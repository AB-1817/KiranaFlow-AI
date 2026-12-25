"""Numbers an alert check needs: queue backlog, failed jobs, server errors and memory."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from models_db import AsyncJob
from observability import request_counts
from security import _ensure_utc, utcnow


def _memory_mb() -> Optional[int]:
    """Resident memory of this process (Linux only)."""
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


def snapshot(db: Session) -> Dict[str, Any]:
    now = utcnow()
    queued = db.query(AsyncJob).filter(AsyncJob.status == "queued")
    oldest = queued.order_by(AsyncJob.created_at.asc()).first()
    failed = (
        db.query(AsyncJob)
        .filter(AsyncJob.status == "dead_letter", AsyncJob.updated_at >= now - timedelta(hours=1))
        .count()
    )
    requests, errors = request_counts()
    return {
        "queued_jobs": queued.count(),
        "oldest_queued_seconds": int((now - _ensure_utc(oldest.created_at)).total_seconds()) if oldest else 0,
        "failed_jobs_last_hour": failed,
        "recent_requests": requests,
        "recent_server_errors": errors,
        "memory_mb": _memory_mb(),
    }
