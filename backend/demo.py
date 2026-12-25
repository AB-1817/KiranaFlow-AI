"""Public demo protections: per-IP rate limits and server-side report storage."""

from __future__ import annotations

import hashlib
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from db import get_db, get_session_factory
from models_db import DemoResult
from security import rate_limiter

logger = logging.getLogger("kiranaflow.demo")

DEMO_RESULT_TTL_SECONDS = 3600


def client_ip(request: Request) -> str:
    """Client address. X-Forwarded-For is trusted only for the configured number of proxies."""
    try:
        hops = int(os.getenv("TRUSTED_PROXY_HOPS", "0") or 0)
    except ValueError:
        hops = 0
    if hops > 0:
        parts = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
        if len(parts) >= hops:
            return parts[-hops]
    return request.client.host if request.client else "unknown"


def ip_key(prefix: str, value: str) -> str:
    """Rate-limit bucket id that does not store the raw address or email."""
    return f"{prefix}:{hashlib.sha256(value.encode('utf-8')).hexdigest()[:40]}"


def demo_rate_limit(request: Request, db: Session = Depends(get_db)) -> None:
    try:
        limit = int(os.getenv("DEMO_RATE_LIMIT_PER_MINUTE", "10") or 10)
    except ValueError:
        limit = 10
    allowed, _, retry_after = rate_limiter.check_and_record(ip_key("demo", client_ip(request)), limit, db=db)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail={
                "error": "DEMO_RATE_LIMIT_EXCEEDED",
                "message": "Too many demo requests. Please wait and try again.",
                "retry_after_seconds": retry_after,
            },
            headers={"Retry-After": str(retry_after)},
        )


def purge_expired_demo_results(db: Session) -> None:
    # Created on demand for processes that never ran the startup schema step (tests, scripts).
    DemoResult.__table__.create(bind=db.connection(), checkfirst=True)
    db.query(DemoResult).filter(DemoResult.expires_at <= datetime.now(timezone.utc)).delete(
        synchronize_session=False
    )
    db.commit()


def save_demo_result(session_id: str, payload: Dict[str, Any]) -> None:
    """Keep the server's own copy of a demo result so reports cannot be forged."""
    sess = get_session_factory()()
    try:
        purge_expired_demo_results(sess)
        sess.add(
            DemoResult(
                session_id=session_id,
                payload_json=payload,
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=DEMO_RESULT_TTL_SECONDS),
            )
        )
        sess.commit()
    except Exception as exc:
        sess.rollback()
        logger.warning(f"Demo result not saved; its report will be unavailable: {exc}")
    finally:
        sess.close()


def load_demo_result(session_id: str) -> Optional[Dict[str, Any]]:
    sess = get_session_factory()()
    try:
        purge_expired_demo_results(sess)
        row = sess.query(DemoResult).filter(DemoResult.session_id == session_id).first()
        return dict(row.payload_json) if row else None
    finally:
        sess.close()
