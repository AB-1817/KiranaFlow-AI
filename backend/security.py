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
from datetime import datetime, timedelta, timezone
from typing import Callable, Deque, Dict, FrozenSet, Iterable, List, Optional, Tuple
import json

from cryptography.fernet import Fernet, MultiFernet
from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy import func
from sqlalchemy.orm import Session

from app_config import is_local_env
from db import get_db
from models_db import ApiKey, AuditLog, OperatorUser, RateLimitEvent, Tenant, UsageEvent

VALID_SCOPES = frozenset({
    "assessments:write",
    "assessments:read",
    "reports:read",
    "webhooks:write",
    "usage:read",
    "overrides:propose",
    "overrides:approve",
    "admin",
})

DEFAULT_BROKER_SCOPES = [
    "assessments:write",
    "assessments:read",
    "reports:read",
    "webhooks:write",
    "usage:read",
]

VALID_OPERATOR_ROLES = frozenset({
    "viewer",
    "credit_analyst",
    "senior_underwriter",
    "tenant_admin",
    "platform_admin",
})

ROLE_SCOPES: Dict[str, FrozenSet[str]] = {
    "viewer": frozenset({"assessments:read", "reports:read", "usage:read"}),
    "credit_analyst": frozenset({
        "assessments:read",
        "assessments:write",
        "reports:read",
        "usage:read",
        "overrides:propose",
    }),
    "senior_underwriter": frozenset({
        "assessments:read",
        "assessments:write",
        "reports:read",
        "usage:read",
        "overrides:propose",
        "overrides:approve",
    }),
    "tenant_admin": VALID_SCOPES,
    "platform_admin": VALID_SCOPES,
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def hash_secret(secret: str) -> str:
    """SHA-256 hex digest of an API key or webhook secret."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _fernet_for(master: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(master.encode("utf-8")).digest()))


def _get_fernet() -> MultiFernet:
    """Encrypts with the current master key; also decrypts with the previous one during rotation."""
    master = os.getenv("KIRANAFLOW_MASTER_KEY", "").strip()
    if not master:
        if not is_local_env():
            raise RuntimeError("KIRANAFLOW_MASTER_KEY must be set outside local development")
        master = "kiranaflow-local-dev-master-key-do-not-use-in-prod"
    previous = os.getenv("KIRANAFLOW_MASTER_KEY_PREVIOUS", "").strip()
    return MultiFernet([_fernet_for(key) for key in (master, previous) if key])


def _get_jwt_secret() -> bytes:
    secret = os.getenv("KIRANAFLOW_JWT_SECRET", "").strip() or os.getenv("KIRANAFLOW_MASTER_KEY", "").strip()
    if not secret:
        if not is_local_env():
            raise RuntimeError("KIRANAFLOW_JWT_SECRET or KIRANAFLOW_MASTER_KEY must be set outside local development")
        secret = "kiranaflow-local-dev-jwt-secret-do-not-use-in-prod"
    return secret.encode("utf-8")


def hash_password(password: str) -> str:
    """Hash operator password with random salt using stdlib hashlib.scrypt."""
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${base64.b64encode(salt).decode('ascii')}${base64.b64encode(derived).decode('ascii')}"


def verify_password(password: str, encoded_hash: str) -> bool:
    """Constant-time verification of a scrypt password hash."""
    try:
        scheme, salt_b64, dk_b64 = encoded_hash.split("$", 2)
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64.encode("ascii"))
        expected = base64.b64decode(dk_b64.encode("ascii"))
        derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=len(expected))
        return hmac.compare_digest(derived, expected)
    except Exception:
        return False


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(val: str) -> bytes:
    pad = "=" * (-len(val) % 4)
    return base64.urlsafe_b64decode((val + pad).encode("ascii"))


def operator_session_seconds() -> int:
    try:
        minutes = int(os.getenv("OPERATOR_SESSION_MINUTES", "") or 60)
    except ValueError:
        minutes = 60
    return max(5, min(minutes, 8 * 60)) * 60


def create_operator_jwt(user: OperatorUser, ttl_seconds: Optional[int] = None) -> str:
    """Issue signed HS256 JWT for authenticated enterprise dashboard operators."""
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": user.id,
        "email": user.email,
        "role": user.role,
        "tenant_id": user.tenant_id,
        "iat": now,
        "exp": now + max(60, int(ttl_seconds or operator_session_seconds())),
    }
    signing_input = (
        f"{_b64url_encode(json.dumps(header, separators=(',', ':')).encode('utf-8'))}."
        f"{_b64url_encode(json.dumps(payload, separators=(',', ':')).encode('utf-8'))}"
    )
    sig = hmac.new(_get_jwt_secret(), signing_input.encode("ascii"), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url_encode(sig)}"


def decode_operator_jwt(token: str) -> Dict[str, object]:
    """Verify HS256 JWT signature and expiration; raise HTTP 401 on tampering/expiry."""
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise HTTPException(401, {"error": "INVALID_TOKEN", "message": "Malformed bearer token."})
    signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
    expected_sig = hmac.new(_get_jwt_secret(), signing_input, hashlib.sha256).digest()
    try:
        provided_sig = _b64url_decode(parts[2])
    except Exception:
        raise HTTPException(401, {"error": "INVALID_TOKEN", "message": "Malformed token signature."})
    previous = os.getenv("KIRANAFLOW_JWT_SECRET_PREVIOUS", "").strip()
    valid = hmac.compare_digest(expected_sig, provided_sig) or bool(
        previous
        and hmac.compare_digest(hmac.new(previous.encode("utf-8"), signing_input, hashlib.sha256).digest(), provided_sig)
    )
    if not valid:
        raise HTTPException(401, {"error": "INVALID_TOKEN", "message": "Invalid token signature."})
    try:
        claims = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
    except Exception:
        raise HTTPException(401, {"error": "INVALID_TOKEN", "message": "Corrupt token claims."})
    exp = int(claims.get("exp") or 0)
    if exp <= int(time.time()):
        raise HTTPException(401, {"error": "TOKEN_EXPIRED", "message": "Session token has expired."})
    return claims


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


MAX_RATE_WINDOW_SECONDS = 3600


class SlidingWindowRateLimiter:
    """Thread-safe sliding-window rate limiter (DB-backed for multi-worker scale, memory fallback)."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self._lock = threading.Lock()
        self._buckets: Dict[str, Deque[float]] = defaultdict(deque)
        self._clock = clock

    def check_and_record(
        self, key_id: str, limit_rpm: int, db: Optional[Session] = None, window_seconds: int = 60
    ) -> Tuple[bool, int, int]:
        """Return (allowed, remaining, retry_after_seconds)."""
        limit = max(int(limit_rpm), 1)
        now = float(self._clock())
        window = float(window_seconds)
        cutoff = now - window

        if db is not None and os.getenv("RATE_LIMIT_BACKEND", "db").lower() != "memory":
            try:
                # Windows differ per bucket, so only purge events older than the longest one.
                db.query(RateLimitEvent).filter(
                    RateLimitEvent.created_epoch <= now - MAX_RATE_WINDOW_SECONDS
                ).delete(synchronize_session=False)
                recent_rows = (
                    db.query(RateLimitEvent.created_epoch)
                    .filter(RateLimitEvent.key_id == key_id, RateLimitEvent.created_epoch > cutoff)
                    .order_by(RateLimitEvent.created_epoch.asc())
                    .all()
                )
                if len(recent_rows) >= limit:
                    oldest = float(recent_rows[0][0])
                    retry_after = max(1, int(math.ceil(window - (now - oldest))))
                    db.commit()
                    return False, 0, retry_after

                db.add(RateLimitEvent(key_id=key_id, created_epoch=now))
                db.commit()
                remaining = max(0, limit - (len(recent_rows) + 1))
                return True, remaining, 0
            except Exception:
                db.rollback()

        with self._lock:
            q = self._buckets[key_id]
            while q and q[0] <= cutoff:
                q.popleft()

            if len(q) >= limit:
                retry_after = max(1, int(math.ceil(window - (now - q[0]))))
                return False, 0, retry_after

            q.append(now)
            remaining = max(0, limit - len(q))
            return True, remaining, 0

    def clear(self, key_id: str, db: Optional[Session] = None) -> None:
        """Forget one bucket, e.g. after a successful login."""
        with self._lock:
            self._buckets.pop(key_id, None)
        if db is not None:
            db.query(RateLimitEvent).filter(RateLimitEvent.key_id == key_id).delete(synchronize_session=False)
            db.commit()

    def reset(self, db: Optional[Session] = None) -> None:
        with self._lock:
            self._buckets.clear()
        own_sess = None
        target_db = db
        if target_db is None and os.getenv("RATE_LIMIT_BACKEND", "db").lower() != "memory":
            try:
                from db import get_session_factory
                own_sess = get_session_factory()()
                target_db = own_sess
            except Exception:
                target_db = None
        if target_db is not None:
            try:
                target_db.query(RateLimitEvent).delete(synchronize_session=False)
                target_db.commit()
            except Exception:
                target_db.rollback()
            finally:
                if own_sess is not None:
                    own_sess.close()


rate_limiter = SlidingWindowRateLimiter()


@dataclass
class AuthContext:
    tenant: Tenant
    api_key: Optional[ApiKey]
    is_sandbox: bool
    is_admin_token: bool = False
    rate_limit_remaining: Optional[int] = None
    rate_limit_rpm: Optional[int] = None
    operator_user: Optional[OperatorUser] = None
    role: Optional[str] = None

    @property
    def actor_type(self) -> str:
        if self.operator_user is not None:
            return "operator_user"
        if self.is_admin_token:
            return "admin"
        return "api_key"

    @property
    def actor_id(self) -> str:
        if self.operator_user is not None:
            return self.operator_user.id
        if self.api_key is not None:
            return self.api_key.id
        return "platform_admin"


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
        if not is_local_env():
            return False
        expected = "kf_admin_dev_token"
    return hmac.compare_digest(x_admin_token.strip(), expected)


def authenticate_api_key(
    request: Request,
    db: Session,
    *,
    required_scopes: Iterable[str] = (),
    allowed_roles: Optional[Iterable[str]] = None,
    enforce_rate_limit: bool = True,
    enforce_quota: bool = False,
) -> AuthContext:
    token = extract_api_key_header_from_request(request)
    if not token:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "MISSING_API_KEY",
                "message": "Provide X-API-Key or Authorization: Bearer <key|jwt>.",
            },
        )

    # Support authenticated enterprise Operator JWT tokens (Authorization: Bearer <jwt>)
    if not (token.startswith("kf_live_") or token.startswith("kf_test_")):
        if token.count(".") == 2:
            claims = decode_operator_jwt(token)
            user_id = str(claims.get("sub") or "")
            user = db.query(OperatorUser).filter(OperatorUser.id == user_id).first()
            if user is None or not user.is_active:
                raise HTTPException(401, {"error": "OPERATOR_INACTIVE", "message": "User account disabled or missing."})
            changed = _ensure_utc(user.password_changed_at)
            if changed is not None and int(claims.get("iat") or 0) < int(changed.timestamp()):
                raise HTTPException(401, {"error": "TOKEN_EXPIRED", "message": "Password changed. Sign in again."})

            tenant_id_hdr = request.headers.get("X-Tenant-Id")
            if user.role == "platform_admin":
                target_tid = (tenant_id_hdr or user.tenant_id or "").strip()
                tenant = (
                    db.query(Tenant).filter(Tenant.id == target_tid).first()
                    if target_tid
                    else None
                )
                if tenant is None:
                    tenant = Tenant(
                        id="platform_admin",
                        name="Platform Admin",
                        business_type="internal",
                        plan_tier="enterprise",
                        monthly_quota=1_000_000,
                        status="active",
                    )
            else:
                if not user.tenant_id:
                    raise HTTPException(403, {"error": "TENANT_UNBOUND", "message": "Operator is not assigned to a tenant."})
                tenant = db.query(Tenant).filter(Tenant.id == user.tenant_id).first()
                if tenant is None or tenant.status != "active":
                    raise HTTPException(403, {"error": "TENANT_SUSPENDED", "message": "Tenant account inactive."})

            if allowed_roles is not None and user.role not in set(allowed_roles):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "error": "INSUFFICIENT_ROLE",
                        "required_roles": sorted(allowed_roles),
                        "current_role": user.role,
                    },
                )

            granted = ROLE_SCOPES.get(user.role, frozenset())
            needed = set(required_scopes)
            if needed and "admin" not in granted and not needed.issubset(granted):
                raise HTTPException(
                    status_code=403,
                    detail={"error": "INSUFFICIENT_SCOPE", "required": sorted(needed), "granted": sorted(granted)},
                )

            if enforce_quota:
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

            return AuthContext(
                tenant=tenant,
                api_key=None,
                is_sandbox=False,
                is_admin_token=(user.role == "platform_admin"),
                operator_user=user,
                role=user.role,
            )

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
            api_key.id, api_key.rate_limit_rpm, db=db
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
    allowed_roles: Optional[Iterable[str]] = None,
) -> Callable[..., AuthContext]:
    """Dependency factory enforcing X-API-Key or Operator JWT auth, roles/scopes, RPM, and quota."""
    def _dep(request: Request, db: Session = Depends(get_db)) -> AuthContext:
        return authenticate_api_key(
            request,
            db,
            required_scopes=scopes,
            allowed_roles=allowed_roles,
            enforce_rate_limit=True,
            enforce_quota=enforce_quota,
        )

    return _dep


def require_admin_access(
    request: Request,
    x_admin_token: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
) -> AuthContext:
    """Allow platform X-Admin-Token, platform_admin/tenant_admin Operator JWT, or 'admin' scope API key."""
    if verify_admin_token(x_admin_token):
        dummy_tenant = Tenant(
            id="platform_admin",
            name="Platform Admin",
            business_type="internal",
            plan_tier="enterprise",
            monthly_quota=1_000_000,
            status="active",
        )
        return AuthContext(
            tenant=dummy_tenant,
            api_key=None,
            is_sandbox=False,
            is_admin_token=True,
            role="platform_admin",
        )
    return authenticate_api_key(request, db, required_scopes=("admin",), enforce_rate_limit=True)
