"""Versioned B2B REST API (/v1/...) for brokers, DSAs, and NBFC lenders."""

from __future__ import annotations

import csv
import io
import logging
import shutil
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Response,
    UploadFile,
)
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from assessment_service import (
    audit_db_fingerprints,
    dispatch_webhooks,
    format_v1_assessment_payload,
    persist_db_fingerprints,
    purge_expired_media_artifacts,
)
from calibration import OUTCOME_STATUS_SCORES, compute_empirical_calibration
from db import get_db, get_session_factory
from models_db import ApiKey, Assessment, AuditLog, LoanOutcome, Tenant, UsageEvent, Webhook
from pdf_generator import generate_sanction_report
from security import (
    DEFAULT_BROKER_SCOPES,
    VALID_SCOPES,
    AuthContext,
    generate_api_key,
    generate_webhook_secret,
    get_monthly_billable_usage,
    record_audit_log,
    record_usage_event,
    require_admin_access,
    require_scopes,
    utcnow,
)

logger = logging.getLogger("kiranaflow.v1")

router = APIRouter(prefix="/v1", tags=["Enterprise B2B API v1"])


# ── Pydantic Request Schemas ──────────────────────────────────────────────────


class CreateTenantRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=160)
    business_type: str = Field(default="broker", pattern="^(broker|dsa|nbfc|fintech|internal)$")
    plan_tier: str = Field(default="starter", pattern="^(sandbox|starter|growth|enterprise)$")
    monthly_quota: int = Field(default=500, ge=1, le=10_000_000)


class CreateApiKeyRequest(BaseModel):
    tenant_id: str = Field(..., min_length=3, max_length=64)
    name: str = Field(default="Production Key", min_length=1, max_length=120)
    environment: str = Field(default="live", pattern="^(live|test)$")
    scopes: Optional[List[str]] = None
    rate_limit_rpm: int = Field(default=60, ge=1, le=10_000)
    expires_in_days: Optional[int] = Field(default=None, ge=1, le=3650)


class RegisterWebhookRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=512)
    events: List[str] = Field(default_factory=lambda: ["assessment.completed", "assessment.rejected"])


class OverrideDecisionRequest(BaseModel):
    decision_status: str = Field(..., pattern="^(AUTO_APPROVE|MANUAL_REVIEW|REJECTED_FRAUD)$")
    notes: str = Field(..., min_length=3, max_length=1000)


class RecordOutcomeRequest(BaseModel):
    assessment_id: str = Field(..., min_length=4, max_length=64)
    outcome_status: str = Field(
        ...,
        pattern="^(REPAID_ON_TIME|LATE_1_30|LATE_31_60|DEFAULT_NPA)$",
    )
    dpd_max: int = Field(default=0, ge=0, le=3650)
    observed_monthly_revenue: Optional[int] = Field(default=None, ge=0, le=100_000_000)
    notes: Optional[str] = Field(default=None, max_length=1000)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _rate_headers(auth: AuthContext, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    if auth.rate_limit_rpm is not None:
        headers["X-RateLimit-Limit"] = str(auth.rate_limit_rpm)
    if auth.rate_limit_remaining is not None:
        headers["X-RateLimit-Remaining"] = str(auth.rate_limit_remaining)
    if extra:
        headers.update(extra)
    return headers


def _apply_headers(response: Response, auth: AuthContext) -> None:
    for k, v in _rate_headers(auth).items():
        response.headers[k] = v


def _save_upload_file(upload: UploadFile, dest: Path) -> None:
    upload.file.seek(0)
    with open(dest, "wb") as out:
        shutil.copyfileobj(upload.file, out)


def _validate_upload_files(
    store_photos: List[UploadFile],
    bank_statement: Optional[UploadFile],
    supplier_bill: Optional[UploadFile],
    payment_receipt: Optional[UploadFile],
    shop_video: Optional[UploadFile],
) -> None:
    if len(store_photos) < 3:
        raise HTTPException(400, f"Minimum 3 store photos required. Got {len(store_photos)}.")
    if len(store_photos) > 5:
        raise HTTPException(400, f"Maximum 5 store photos allowed. Got {len(store_photos)}.")

    def _is_pdf(u: UploadFile) -> bool:
        return "pdf" in (u.content_type or "").lower() or (u.filename or "").lower().endswith(".pdf")

    def _is_img(u: UploadFile) -> bool:
        ct = (u.content_type or "").lower()
        fn = (u.filename or "").lower()
        return any(x in ct for x in ("jpeg", "jpg", "png")) or fn.endswith((".jpg", ".jpeg", ".png"))

    def _is_vid(u: UploadFile) -> bool:
        ct = (u.content_type or "").lower()
        fn = (u.filename or "").lower()
        return ct.startswith("video/") or fn.endswith((".mp4", ".mov", ".avi", ".mkv"))

    if bank_statement is not None and not _is_pdf(bank_statement):
        raise HTTPException(400, "bank_statement must be a PDF file.")
    if supplier_bill is not None and not _is_img(supplier_bill):
        raise HTTPException(400, "supplier_bill must be a JPG or PNG image.")
    if payment_receipt is not None and not _is_img(payment_receipt):
        raise HTTPException(400, "payment_receipt must be a JPG or PNG image.")
    if shop_video is not None and not _is_vid(shop_video):
        raise HTTPException(400, "shop_video must be MP4, MOV, AVI, or MKV.")
    for i, photo in enumerate(store_photos):
        if not _is_img(photo):
            raise HTTPException(400, f"store_photos[{i}] must be JPG or PNG.")


def _store_batch_files(
    *,
    session_dir: Path,
    store_photos: List[UploadFile],
    bank_statement: Optional[UploadFile],
    supplier_bill: Optional[UploadFile],
    payment_receipt: Optional[UploadFile],
    shop_video: Optional[UploadFile],
) -> Dict[str, Any]:
    session_dir.mkdir(parents=True, exist_ok=True)
    image_paths: List[str] = []
    original_filenames: List[str] = []

    for i, photo in enumerate(store_photos):
        orig = photo.filename or f"store_{i}.jpg"
        ext = Path(orig).suffix or ".jpg"
        dest = session_dir / f"store_{i}{ext}"
        _save_upload_file(photo, dest)
        image_paths.append(str(dest))
        original_filenames.append(orig)

    bank_path = bill_path = receipt_path = video_path = None
    if bank_statement is not None:
        p = session_dir / "bank_statement.pdf"
        _save_upload_file(bank_statement, p)
        bank_path = str(p)
    if supplier_bill is not None:
        ext = Path(supplier_bill.filename or "bill.jpg").suffix or ".jpg"
        p = session_dir / f"supplier_bill{ext}"
        _save_upload_file(supplier_bill, p)
        bill_path = str(p)
    if payment_receipt is not None:
        ext = Path(payment_receipt.filename or "receipt.jpg").suffix or ".jpg"
        p = session_dir / f"payment_receipt{ext}"
        _save_upload_file(payment_receipt, p)
        receipt_path = str(p)
    if shop_video is not None:
        ext = Path(shop_video.filename or "video.mp4").suffix or ".mp4"
        p = session_dir / f"shop_video{ext}"
        _save_upload_file(shop_video, p)
        video_path = str(p)

    return {
        "image_paths": image_paths,
        "original_filenames": original_filenames,
        "bank_path": bank_path,
        "bill_path": bill_path,
        "receipt_path": receipt_path,
        "video_path": video_path,
    }


# ── Tenant & API Key Management ───────────────────────────────────────────────


@router.post("/tenants", status_code=201)
def create_tenant(
    body: CreateTenantRequest,
    response: Response,
    auth: AuthContext = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    if not auth.is_admin_token:
        raise HTTPException(403, {"error": "PLATFORM_ADMIN_REQUIRED", "message": "X-Admin-Token required to provision tenants."})

    tenant = Tenant(
        id=f"kf_ten_{uuid.uuid4().hex[:12]}",
        name=body.name.strip(),
        business_type=body.business_type,
        plan_tier=body.plan_tier,
        monthly_quota=body.monthly_quota,
        status="active",
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)

    record_audit_log(
        db,
        tenant_id=tenant.id,
        actor_type="admin",
        actor_id="platform_admin",
        action="tenant.created",
        resource_type="tenant",
        resource_id=tenant.id,
        details={"name": tenant.name, "business_type": tenant.business_type, "plan_tier": tenant.plan_tier},
    )
    _apply_headers(response, auth)
    return {
        "id": tenant.id,
        "name": tenant.name,
        "business_type": tenant.business_type,
        "plan_tier": tenant.plan_tier,
        "monthly_quota": tenant.monthly_quota,
        "status": tenant.status,
        "created_at": tenant.created_at.isoformat(),
    }


@router.get("/tenants")
def list_tenants(
    response: Response,
    auth: AuthContext = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    _apply_headers(response, auth)
    if auth.is_admin_token:
        rows = db.query(Tenant).order_by(Tenant.created_at.desc()).all()
    else:
        rows = [auth.tenant]
    return {
        "tenants": [
            {
                "id": t.id,
                "name": t.name,
                "business_type": t.business_type,
                "plan_tier": t.plan_tier,
                "monthly_quota": t.monthly_quota,
                "status": t.status,
                "created_at": t.created_at.isoformat(),
            }
            for t in rows
        ]
    }


@router.post("/keys", status_code=201)
def create_api_key(
    body: CreateApiKeyRequest,
    response: Response,
    auth: AuthContext = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    if not auth.is_admin_token and auth.tenant.id != body.tenant_id:
        raise HTTPException(403, {"error": "TENANT_ISOLATION", "message": "Cannot create API keys for another tenant."})

    tenant = db.query(Tenant).filter(Tenant.id == body.tenant_id).first()
    if tenant is None:
        raise HTTPException(404, {"error": "TENANT_NOT_FOUND", "tenant_id": body.tenant_id})

    requested_scopes = list(body.scopes) if body.scopes is not None else list(DEFAULT_BROKER_SCOPES)
    invalid = sorted(set(requested_scopes) - VALID_SCOPES)
    if invalid:
        raise HTTPException(400, {"error": "INVALID_SCOPES", "invalid_scopes": invalid, "allowed": sorted(VALID_SCOPES)})

    plaintext, prefix, key_hash = generate_api_key(body.environment)
    expires_at = utcnow() + timedelta(days=body.expires_in_days) if body.expires_in_days else None

    key_row = ApiKey(
        id=f"kf_key_{uuid.uuid4().hex[:14]}",
        tenant_id=tenant.id,
        name=body.name.strip(),
        key_prefix=prefix,
        key_hash=key_hash,
        environment=body.environment,
        scopes_json=requested_scopes,
        rate_limit_rpm=body.rate_limit_rpm,
        is_active=True,
        expires_at=expires_at,
    )
    db.add(key_row)
    db.commit()
    db.refresh(key_row)

    record_audit_log(
        db,
        tenant_id=tenant.id,
        actor_type="admin" if auth.is_admin_token else "api_key",
        actor_id=auth.api_key.id if auth.api_key else "platform_admin",
        action="api_key.created",
        resource_type="api_key",
        resource_id=key_row.id,
        details={"key_prefix": prefix, "environment": body.environment, "scopes": requested_scopes},
    )
    _apply_headers(response, auth)
    return {
        "key_id": key_row.id,
        "tenant_id": key_row.tenant_id,
        "name": key_row.name,
        "api_key": plaintext,  # Shown ONCE on creation; never stored in DB
        "key_prefix": key_row.key_prefix,
        "environment": key_row.environment,
        "scopes": key_row.scopes_json,
        "rate_limit_rpm": key_row.rate_limit_rpm,
        "expires_at": key_row.expires_at.isoformat() if key_row.expires_at else None,
        "created_at": key_row.created_at.isoformat(),
    }


@router.get("/keys")
def list_api_keys(
    response: Response,
    tenant_id: Optional[str] = Query(default=None),
    auth: AuthContext = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    _apply_headers(response, auth)
    q = db.query(ApiKey)
    if auth.is_admin_token:
        if tenant_id:
            q = q.filter(ApiKey.tenant_id == tenant_id)
    else:
        q = q.filter(ApiKey.tenant_id == auth.tenant.id)

    rows = q.order_by(ApiKey.created_at.desc()).all()
    return {
        "keys": [
            {
                "key_id": k.id,
                "tenant_id": k.tenant_id,
                "name": k.name,
                "key_prefix": k.key_prefix,
                "environment": k.environment,
                "scopes": k.scopes_json,
                "rate_limit_rpm": k.rate_limit_rpm,
                "is_active": k.is_active,
                "expires_at": k.expires_at.isoformat() if k.expires_at else None,
                "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None,
                "created_at": k.created_at.isoformat(),
            }
            for k in rows
        ]
    }


@router.delete("/keys/{key_id}")
def revoke_api_key(
    key_id: str,
    response: Response,
    auth: AuthContext = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    row = db.query(ApiKey).filter(ApiKey.id == key_id).first()
    if row is None or (not auth.is_admin_token and row.tenant_id != auth.tenant.id):
        raise HTTPException(404, {"error": "KEY_NOT_FOUND", "key_id": key_id})

    row.is_active = False
    db.add(row)
    db.commit()

    record_audit_log(
        db,
        tenant_id=row.tenant_id,
        actor_type="admin" if auth.is_admin_token else "api_key",
        actor_id=auth.api_key.id if auth.api_key else "platform_admin",
        action="api_key.revoked",
        resource_type="api_key",
        resource_id=row.id,
        details={"key_prefix": row.key_prefix},
    )
    _apply_headers(response, auth)
    return {"key_id": row.id, "is_active": False, "status": "revoked"}


# ── Background Worker & Persistence Helper ────────────────────────────────────


def _complete_assessment_row(
    db: Session,
    *,
    assessment: Assessment,
    pred_dict: Dict[str, Any],
    dup_audit: Dict[str, Any],
    api_key_id: Optional[str],
    latency_ms: float,
    endpoint: str,
) -> Dict[str, Any]:
    decision_status = str(pred_dict.get("decision_status", "MANUAL_REVIEW"))
    assessment.status = "completed"
    assessment.decision_status = decision_status
    assessment.trust_score = float(pred_dict.get("trust_score", 0.0))
    assessment.confidence_score = float(pred_dict.get("confidence_score", 0.0))
    assessment.monthly_revenue = int(pred_dict.get("monthly_revenue", 0))
    assessment.recommended_loan_amount = int(pred_dict.get("recommended_loan_amount", 0))
    assessment.location_tier = str(pred_dict.get("location_tier", "unknown"))
    assessment.geo_source = str((pred_dict.get("data_provenance") or {}).get("geo_source", "fallback"))
    assessment.reason_codes_json = list(pred_dict.get("reason_codes", []))
    assessment.payload_json = pred_dict
    assessment.completed_at = utcnow()
    db.add(assessment)
    db.commit()
    db.refresh(assessment)

    if not dup_audit.get("duplicate_detected"):
        persist_db_fingerprints(
            db,
            tenant_id=assessment.tenant_id,
            assessment_id=assessment.id,
            hashes=list(dup_audit.get("hashes", [])),
            sha256s=list(dup_audit.get("sha256s", [])),
            is_sandbox=assessment.is_sandbox,
        )

    record_usage_event(
        db,
        tenant_id=assessment.tenant_id,
        api_key_id=api_key_id,
        endpoint=endpoint,
        method="POST",
        assessment_id=assessment.id,
        status_code=200,
        billable_units=0 if assessment.is_sandbox else 1,
        is_sandbox=assessment.is_sandbox,
        latency_ms=latency_ms,
    )
    record_audit_log(
        db,
        tenant_id=assessment.tenant_id,
        actor_type="api_key",
        actor_id=api_key_id or assessment.tenant_id,
        action="assessment.completed",
        resource_type="assessment",
        resource_id=assessment.id,
        details={
            "decision_status": decision_status,
            "is_sandbox": assessment.is_sandbox,
            "recommended_loan_amount": assessment.recommended_loan_amount,
            "duplicate_detected": bool(dup_audit.get("duplicate_detected")),
        },
    )

    formatted = format_v1_assessment_payload(assessment)
    event_name = "assessment.rejected" if decision_status.startswith("REJECTED_") else "assessment.completed"
    dispatch_webhooks(db, tenant_id=assessment.tenant_id, event_name=event_name, payload=formatted)
    return formatted


def _run_async_v1_worker(
    *,
    assessment_id: str,
    session_dir: Path,
    file_bundle: Dict[str, Any],
    lat: Optional[float],
    lon: Optional[float],
    inventory_days: Optional[float],
    receivable_days: Optional[float],
    payable_days: Optional[float],
    retain_media: bool,
) -> None:
    import api

    t0 = time.perf_counter()
    SessionLocal = get_session_factory()
    db = SessionLocal()
    try:
        assessment = db.query(Assessment).filter(Assessment.id == assessment_id).first()
        if assessment is None:
            return
        assessment.status = "processing"
        db.add(assessment)
        db.commit()

        dup_capture: Dict[str, Any] = {}

        def _db_dup_check(paths: List[str]) -> Dict[str, Any]:
            res = audit_db_fingerprints(
                db, paths, tenant_id=assessment.tenant_id, is_sandbox=assessment.is_sandbox
            )
            dup_capture.update(res)
            return res

        pred_resp, dup_audit = api.execute_underwriting_session(
            session_id=assessment.id,
            session_dir=session_dir,
            image_paths=file_bundle["image_paths"],
            original_filenames=file_bundle["original_filenames"],
            bank_path=file_bundle["bank_path"],
            bill_path=file_bundle["bill_path"],
            receipt_path=file_bundle["receipt_path"],
            video_path=file_bundle["video_path"],
            lat=lat,
            lon=lon,
            inventory_days=inventory_days,
            receivable_days=receivable_days,
            payable_days=payable_days,
            duplicate_auditor=_db_dup_check,
            retain_thumbnail=retain_media,
            calibration_db=db,
            calibration_tenant_id=assessment.tenant_id,
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0
        _complete_assessment_row(
            db,
            assessment=assessment,
            pred_dict=pred_resp.model_dump(),
            dup_audit=dup_audit or dup_capture,
            api_key_id=assessment.api_key_id,
            latency_ms=latency_ms,
            endpoint="/v1/assessments?async=true",
        )
    except HTTPException as he:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        detail = he.detail if isinstance(he.detail, dict) else {"message": str(he.detail)}
        reasons = list(detail.get("reason_codes", []))
        assessment = db.query(Assessment).filter(Assessment.id == assessment_id).first()
        if assessment is not None:
            assessment.status = "completed" if he.status_code == 422 else "failed"
            assessment.decision_status = "REJECTED_INVALID_EVIDENCE" if he.status_code == 422 else "FAILED"
            assessment.reason_codes_json = reasons
            assessment.error_detail = str(detail.get("message", he.detail))
            assessment.completed_at = utcnow()
            assessment.payload_json = {
                "decision_status": assessment.decision_status,
                "reason_codes": reasons,
                "recommended_loan_amount": 0,
                "monthly_revenue": 0,
                "confidence_score": 0.0,
                "trust_score": 0.0,
            }
            db.add(assessment)
            db.commit()
            record_usage_event(
                db,
                tenant_id=assessment.tenant_id,
                api_key_id=assessment.api_key_id,
                endpoint="/v1/assessments?async=true",
                method="POST",
                assessment_id=assessment.id,
                status_code=he.status_code,
                billable_units=0,
                is_sandbox=assessment.is_sandbox,
                latency_ms=latency_ms,
            )
            ev_name = "assessment.rejected" if he.status_code == 422 else "assessment.failed"
            dispatch_webhooks(
                db,
                tenant_id=assessment.tenant_id,
                event_name=ev_name,
                payload=format_v1_assessment_payload(assessment),
            )
    except Exception as exc:
        logger.exception(f"[{assessment_id}] Async v1 assessment failed: {exc}")
        assessment = db.query(Assessment).filter(Assessment.id == assessment_id).first()
        if assessment is not None:
            assessment.status = "failed"
            assessment.decision_status = "FAILED"
            assessment.error_detail = str(exc)
            assessment.completed_at = utcnow()
            db.add(assessment)
            db.commit()
    finally:
        db.close()
        shutil.rmtree(session_dir, ignore_errors=True)


# ── Versioned B2B Assessment Endpoints ────────────────────────────────────────


@router.post("/assessments")
async def create_v1_assessment(
    background_tasks: BackgroundTasks,
    async_mode: bool = Query(default=False, alias="async"),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    store_photos: List[UploadFile] = File(...),
    bank_statement: Optional[UploadFile] = File(None),
    supplier_bill: Optional[UploadFile] = File(None),
    payment_receipt: Optional[UploadFile] = File(None),
    lat: Optional[float] = Form(None),
    lon: Optional[float] = Form(None),
    inventory_days: Optional[float] = Form(None),
    receivable_days: Optional[float] = Form(None),
    payable_days: Optional[float] = Form(None),
    shop_video: Optional[UploadFile] = File(None),
    external_ref_id: Optional[str] = Form(None),
    retain_media: bool = Form(False),
    auth: AuthContext = Depends(require_scopes("assessments:write", enforce_quota=True)),
    db: Session = Depends(get_db),
):
    """Run synchronous or async Kirana store underwriting with idempotency & tenant metering."""
    import api

    t0 = time.perf_counter()

    # 1. Idempotency replay guard (no double charge, no re-inference)
    idem_clean = idempotency_key.strip() if idempotency_key else None
    if idem_clean:
        existing = (
            db.query(Assessment)
            .filter(Assessment.tenant_id == auth.tenant.id, Assessment.idempotency_key == idem_clean)
            .first()
        )
        if existing is not None:
            replay_code = 202 if existing.status in ("queued", "processing") else (
                422 if existing.decision_status == "REJECTED_INVALID_EVIDENCE" else 200
            )
            return JSONResponse(
                status_code=replay_code,
                content=format_v1_assessment_payload(existing),
                headers=_rate_headers(auth, {"X-Idempotency-Replayed": "true"}),
            )

    _validate_upload_files(store_photos, bank_statement, supplier_bill, payment_receipt, shop_video)

    assessment_id = f"kf_asm_{uuid.uuid4().hex[:16]}"
    request_id = f"req_{uuid.uuid4().hex[:12]}"
    session_dir = api.TEMP_UPLOADS_DIR / f"v1_{assessment_id}"
    file_bundle = _store_batch_files(
        session_dir=session_dir,
        store_photos=store_photos,
        bank_statement=bank_statement,
        supplier_bill=supplier_bill,
        payment_receipt=payment_receipt,
        shop_video=shop_video,
    )

    assessment = Assessment(
        id=assessment_id,
        request_id=request_id,
        tenant_id=auth.tenant.id,
        api_key_id=auth.api_key.id if auth.api_key else None,
        external_ref_id=external_ref_id,
        idempotency_key=idem_clean,
        is_sandbox=auth.is_sandbox,
        status="queued" if async_mode else "processing",
        decision_status="PENDING" if async_mode else "MANUAL_REVIEW",
    )
    db.add(assessment)
    db.commit()
    db.refresh(assessment)

    if async_mode:
        record_audit_log(
            db,
            tenant_id=auth.tenant.id,
            actor_type="api_key",
            actor_id=auth.api_key.id if auth.api_key else auth.tenant.id,
            action="assessment.queued",
            resource_type="assessment",
            resource_id=assessment.id,
            details={"external_ref_id": external_ref_id, "is_sandbox": auth.is_sandbox},
        )
        background_tasks.add_task(
            _run_async_v1_worker,
            assessment_id=assessment.id,
            session_dir=session_dir,
            file_bundle=file_bundle,
            lat=lat,
            lon=lon,
            inventory_days=inventory_days,
            receivable_days=receivable_days,
            payable_days=payable_days,
            retain_media=retain_media,
        )
        return JSONResponse(
            status_code=202,
            content={
                "assessment_id": assessment.id,
                "request_id": assessment.request_id,
                "external_ref_id": assessment.external_ref_id,
                "idempotency_key": assessment.idempotency_key,
                "is_sandbox": assessment.is_sandbox,
                "status": "queued",
                "poll_url": f"/v1/assessments/{assessment.id}",
            },
            headers=_rate_headers(auth),
        )

    # Synchronous execution path
    try:
        dup_capture: Dict[str, Any] = {}

        def _db_dup_check(paths: List[str]) -> Dict[str, Any]:
            res = audit_db_fingerprints(
                db, paths, tenant_id=auth.tenant.id, is_sandbox=auth.is_sandbox
            )
            dup_capture.update(res)
            return res

        pred_resp, dup_audit = api.execute_underwriting_session(
            session_id=assessment.id,
            session_dir=session_dir,
            image_paths=file_bundle["image_paths"],
            original_filenames=file_bundle["original_filenames"],
            bank_path=file_bundle["bank_path"],
            bill_path=file_bundle["bill_path"],
            receipt_path=file_bundle["receipt_path"],
            video_path=file_bundle["video_path"],
            lat=lat,
            lon=lon,
            inventory_days=inventory_days,
            receivable_days=receivable_days,
            payable_days=payable_days,
            duplicate_auditor=_db_dup_check,
            retain_thumbnail=retain_media,
            calibration_db=db,
            calibration_tenant_id=auth.tenant.id,
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0
        formatted = _complete_assessment_row(
            db,
            assessment=assessment,
            pred_dict=pred_resp.model_dump(),
            dup_audit=dup_audit or dup_capture,
            api_key_id=auth.api_key.id if auth.api_key else None,
            latency_ms=latency_ms,
            endpoint="/v1/assessments",
        )
        return JSONResponse(status_code=200, content=formatted, headers=_rate_headers(auth))

    except HTTPException as he:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        detail = he.detail if isinstance(he.detail, dict) else {"message": str(he.detail)}
        reasons = list(detail.get("reason_codes", []))
        if he.status_code == 422:
            assessment.status = "completed"
            assessment.decision_status = "REJECTED_INVALID_EVIDENCE"
            assessment.reason_codes_json = reasons
            assessment.error_detail = str(detail.get("message", he.detail))
            assessment.recommended_loan_amount = 0
            assessment.monthly_revenue = 0
            assessment.completed_at = utcnow()
            assessment.payload_json = {
                "decision_status": "REJECTED_INVALID_EVIDENCE",
                "reason_codes": reasons,
                "recommended_loan_amount": 0,
                "monthly_revenue": 0,
                "confidence_score": 0.0,
                "trust_score": 0.0,
                "safe_loan_band": "INELIGIBLE",
                "error": detail.get("error", "INVALID_STORE_EVIDENCE"),
                "message": detail.get("message"),
                "per_image": detail.get("per_image", []),
            }
            db.add(assessment)
            db.commit()
            record_usage_event(
                db,
                tenant_id=auth.tenant.id,
                api_key_id=auth.api_key.id if auth.api_key else None,
                endpoint="/v1/assessments",
                method="POST",
                assessment_id=assessment.id,
                status_code=422,
                billable_units=0,
                is_sandbox=auth.is_sandbox,
                latency_ms=latency_ms,
            )
            record_audit_log(
                db,
                tenant_id=auth.tenant.id,
                actor_type="api_key",
                actor_id=auth.api_key.id if auth.api_key else auth.tenant.id,
                action="assessment.rejected_invalid_evidence",
                resource_type="assessment",
                resource_id=assessment.id,
                details={"reason_codes": reasons},
            )
            formatted = format_v1_assessment_payload(assessment)
            dispatch_webhooks(db, tenant_id=auth.tenant.id, event_name="assessment.rejected", payload=formatted)
            return JSONResponse(status_code=422, content=formatted, headers=_rate_headers(auth))

        assessment.status = "failed"
        assessment.decision_status = "FAILED"
        assessment.error_detail = str(detail)
        assessment.completed_at = utcnow()
        db.add(assessment)
        db.commit()
        raise
    finally:
        # DPDP compliance: purge raw uploaded images/PDFs/video immediately after execution
        shutil.rmtree(session_dir, ignore_errors=True)


@router.get("/assessments")
def list_v1_assessments(
    response: Response,
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    decision_status: Optional[str] = Query(default=None),
    external_ref_id: Optional[str] = Query(default=None),
    include_sandbox: bool = Query(default=True),
    auth: AuthContext = Depends(require_scopes("assessments:read")),
    db: Session = Depends(get_db),
):
    _apply_headers(response, auth)
    q = db.query(Assessment).filter(Assessment.tenant_id == auth.tenant.id)
    if decision_status:
        q = q.filter(Assessment.decision_status == decision_status)
    if external_ref_id:
        q = q.filter(Assessment.external_ref_id == external_ref_id)
    if not include_sandbox:
        q = q.filter(Assessment.is_sandbox.is_(False))

    total = q.count()
    rows = q.order_by(Assessment.created_at.desc()).offset(offset).limit(limit).all()
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "assessments": [format_v1_assessment_payload(a) for a in rows],
    }


@router.get("/assessments/{assessment_id}")
def get_v1_assessment(
    assessment_id: str,
    response: Response,
    auth: AuthContext = Depends(require_scopes("assessments:read")),
    db: Session = Depends(get_db),
):
    _apply_headers(response, auth)
    row = (
        db.query(Assessment)
        .filter(Assessment.id == assessment_id, Assessment.tenant_id == auth.tenant.id)
        .first()
    )
    if row is None:
        raise HTTPException(404, {"error": "ASSESSMENT_NOT_FOUND", "assessment_id": assessment_id})
    return format_v1_assessment_payload(row)


@router.get("/assessments/{assessment_id}/report.pdf")
def get_v1_assessment_pdf(
    assessment_id: str,
    auth: AuthContext = Depends(require_scopes("reports:read")),
    db: Session = Depends(get_db),
):
    import api

    row = (
        db.query(Assessment)
        .filter(Assessment.id == assessment_id, Assessment.tenant_id == auth.tenant.id)
        .first()
    )
    if row is None:
        raise HTTPException(404, {"error": "ASSESSMENT_NOT_FOUND", "assessment_id": assessment_id})
    if row.status in ("queued", "processing"):
        raise HTTPException(409, {"error": "ASSESSMENT_NOT_READY", "status": row.status})

    thumb_path = api.REPORT_THUMBS_DIR / f"{row.id}.jpg"
    storefront_img = str(thumb_path) if thumb_path.exists() else None
    payload = dict(row.payload_json or {})
    payload.setdefault("session_id", row.id)
    pdf_buf = generate_sanction_report(payload, storefront_image_path=storefront_img)
    return StreamingResponse(
        pdf_buf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"attachment; filename=KiranaFlow_{row.id}.pdf",
            **_rate_headers(auth),
        },
    )


@router.post("/assessments/{assessment_id}/override")
def override_v1_assessment(
    assessment_id: str,
    body: OverrideDecisionRequest,
    response: Response,
    auth: AuthContext = Depends(require_scopes("admin")),
    db: Session = Depends(get_db),
):
    _apply_headers(response, auth)
    row = (
        db.query(Assessment)
        .filter(Assessment.id == assessment_id, Assessment.tenant_id == auth.tenant.id)
        .first()
    )
    if row is None:
        raise HTTPException(404, {"error": "ASSESSMENT_NOT_FOUND", "assessment_id": assessment_id})

    prev_status = row.decision_status
    payload = dict(row.payload_json or {})
    payload["decision_status"] = body.decision_status
    if body.decision_status == "REJECTED_FRAUD":
        payload["recommended_loan_amount"] = 0
        payload["safe_loan_band"] = "INELIGIBLE"
        row.recommended_loan_amount = 0

    row.decision_status = body.decision_status
    row.payload_json = payload
    db.add(row)
    db.commit()

    record_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type="api_key",
        actor_id=auth.api_key.id if auth.api_key else auth.tenant.id,
        action="assessment.override",
        resource_type="assessment",
        resource_id=row.id,
        details={"previous_status": prev_status, "new_status": body.decision_status, "notes": body.notes},
    )
    return format_v1_assessment_payload(row)


# ── Webhooks, Usage Metering, Audit Trail & DPDP Purge ────────────────────────


@router.post("/webhooks", status_code=201)
def register_webhook(
    body: RegisterWebhookRequest,
    response: Response,
    auth: AuthContext = Depends(require_scopes("webhooks:write")),
    db: Session = Depends(get_db),
):
    if not (body.url.startswith("https://") or body.url.startswith("http://")):
        raise HTTPException(400, {"error": "INVALID_WEBHOOK_URL"})

    plaintext_secret, secret_hash, secret_enc = generate_webhook_secret()
    hook = Webhook(
        id=f"kf_whk_{uuid.uuid4().hex[:12]}",
        tenant_id=auth.tenant.id,
        url=body.url.strip(),
        secret_hash=secret_hash,
        secret_encrypted=secret_enc,
        events_json=list(dict.fromkeys(body.events)),
        is_active=True,
    )
    db.add(hook)
    db.commit()
    db.refresh(hook)

    record_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type="api_key",
        actor_id=auth.api_key.id if auth.api_key else auth.tenant.id,
        action="webhook.created",
        resource_type="webhook",
        resource_id=hook.id,
        details={"url": hook.url, "events": hook.events_json},
    )
    _apply_headers(response, auth)
    return {
        "webhook_id": hook.id,
        "tenant_id": hook.tenant_id,
        "url": hook.url,
        "events": hook.events_json,
        "signing_secret": plaintext_secret,  # Displayed ONCE on creation
        "is_active": hook.is_active,
        "created_at": hook.created_at.isoformat(),
    }


@router.get("/webhooks")
def list_webhooks(
    response: Response,
    auth: AuthContext = Depends(require_scopes("webhooks:write")),
    db: Session = Depends(get_db),
):
    _apply_headers(response, auth)
    rows = db.query(Webhook).filter(Webhook.tenant_id == auth.tenant.id).order_by(Webhook.created_at.desc()).all()
    return {
        "webhooks": [
            {
                "webhook_id": h.id,
                "url": h.url,
                "events": h.events_json,
                "is_active": h.is_active,
                "created_at": h.created_at.isoformat(),
            }
            for h in rows
        ]
    }


@router.delete("/webhooks/{webhook_id}")
def delete_webhook(
    webhook_id: str,
    response: Response,
    auth: AuthContext = Depends(require_scopes("webhooks:write")),
    db: Session = Depends(get_db),
):
    hook = db.query(Webhook).filter(Webhook.id == webhook_id, Webhook.tenant_id == auth.tenant.id).first()
    if hook is None:
        raise HTTPException(404, {"error": "WEBHOOK_NOT_FOUND", "webhook_id": webhook_id})
    hook.is_active = False
    db.add(hook)
    db.commit()
    record_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type="api_key",
        actor_id=auth.api_key.id if auth.api_key else auth.tenant.id,
        action="webhook.revoked",
        resource_type="webhook",
        resource_id=hook.id,
        details={},
    )
    _apply_headers(response, auth)
    return {"webhook_id": hook.id, "is_active": False}


@router.get("/usage")
def get_usage_metrics(
    response: Response,
    format: str = Query(default="json", pattern="^(json|csv)$"),
    auth: AuthContext = Depends(require_scopes("usage:read")),
    db: Session = Depends(get_db),
):
    events = (
        db.query(UsageEvent)
        .filter(UsageEvent.tenant_id == auth.tenant.id)
        .order_by(UsageEvent.created_at.desc())
        .limit(500)
        .all()
    )

    if format == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["id", "created_at", "endpoint", "assessment_id", "status_code", "billable_units", "is_sandbox", "latency_ms"])
        for ev in events:
            writer.writerow([
                ev.id,
                ev.created_at.isoformat() if ev.created_at else "",
                ev.endpoint,
                ev.assessment_id or "",
                ev.status_code,
                ev.billable_units,
                ev.is_sandbox,
                ev.latency_ms,
            ])
        buf.seek(0)
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=kiranaflow_usage.csv", **_rate_headers(auth)},
        )

    used_month = get_monthly_billable_usage(db, auth.tenant.id)
    sandbox_count = sum(1 for e in events if e.is_sandbox)
    avg_latency = round(sum(e.latency_ms for e in events) / len(events), 2) if events else 0.0

    decision_counts = dict(
        db.query(Assessment.decision_status, func.count(Assessment.id))
        .filter(Assessment.tenant_id == auth.tenant.id)
        .group_by(Assessment.decision_status)
        .all()
    )

    _apply_headers(response, auth)
    return {
        "tenant_id": auth.tenant.id,
        "plan_tier": auth.tenant.plan_tier,
        "monthly_quota": auth.tenant.monthly_quota,
        "used_this_month": used_month,
        "remaining_quota": max(0, int(auth.tenant.monthly_quota) - used_month),
        "sandbox_calls": sandbox_count,
        "total_recorded_events": len(events),
        "avg_latency_ms": avg_latency,
        "by_decision_status": decision_counts,
        "recent_events": [
            {
                "id": ev.id,
                "endpoint": ev.endpoint,
                "assessment_id": ev.assessment_id,
                "status_code": ev.status_code,
                "billable_units": ev.billable_units,
                "is_sandbox": ev.is_sandbox,
                "latency_ms": ev.latency_ms,
                "created_at": ev.created_at.isoformat() if ev.created_at else None,
            }
            for ev in events[:50]
        ],
    }


@router.get("/audit-logs")
def get_audit_logs(
    response: Response,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(require_scopes("assessments:read")),
    db: Session = Depends(get_db),
):
    _apply_headers(response, auth)
    q = db.query(AuditLog).filter(AuditLog.tenant_id == auth.tenant.id)
    total = q.count()
    rows = q.order_by(AuditLog.created_at.desc()).offset(offset).limit(limit).all()
    return {
        "total": total,
        "audit_logs": [
            {
                "id": log.id,
                "actor_type": log.actor_type,
                "actor_id": log.actor_id,
                "action": log.action,
                "resource_type": log.resource_type,
                "resource_id": log.resource_id,
                "details": log.details_json,
                "created_at": log.created_at.isoformat() if log.created_at else None,
            }
            for log in rows
        ],
    }


@router.post("/maintenance/dpdp-purge")
def trigger_dpdp_purge(
    response: Response,
    ttl_seconds: Optional[int] = Query(default=None, ge=0),
    auth: AuthContext = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    import api

    _apply_headers(response, auth)
    purged = purge_expired_media_artifacts(
        api.TEMP_UPLOADS_DIR,
        api.REPORT_THUMBS_DIR,
        ttl_seconds=ttl_seconds,
        db=db,
    )
    return {"purged_entries": purged, "ttl_seconds": ttl_seconds}


# ── Post-Disbursement Repayment Feedback & Calibration ───────────────────────


@router.post("/outcomes", status_code=201)
def record_loan_outcome(
    body: RecordOutcomeRequest,
    response: Response,
    auth: AuthContext = Depends(require_scopes("assessments:write")),
    db: Session = Depends(get_db),
):
    """Record post-disbursement repayment & observed revenue outcome for calibration."""
    assessment = (
        db.query(Assessment)
        .filter(Assessment.id == body.assessment_id, Assessment.tenant_id == auth.tenant.id)
        .first()
    )
    if assessment is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "ASSESSMENT_NOT_FOUND", "message": "Assessment not found for tenant."},
        )

    repayment_ratio = float(OUTCOME_STATUS_SCORES[body.outcome_status])
    is_sandbox = bool(assessment.is_sandbox or auth.is_sandbox)

    outcome = LoanOutcome(
        id=f"out_{uuid.uuid4().hex[:16]}",
        tenant_id=auth.tenant.id,
        assessment_id=assessment.id,
        outcome_status=body.outcome_status,
        repayment_ratio=repayment_ratio,
        dpd_max=body.dpd_max,
        observed_monthly_revenue=body.observed_monthly_revenue,
        notes=body.notes,
        is_sandbox=is_sandbox,
    )
    db.add(outcome)
    db.commit()
    db.refresh(outcome)

    record_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type="api_key" if auth.api_key else "admin",
        actor_id=auth.api_key.id if auth.api_key else "platform_admin",
        action="outcome.recorded",
        resource_type="loan_outcome",
        resource_id=outcome.id,
        details={
            "assessment_id": assessment.id,
            "outcome_status": outcome.outcome_status,
            "dpd_max": outcome.dpd_max,
            "observed_monthly_revenue": outcome.observed_monthly_revenue,
            "is_sandbox": outcome.is_sandbox,
        },
    )

    calibration = compute_empirical_calibration(db, tenant_id=auth.tenant.id)
    _apply_headers(response, auth)
    return {
        "outcome_id": outcome.id,
        "assessment_id": outcome.assessment_id,
        "outcome_status": outcome.outcome_status,
        "repayment_ratio": outcome.repayment_ratio,
        "dpd_max": outcome.dpd_max,
        "observed_monthly_revenue": outcome.observed_monthly_revenue,
        "is_sandbox": outcome.is_sandbox,
        "reported_at": outcome.reported_at.isoformat() if outcome.reported_at else None,
        "calibration": calibration,
    }


@router.get("/outcomes/metrics")
def get_outcome_metrics(
    response: Response,
    auth: AuthContext = Depends(require_scopes("assessments:read")),
    db: Session = Depends(get_db),
):
    """Return empirical repayment calibration metrics and outcome counts for tenant."""
    calibration = compute_empirical_calibration(db, tenant_id=auth.tenant.id)

    outcomes = (
        db.query(LoanOutcome)
        .filter(LoanOutcome.tenant_id == auth.tenant.id)
        .order_by(LoanOutcome.reported_at.desc())
        .all()
    )
    by_status: Dict[str, int] = {}
    live_count = 0
    sandbox_count = 0
    for item in outcomes:
        by_status[item.outcome_status] = by_status.get(item.outcome_status, 0) + 1
        if item.is_sandbox:
            sandbox_count += 1
        else:
            live_count += 1

    _apply_headers(response, auth)
    return {
        "tenant_id": auth.tenant.id,
        "calibration": calibration,
        "live_outcome_count": live_count,
        "sandbox_outcome_count": sandbox_count,
        "by_outcome_status": by_status,
        "recent_outcomes": [
            {
                "outcome_id": o.id,
                "assessment_id": o.assessment_id,
                "outcome_status": o.outcome_status,
                "repayment_ratio": o.repayment_ratio,
                "dpd_max": o.dpd_max,
                "observed_monthly_revenue": o.observed_monthly_revenue,
                "is_sandbox": o.is_sandbox,
                "reported_at": o.reported_at.isoformat() if o.reported_at else None,
            }
            for o in outcomes[:20]
        ],
    }
