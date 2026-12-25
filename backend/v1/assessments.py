"""Create, read, correct and erase assessments."""

from __future__ import annotations

import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import (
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
from sqlalchemy.orm import Session

import storage
from assessment_service import (
    audit_db_fingerprints,
    dispatch_webhooks,
    enqueue_async_job,
    erase_assessment_media,
    format_v1_assessment_payload,
)
from capture import consume_capture_token, release_capture_token
from concurrency import run_heavy
from db import get_db
from models_db import (
    Assessment,
)
from pdf_generator import generate_sanction_report
from security import (
    AuthContext,
    record_audit_log,
    record_usage_event,
    require_scopes,
    utcnow,
)
from sizing import STORE_CATEGORIES, size_loan
from underwriting import paths, pipeline
from uploads import save_upload
from v1.common import _apply_headers, _rate_headers, router
from v1.jobs import _complete_assessment_row, _job_run_spec, _run_job_inline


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
    session_dir = paths.TEMP_UPLOADS_DIR / f"v1_{assessment_id}"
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
            pipeline.execute_underwriting_session,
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

    row = (
        db.query(Assessment)
        .filter(Assessment.id == assessment_id, Assessment.tenant_id == auth.tenant.id)
        .first()
    )
    if row is None:
        raise HTTPException(404, {"error": "ASSESSMENT_NOT_FOUND", "assessment_id": assessment_id})
    if row.status in ("queued", "processing"):
        raise HTTPException(409, {"error": "ASSESSMENT_NOT_READY", "status": row.status})

    storefront_img = storage.fetch_thumbnail(paths.REPORT_THUMBS_DIR, row.id)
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
        report_thumbs_dir=paths.REPORT_THUMBS_DIR,
        actor_type=auth.actor_type,
        actor_id=auth.actor_id,
        purge_fingerprints=purge_fingerprints,
    )
