"""Versioned B2B REST API (/v1/...) for brokers, DSAs, and NBFC lenders."""

from __future__ import annotations

import csv
import io
import logging
import os
import shutil
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import (
    Request,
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
    claim_job,
    enqueue_async_job,
    register_job_handler,
    run_claimed_job,
    erase_assessment_media,
    format_v1_assessment_payload,
    persist_db_fingerprints,
    process_pending_jobs,
    purge_expired_media_artifacts,
    validate_webhook_url,
)
from calibration import OUTCOME_STATUS_SCORES, compute_empirical_calibration
from capture import consume_capture_token, release_capture_token
from concurrency import run_heavy
from db import get_db, get_session_factory
from demo import client_ip, ip_key
from models_db import (
    ApiKey,
    Assessment,
    AsyncJob,
    AuditLog,
    DecisionApprovalRequest,
    LoanOutcome,
    OperatorUser,
    Tenant,
    UsageEvent,
    Webhook,
)
from pdf_generator import generate_sanction_report
import storage
from uploads import save_upload
from sizing import STORE_CATEGORIES, size_loan
from security import (
    rate_limiter,
    DEFAULT_BROKER_SCOPES,
    ROLE_SCOPES,
    VALID_OPERATOR_ROLES,
    VALID_SCOPES,
    AuthContext,
    create_operator_jwt,
    generate_api_key,
    generate_webhook_secret,
    get_monthly_billable_usage,
    hash_password,
    record_audit_log,
    record_usage_event,
    require_admin_access,
    require_scopes,
    utcnow,
    verify_password,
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


class CreateOperatorRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=160)
    full_name: str = Field(..., min_length=2, max_length=120)
    password: str = Field(..., min_length=8, max_length=128)
    role: str = Field(
        default="credit_analyst",
        pattern="^(viewer|credit_analyst|senior_underwriter|tenant_admin|platform_admin)$",
    )
    tenant_id: Optional[str] = Field(default=None, max_length=64)


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=160)
    password: str = Field(..., min_length=1, max_length=128)


class ReviewOverrideRequest(BaseModel):
    action: str = Field(..., pattern="^(approve|reject)$")
    review_notes: str = Field(..., min_length=3, max_length=1000)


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
        save_upload(photo, dest)
        image_paths.append(str(dest))
        original_filenames.append(orig)

    bank_path = bill_path = receipt_path = video_path = None
    if bank_statement is not None:
        p = session_dir / "bank_statement.pdf"
        save_upload(bank_statement, p)
        bank_path = str(p)
    if supplier_bill is not None:
        ext = Path(supplier_bill.filename or "bill.jpg").suffix or ".jpg"
        p = session_dir / f"supplier_bill{ext}"
        save_upload(supplier_bill, p)
        bill_path = str(p)
    if payment_receipt is not None:
        ext = Path(payment_receipt.filename or "receipt.jpg").suffix or ".jpg"
        p = session_dir / f"payment_receipt{ext}"
        save_upload(payment_receipt, p)
        receipt_path = str(p)
    if shop_video is not None:
        ext = Path(shop_video.filename or "video.mp4").suffix or ".mp4"
        p = session_dir / f"shop_video{ext}"
        save_upload(shop_video, p)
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


_FILE_KEYS = ("bank_path", "bill_path", "receipt_path", "video_path")


def _job_run_spec(file_bundle: Dict[str, Any], **params: Any) -> Dict[str, Any]:
    """JSON-safe description of an assessment run; files are stored by name."""
    return {
        "images": [Path(p).name for p in file_bundle["image_paths"]],
        "original_filenames": file_bundle["original_filenames"],
        "files": {k: Path(file_bundle[k]).name for k in _FILE_KEYS if file_bundle[k]},
        "params": params,
    }


def _job_dir(assessment_id: str) -> Path:
    import api

    return api.TEMP_UPLOADS_DIR / f"v1_{assessment_id}"


def _discard_job_files(assessment_id: str) -> None:
    shutil.rmtree(_job_dir(assessment_id), ignore_errors=True)
    try:
        storage.delete_job_files(assessment_id)
    except Exception as exc:
        logger.warning(f"[{assessment_id}] Could not delete stored uploads: {exc}")


def _finish_without_result(
    db: Session, assessment: Assessment, *, status_code: int, detail: Dict[str, Any], latency_ms: float
) -> None:
    """Record a rejected (422) or permanently failed queued assessment and notify the tenant."""
    rejected = status_code == 422
    reasons = list(detail.get("reason_codes", []))
    assessment.status = "completed" if rejected else "failed"
    assessment.decision_status = "REJECTED_INVALID_EVIDENCE" if rejected else "FAILED"
    assessment.reason_codes_json = reasons
    assessment.error_detail = str(detail.get("message", ""))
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
        status_code=status_code,
        billable_units=0,
        is_sandbox=assessment.is_sandbox,
        latency_ms=latency_ms,
    )
    dispatch_webhooks(
        db,
        tenant_id=assessment.tenant_id,
        event_name="assessment.rejected" if rejected else "assessment.failed",
        payload=format_v1_assessment_payload(assessment),
    )


def _run_assessment_job(db: Session, job: AsyncJob) -> None:
    """Handler for 'assessment_run' jobs. Raising means the queue retries it."""
    import api

    t0 = time.perf_counter()
    assessment = db.query(Assessment).filter(Assessment.id == job.resource_id).first()
    if assessment is None or assessment.status in ("completed", "failed"):
        _discard_job_files(job.resource_id)  # Already finished before a crash.
        return

    spec = (job.payload_json or {}).get("run") or {}
    session_dir = _job_dir(assessment.id)
    names = list(spec.get("images", [])) + list(spec.get("files", {}).values())
    if not names or not storage.fetch_job_files(assessment.id, session_dir, names):
        _finish_without_result(
            db,
            assessment,
            status_code=410,
            detail={"message": "Uploaded files expired before processing. Submit again."},
            latency_ms=0.0,
        )
        _discard_job_files(assessment.id)
        return

    assessment.status = "processing"
    db.add(assessment)
    db.commit()

    dup_capture: Dict[str, Any] = {}

    def _db_dup_check(paths: List[str]) -> Dict[str, Any]:
        res = audit_db_fingerprints(db, paths, tenant_id=assessment.tenant_id, is_sandbox=assessment.is_sandbox)
        dup_capture.update(res)
        return res

    params = dict(spec.get("params", {}))
    retain_media = bool(params.pop("retain_media", False))
    files = spec.get("files", {})
    try:
        pred_resp, dup_audit = api.execute_underwriting_session(
            session_id=assessment.id,
            session_dir=session_dir,
            image_paths=[str(session_dir / n) for n in spec["images"]],
            original_filenames=list(spec.get("original_filenames", [])),
            duplicate_auditor=_db_dup_check,
            retain_thumbnail=retain_media,
            calibration_db=db,
            calibration_tenant_id=assessment.tenant_id,
            **{k: str(session_dir / files[k]) if k in files else None for k in _FILE_KEYS},
            **params,
        )
    except HTTPException as he:
        if he.status_code >= 500:
            raise RuntimeError(str(he.detail))
        detail = he.detail if isinstance(he.detail, dict) else {"message": str(he.detail)}
        _finish_without_result(
            db, assessment, status_code=he.status_code, detail=detail,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )
    else:
        _complete_assessment_row(
            db,
            assessment=assessment,
            pred_dict=pred_resp.model_dump(),
            dup_audit=dup_audit or dup_capture,
            api_key_id=assessment.api_key_id,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            endpoint="/v1/assessments?async=true",
        )
    _discard_job_files(assessment.id)


def _abandon_assessment_job(db: Session, job: AsyncJob) -> None:
    assessment = db.query(Assessment).filter(Assessment.id == job.resource_id).first()
    if assessment is not None and assessment.status not in ("completed", "failed"):
        _finish_without_result(
            db,
            assessment,
            status_code=500,
            detail={"message": "Processing failed repeatedly. Submit again."},
            latency_ms=0.0,
        )
    _discard_job_files(job.resource_id)


register_job_handler("assessment_run", _run_assessment_job, _abandon_assessment_job)


def _run_job_inline(job_id: str) -> None:
    """Run a job in this process (ASSESSMENT_QUEUE=inline, the default)."""
    db = get_session_factory()()
    try:
        job = claim_job(db, job_id)
        if job is not None:
            run_claimed_job(db, job)
    finally:
        db.close()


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
    consent_granted: bool = Form(True),
    consent_id: Optional[str] = Form(None),
    capture_token: Optional[str] = Form(None),
    store_category: str = Form("Balanced"),
    auth: AuthContext = Depends(require_scopes("assessments:write", enforce_quota=True)),
    db: Session = Depends(get_db),
):
    """Run synchronous or async Kirana store underwriting with idempotency & tenant metering."""
    import api

    t0 = time.perf_counter()

    if os.getenv("REQUIRE_DPDP_CONSENT", "0") == "1" and not consent_granted:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "DPDP_CONSENT_REQUIRED",
                "message": "Explicit merchant DPDP consent (consent_granted=true) is required.",
            },
        )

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
    if store_category not in STORE_CATEGORIES:
        raise HTTPException(400, f"store_category must be one of: {', '.join(STORE_CATEGORIES)}.")

    assessment_id = f"kf_asm_{uuid.uuid4().hex[:16]}"
    request_id = f"req_{uuid.uuid4().hex[:12]}"
    session_dir = api.TEMP_UPLOADS_DIR / f"v1_{assessment_id}"
    try:
        file_bundle = _store_batch_files(
            session_dir=session_dir,
            store_photos=store_photos,
            bank_statement=bank_statement,
            supplier_bill=supplier_bill,
            payment_receipt=payment_receipt,
            shop_video=shop_video,
        )
    except HTTPException:
        shutil.rmtree(session_dir, ignore_errors=True)
        raise

    effective_consent_id = (consent_id or "").strip() or (f"dpdp_{uuid.uuid4().hex[:12]}" if consent_granted else None)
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
        consent_id=effective_consent_id,
        consent_granted=bool(consent_granted),
    )
    db.add(assessment)
    db.commit()
    db.refresh(assessment)

    if effective_consent_id:
        record_audit_log(
            db,
            tenant_id=auth.tenant.id,
            actor_type=auth.actor_type,
            actor_id=auth.actor_id,
            action="dpdp.consent_recorded",
            resource_type="assessment",
            resource_id=assessment.id,
            details={"consent_id": effective_consent_id, "consent_granted": bool(consent_granted)},
        )

    capture_id = consume_capture_token(capture_token)

    if async_mode:
        queued_for_worker = os.getenv("ASSESSMENT_QUEUE", "inline").lower() == "worker"
        if queued_for_worker:
            storage.publish_job_files(assessment.id, session_dir)
        job_row = enqueue_async_job(
            db,
            job_type="assessment_run",
            tenant_id=auth.tenant.id,
            resource_id=assessment.id,
            payload={
                "assessment_id": assessment.id,
                "external_ref_id": external_ref_id,
                "run": _job_run_spec(
                    file_bundle,
                    lat=lat,
                    lon=lon,
                    inventory_days=inventory_days,
                    receivable_days=receivable_days,
                    payable_days=payable_days,
                    retain_media=retain_media,
                    consent_granted=bool(consent_granted),
                    consent_id=effective_consent_id,
                    live_capture=capture_id is not None,
                    store_category=store_category,
                ),
            },
        )
        record_audit_log(
            db,
            tenant_id=auth.tenant.id,
            actor_type=auth.actor_type,
            actor_id=auth.actor_id,
            action="assessment.queued",
            resource_type="assessment",
            resource_id=assessment.id,
            details={"external_ref_id": external_ref_id, "is_sandbox": auth.is_sandbox, "job_id": job_row.id},
        )
        if not queued_for_worker:
            background_tasks.add_task(_run_job_inline, job_row.id)
        return JSONResponse(
            status_code=202,
            content={
                "assessment_id": assessment.id,
                "job_id": job_row.id,
                "request_id": assessment.request_id,
                "external_ref_id": assessment.external_ref_id,
                "idempotency_key": assessment.idempotency_key,
                "consent_id": effective_consent_id,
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

        pred_resp, dup_audit = await run_heavy(
            api.execute_underwriting_session,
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
            consent_granted=bool(consent_granted),
            consent_id=effective_consent_id,
            live_capture=capture_id is not None,
            store_category=store_category,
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
        release_capture_token(capture_id)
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

    storefront_img = storage.fetch_thumbnail(api.REPORT_THUMBS_DIR, row.id)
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


class SizingCorrectionRequest(BaseModel):
    stock_value: Optional[float] = Field(default=None, ge=0, le=100_000_000)
    turnover_days: Optional[float] = Field(default=None, gt=0, le=365)
    bank_monthly_inflow: Optional[float] = Field(default=None, ge=0, le=100_000_000)
    store_category: Optional[str] = None
    notes: str = Field(..., min_length=3, max_length=1000)


@router.post("/assessments/{assessment_id}/sizing")
def correct_loan_sizing(
    assessment_id: str,
    body: SizingCorrectionRequest,
    response: Response,
    auth: AuthContext = Depends(require_scopes("overrides:propose")),
    db: Session = Depends(get_db),
):
    """Recalculate with a credit officer's corrected assumptions. Advisory: it approves nothing."""
    row = (
        db.query(Assessment)
        .filter(Assessment.id == assessment_id, Assessment.tenant_id == auth.tenant.id)
        .first()
    )
    if row is None:
        raise HTTPException(404, {"error": "ASSESSMENT_NOT_FOUND", "assessment_id": assessment_id})
    payload = dict(row.payload_json or {})
    original = (payload.get("loan_sizing") or {}).get("assumptions")
    if not original:
        raise HTTPException(409, {"error": "NO_SIZING", "message": "This assessment has no loan calculation."})
    if body.store_category is not None and body.store_category not in STORE_CATEGORIES:
        raise HTTPException(400, {"error": "INVALID_CATEGORY", "allowed": list(STORE_CATEGORIES)})

    corrections = body.model_dump(exclude={"notes"}, exclude_none=True)
    inputs = {**original, **corrections}
    sizing = size_loan(
        stock_value=inputs["stock_value"],
        turnover_days=inputs["turnover_days"],
        bank_monthly_inflow=inputs.get("bank_monthly_inflow"),
        store_category=inputs["store_category"],
        ccc_days=inputs["cash_cycle_days"],
        population_density=inputs["population_density"],
        trust_score=inputs["trust_score"],
        location_verified=inputs["location_verified"],
        shelf_density=inputs["shelf_density"],
    )
    payload["officer_sizing"] = {
        **sizing,
        "corrections": corrections,
        "notes": body.notes.strip(),
        "corrected_by": auth.actor_id,
        "corrected_at": utcnow().isoformat(),
    }
    row.payload_json = payload
    db.add(row)
    db.commit()
    record_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type=auth.actor_type,
        actor_id=auth.actor_id,
        action="assessment.sizing_corrected",
        resource_type="assessment",
        resource_id=row.id,
        details={
            "corrections": corrections,
            "amount_before": row.recommended_loan_amount,
            "amount_after": sizing["recommended_loan_amount"],
            "notes": body.notes.strip(),
        },
    )
    _apply_headers(response, auth)
    return payload["officer_sizing"]


@router.delete("/assessments/{assessment_id}/media")
def delete_v1_assessment_media(
    assessment_id: str,
    response: Response,
    purge_fingerprints: bool = Query(default=False),
    auth: AuthContext = Depends(require_scopes("assessments:write")),
    db: Session = Depends(get_db),
):
    """DPDP Right-to-Erasure: immediately remove retained thumbnail and optionally hash fingerprints."""
    import api

    row = (
        db.query(Assessment)
        .filter(Assessment.id == assessment_id, Assessment.tenant_id == auth.tenant.id)
        .first()
    )
    if row is None:
        raise HTTPException(404, {"error": "ASSESSMENT_NOT_FOUND", "assessment_id": assessment_id})

    _apply_headers(response, auth)
    return erase_assessment_media(
        db,
        assessment=row,
        report_thumbs_dir=api.REPORT_THUMBS_DIR,
        actor_type=auth.actor_type,
        actor_id=auth.actor_id,
        purge_fingerprints=purge_fingerprints,
    )


# ── Enterprise RBAC Auth & Users ─────────────────────────────────────────────


@router.post("/auth/users", status_code=201)
def create_operator_user(
    body: CreateOperatorRequest,
    response: Response,
    auth: AuthContext = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    email_clean = body.email.strip().lower()
    if body.role not in VALID_OPERATOR_ROLES:
        raise HTTPException(400, {"error": "INVALID_ROLE"})

    target_tenant_id = body.tenant_id
    if not auth.is_admin_token:
        target_tenant_id = auth.tenant.id
        if body.role == "platform_admin":
            raise HTTPException(403, {"error": "FORBIDDEN_ROLE", "message": "Only platform admin can create platform admins."})
    elif body.role != "platform_admin":
        if not target_tenant_id:
            raise HTTPException(400, {"error": "TENANT_ID_REQUIRED"})
        t = db.query(Tenant).filter(Tenant.id == target_tenant_id).first()
        if t is None:
            raise HTTPException(404, {"error": "TENANT_NOT_FOUND", "tenant_id": target_tenant_id})

    # Otherwise an API key could create an approver, log in as them and approve its own proposal.
    is_api_key = auth.operator_user is None and not auth.is_admin_token
    if is_api_key and "overrides:approve" in ROLE_SCOPES.get(body.role, frozenset()):
        raise HTTPException(
            403,
            {"error": "OPERATOR_LOGIN_REQUIRED", "message": "API keys cannot create operators who can approve."},
        )

    if db.query(OperatorUser).filter(OperatorUser.email == email_clean).first() is not None:
        raise HTTPException(409, {"error": "EMAIL_EXISTS", "message": "Operator email already registered."})

    user = OperatorUser(
        id=f"kf_usr_{uuid.uuid4().hex[:14]}",
        tenant_id=target_tenant_id,
        email=email_clean,
        full_name=body.full_name.strip(),
        role=body.role,
        password_hash=hash_password(body.password),
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    record_audit_log(
        db,
        tenant_id=user.tenant_id,
        actor_type=auth.actor_type,
        actor_id=auth.actor_id,
        action="operator.created",
        resource_type="operator_user",
        resource_id=user.id,
        details={"email": user.email, "role": user.role},
    )
    _apply_headers(response, auth)
    return {
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "is_active": user.is_active,
        "created_at": user.created_at.isoformat(),
    }


@router.get("/auth/users")
def list_operator_users(
    response: Response,
    tenant_id: Optional[str] = Query(default=None),
    auth: AuthContext = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    _apply_headers(response, auth)
    q = db.query(OperatorUser)
    if not auth.is_admin_token:
        q = q.filter(OperatorUser.tenant_id == auth.tenant.id)
    elif tenant_id:
        q = q.filter(OperatorUser.tenant_id == tenant_id)
    rows = q.order_by(OperatorUser.created_at.desc()).all()
    return {
        "users": [
            {
                "user_id": u.id,
                "tenant_id": u.tenant_id,
                "email": u.email,
                "full_name": u.full_name,
                "role": u.role,
                "is_active": u.is_active,
                "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
                "created_at": u.created_at.isoformat(),
            }
            for u in rows
        ]
    }


@router.post("/auth/login")
def login_operator(
    body: LoginRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    email_clean = body.email.strip().lower()
    email_bucket = ip_key("login-email", email_clean)
    max_attempts = int(os.getenv("LOGIN_MAX_ATTEMPTS", "5") or 5)
    for bucket, limit in (
        (ip_key("login-ip", client_ip(request)), max_attempts * 4),
        (email_bucket, max_attempts),
    ):
        allowed, _, retry_after = rate_limiter.check_and_record(bucket, limit, db=db, window_seconds=900)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail={
                    "error": "TOO_MANY_LOGIN_ATTEMPTS",
                    "message": "Too many login attempts. Try again later.",
                    "retry_after_seconds": retry_after,
                },
                headers={"Retry-After": str(retry_after)},
            )
    user = db.query(OperatorUser).filter(OperatorUser.email == email_clean).first()
    if user is None or not user.is_active or not verify_password(body.password, user.password_hash):
        raise HTTPException(401, {"error": "INVALID_CREDENTIALS", "message": "Invalid email or password."})

    rate_limiter.clear(email_bucket, db=db)
    user.last_login_at = utcnow()
    db.add(user)
    db.commit()

    token = create_operator_jwt(user)
    record_audit_log(
        db,
        tenant_id=user.tenant_id,
        actor_type="operator_user",
        actor_id=user.id,
        action="operator.login",
        resource_type="operator_user",
        resource_id=user.id,
        details={"email": user.email, "role": user.role},
    )
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "user_id": user.id,
            "tenant_id": user.tenant_id,
            "email": user.email,
            "full_name": user.full_name,
            "role": user.role,
            "scopes": sorted(ROLE_SCOPES.get(user.role, frozenset())),
        },
    }


@router.get("/auth/me")
def get_auth_identity(
    response: Response,
    auth: AuthContext = Depends(require_scopes()),
):
    _apply_headers(response, auth)
    if auth.operator_user is not None:
        return {
            "actor_type": "operator_user",
            "actor_id": auth.operator_user.id,
            "email": auth.operator_user.email,
            "full_name": auth.operator_user.full_name,
            "role": auth.operator_user.role,
            "tenant_id": auth.tenant.id,
            "tenant_name": auth.tenant.name,
            "scopes": sorted(ROLE_SCOPES.get(auth.operator_user.role, frozenset())),
        }
    return {
        "actor_type": auth.actor_type,
        "actor_id": auth.actor_id,
        "role": auth.role or "api_key",
        "tenant_id": auth.tenant.id,
        "tenant_name": auth.tenant.name,
        "is_sandbox": auth.is_sandbox,
        "scopes": list(auth.api_key.scopes_json) if auth.api_key else ["admin"],
    }


# ── Maker-Checker Dual Approval Governance ───────────────────────────────────


@router.post("/assessments/{assessment_id}/override-requests", status_code=201)
def propose_v1_override(
    assessment_id: str,
    body: OverrideDecisionRequest,
    response: Response,
    auth: AuthContext = Depends(require_scopes("overrides:propose")),
    db: Session = Depends(get_db),
):
    """Maker step: propose a manual decision override pending Checker dual approval."""
    row = (
        db.query(Assessment)
        .filter(Assessment.id == assessment_id, Assessment.tenant_id == auth.tenant.id)
        .first()
    )
    if row is None:
        raise HTTPException(404, {"error": "ASSESSMENT_NOT_FOUND", "assessment_id": assessment_id})

    req_row = DecisionApprovalRequest(
        id=f"kf_ovr_{uuid.uuid4().hex[:14]}",
        tenant_id=auth.tenant.id,
        assessment_id=row.id,
        requested_by_actor_id=auth.actor_id,
        requested_by_role=auth.role or "api_key",
        proposed_status=body.decision_status,
        notes=body.notes.strip(),
        status="pending",
    )
    db.add(req_row)
    db.commit()
    db.refresh(req_row)

    record_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type=auth.actor_type,
        actor_id=auth.actor_id,
        action="assessment.override_proposed",
        resource_type="decision_approval_request",
        resource_id=req_row.id,
        details={
            "assessment_id": row.id,
            "current_status": row.decision_status,
            "proposed_status": req_row.proposed_status,
            "notes": req_row.notes,
        },
    )
    _apply_headers(response, auth)
    return {
        "request_id": req_row.id,
        "assessment_id": req_row.assessment_id,
        "proposed_status": req_row.proposed_status,
        "notes": req_row.notes,
        "status": req_row.status,
        "requested_by_actor_id": req_row.requested_by_actor_id,
        "requested_by_role": req_row.requested_by_role,
        "created_at": req_row.created_at.isoformat(),
    }


@router.get("/override-requests")
def list_v1_override_requests(
    response: Response,
    status: Optional[str] = Query(default=None, pattern="^(pending|approved|rejected)$"),
    auth: AuthContext = Depends(require_scopes("assessments:read")),
    db: Session = Depends(get_db),
):
    _apply_headers(response, auth)
    q = db.query(DecisionApprovalRequest).filter(DecisionApprovalRequest.tenant_id == auth.tenant.id)
    if status:
        q = q.filter(DecisionApprovalRequest.status == status)
    rows = q.order_by(DecisionApprovalRequest.created_at.desc()).limit(100).all()
    return {
        "override_requests": [
            {
                "request_id": r.id,
                "assessment_id": r.assessment_id,
                "proposed_status": r.proposed_status,
                "notes": r.notes,
                "status": r.status,
                "requested_by_actor_id": r.requested_by_actor_id,
                "requested_by_role": r.requested_by_role,
                "reviewed_by_actor_id": r.reviewed_by_actor_id,
                "review_notes": r.review_notes,
                "created_at": r.created_at.isoformat(),
                "reviewed_at": r.reviewed_at.isoformat() if r.reviewed_at else None,
            }
            for r in rows
        ]
    }


@router.post("/override-requests/{request_id}/review")
def review_v1_override_request(
    request_id: str,
    body: ReviewOverrideRequest,
    response: Response,
    auth: AuthContext = Depends(require_scopes("overrides:approve")),
    db: Session = Depends(get_db),
):
    """Checker step: approve or reject a Maker override proposal (enforces Maker != Checker)."""
    if auth.operator_user is None:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "OPERATOR_LOGIN_REQUIRED",
                "message": "Only a logged-in operator can approve or reject an override. API keys cannot.",
            },
        )
    req_row = (
        db.query(DecisionApprovalRequest)
        .filter(
            DecisionApprovalRequest.id == request_id,
            DecisionApprovalRequest.tenant_id == auth.tenant.id,
        )
        .first()
    )
    if req_row is None:
        raise HTTPException(404, {"error": "OVERRIDE_REQUEST_NOT_FOUND", "request_id": request_id})
    if req_row.status != "pending":
        raise HTTPException(409, {"error": "OVERRIDE_ALREADY_RESOLVED", "status": req_row.status})
    if req_row.requested_by_actor_id == auth.actor_id:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "SELF_APPROVAL_FORBIDDEN",
                "message": "Maker and Checker must be distinct operators/keys for dual approval.",
            },
        )

    assessment = (
        db.query(Assessment)
        .filter(Assessment.id == req_row.assessment_id, Assessment.tenant_id == auth.tenant.id)
        .first()
    )
    if assessment is None:
        raise HTTPException(404, {"error": "ASSESSMENT_NOT_FOUND", "assessment_id": req_row.assessment_id})

    req_row.status = "approved" if body.action == "approve" else "rejected"
    req_row.reviewed_by_actor_id = auth.actor_id
    req_row.review_notes = body.review_notes.strip()
    req_row.reviewed_at = utcnow()
    db.add(req_row)

    prev_status = assessment.decision_status
    if body.action == "approve":
        payload = dict(assessment.payload_json or {})
        payload["decision_status"] = req_row.proposed_status
        if req_row.proposed_status == "REJECTED_FRAUD":
            payload["recommended_loan_amount"] = 0
            payload["safe_loan_band"] = "INELIGIBLE"
            assessment.recommended_loan_amount = 0
        assessment.decision_status = req_row.proposed_status
        assessment.payload_json = payload
        db.add(assessment)

    db.commit()
    db.refresh(req_row)

    record_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type=auth.actor_type,
        actor_id=auth.actor_id,
        action=f"assessment.override_{req_row.status}",
        resource_type="assessment",
        resource_id=assessment.id,
        details={
            "request_id": req_row.id,
            "previous_status": prev_status,
            "proposed_status": req_row.proposed_status,
            "review_notes": req_row.review_notes,
            "maker_actor_id": req_row.requested_by_actor_id,
        },
    )

    if body.action == "approve":
        dispatch_webhooks(
            db,
            tenant_id=auth.tenant.id,
            event_name="assessment.overridden",
            payload=format_v1_assessment_payload(assessment),
        )

    _apply_headers(response, auth)
    return {
        "request_id": req_row.id,
        "assessment_id": req_row.assessment_id,
        "status": req_row.status,
        "decision_status": assessment.decision_status,
        "reviewed_by_actor_id": req_row.reviewed_by_actor_id,
        "review_notes": req_row.review_notes,
        "reviewed_at": req_row.reviewed_at.isoformat() if req_row.reviewed_at else None,
    }


# ── Webhooks, Usage Metering, Audit Trail & DPDP Purge ────────────────────────


@router.post("/webhooks", status_code=201)
def register_webhook(
    body: RegisterWebhookRequest,
    response: Response,
    auth: AuthContext = Depends(require_scopes("webhooks:write")),
    db: Session = Depends(get_db),
):
    try:
        validated_url = validate_webhook_url(body.url, resolve_dns=False)
    except ValueError as ve:
        raise HTTPException(400, {"error": "INVALID_WEBHOOK_URL", "message": str(ve)})

    plaintext_secret, secret_hash, secret_enc = generate_webhook_secret()
    hook = Webhook(
        id=f"kf_whk_{uuid.uuid4().hex[:12]}",
        tenant_id=auth.tenant.id,
        url=validated_url,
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


@router.get("/jobs")
def list_async_jobs(
    response: Response,
    status: Optional[str] = Query(default=None),
    auth: AuthContext = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    """List durable async assessment and webhook retry jobs."""
    _apply_headers(response, auth)
    q = db.query(AsyncJob)
    if not auth.is_admin_token:
        q = q.filter(AsyncJob.tenant_id == auth.tenant.id)
    if status:
        q = q.filter(AsyncJob.status == status)
    rows = q.order_by(AsyncJob.created_at.desc()).limit(100).all()
    return {
        "jobs": [
            {
                "job_id": j.id,
                "job_type": j.job_type,
                "tenant_id": j.tenant_id,
                "resource_id": j.resource_id,
                "status": j.status,
                "attempts": j.attempts,
                "max_attempts": j.max_attempts,
                "last_error": j.last_error,
                "run_after": j.run_after.isoformat() if j.run_after else None,
                "created_at": j.created_at.isoformat() if j.created_at else None,
            }
            for j in rows
        ]
    }


@router.post("/jobs/process")
def run_pending_jobs(
    response: Response,
    max_jobs: int = Query(default=10, ge=1, le=100),
    auth: AuthContext = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    """Process due durable retry jobs (webhook retries / dead-letter recovery)."""
    _apply_headers(response, auth)
    return process_pending_jobs(db, max_jobs=max_jobs)
