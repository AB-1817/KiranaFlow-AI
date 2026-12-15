"""Enterprise API security: key hashing, scopes, sliding-window RPM limits, quota & HMAC webhooks."""

from __future__ import annotations

import base64
import hashlib
import hmac
import math
import os
import secrets
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Deque, Dict, Iterable, List, Optional, Tuple

from cryptography.fernet import Fernet
from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy import func
from sqlalchemy.orm import Session

from db import get_db
from models_db import ApiKey, AuditLog, Tenant, UsageEvent

VALID_SCOPES = frozenset({
    "assessments:write",
    "assessments:read",
    "reports:read",
    "webhooks:write",
    "usage:read",
    "admin",
})

DEFAULT_BROKER_SCOPES = [
    "assessments:write",
    "assessments:read",
    "reports:read",
    "webhooks:write",
    "usage:read",
]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def hash_secret(secret: str) -> str:
    """SHA-256 hex digest of an API key or webhook secret."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _get_fernet() -> Fernet:
    master = os.getenv("KIRANAFLOW_MASTER_KEY", "").strip()
    if not master:
        if os.getenv("ENVIRONMENT", "").lower() == "production":
            raise RuntimeError("KIRANAFLOW_MASTER_KEY must be set in production")
        master = "kiranaflow-local-dev-master-key-do-not-use-in-prod"
    digest = hashlib.sha256(master.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_webhook_secret(secret: str) -> str:
    return _get_fernet().encrypt(secret.encode("utf-8")).decode("utf-8")


def decrypt_webhook_secret(ciphertext: str) -> str:
    return _get_fernet().decrypt(ciphertext.encode("utf-8")).decode("utf-8")


def generate_api_key(environment: str = "live") -> Tuple[str, str, str]:
    """Generate (plaintext_key, key_prefix, key_hash). Plaintext is never stored."""
    env = "test" if environment == "test" else "live"
    token = secrets.token_hex(16)
    plaintext = f"kf_{env}_{token}"
    prefix = plaintext[:16]
    return plaintext, prefix, hash_secret(plaintext)


def generate_webhook_secret() -> Tuple[str, str, str]:
    """Generate (plaintext_secret, secret_hash, encrypted_ciphertext)."""
    plaintext = f"whsec_{secrets.token_hex(20)}"
    return plaintext, hash_secret(plaintext), encrypt_webhook_secret(plaintext)


def sign_webhook_payload(
    secret: str,
    payload: bytes | str,
    timestamp: Optional[int] = None,
) -> Tuple[str, int]:
    """Produce Stripe-compatible HMAC-SHA256 header: t=<unix>,v1=<hex>."""
    ts = int(timestamp if timestamp is not None else time.time())
    body_bytes = payload.encode("utf-8") if isinstance(payload, str) else payload
    signed_msg = f"{ts}.".encode("utf-8") + body_bytes
    sig = hmac.new(secret.encode("utf-8"), signed_msg, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}", ts


def verify_webhook_signature(
    secret: str,
    payload: bytes | str,
    signature_header: str,
    tolerance_seconds: int = 300,
) -> bool:
    """Constant-time verification of X-KiranaFlow-Signature header."""
    if not signature_header:
        return False
    parts = dict(item.split("=", 1) for item in signature_header.split(",") if "=" in item)
    if "t" not in parts or "v1" not in parts:
        return False
    try:
        ts = int(parts["t"])
    except ValueError:
        return False
    if abs(int(time.time()) - ts) > tolerance_seconds:
        return False
    expected_hdr, _ = sign_webhook_payload(secret, payload, timestamp=ts)
    expected_sig = expected_hdr.split("v1=", 1)[1]
    return hmac.compare_digest(expected_sig, parts["v1"])


class SlidingWindowRateLimiter:
    """Thread-safe in-memory 60-second sliding-window rate limiter per API key."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._lock = threading.Lock()
        self._buckets: Dict[str, Deque[float]] = defaultdict(deque)
        self._clock = clock

    def check_and_record(self, key_id: str, limit_rpm: int) -> Tuple[bool, int, int]:
        """Return (allowed, remaining, retry_after_seconds)."""
        limit = max(int(limit_rpm), 1)
        now = self._clock()
        cutoff = now - 60.0

        with self._lock:
            q = self._buckets[key_id]
            while q and q[0] <= cutoff:
                q.popleft()

            if len(q) >= limit:
                retry_after = max(1, int(math.ceil(60.0 - (now - q[0]))))
                return False, 0, retry_after

            q.append(now)
            remaining = max(0, limit - len(q))
            return True, remaining, 0

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


rate_limiter = SlidingWindowRateLimiter()


@dataclass
class AuthContext:
    tenant: Tenant
    api_key: Optional[ApiKey]
    is_sandbox: bool
    is_admin_token: bool = False
    rate_limit_remaining: Optional[int] = None
    rate_limit_rpm: Optional[int] = None


def extract_api_key_token(
    x_api_key: Optional[str] = None,
    authorization: Optional[str] = None,
) -> Optional[str]:
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()
    if authorization and authorization.strip():
        parts = authorization.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
    return None


def get_monthly_billable_usage(db: Session, tenant_id: str) -> int:
    now = utcnow()
    month_start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    total = (
        db.query(func.coalesce(func.sum(UsageEvent.billable_units), 0))
        .filter(
            UsageEvent.tenant_id == tenant_id,
            UsageEvent.created_at >= month_start,
        )
        .scalar()
    )
    return int(total or 0)


def record_usage_event(
    db: Session,
    *,
    tenant_id: str,
    api_key_id: Optional[str],
    endpoint: str,
    method: str,
    status_code: int,
    billable_units: int,
    is_sandbox: bool,
    latency_ms: float,
    assessment_id: Optional[str] = None,
) -> UsageEvent:
    ev = UsageEvent(
        tenant_id=tenant_id,
        api_key_id=api_key_id,
        endpoint=endpoint,
        method=method,
        assessment_id=assessment_id,
        status_code=status_code,
        billable_units=billable_units,
        is_sandbox=is_sandbox,
        latency_ms=round(float(latency_ms), 2),
    )
    db.add(ev)
    db.commit()
    return ev


def record_audit_log(
    db: Session,
    *,
    tenant_id: Optional[str],
    actor_type: str,
    actor_id: str,
    action: str,
    resource_type: str,
    resource_id: str,
    details: Optional[dict] = None,
) -> AuditLog:
    entry = AuditLog(
        tenant_id=tenant_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        details_json=details or {},
    )
    db.add(entry)
    db.commit()
    return entry


def verify_admin_token(x_admin_token: Optional[str]) -> bool:
    if not x_admin_token:
        return False
    expected = os.getenv("KIRANAFLOW_ADMIN_TOKEN", "").strip()
    if not expected:
        if os.getenv("ENVIRONMENT", "").lower() == "production":
            return False
        expected = "kf_admin_dev_token"
    return hmac.compare_digest(x_admin_token.strip(), expected)


def authenticate_api_key(
    request: Request,
    db: Session,
    *,
    required_scopes: Iterable[str] = (),
    enforce_rate_limit: bool = True,
    enforce_quota: bool = False,
) -> AuthContext:
    token = extract_api_key_header_from_request(request)
    if not token:
        raise HTTPException(
            status_code=401,
            detail={"error": "MISSING_API_KEY", "message": "Provide X-API-Key or Authorization: Bearer <key>."},
        )
    if not (token.startswith("kf_live_") or token.startswith("kf_test_")):
        raise HTTPException(
            status_code=401,
            detail={"error": "INVALID_API_KEY_FORMAT", "message": "API key must start with kf_live_ or kf_test_."},
        )

    hashed = hash_secret(token)
    api_key = db.query(ApiKey).filter(ApiKey.key_hash == hashed).first()
    if api_key is None or not hmac.compare_digest(api_key.key_hash, hashed):
        raise HTTPException(
            status_code=401,
            detail={"error": "INVALID_API_KEY", "message": "API key not recognized."},
        )

    if not api_key.is_active:
        raise HTTPException(
            status_code=403,
            detail={"error": "KEY_REVOKED", "message": "This API key has been revoked."},
        )

    now = utcnow()
    exp = _ensure_utc(api_key.expires_at)
    if exp is not None and exp <= now:
        raise HTTPException(
            status_code=403,
            detail={"error": "KEY_EXPIRED", "message": "This API key has expired."},
        )

    tenant = db.query(Tenant).filter(Tenant.id == api_key.tenant_id).first()
    if tenant is None or tenant.status != "active":
        raise HTTPException(
            status_code=403,
            detail={"error": "TENANT_SUSPENDED", "message": "Tenant account is inactive or suspended."},
        )

    granted = set(api_key.scopes_json or [])
    needed = set(required_scopes)
    if needed and "admin" not in granted and not needed.issubset(granted):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "INSUFFICIENT_SCOPE",
                "required": sorted(needed),
                "granted": sorted(granted),
            },
        )

    remaining = None
    if enforce_rate_limit:
        allowed, remaining, retry_after = rate_limiter.check_and_record(
            api_key.id, api_key.rate_limit_rpm
        )
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail={
                    "error": "RATE_LIMIT_EXCEEDED",
                    "limit_rpm": api_key.rate_limit_rpm,
                    "retry_after_seconds": retry_after,
                },
                headers={
                    "Retry-After": str(retry_after),
                    "X-RateLimit-Limit": str(api_key.rate_limit_rpm),
                    "X-RateLimit-Remaining": "0",
                },
            )

    is_sandbox = (api_key.environment == "test") or token.startswith("kf_test_")

    if enforce_quota and not is_sandbox:
        used = get_monthly_billable_usage(db, tenant.id)
        if used >= int(tenant.monthly_quota):
            raise HTTPException(
                status_code=402,
                detail={
                    "error": "MONTHLY_QUOTA_EXCEEDED",
                    "monthly_quota": int(tenant.monthly_quota),
                    "used_this_month": used,
                },
            )

    api_key.last_used_at = now
    db.add(api_key)
    db.commit()

    return AuthContext(
        tenant=tenant,
        api_key=api_key,
        is_sandbox=is_sandbox,
        rate_limit_remaining=remaining,
        rate_limit_rpm=api_key.rate_limit_rpm,
    )


def extract_api_key_header_from_request(request: Request) -> Optional[str]:
    return extract_api_key_token(
        x_api_key=request.headers.get("X-API-Key"),
        authorization=request.headers.get("Authorization"),
    )


def require_scopes(
    *scopes: str,
    enforce_quota: bool = False,
) -> Callable[..., AuthContext]:
    """Dependency factory enforcing X-API-Key auth, scopes, rate limits, and optional monthly quota."""
    def _dep(request: Request, db: Session = Depends(get_db)) -> AuthContext:
        return authenticate_api_key(
            request,
            db,
            required_scopes=scopes,
            enforce_rate_limit=True,
            enforce_quota=enforce_quota,
        )

    return _dep


def require_admin_access(
    request: Request,
    x_admin_token: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
) -> AuthContext:
    """Allow either platform X-Admin-Token OR a tenant API key possessing the 'admin' scope."""
    if verify_admin_token(x_admin_token):
        dummy_tenant = Tenant(
            id="platform_admin",
            name="Platform Admin",
            business_type="internal",
            plan_tier="enterprise",
            monthly_quota=1_000_000,
            status="active",
        )
        return AuthContext(tenant=dummy_tenant, api_key=None, is_sandbox=False, is_admin_token=True)
    return authenticate_api_key(request, db, required_scopes=("admin",), enforce_rate_limit=True)
