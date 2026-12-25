"""Field records, the held-out test group and the accuracy report."""

from __future__ import annotations

import io
import sys
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

BACKEND_DIR = Path(__file__).resolve().parents[1]
for extra in (BACKEND_DIR, BACKEND_DIR / "scripts"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import accuracy_report as report  # noqa: E402
import api  # noqa: E402
import field_study  # noqa: E402
import retrain_calibrated_model as retrain  # noqa: E402
from db import configure_database, get_session_factory, init_db  # noqa: E402
from models_db import Assessment, FieldRecord, LoanOutcome  # noqa: E402
from security import rate_limiter  # noqa: E402

ADMIN = {"X-Admin-Token": "kf_admin_dev_token"}
FEATURES = {name: 1.0 for name in retrain.FEATURE_NAMES}


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for name in ("DATABASE_URL", "KIRANAFLOW_ADMIN_TOKEN", "ENVIRONMENT", "STORAGE_BUCKET"):
        monkeypatch.delenv(name, raising=False)
    url = f"sqlite:///{(tmp_path / 'field.db').as_posix()}"
    configure_database(url)
    init_db(url)
    rate_limiter.reset()
    monkeypatch.setattr(field_study, "PHOTO_DIR", tmp_path / "field_photos")
    yield TestClient(api.app)
    rate_limiter.reset()


def _lender(client: TestClient):
    tenant = client.post(
        "/v1/tenants",
        headers=ADMIN,
        json={"name": f"L{uuid.uuid4().hex[:6]}", "business_type": "nbfc", "plan_tier": "growth", "monthly_quota": 50},
    ).json()["id"]
    key = client.post(
        "/v1/keys",
        headers=ADMIN,
        json={"tenant_id": tenant, "name": "k", "environment": "live", "scopes": ["admin"], "rate_limit_rpm": 60},
    ).json()["api_key"]
    return tenant, {"X-API-Key": key}


def _assessment(tenant: str, **extra) -> str:
    db = get_session_factory()()
    row = Assessment(
        id=f"kf_asm_{uuid.uuid4().hex[:14]}",
        request_id="r",
        tenant_id=tenant,
        payload_json={
            "loan_sizing": {"monthly_revenue": 80_000, "assumptions": {"store_category": "Balanced"}},
            "model_estimate": {"monthly_revenue": 150_000, "features": FEATURES},
            "geo_features": {"latitude": 21.1, "longitude": 79.0},
        },
        **extra,
    )
    db.add(row)
    db.commit()
    made = row.id
    db.close()
    return made


def _form(assessment_id: str, **changes) -> dict:
    return {
        "assessment_id": assessment_id,
        "store_ref": "shop-1",
        "city": "nagpur",
        "store_size_sqft": "200",
        "verified_monthly_sales": "100000",
        "verification_method": "upi_statement",
        "verification_days": "30",
        "consent_research": "true",
        **changes,
    }


def _photo():
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (90, 120, 40)).save(buf, "JPEG")
    return ("photos", ("p.jpg", buf.getvalue(), "image/jpeg"))


def test_record_needs_consent_and_can_be_withdrawn(client: TestClient):
    tenant, lender = _lender(client)
    _, other = _lender(client)
    assessment_id = _assessment(tenant)
    refused = client.post("/v1/field-records", headers=lender, data=_form(assessment_id, consent_research="false"))
    assert refused.status_code == 400
    assert client.post("/v1/field-records", headers=other, data=_form(assessment_id)).status_code == 404

    made = client.post("/v1/field-records", headers=lender, data=_form(assessment_id), files=[_photo()])
    assert made.status_code == 201, made.text
    record = made.json()
    assert record["photo_count"] == 1 and "holdout" not in record and "formula_revenue" not in record
    assert (field_study.PHOTO_DIR / record["record_id"] / "0.jpg").exists()
    assert client.post("/v1/field-records", headers=lender, data=_form(assessment_id)).status_code == 409

    assert client.delete(f"/v1/field-records/{record['record_id']}", headers=lender).status_code == 200
    assert not (field_study.PHOTO_DIR / record["record_id"]).exists()
    assert client.get("/v1/field-records", headers=lender).json()["records"] == []


def test_holdout_is_stable_and_about_the_stated_share():
    assert field_study.is_holdout("t:Shop-9 ") == field_study.is_holdout("t:shop-9")
    share = sum(field_study.is_holdout(f"t:{i}") for i in range(4000)) / 4000
    assert 0.27 < share < 0.33


def test_held_out_stores_never_reach_training(client: TestClient):
    tenant, _ = _lender(client)
    test_id, train_id = _assessment(tenant), _assessment(tenant)
    # A second visit to the held-out shop, with a repayment outcome but no field record.
    revisit_id = _assessment(tenant, external_ref_id="held")
    db = get_session_factory()()
    for assessment_id, store, held, sales in ((test_id, "held", True, 111.0), (train_id, "open", False, 222.0)):
        db.add(FieldRecord(
            id=uuid.uuid4().hex, tenant_id=tenant, assessment_id=assessment_id, store_ref=store, city="X",
            store_size_sqft=200, store_category="Balanced", verified_monthly_sales=sales,
            verification_method="pos_records", verification_days=30, features_json=FEATURES, holdout=held,
            collected_by="t",
        ))
    for assessment_id in (test_id, revisit_id):
        db.add(LoanOutcome(
            id=uuid.uuid4().hex, tenant_id=tenant, assessment_id=assessment_id, outcome_status="repaid",
            observed_monthly_revenue=999.0,
        ))
    db.commit()
    db.close()
    frame = retrain.export_outcomes_training_dataframe(min_rows=1)
    assert list(frame["observed_monthly_revenue"]) == [222.0]


def _record(index: int, **changes):
    base = dict(
        tenant_id="t", store_ref=f"s{index}", assessment_id=f"a{index}", city="Nagpur", store_size_sqft=200,
        store_category="Balanced", verified_monthly_sales=100.0, formula_revenue=90.0, model_revenue=150.0,
        verification_method="pos_records", holdout=True, created_at=datetime(2026, 1, 1) + timedelta(days=index),
    )
    return SimpleNamespace(**{**base, **changes})


def test_report_uses_only_unseen_verified_stores():
    records = [_record(i) for i in range(50)]
    records += [_record(100, holdout=False), _record(101, verification_method="owner_declared")]
    assert len(report.evaluation_set(records)) == 50
    result = report.errors(report.evaluation_set(records), "formula_revenue")
    assert round(result["average_error"], 2) == 0.10 and result["within_25"] == 1.0 and round(result["bias"], 2) == -0.10
    assert "formula has the lower average error" in report.build_report(records, [])
    assert "off by 10% on average" in report.build_summary(records)


def test_report_says_so_when_there_is_too_little_data():
    text = report.build_report([_record(1)], [])
    assert "Not decided" in text and "(too few)" in text
    assert "No accuracy figure yet" in report.build_summary([])


def test_drift_measure_notices_a_shift():
    base = [float(x) for x in range(100)]
    assert report.psi(base, base) < 0.01
    assert report.psi(base, [x + 80 for x in base]) > 0.25
