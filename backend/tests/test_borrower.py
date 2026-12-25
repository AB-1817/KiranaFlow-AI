"""Plain reasons, review requests and data retention."""

from __future__ import annotations

import sys
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import api  # noqa: E402
from borrower import GENERIC, explain  # noqa: E402
from db import configure_database, get_session_factory, init_db  # noqa: E402
from models_db import Assessment, ReviewRequest  # noqa: E402
from retention import apply_retention  # noqa: E402
from security import rate_limiter, utcnow  # noqa: E402

ADMIN = {"X-Admin-Token": "kf_admin_dev_token"}


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for name in ("DATABASE_URL", "KIRANAFLOW_ADMIN_TOKEN", "ENVIRONMENT", "ASSESSMENT_RETENTION_DAYS"):
        monkeypatch.delenv(name, raising=False)
    url = f"sqlite:///{(tmp_path / 'borrower.db').as_posix()}"
    configure_database(url)
    init_db(url)
    rate_limiter.reset()
    yield TestClient(api.app)
    rate_limiter.reset()


def _lender(client: TestClient, name: str):
    tenant = client.post(
        "/v1/tenants",
        headers=ADMIN,
        json={"name": name, "business_type": "nbfc", "plan_tier": "growth", "monthly_quota": 50},
    ).json()["id"]
    key = client.post(
        "/v1/keys",
        headers=ADMIN,
        json={"tenant_id": tenant, "name": "k", "environment": "live", "scopes": ["admin"], "rate_limit_rpm": 60},
    ).json()["api_key"]
    return tenant, {"X-API-Key": key}


def _assessment(tenant: str) -> str:
    db = get_session_factory()()
    row = Assessment(
        id=f"kf_asm_{uuid.uuid4().hex[:14]}",
        request_id="r1",
        tenant_id=tenant,
        external_ref_id="shop-42",
        payload_json={"latitude": 21.15},
        created_at=utcnow() - timedelta(days=400),
    )
    db.add(row)
    db.commit()
    made = row.id
    db.close()
    return made


def test_every_reason_reads_as_a_sentence():
    lines = explain(["STALE_EVIDENCE", "STALE_EVIDENCE", "SOMETHING_NEW"])
    assert lines == ["The photos are old. Take new ones.", GENERIC]


def test_review_request_reaches_only_the_right_lender(client: TestClient):
    tenant, lender = _lender(client, "Lender A")
    _, other = _lender(client, "Lender B")
    body = {"assessment_id": _assessment(tenant), "contact": "9999999999", "message": "My shop was closed that day."}
    real = client.post("/v1/review-requests", json=body)
    fake = client.post("/v1/review-requests", json={**body, "assessment_id": "kf_asm_missing"})
    assert real.status_code == fake.status_code == 202 and real.json() == fake.json()

    mine = client.get("/v1/review-requests", headers=lender).json()["requests"]
    assert [r["contact"] for r in mine] == ["9999999999"]
    assert client.get("/v1/review-requests", headers=other).json()["requests"] == []
    resolved = client.post(
        f"/v1/review-requests/{mine[0]['request_id']}/resolve", headers=lender, json={"resolution_notes": "Visited."}
    )
    assert resolved.status_code == 200


def test_old_personal_data_is_removed_when_a_period_is_set(client: TestClient, monkeypatch):
    tenant, _ = _lender(client, "Lender C")
    assessment_id = _assessment(tenant)
    client.post("/v1/review-requests", json={"assessment_id": assessment_id, "contact": "9999999999", "message": "Please check."})
    db = get_session_factory()()
    request = db.query(ReviewRequest).one()
    request.resolved_at = utcnow() - timedelta(days=100)
    db.commit()

    assert apply_retention(db) == {"assessments": 0, "review_contacts": 1}
    monkeypatch.setenv("ASSESSMENT_RETENTION_DAYS", "365")
    assert apply_retention(db)["assessments"] == 1
    row = db.get(Assessment, assessment_id)
    assert row.payload_json == {"purged": True} and row.external_ref_id is None
    db.close()
