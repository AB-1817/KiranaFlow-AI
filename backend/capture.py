"""Short-lived, single-use tokens for photos taken with the in-app camera.

A token only shows that the client asked for one before uploading. A browser can
be scripted, so this supports human review and is not proof of a live photo.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.exc import IntegrityError

from db import get_session_factory
from models_db import UsedCaptureToken
from security import _get_jwt_secret

CAPTURE_TOKEN_TTL_SECONDS = 900


def _sign(body: str) -> str:
    return hmac.new(_get_jwt_secret(), f"capture:{body}".encode("ascii"), hashlib.sha256).hexdigest()


def issue_capture_token() -> str:
    body = f"{int(time.time()) + CAPTURE_TOKEN_TTL_SECONDS}.{secrets.token_hex(16)}"
    return f"{body}.{_sign(body)}"


def _nonce_if_valid(token: str) -> Optional[str]:
    try:
        expiry, nonce, signature = token.strip().split(".")
        if not hmac.compare_digest(signature, _sign(f"{expiry}.{nonce}")) or int(expiry) <= time.time():
            return None
    except (ValueError, UnicodeEncodeError, TypeError):
        return None
    return nonce


def consume_capture_token(token: Optional[str]) -> Optional[str]:
    """Mark a valid, unused token as used. Returns its id, or None."""
    nonce = _nonce_if_valid(token or "")
    if nonce is None:
        return None
    db = get_session_factory()()
    try:
        UsedCaptureToken.__table__.create(bind=db.connection(), checkfirst=True)
        now = datetime.now(timezone.utc)
        db.query(UsedCaptureToken).filter(UsedCaptureToken.expires_at <= now).delete(synchronize_session=False)
        db.add(UsedCaptureToken(nonce=nonce, expires_at=now + timedelta(seconds=CAPTURE_TOKEN_TTL_SECONDS)))
        db.commit()
        return nonce
    except IntegrityError:
        db.rollback()
        return None
    finally:
        db.close()


def release_capture_token(nonce: Optional[str]) -> None:
    """Give a token back when the upload it came with was not assessed."""
    if not nonce:
        return
    db = get_session_factory()()
    try:
        db.query(UsedCaptureToken).filter(UsedCaptureToken.nonce == nonce).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()
