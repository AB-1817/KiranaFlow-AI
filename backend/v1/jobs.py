"""Queued assessments: the job handler and job endpoints."""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import (
    Depends,
    HTTPException,
    Query,
    Response,
)
from sqlalchemy.orm import Session

import site_visit
import storage
from assessment_service import (
    audit_db_fingerprints,
    claim_job,
    dispatch_webhooks,
    format_v1_assessment_payload,
    persist_db_fingerprints,
    process_pending_jobs,
    register_job_handler,
    run_claimed_job,
)
from db import get_db, get_session_factory
from models_db import (
    Assessment,
    AsyncJob,
)
from security import (
    AuthContext,
    record_audit_log,
    record_usage_event,
    require_admin_access,
    utcnow,
)
from underwriting import paths, pipeline
from v1.common import _apply_headers, logger, router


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
    if decision_status == "AUTO_APPROVE" and not site_visit.is_verified(assessment.site_visit_json):
        decision_status = "MANUAL_REVIEW"
        pred_dict = {**pred_dict, "decision_status": decision_status, "review_route": "Manual Review"}
    if decision_status.startswith("REJECTED_"):
        assessment.site_visit_json = site_visit.void(assessment.site_visit_json)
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

    return paths.TEMP_UPLOADS_DIR / f"v1_{assessment_id}"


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
    assessment.site_visit_json = site_visit.void(assessment.site_visit_json)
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
        res = audit_db_fingerprints(
            db, paths, tenant_id=assessment.tenant_id, is_sandbox=assessment.is_sandbox, revisit=assessment
        )
        dup_capture.update(res)
        return res

    params = dict(spec.get("params", {}))
    retain_media = bool(params.pop("retain_media", False))
    files = spec.get("files", {})
    try:
        pred_resp, dup_audit = pipeline.execute_underwriting_session(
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
