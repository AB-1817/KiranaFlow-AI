"""Router and response helpers shared by the /v1 modules."""

from __future__ import annotations

import logging
from typing import Dict, Optional

from fastapi import (
    APIRouter,
    Response,
)

from security import (
    AuthContext,
)

logger = logging.getLogger("kiranaflow.v1")


router = APIRouter(prefix="/v1", tags=["Enterprise B2B API v1"])


# ── Helpers ───────────────────────────────────────────────────────────────────
def _rate_headers(auth: AuthContext, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    if auth.rate_limit_rpm is not None:
        headers["X-RateLimit-Limit"] = str(auth.rate_limit_rpm)
    if auth.rate_limit_remaining is not None:
        headers["X-RateLimit-Remaining"] = str(auth.rate_limit_remaining)
    if extra:
        headers.update(extra)
    return headers


def _apply_headers(response: Response, auth: AuthContext) -> None:
    for k, v in _rate_headers(auth).items():
        response.headers[k] = v
