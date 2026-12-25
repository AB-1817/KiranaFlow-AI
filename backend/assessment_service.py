"""Assessment persistence, cross-broker pHash fraud DB, webhook dispatch & DPDP cleanup."""

from __future__ import annotations

from app_config import is_local_env
import ipaddress
import json
import logging
import os
import shutil
import socket
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

from sqlalchemy.orm import Session

import fraudengine
import site_visit
import storage
from models_db import Assessment, AsyncJob, AuditLog, ImageFingerprint, Webhook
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
    revisit: Optional[Assessment] = None,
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

    # An officer photographing a shop again sees the same shelves as the merchant's own
    # upload. Only look-alikes are excused, for the same tenant and shop reference; an
    # identical file is still a duplicate.
    look_alike_rows = existing_rows
    if revisit is not None and revisit.external_ref_id and site_visit.is_verified(revisit.site_visit_json):
        same_shop = {
            row_id
            for (row_id,) in db.query(Assessment.id).filter(
                Assessment.tenant_id == tenant_id, Assessment.external_ref_id == revisit.external_ref_id
            )
        }
        look_alike_rows = [r for r in existing_rows if r.assessment_id not in same_shop]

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
            for row in look_alike_rows:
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

    try:
        purged += storage.purge_remote(ttl)
    except Exception as exc:
        logger.warning(f"Object storage purge failed: {exc}")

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


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_webhook_url(url: str, *, resolve_dns: bool = False) -> str:
    """Enforce SSRF protections on registered & delivered webhook URLs."""
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        raise ValueError("Webhook URL must use http:// or https://.")
    if not is_local_env() and scheme != "https":
        if os.getenv("ALLOW_HTTP_WEBHOOKS", "0") != "1":
            raise ValueError("Production webhooks must use https://.")
    if parsed.username or parsed.password:
        raise ValueError("Webhook URL must not embed credentials.")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("Webhook URL must contain a valid hostname.")

    allow_local = os.getenv("ALLOW_LOCAL_WEBHOOKS", "0") == "1"
    if not allow_local:
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            raise ValueError(f"Blocked internal webhook hostname: {host}")
        try:
            ip_literal = ipaddress.ip_address(host)
            if _is_forbidden_ip(ip_literal):
                raise ValueError(f"Blocked non-public webhook IP target: {host}")
        except ValueError as ve:
            if str(ve).startswith("Blocked non-public"):
                raise

        if resolve_dns:
            try:
                infos = socket.getaddrinfo(host, parsed.port or (443 if scheme == "https" else 80))
                for info in infos:
                    ip_str = info[4][0].split("%", 1)[0]
                    ip_obj = ipaddress.ip_address(ip_str)
                    if _is_forbidden_ip(ip_obj):
                        raise ValueError(f"Resolved webhook host {host} -> forbidden IP {ip_str}")
            except OSError as exc:
                raise ValueError(f"Unable to resolve webhook host {host}: {exc}") from exc

    return cleaned


def _default_post(url: str, *, content: bytes, headers: Dict[str, str], timeout: float = 5.0) -> Any:
    import httpx

    validate_webhook_url(url, resolve_dns=True)
    return httpx.post(url, content=content, headers=headers, timeout=timeout)


def enqueue_async_job(
    db: Session,
    *,
    job_type: str,
    tenant_id: Optional[str],
    resource_id: str,
    payload: Dict[str, Any],
    delay_seconds: int = 0,
    max_attempts: int = 3,
) -> AsyncJob:
    """Persist an idempotent durable background job for retry & restart recovery."""
    now = utcnow()
    job = AsyncJob(
        id=f"kf_job_{uuid.uuid4().hex[:16]}",
        job_type=job_type,
        tenant_id=tenant_id,
        resource_id=resource_id,
        payload_json=payload,
        status="queued",
        attempts=0,
        max_attempts=max_attempts,
        run_after=now + timedelta(seconds=max(0, delay_seconds)),
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def _deliver_single_webhook(
    db: Session,
    *,
    hook: Webhook,
    event_name: str,
    delivery_id: str,
    body_bytes: bytes,
    queue_retry_on_fail: bool = True,
) -> Dict[str, Any]:
    sender = _WEBHOOK_POST_FN or _default_post
    try:
        secret = decrypt_webhook_secret(hook.secret_encrypted)
    except Exception as e:
        logger.warning(f"Failed decrypting webhook {hook.id}: {e}")
        return {"webhook_id": hook.id, "event": event_name, "status_code": 0, "delivered": False}

    sig_header, _ = sign_webhook_payload(secret, body_bytes)
    headers = {
        "Content-Type": "application/json",
        "X-KiranaFlow-Signature": sig_header,
        "X-KiranaFlow-Event": event_name,
        "X-KiranaFlow-Delivery": delivery_id,
    }

    t0 = time.perf_counter()
    status_code = 0
    ok = False
    err_msg = None
    for _attempt in range(2):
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
        tenant_id=hook.tenant_id,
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

    if not ok and queue_retry_on_fail:
        enqueue_async_job(
            db,
            job_type="webhook_retry",
            tenant_id=hook.tenant_id,
            resource_id=hook.id,
            payload={
                "webhook_id": hook.id,
                "event_name": event_name,
                "delivery_id": delivery_id,
                "body_json": body_bytes.decode("utf-8"),
            },
            delay_seconds=15,
            max_attempts=3,
        )

    return {
        "webhook_id": hook.id,
        "event": event_name,
        "status_code": status_code,
        "delivered": ok,
    }


def dispatch_webhooks(
    db: Session,
    *,
    tenant_id: str,
    event_name: str,
    payload: Dict[str, Any],
    queue_retry_on_fail: bool = True,
) -> List[Dict[str, Any]]:
    """Sign (HMAC-SHA256) and deliver matching webhook events for a tenant."""
    hooks = (
        db.query(Webhook)
        .filter(Webhook.tenant_id == tenant_id, Webhook.is_active.is_(True))
        .all()
    )
    if not hooks:
        return []

    delivery_results: List[Dict[str, Any]] = []
    delivery_id = f"kf_dlv_{uuid.uuid4().hex[:16]}"
    envelope = {
        "event": event_name,
        "delivery_id": delivery_id,
        "timestamp": utcnow().isoformat(),
        "data": payload,
    }
    body_bytes = json.dumps(envelope, separators=(",", ":"), default=str).encode("utf-8")

    for hook in hooks:
        subscribed = hook.events_json or ["*"]
        if "*" not in subscribed and event_name not in subscribed:
            continue
        delivery_results.append(
            _deliver_single_webhook(
                db,
                hook=hook,
                event_name=event_name,
                delivery_id=delivery_id,
                body_bytes=body_bytes,
                queue_retry_on_fail=queue_retry_on_fail,
            )
        )

    return delivery_results


JobHandler = Callable[[Session, AsyncJob], None]

# job_type -> (handler, on_dead_letter). A handler returns on success and raises to be retried.
_JOB_HANDLERS: Dict[str, Any] = {}


def register_job_handler(
    job_type: str, handler: JobHandler, on_dead_letter: Optional[JobHandler] = None
) -> None:
    _JOB_HANDLERS[job_type] = (handler, on_dead_letter)


def _retry_webhook(db: Session, job: AsyncJob) -> None:
    payload = dict(job.payload_json or {})
    hook = db.query(Webhook).filter(Webhook.id == payload.get("webhook_id")).first()
    if hook is None or not hook.is_active:
        return  # Webhook removed or inactive: close the retry.
    res = _deliver_single_webhook(
        db,
        hook=hook,
        event_name=str(payload.get("event_name") or "assessment.completed"),
        delivery_id=str(payload.get("delivery_id") or job.id),
        body_bytes=str(payload.get("body_json") or "{}").encode("utf-8"),
        queue_retry_on_fail=False,
    )
    if not res.get("delivered"):
        raise RuntimeError(f"HTTP {res.get('status_code')}")


register_job_handler("webhook_retry", _retry_webhook)


def claim_job(db: Session, job_id: str) -> Optional[AsyncJob]:
    """Atomically move one queued job to running, so only one worker takes it."""
    claimed = (
        db.query(AsyncJob)
        .filter(AsyncJob.id == job_id, AsyncJob.status == "queued")
        .update(
            {"status": "running", "attempts": AsyncJob.attempts + 1, "updated_at": utcnow()},
            synchronize_session=False,
        )
    )
    db.commit()
    if claimed != 1:
        return None
    return db.query(AsyncJob).filter(AsyncJob.id == job_id).populate_existing().first()


def _dead_letter(db: Session, job: AsyncJob, error: str) -> None:
    job.status = "dead_letter"
    job.last_error = error
    job.updated_at = utcnow()
    db.add(job)
    db.commit()
    record_audit_log(
        db,
        tenant_id=job.tenant_id,
        actor_type="system",
        actor_id="durable_job_worker",
        action="job.dead_letter",
        resource_type="async_job",
        resource_id=job.id,
        details={"job_type": job.job_type, "resource_id": job.resource_id, "error": error},
    )
    _, on_dead_letter = _JOB_HANDLERS.get(job.job_type, (None, None))
    if on_dead_letter is not None:
        on_dead_letter(db, job)


def run_claimed_job(db: Session, job: AsyncJob) -> str:
    """Execute a claimed job and record the outcome. Returns the new job status."""
    job_id = job.id
    handler, _ = _JOB_HANDLERS.get(job.job_type, (None, None))
    try:
        if handler is None:
            raise RuntimeError(f"No handler for job type {job.job_type}")
        handler(db, job)
    except Exception as exc:
        logger.warning(f"Job {job_id} attempt failed: {exc}")
        db.rollback()
        job = db.query(AsyncJob).filter(AsyncJob.id == job_id).first()
        if job.attempts >= job.max_attempts:
            _dead_letter(db, job, str(exc))
            return "dead_letter"
        job.status = "queued"
        job.last_error = str(exc)
        job.run_after = utcnow() + timedelta(seconds=15 * (2 ** job.attempts))
    else:
        job = db.query(AsyncJob).filter(AsyncJob.id == job_id).first()
        job.status = "completed"
        job.last_error = None
    job.updated_at = utcnow()
    db.add(job)
    db.commit()
    return job.status


def requeue_stale_jobs(db: Session) -> int:
    """Recover jobs left 'running' by a worker that died mid-run."""
    stale_after = int(os.getenv("JOB_STALE_SECONDS", "600") or 600)
    cutoff = utcnow() - timedelta(seconds=stale_after)
    stale = db.query(AsyncJob).filter(AsyncJob.status == "running", AsyncJob.updated_at < cutoff).all()
    for job in stale:
        if job.attempts >= job.max_attempts:
            _dead_letter(db, job, "worker_lost")
        else:
            job.status = "queued"
            job.last_error = "worker_lost"
            job.run_after = utcnow()
            job.updated_at = utcnow()
            db.add(job)
            db.commit()
    return len(stale)


def process_pending_jobs(
    db: Session, *, max_jobs: int = 10, exclude_types: tuple = ()
) -> Dict[str, int]:
    """Process due jobs with exponential backoff."""
    requeue_stale_jobs(db)
    query = db.query(AsyncJob.id).filter(AsyncJob.status == "queued", AsyncJob.run_after <= utcnow())
    if exclude_types:
        query = query.filter(AsyncJob.job_type.notin_(exclude_types))
    due_ids = [row[0] for row in query.order_by(AsyncJob.created_at.asc()).limit(max_jobs).all()]

    processed = succeeded = dead_lettered = 0
    for job_id in due_ids:
        job = claim_job(db, job_id)
        if job is None:
            continue  # Another worker took it.
        processed += 1
        outcome = run_claimed_job(db, job)
        succeeded += outcome == "completed"
        dead_lettered += outcome == "dead_letter"

    return {"processed": processed, "succeeded": succeeded, "dead_lettered": dead_lettered}


def erase_assessment_media(
    db: Session,
    *,
    assessment: Assessment,
    report_thumbs_dir: Path,
    actor_type: str,
    actor_id: str,
    purge_fingerprints: bool = False,
) -> Dict[str, Any]:
    """DPDP Right-to-Erasure: purge stored thumbnails (and optionally hashes) for an assessment."""
    thumb_deleted = False
    thumb_path = report_thumbs_dir / f"{assessment.id}.jpg"
    if storage.delete_thumbnail(assessment.id):
        thumb_deleted = True
    if thumb_path.exists():
        thumb_path.unlink(missing_ok=True)
        thumb_deleted = True

    fingerprints_removed = 0
    if purge_fingerprints:
        fingerprints_removed = (
            db.query(ImageFingerprint)
            .filter(ImageFingerprint.assessment_id == assessment.id)
            .delete(synchronize_session=False)
        )

    erased_at = utcnow()
    assessment.media_erased_at = erased_at
    payload = dict(assessment.payload_json or {})
    payload["media_erased_at"] = erased_at.isoformat()
    assessment.payload_json = payload
    db.add(assessment)
    db.commit()

    record_audit_log(
        db,
        tenant_id=assessment.tenant_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action="dpdp.media_erased",
        resource_type="assessment",
        resource_id=assessment.id,
        details={
            "thumb_deleted": thumb_deleted,
            "fingerprints_removed": fingerprints_removed,
            "purge_fingerprints": purge_fingerprints,
        },
    )
    return {
        "assessment_id": assessment.id,
        "thumb_deleted": thumb_deleted,
        "fingerprints_removed": fingerprints_removed,
        "media_erased_at": erased_at.isoformat(),
    }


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
        "recommended_action": payload.get("recommended_action"),
        "estimate_label": payload.get("estimate_label", "Unvalidated estimate"),
        "loan_sizing": payload.get("loan_sizing"),
        "officer_sizing": payload.get("officer_sizing"),
        "model_estimate": payload.get("model_estimate"),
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
        "site_visit": assessment.site_visit_json,
        "site_visit_required": not site_visit.is_verified(assessment.site_visit_json),
        "consent_id": getattr(assessment, "consent_id", None),
        "consent_granted": bool(getattr(assessment, "consent_granted", True)),
        "media_erased_at": (
            assessment.media_erased_at.isoformat()
            if getattr(assessment, "media_erased_at", None)
            else payload.get("media_erased_at")
        ),
        "model_version": assessment.model_version,
        "created_at": assessment.created_at.isoformat() if assessment.created_at else None,
        "completed_at": assessment.completed_at.isoformat() if assessment.completed_at else None,
    }
