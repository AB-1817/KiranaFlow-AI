"""An applicant can ask for a decision to be looked at again; the lender answers."""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from db import get_db
from demo import client_ip, ip_key
from models_db import Assessment, ReviewRequest
from security import (
    AuthContext,
    decrypt_webhook_secret,
    encrypt_webhook_secret,
    rate_limiter,
    record_audit_log,
    require_scopes,
    utcnow,
)
from v1.common import _apply_headers, router

_RECEIVED = {
    "received": True,
    "message": "If the reference is correct, the lender now has your request and will contact you.",
}


class NewReviewRequest(BaseModel):
    assessment_id: str = Field(..., min_length=5, max_length=64)
    contact: str = Field(..., min_length=5, max_length=160, description="Phone or email")
    message: str = Field(..., min_length=5, max_length=1000)


class ResolveReviewRequest(BaseModel):
    resolution_notes: str = Field(..., min_length=3, max_length=1000)


@router.post("/review-requests", status_code=202)
def create_review_request(body: NewReviewRequest, request: Request, db: Session = Depends(get_db)):
    """Public. The reply never says whether the reference exists."""
    allowed, _, retry_after = rate_limiter.check_and_record(
        ip_key("review-ip", client_ip(request)), 5, db=db, window_seconds=900
    )
    if not allowed:
        raise HTTPException(429, {"error": "TOO_MANY_REQUESTS", "retry_after_seconds": retry_after})
    assessment = db.query(Assessment).filter(Assessment.id == body.assessment_id.strip()).first()
    if assessment is not None:
        row = ReviewRequest(
            id=f"kf_rev_{uuid.uuid4().hex[:14]}",
            tenant_id=assessment.tenant_id,
            assessment_id=assessment.id,
            contact_encrypted=encrypt_webhook_secret(body.contact.strip()),
            message=body.message.strip(),
            status="open",
        )
        db.add(row)
        db.commit()
        record_audit_log(
            db,
            tenant_id=assessment.tenant_id,
            actor_type="applicant",
            actor_id="public",
            action="review.requested",
            resource_type="review_request",
            resource_id=row.id,
            details={"assessment_id": assessment.id},
        )
    return _RECEIVED


@router.get("/review-requests")
def list_review_requests(
    response: Response,
    status: Optional[str] = Query(default=None, pattern="^(open|resolved)$"),
    auth: AuthContext = Depends(require_scopes("assessments:read")),
    db: Session = Depends(get_db),
):
    q = db.query(ReviewRequest).filter(ReviewRequest.tenant_id == auth.tenant.id)
    if status:
        q = q.filter(ReviewRequest.status == status)
    _apply_headers(response, auth)
    return {
        "requests": [
            {
                "request_id": r.id,
                "assessment_id": r.assessment_id,
                "contact": decrypt_webhook_secret(r.contact_encrypted) if r.contact_encrypted else None,
                "message": r.message,
                "status": r.status,
                "resolution_notes": r.resolution_notes,
                "created_at": r.created_at.isoformat(),
                "resolved_at": r.resolved_at.isoformat() if r.resolved_at else None,
            }
            for r in q.order_by(ReviewRequest.created_at.desc()).limit(200).all()
        ]
    }


@router.post("/review-requests/{request_id}/resolve")
def resolve_review_request(
    request_id: str,
    body: ResolveReviewRequest,
    response: Response,
    auth: AuthContext = Depends(require_scopes("overrides:propose")),
    db: Session = Depends(get_db),
):
    row = (
        db.query(ReviewRequest)
        .filter(ReviewRequest.id == request_id, ReviewRequest.tenant_id == auth.tenant.id)
        .first()
    )
    if row is None:
        raise HTTPException(404, {"error": "REVIEW_REQUEST_NOT_FOUND"})
    row.status = "resolved"
    row.resolution_notes = body.resolution_notes.strip()
    row.resolved_at = utcnow()
    db.add(row)
    db.commit()
    record_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type=auth.actor_type,
        actor_id=auth.actor_id,
        action="review.resolved",
        resource_type="review_request",
        resource_id=row.id,
        details={},
    )
    _apply_headers(response, auth)
    return {"request_id": row.id, "status": row.status}
