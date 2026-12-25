"""Run heavy inference off the event loop with a fixed concurrency limit."""

from __future__ import annotations

import functools
import os
from typing import Any, Callable, Optional

import anyio

_limiter: Optional[anyio.CapacityLimiter] = None


async def run_heavy(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    global _limiter
    if _limiter is None:
        _limiter = anyio.CapacityLimiter(max(1, int(os.getenv("MAX_CONCURRENT_ASSESSMENTS", "2") or 2)))
    return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs), limiter=_limiter)
