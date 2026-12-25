"""Tenants and API keys."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import List, Optional

from fastapi import (
    Depends,
    HTTPException,
    Query,
    Response,
)
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from db import get_db
from models_db import (
    ApiKey,
    Tenant,
)
from security import (
    DEFAULT_BROKER_SCOPES,
    VALID_SCOPES,
    AuthContext,
    generate_api_key,
    record_audit_log,
    require_admin_access,
    utcnow,
)
from v1.common import _apply_headers, router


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
