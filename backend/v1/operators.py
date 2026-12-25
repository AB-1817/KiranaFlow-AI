"""Operator accounts, login and maker-checker overrides."""

from __future__ import annotations

import os
import uuid
from typing import List, Optional

from fastapi import (
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
)
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

import site_visit
from assessment_service import (
    dispatch_webhooks,
    format_v1_assessment_payload,
)
from db import get_db
from demo import client_ip, ip_key
from models_db import (
    Assessment,
    DecisionApprovalRequest,
    OperatorUser,
    Tenant,
)
from accounts import check_totp, mfa_required
from security import (
    ROLE_SCOPES,
    VALID_OPERATOR_ROLES,
    AuthContext,
    create_operator_jwt,
    hash_password,
    rate_limiter,
    record_audit_log,
    require_admin_access,
    require_scopes,
    utcnow,
    verify_password,
)
from v1.common import _apply_headers, router


class OverrideDecisionRequest(BaseModel):
    decision_status: str = Field(..., pattern="^(AUTO_APPROVE|MANUAL_REVIEW|REJECTED_FRAUD)$")
    notes: str = Field(..., min_length=3, max_length=1000)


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
    mfa_code: Optional[str] = Field(default=None, max_length=12)


class ReviewOverrideRequest(BaseModel):
    action: str = Field(..., pattern="^(approve|reject)$")
    review_notes: str = Field(..., min_length=3, max_length=1000)
    checklist: List[str] = Field(default_factory=list, max_length=10)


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

    if user.mfa_enabled and not check_totp(user, body.mfa_code):
        error = "INVALID_MFA_CODE" if body.mfa_code else "MFA_REQUIRED"
        raise HTTPException(401, {"error": error, "message": "Enter the 6-digit code from your authenticator app."})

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
            "mfa_enabled": user.mfa_enabled,
            "mfa_required": mfa_required(),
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


def _require_site_visit(assessment: Assessment, auth: AuthContext, ticked: List[str]) -> None:
    visit = assessment.site_visit_json
    if not site_visit.is_verified(visit):
        raise HTTPException(
            409,
            {"error": "SITE_VISIT_REQUIRED", "message": "An officer must photograph the shop before approval."},
        )
    if visit.get("officer_id") == auth.actor_id:
        raise HTTPException(
            403,
            {"error": "OFFICER_CANNOT_APPROVE", "message": "The officer who took the photos cannot approve them."},
        )
    missing = [item for item in site_visit.CHECKLIST if item not in ticked]
    if missing:
        raise HTTPException(
            400, {"error": "CHECKLIST_INCOMPLETE", "message": "Confirm every item before approving.", "missing": missing}
        )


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
    if mfa_required() and not auth.operator_user.mfa_enabled:
        raise HTTPException(
            403,
            {"error": "MFA_ENROLLMENT_REQUIRED", "message": "Set up a second factor before approving decisions."},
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

    if body.action == "approve" and req_row.proposed_status == "AUTO_APPROVE":
        _require_site_visit(assessment, auth, body.checklist)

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
            "checklist": sorted(set(body.checklist) & set(site_visit.CHECKLIST)),
            "site_visit_officer_id": (assessment.site_visit_json or {}).get("officer_id"),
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
