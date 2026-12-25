"""Alert thresholds and the status feed they read."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
for extra in (BACKEND_DIR, BACKEND_DIR / "scripts"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import api  # noqa: E402
import check_alerts  # noqa: E402
from db import configure_database, resolve_database_url, init_db  # noqa: E402

HEALTHY = {
    "queued_jobs": 0,
    "oldest_queued_seconds": 0,
    "failed_jobs_last_hour": 0,
    "recent_requests": 100,
    "recent_server_errors": 0,
    "memory_mb": 900,
}


def test_status_needs_a_token_and_returns_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for name in ("DATABASE_URL", "KIRANAFLOW_ADMIN_TOKEN", "ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)
    url = f"sqlite:///{(tmp_path / 'ops.db').as_posix()}"
    configure_database(url)
    init_db(url)
    monkeypatch.setenv("MONITOR_TOKEN", "watcher")
    client = TestClient(api.app)
    assert client.get("/ops/status").status_code == 401
    assert client.get("/ops/status", headers={"X-Monitor-Token": "wrong"}).status_code == 401
    body = client.get("/ops/status", headers={"X-Monitor-Token": "watcher"}).json()
    assert body["queued_jobs"] == 0 and body["failed_jobs_last_hour"] == 0
    # The monitor token opens nothing else.
    assert client.get("/v1/tenants", headers={"X-Admin-Token": "watcher"}).status_code in (401, 403)


def test_each_failure_raises_its_own_alert():
    assert check_alerts.problems(200, HEALTHY) == []
    assert check_alerts.problems(503, None)[0].startswith("[uptime]")
    for change, tag in (
        ({"recent_server_errors": 20}, "[errors]"),
        ({"queued_jobs": 50}, "[queue]"),
        ({"failed_jobs_last_hour": 1}, "[queue]"),
        ({"memory_mb": 1900}, "[memory]"),
    ):
        found = check_alerts.problems(200, {**HEALTHY, **change})
        assert len(found) == 1 and found[0].startswith(tag), (change, found)


def test_inference_threads_follow_the_container_cpu_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """One thread per host core inside a 1 CPU container made an assessment about 12 times slower."""
    from onnx_yolo import cpu_limit

    monkeypatch.delenv("ORT_NUM_THREADS", raising=False)
    cpu_max = tmp_path / "cpu.max"
    for contents, expected in (("100000 100000", 1), ("250000 100000", 2), ("50000 100000", 1), ("max 100000", 0)):
        cpu_max.write_text(contents)
        assert cpu_limit(cpu_max) == expected, contents
    assert cpu_limit(tmp_path / "missing") == 0
    monkeypatch.setenv("ORT_NUM_THREADS", "4")
    assert cpu_limit(cpu_max) == 4


@pytest.mark.parametrize("given", ["postgres://u:p@h/d", "postgresql://u:p@h/d", "postgresql+psycopg2://u:p@h/d"])
def test_hosted_postgres_addresses_use_the_installed_driver(given: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATABASE_URL", given)
    assert resolve_database_url() == "postgresql+psycopg2://u:p@h/d"
