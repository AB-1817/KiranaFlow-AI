"""Structured request logs with request ids, and optional error alerts without personal data."""

from __future__ import annotations

from app_config import is_local_env
import collections
import contextvars
import json
import logging
import os
import time
import uuid

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")
logger = logging.getLogger("kiranaflow.request")

_ERROR_WINDOW_SECONDS = 300
_recent: collections.deque = collections.deque(maxlen=10_000)  # (time, is_server_error)


def request_counts() -> tuple[int, int]:
    """Requests and 5xx responses in this process over the last five minutes."""
    cutoff = time.monotonic() - _ERROR_WINDOW_SECONDS
    window = [failed for at, failed in list(_recent) if at >= cutoff]
    return len(window), sum(window)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": self.formatTime(record),
            "level": record.levelname,
            "logger": record.name,
            "request_id": request_id_var.get(),
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry)


def configure_logging() -> None:
    handler = logging.StreamHandler()
    if os.getenv("LOG_FORMAT", "text" if is_local_env() else "json") == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s | %(name)s | %(levelname)s | %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    # RequestIdMiddleware logs requests; uvicorn's access log would repeat them with query strings.
    logging.getLogger("uvicorn.access").disabled = True


def configure_error_alerts() -> bool:
    """Send unhandled errors to Sentry when SENTRY_DSN is set."""
    dsn = os.getenv("SENTRY_DSN", "").strip()
    if not dsn:
        return False
    import sentry_sdk

    sentry_sdk.init(
        dsn=dsn,
        environment=os.getenv("ENVIRONMENT", "development"),
        send_default_pii=False,
        include_local_variables=False,  # locals can hold borrower data
        max_request_body_size="never",
    )
    return True


class RequestIdMiddleware:
    """Attach X-Request-ID and log one line per request (path only, never the query string)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        incoming = dict(scope.get("headers") or []).get(b"x-request-id", b"").decode("latin-1")
        rid = incoming if incoming and len(incoming) <= 64 and incoming.replace("-", "").isalnum() else uuid.uuid4().hex
        token = request_id_var.set(rid)
        started = time.perf_counter()
        status = 500

        async def send_with_id(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message.setdefault("headers", [])
                message["headers"].append((b"x-request-id", rid.encode("latin-1")))
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            elapsed = round((time.perf_counter() - started) * 1000, 1)
            logger.info(f"{scope['method']} {scope['path']} {status} {elapsed}ms")
            if not scope["path"].startswith(("/health", "/ops")):
                _recent.append((time.monotonic(), status >= 500))
            request_id_var.reset(token)
