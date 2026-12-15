"""Assessment persistence, cross-broker pHash fraud DB, webhook dispatch & DPDP cleanup."""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy.orm import Session

import fraudengine
from models_db import Assessment, AuditLog, ImageFingerprint, Webhook
from security import decrypt_webhook_secret, record_audit_log, sign_webhook_payload, utcnow

logger = logging.getLogger("kiranaflow.assessment_service")

# Injectable HTTP POST callable for deterministic webhook tests
_WEBHOOK_POST_FN: Optional[Callable[..., Any]] = None


def set_webhook_test_sender(fn: Optional[Callable[..., Any]]) -> None:
    """Override HTTP POST function during tests; pass None to restore default."""
    global _WEBHOOK_POST_FN
    _WEBHOOK_POST_FN = fn


def confidence_band(score: float) -> str:
    s = float(score or 0.0)
    if s >= 0.80:
        return "HIGH"
    if s >= 0.55:
        return "MEDIUM"
    if s > 0.0:
        return "LOW"
    return "NONE"


def audit_db_fingerprints(
    db: Session,
    image_paths: List[str],
    *,
    tenant_id: str,
    is_sandbox: bool,
) -> Dict[str, Any]:
    """Check intra-batch & cross-application duplicate photos against SQLAlchemy image_fingerprints."""
    phashes: List[str] = []
    sha256s: List[str] = []
    for path in image_paths:
        fp = fraudengine.generate_image_fingerprint(path)
        if fp:
            phashes.append(fp)
        try:
            sha256s.append(fraudengine.generate_sha256(path))
        except Exception:
            pass

    intra_dup = False
    if len(sha256s) != len(set(sha256s)):
        intra_dup = True
    if not intra_dup:
        for i in range(len(phashes)):
            for j in range(i + 1, len(phashes)):
                try:
                    if fraudengine._hash_similarity(phashes[i], phashes[j]) >= 0.90:
                        intra_dup = True
                        break
                except Exception:
                    continue
            if intra_dup:
                break

    flags: List[str] = []
    if intra_dup:
        flags.append("INTRA_BATCH_DUPLICATE_PHOTOS")

    q = db.query(ImageFingerprint)
    if is_sandbox:
        # Sandbox isolated strictly from live fingerprint pool and other tenants
        q = q.filter(ImageFingerprint.is_sandbox.is_(True), ImageFingerprint.tenant_id == tenant_id)
    else:
        q = q.filter(ImageFingerprint.is_sandbox.is_(False))

    existing_rows = q.all()
    sha_to_row = {r.sha256: r for r in existing_rows if r.sha256}

    historical_dup = False
    cross_broker_dup = False
    matched_hashes: List[str] = []

    for sha in sha256s:
        if sha in sha_to_row:
            row = sha_to_row[sha]
            historical_dup = True
            matched_hashes.append(row.phash)
            if row.tenant_id != tenant_id:
                cross_broker_dup = True

    if not historical_dup:
        for fp in phashes:
            for row in existing_rows:
                try:
                    if fraudengine._hash_similarity(fp, row.phash) >= 0.90:
                        historical_dup = True
                        matched_hashes.append(row.phash)
                        if row.tenant_id != tenant_id:
                            cross_broker_dup = True
                        break
                except Exception:
                    continue
            if historical_dup:
                break

    if historical_dup:
        flags.append("duplicate_evidence_detected")
    if cross_broker_dup:
        flags.append("CROSS_BROKER_DUPLICATE_EVIDENCE")

    duplicate_detected = intra_dup or historical_dup
    return {
        "duplicate_detected": duplicate_detected,
        "intra_batch_duplicate": intra_dup,
        "historical_duplicate": historical_dup,
        "cross_broker_duplicate": cross_broker_dup,
        "matched_hashes": matched_hashes,
        "flags": flags,
        "trust_score": 0.0 if duplicate_detected else 1.0,
        "hashes": phashes,
        "sha256s": sha256s,
    }


def persist_db_fingerprints(
    db: Session,
    *,
    tenant_id: str,
    assessment_id: str,
    hashes: List[str],
    sha256s: List[str],
    is_sandbox: bool,
) -> None:
    """Persist new image fingerprints into SQLAlchemy DB (skipped on duplicates)."""
    count = max(len(hashes), len(sha256s))
    for i in range(count):
        ph = hashes[i] if i < len(hashes) else ""
        sh = sha256s[i] if i < len(sha256s) else ""
        if not ph and not sh:
            continue
        db.add(
            ImageFingerprint(
                tenant_id=tenant_id,
                assessment_id=assessment_id,
                phash=ph,
                sha256=sh,
                is_sandbox=is_sandbox,
            )
        )
    db.commit()


def purge_expired_media_artifacts(
    temp_uploads_dir: Path,
    report_thumbs_dir: Path,
    ttl_seconds: Optional[int] = None,
    db: Optional[Session] = None,
) -> int:
    """DPDP Act TTL sweep deleting raw temporary media and aged report thumbnails."""
    ttl = ttl_seconds if ttl_seconds is not None else int(os.getenv("DPDP_MEDIA_TTL_SECONDS", "3600"))
    cutoff = time.time() - max(ttl, 0)
    purged = 0

    if temp_uploads_dir.exists():
        for entry in temp_uploads_dir.iterdir():
            if entry == report_thumbs_dir or entry.name.startswith("_"):
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    if entry.is_dir():
                        shutil.rmtree(entry, ignore_errors=True)
                    else:
                        entry.unlink(missing_ok=True)
                    purged += 1
            except Exception:
                continue

    if report_thumbs_dir.exists():
        for thumb in report_thumbs_dir.iterdir():
            try:
                if thumb.is_file() and thumb.stat().st_mtime < cutoff:
                    thumb.unlink(missing_ok=True)
                    purged += 1
            except Exception:
                continue

    if purged > 0 and db is not None:
        record_audit_log(
            db,
            tenant_id=None,
            actor_type="system",
            actor_id="dpdp_ttl_janitor",
            action="dpdp.media_purged",
            resource_type="media_artifacts",
            resource_id="temp_uploads",
            details={"purged_entries": purged, "ttl_seconds": ttl},
        )
    return purged


def _default_post(url: str, *, content: bytes, headers: Dict[str, str], timeout: float = 5.0) -> Any:
    import httpx

    return httpx.post(url, content=content, headers=headers, timeout=timeout)


def dispatch_webhooks(
    db: Session,
    *,
    tenant_id: str,
    event_name: str,
    payload: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Sign (HMAC-SHA256) and deliver matching webhook events for a tenant."""
    hooks = (
        db.query(Webhook)
        .filter(Webhook.tenant_id == tenant_id, Webhook.is_active.is_(True))
        .all()
    )
    if not hooks:
        return []

    sender = _WEBHOOK_POST_FN or _default_post
    delivery_results: List[Dict[str, Any]] = []

    envelope = {
        "event": event_name,
        "delivery_id": f"kf_dlv_{uuid.uuid4().hex[:16]}",
        "timestamp": utcnow().isoformat(),
        "data": payload,
    }
    body_bytes = json.dumps(envelope, separators=(",", ":"), default=str).encode("utf-8")

    for hook in hooks:
        subscribed = hook.events_json or ["*"]
        if "*" not in subscribed and event_name not in subscribed:
            continue

        try:
            secret = decrypt_webhook_secret(hook.secret_encrypted)
        except Exception as e:
            logger.warning(f"Failed decrypting webhook {hook.id}: {e}")
            continue

        sig_header, _ = sign_webhook_payload(secret, body_bytes)
        headers = {
            "Content-Type": "application/json",
            "X-KiranaFlow-Signature": sig_header,
            "X-KiranaFlow-Event": event_name,
            "X-KiranaFlow-Delivery": envelope["delivery_id"],
        }

        t0 = time.perf_counter()
        status_code = 0
        ok = False
        err_msg = None
        for attempt in range(2):
            try:
                resp = sender(hook.url, content=body_bytes, headers=headers, timeout=5.0)
                status_code = int(getattr(resp, "status_code", 200))
                ok = 200 <= status_code < 300
                if ok:
                    break
            except Exception as exc:
                err_msg = str(exc)

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        record_audit_log(
            db,
            tenant_id=tenant_id,
            actor_type="webhook",
            actor_id=hook.id,
            action="webhook.delivered" if ok else "webhook.failed",
            resource_type="webhook",
            resource_id=hook.id,
            details={
                "event": event_name,
                "url": hook.url,
                "status_code": status_code,
                "latency_ms": latency_ms,
                "error": err_msg,
            },
        )
        delivery_results.append(
            {
                "webhook_id": hook.id,
                "event": event_name,
                "status_code": status_code,
                "delivered": ok,
            }
        )

    return delivery_results


def format_v1_assessment_payload(assessment: Assessment) -> Dict[str, Any]:
    """Serialize Assessment ORM row into standardized B2B /v1/assessments contract."""
    payload = dict(assessment.payload_json or {})
    if assessment.status in ("queued", "processing"):
        return {
            "assessment_id": assessment.id,
            "request_id": assessment.request_id,
            "external_ref_id": assessment.external_ref_id,
            "idempotency_key": assessment.idempotency_key,
            "is_sandbox": assessment.is_sandbox,
            "status": assessment.status,
            "decision_status": assessment.decision_status,
            "model_version": assessment.model_version,
            "created_at": assessment.created_at.isoformat() if assessment.created_at else None,
            "completed_at": None,
        }

    if assessment.status == "failed" and not payload:
        return {
            "assessment_id": assessment.id,
            "request_id": assessment.request_id,
            "external_ref_id": assessment.external_ref_id,
            "idempotency_key": assessment.idempotency_key,
            "is_sandbox": assessment.is_sandbox,
            "status": "failed",
            "decision_status": assessment.decision_status,
            "reason_codes": assessment.reason_codes_json or [],
            "error": assessment.error_detail,
            "created_at": assessment.created_at.isoformat() if assessment.created_at else None,
            "completed_at": assessment.completed_at.isoformat() if assessment.completed_at else None,
        }

    conf = float(payload.get("confidence_score", assessment.confidence_score or 0.0))
    return {
        "assessment_id": assessment.id,
        "request_id": assessment.request_id,
        "external_ref_id": assessment.external_ref_id,
        "idempotency_key": assessment.idempotency_key,
        "is_sandbox": assessment.is_sandbox,
        "status": assessment.status,
        "decision_status": payload.get("decision_status", assessment.decision_status),
        "reason_codes": payload.get("reason_codes", assessment.reason_codes_json or []),
        "confidence_score": conf,
        "confidence_band": confidence_band(conf),
        "trust_score": float(payload.get("trust_score", assessment.trust_score or 0.0)),
        "monthly_revenue": int(payload.get("monthly_revenue", assessment.monthly_revenue or 0)),
        "net_cash_flow": int(payload.get("net_cash_flow", 0)),
        "recommended_loan_amount": int(payload.get("recommended_loan_amount", assessment.recommended_loan_amount or 0)),
        "estimated_revenue_band": payload.get("monthly_revenue_range", [0, 0]),
        "net_income_band": payload.get("monthly_income_range", [0, 0]),
        "recommended_loan_band": payload.get("safe_loan_band", "INELIGIBLE"),
        "ccc_days": float(payload.get("ccc_value", 0.0)),
        "ccc_tier": payload.get("ccc_tier", "N/A"),
        "location_tier": payload.get("location_tier", assessment.location_tier),
        "geo_multiplier": float(payload.get("geo_multiplier", 1.0)),
        "fraud_status": payload.get("fraud_status", "Unknown"),
        "review_route": payload.get("review_route", "Manual Review"),
        "fraud_flags": payload.get("fraud_flags", []),
        "exif_flags": payload.get("exif_flags", []),
        "duplicate_detected": bool(payload.get("duplicate_detected", False)),
        "data_provenance": payload.get("data_provenance", {}),
        "vision_features": payload.get("vision_features", {}),
        "geo_features": payload.get("geo_features", {}),
        "shap_contributions": payload.get("shap_contributions", []),
        "risk_flags": payload.get("risk_flags", []),
        "bank_analysis": payload.get("bank_analysis"),
        "payment_reconciliation": payload.get("payment_reconciliation"),
        "video_analysis": payload.get("video_analysis"),
        "model_version": assessment.model_version,
        "created_at": assessment.created_at.isoformat() if assessment.created_at else None,
        "completed_at": assessment.completed_at.isoformat() if assessment.completed_at else None,
    }
