"""Second factor, password change and reset, and API key rotation."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Optional

from fastapi import Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

import accounts
from db import get_db
from demo import client_ip, ip_key
from models_db import ApiKey, OperatorUser
from security import (
    ROLE_SCOPES,
    AuthContext,
    _ensure_utc,
    generate_api_key,
    hash_password,
    hash_secret,
    rate_limiter,
    record_audit_log,
    require_admin_access,
    require_scopes,
    utcnow,
    verify_password,
)
from v1.common import _apply_headers, router


class MfaCodeRequest(BaseModel):
    code: str = Field(..., pattern=r"^\d{6}$")


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=8, max_length=128)


class IssueResetRequest(BaseModel):
    reset_mfa: bool = False


class UseResetRequest(BaseModel):
    token: str = Field(..., min_length=20, max_length=128)
    new_password: str = Field(..., min_length=8, max_length=128)


class RotateKeyRequest(BaseModel):
    overlap_hours: int = Field(default=24, ge=0, le=168)


def _operator(auth: AuthContext) -> OperatorUser:
    if auth.operator_user is None:
        raise HTTPException(403, {"error": "OPERATOR_LOGIN_REQUIRED", "message": "Sign in as an operator."})
    return auth.operator_user


def _audit(db: Session, auth_tenant: Optional[str], actor_type: str, actor_id: str, action: str, user_id: str) -> None:
    record_audit_log(
        db,
        tenant_id=auth_tenant,
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        resource_type="operator_user",
        resource_id=user_id,
        details={},
    )


@router.post("/auth/mfa/setup")
def setup_mfa(response: Response, auth: AuthContext = Depends(require_scopes()), db: Session = Depends(get_db)):
    user = _operator(auth)
    if user.mfa_enabled:
        raise HTTPException(409, {"error": "MFA_ALREADY_ENABLED", "message": "Ask an admin to reset it first."})
    secret = accounts.new_totp_secret()
    accounts.store_totp_secret(user, secret)
    db.add(user)
    db.commit()
    _apply_headers(response, auth)
    return {"secret": secret, "otpauth_uri": accounts.otpauth_uri(user.email, secret)}


@router.post("/auth/mfa/enable")
def enable_mfa(
    body: MfaCodeRequest,
    response: Response,
    auth: AuthContext = Depends(require_scopes()),
    db: Session = Depends(get_db),
):
    user = _operator(auth)
    if not accounts.check_totp(user, body.code):
        raise HTTPException(400, {"error": "INVALID_MFA_CODE", "message": "That code is not valid."})
    user.mfa_enabled = True
    db.add(user)
    db.commit()
    _audit(db, user.tenant_id, "operator_user", user.id, "operator.mfa_enabled", user.id)
    _apply_headers(response, auth)
    return {"mfa_enabled": True}


@router.post("/auth/password")
def change_password(
    body: ChangePasswordRequest,
    response: Response,
    auth: AuthContext = Depends(require_scopes()),
    db: Session = Depends(get_db),
):
    user = _operator(auth)
    if not verify_password(body.current_password, user.password_hash):
        raise HTTPException(401, {"error": "INVALID_CREDENTIALS", "message": "Current password is wrong."})
    accounts.set_password(user, hash_password(body.new_password))
    db.add(user)
    db.commit()
    _audit(db, user.tenant_id, "operator_user", user.id, "operator.password_changed", user.id)
    _apply_headers(response, auth)
    return {"password_changed": True, "message": "Sign in again."}


@router.post("/auth/users/{user_id}/password-reset", status_code=201)
def issue_password_reset(
    user_id: str,
    body: IssueResetRequest,
    response: Response,
    auth: AuthContext = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    """An admin hands the one-time token to the operator; there is no email service."""
    user = db.query(OperatorUser).filter(OperatorUser.id == user_id).first()
    if user is None or (not auth.is_admin_token and user.tenant_id != auth.tenant.id):
        raise HTTPException(404, {"error": "USER_NOT_FOUND", "user_id": user_id})
    if not auth.is_admin_token:
        # An API key that could reset an approver's password could approve its own proposals.
        if auth.operator_user is None and "overrides:approve" in ROLE_SCOPES.get(user.role, frozenset()):
            raise HTTPException(403, {"error": "OPERATOR_LOGIN_REQUIRED", "message": "API keys cannot reset approvers."})
        if user.role == "platform_admin":
            raise HTTPException(403, {"error": "FORBIDDEN_ROLE"})
    token = accounts.issue_reset_token(user)
    if body.reset_mfa:
        user.mfa_enabled = False
        user.totp_secret_enc = None
    db.add(user)
    db.commit()
    _audit(db, user.tenant_id, auth.actor_type, auth.actor_id, "operator.password_reset_issued", user.id)
    _apply_headers(response, auth)
    return {"reset_token": token, "expires_at": _ensure_utc(user.reset_expires_at).isoformat()}


@router.post("/auth/password-reset")
def use_password_reset(body: UseResetRequest, request: Request, db: Session = Depends(get_db)):
    allowed, _, retry_after = rate_limiter.check_and_record(
        ip_key("reset-ip", client_ip(request)), 10, db=db, window_seconds=900
    )
    if not allowed:
        raise HTTPException(429, {"error": "TOO_MANY_ATTEMPTS", "retry_after_seconds": retry_after})
    user = db.query(OperatorUser).filter(OperatorUser.reset_token_hash == hash_secret(body.token)).first()
    if not accounts.reset_token_valid(user):
        raise HTTPException(400, {"error": "INVALID_RESET_TOKEN", "message": "Token is wrong, used or expired."})
    accounts.set_password(user, hash_password(body.new_password))
    db.add(user)
    db.commit()
    _audit(db, user.tenant_id, "operator_user", user.id, "operator.password_reset", user.id)
    return {"password_changed": True}


@router.post("/keys/{key_id}/rotate", status_code=201)
def rotate_api_key(
    key_id: str,
    body: RotateKeyRequest,
    response: Response,
    auth: AuthContext = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    """Issue a replacement with the same permissions; the old key expires after the overlap."""
    old = db.query(ApiKey).filter(ApiKey.id == key_id).first()
    if old is None or not old.is_active or (not auth.is_admin_token and old.tenant_id != auth.tenant.id):
        raise HTTPException(404, {"error": "KEY_NOT_FOUND", "key_id": key_id})
    plaintext, prefix, key_hash = generate_api_key(old.environment)
    new = ApiKey(
        id=f"kf_key_{uuid.uuid4().hex[:14]}",
        tenant_id=old.tenant_id,
        name=old.name,
        key_prefix=prefix,
        key_hash=key_hash,
        environment=old.environment,
        scopes_json=list(old.scopes_json),
        rate_limit_rpm=old.rate_limit_rpm,
        is_active=True,
        expires_at=old.expires_at,
    )
    old_expiry = utcnow() + timedelta(hours=body.overlap_hours)
    current = _ensure_utc(old.expires_at)
    old.expires_at = min(old_expiry, current) if current else old_expiry
    db.add_all([new, old])
    db.commit()
    record_audit_log(
        db,
        tenant_id=old.tenant_id,
        actor_type=auth.actor_type,
        actor_id=auth.actor_id,
        action="api_key.rotated",
        resource_type="api_key",
        resource_id=new.id,
        details={"replaces": old.id, "overlap_hours": body.overlap_hours},
    )
    _apply_headers(response, auth)
    return {
        "key_id": new.id,
        "api_key": plaintext,
        "key_prefix": prefix,
        "old_key_expires_at": _ensure_utc(old.expires_at).isoformat(),
    }
