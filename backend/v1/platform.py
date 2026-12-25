"""Webhooks, usage, audit log, outcomes and maintenance."""

from __future__ import annotations

import csv
import io
import uuid
from typing import Dict, List, Optional

from fastapi import (
    Depends,
    HTTPException,
    Query,
    Response,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from assessment_service import (
    purge_expired_media_artifacts,
    validate_webhook_url,
)
from calibration import OUTCOME_STATUS_SCORES, compute_empirical_calibration
from db import get_db
from models_db import (
    Assessment,
    AuditLog,
    LoanOutcome,
    UsageEvent,
    Webhook,
)
from security import (
    AuthContext,
    generate_webhook_secret,
    get_monthly_billable_usage,
    record_audit_log,
    require_admin_access,
    require_scopes,
)
from underwriting import paths
from v1.common import _apply_headers, _rate_headers, router


class RegisterWebhookRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=512)
    events: List[str] = Field(default_factory=lambda: ["assessment.completed", "assessment.rejected"])


class RecordOutcomeRequest(BaseModel):
    assessment_id: str = Field(..., min_length=4, max_length=64)
    outcome_status: str = Field(
        ...,
        pattern="^(REPAID_ON_TIME|LATE_1_30|LATE_31_60|DEFAULT_NPA)$",
    )
    dpd_max: int = Field(default=0, ge=0, le=3650)
    observed_monthly_revenue: Optional[int] = Field(default=None, ge=0, le=100_000_000)
    notes: Optional[str] = Field(default=None, max_length=1000)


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

    _apply_headers(response, auth)
    purged = purge_expired_media_artifacts(
        paths.TEMP_UPLOADS_DIR,
        paths.REPORT_THUMBS_DIR,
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
