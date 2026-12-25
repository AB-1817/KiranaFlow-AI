"""Operator account security: TOTP second factor and one-time password reset tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import struct
import time
from datetime import timedelta
from typing import Optional
from urllib.parse import quote

from app_config import is_local_env
from models_db import OperatorUser
from security import _ensure_utc, decrypt_webhook_secret, encrypt_webhook_secret, hash_secret, utcnow

_STEP_SECONDS = 30
RESET_TOKEN_TTL = timedelta(hours=1)


def mfa_required() -> bool:
    """Operators need a second factor to approve decisions outside local development."""
    flag = os.getenv("REQUIRE_MFA", "").strip()
    if flag:
        return flag == "1"
    return not is_local_env()


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii")


def totp_code(secret: str, step: int) -> str:
    """RFC 6238 code (HMAC-SHA1, 6 digits) for one 30-second step."""
    digest = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{value % 1_000_000:06d}"


def otpauth_uri(email: str, secret: str) -> str:
    return f"otpauth://totp/{quote('KiranaFlow:' + email)}?secret={secret}&issuer=KiranaFlow"


def store_totp_secret(user: OperatorUser, secret: str) -> None:
    user.totp_secret_enc = encrypt_webhook_secret(secret)
    user.totp_last_step = None


def check_totp(user: OperatorUser, code: Optional[str], *, now: Optional[float] = None) -> bool:
    """Accept the previous, current or next step, and each step only once. Caller commits."""
    if not user.totp_secret_enc or not code:
        return False
    secret = decrypt_webhook_secret(user.totp_secret_enc)
    current = int((now or time.time()) // _STEP_SECONDS)
    for step in (current - 1, current, current + 1):
        if user.totp_last_step is not None and step <= user.totp_last_step:
            continue
        if hmac.compare_digest(totp_code(secret, step), code.strip()):
            user.totp_last_step = step
            return True
    return False


def issue_reset_token(user: OperatorUser) -> str:
    """Returns the token once; only its hash is stored. Caller commits."""
    token = f"kf_reset_{secrets.token_urlsafe(32)}"
    user.reset_token_hash = hash_secret(token)
    user.reset_expires_at = utcnow() + RESET_TOKEN_TTL
    return token


def reset_token_valid(user: Optional[OperatorUser]) -> bool:
    if user is None or not user.is_active:
        return False
    expires = _ensure_utc(user.reset_expires_at)
    return expires is not None and expires > utcnow()


def set_password(user: OperatorUser, password_hash: str) -> None:
    """Change the password and end every session issued before now."""
    user.password_hash = password_hash
    user.password_changed_at = utcnow()
    user.reset_token_hash = None
    user.reset_expires_at = None
