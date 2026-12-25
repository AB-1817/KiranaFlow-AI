"""Forged reports, approval bypass, oversized uploads, rate limits, CORS and tenant privacy."""

from __future__ import annotations

import io
import sys
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import api  # noqa: E402
from underwriting import pipeline  # noqa: E402
import calibration  # noqa: E402
import demo  # noqa: E402
from db import configure_database, init_db  # noqa: E402
from security import rate_limiter  # noqa: E402

ADMIN = {"X-Admin-Token": "kf_admin_dev_token"}
PASSWORD = "StrongPassword!123"


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("KIRANAFLOW_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    url = f"sqlite:///{(tmp_path / 'security.db').as_posix()}"
    configure_database(url)
    init_db(url)
    rate_limiter.reset()
    yield TestClient(api.app)
    rate_limiter.reset()


def _tenant(client: TestClient, name: str) -> str:
    resp = client.post(
        "/v1/tenants",
        headers=ADMIN,
        json={"name": name, "business_type": "nbfc", "plan_tier": "growth", "monthly_quota": 50},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _jpeg(size=(64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (120, 90, 40)).save(buf, "JPEG")
    return buf.getvalue()


def test_report_uses_only_the_server_copy(client: TestClient):
    forged = {"session_id": uuid.uuid4().hex, "recommended_loan_amount": 9_999_999, "decision_status": "AUTO_APPROVE"}
    assert client.post("/generate_report", json=forged).status_code == 404

    real_id = uuid.uuid4().hex
    demo.save_demo_result(real_id, {"session_id": real_id, "recommended_loan_amount": 1000})
    stored = demo.load_demo_result(real_id)
    assert stored is not None and stored["recommended_loan_amount"] == 1000


def test_direct_override_is_gone_and_api_keys_cannot_approve(client: TestClient):
    tenant_id = _tenant(client, "Approvals Co")
    key = client.post(
        "/v1/keys",
        headers=ADMIN,
        json={"tenant_id": tenant_id, "name": "k", "environment": "live", "scopes": ["admin"], "rate_limit_rpm": 60},
    ).json()["api_key"]
    hdr = {"X-API-Key": key}

    direct = client.post(
        "/v1/assessments/kf_asm_x/override", headers=hdr, json={"decision_status": "AUTO_APPROVE", "notes": "bypass"}
    )
    assert direct.status_code in (404, 405)

    review = client.post(
        "/v1/override-requests/kf_ovr_x/review", headers=hdr, json={"action": "approve", "review_notes": "by key"}
    )
    assert review.status_code == 403
    assert review.json()["detail"]["error"] == "OPERATOR_LOGIN_REQUIRED"

    user = {"email": "puppet@x.in", "full_name": "Puppet", "password": PASSWORD, "role": "senior_underwriter"}
    assert client.post("/v1/auth/users", headers=hdr, json=user).status_code == 403


def test_repeated_logins_are_throttled(client: TestClient):
    body = {"email": "nobody@x.in", "password": "wrong-password"}
    codes = [client.post("/v1/auth/login", json=body).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]


def test_demo_endpoints_are_rate_limited_per_ip(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DEMO_RATE_LIMIT_PER_MINUTE", "2")
    files = {"file": ("s.pdf", b"%PDF-1.4 not really", "application/pdf")}
    codes = [client.post("/bank/parse", files=files).status_code for _ in range(3)]
    assert codes[:2] == [200, 200] and codes[2] == 429


def test_forwarded_header_ignored_unless_a_proxy_is_configured(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DEMO_RATE_LIMIT_PER_MINUTE", "1")
    files = {"file": ("s.pdf", b"%PDF-1.4 x", "application/pdf")}
    first = client.post("/bank/parse", files=files, headers={"X-Forwarded-For": "1.1.1.1"})
    second = client.post("/bank/parse", files=files, headers={"X-Forwarded-For": "2.2.2.2"})
    assert (first.status_code, second.status_code) == (200, 429)


def test_oversized_uploads_are_refused(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MAX_IMAGE_MB", "1")
    big = {"file": ("big.jpg", _jpeg() + b"0" * (2 * 1024 * 1024), "image/jpeg")}
    assert client.post("/vision/analyze", files=big).status_code == 413

    monkeypatch.setenv("MAX_IMAGE_MEGAPIXELS", "1")
    wide = {"file": ("wide.jpg", _jpeg((1500, 1500)), "image/jpeg")}
    assert client.post("/vision/analyze", files=wide).status_code == 413

    monkeypatch.setenv("MAX_REQUEST_MB", "1")
    assert client.post("/vision/analyze", files=big).status_code == 413


def test_long_pdf_is_refused(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from pypdf import PdfWriter

    monkeypatch.setenv("MAX_PDF_PAGES", "2")
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    resp = client.post("/bank/parse", files={"file": ("s.pdf", buf.getvalue(), "application/pdf")})
    assert resp.status_code == 413


def test_cors_does_not_allow_every_origin(client: TestClient):
    preflight = {"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"}
    resp = client.options("/predict", headers=preflight)
    assert resp.headers.get("access-control-allow-origin") not in ("*", "https://evil.example")
    ok = client.options("/predict", headers={**preflight, "Origin": "http://localhost:3000"})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:3000"


def test_calibration_never_uses_other_tenants_outcomes(client: TestClient):
    from db import get_session_factory
    from models_db import Assessment, LoanOutcome

    lender = _tenant(client, "Has Data")
    newcomer = _tenant(client, "No Data")
    db = get_session_factory()()
    try:
        for i in range(6):
            db.add(Assessment(id=f"a{i}", request_id=f"r{i}", tenant_id=lender, monthly_revenue=1000))
            db.flush()
            db.add(
                LoanOutcome(
                    id=f"o{i}", tenant_id=lender, assessment_id=f"a{i}",
                    outcome_status="DEFAULT_NPA", repayment_ratio=0.0, is_sandbox=False,
                )
            )
        db.commit()
        metrics = calibration.compute_empirical_calibration(db, tenant_id=newcomer)
    finally:
        db.close()
    assert metrics["sample_count"] == 0 and metrics["npa_rate"] is None


def test_pilot_mode_never_auto_approves(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    import gatekeeper
    import numpy as np

    monkeypatch.delenv("PILOT_MODE", raising=False)
    vision = {
        "total_product_detections": 90, "shelf_density_index": 0.5, "inventory_value_proxy": 90_000,
        "sku_diversity_proxy": 45, "refill_signal_proxy": "normal", "images_analyzed": 3, "per_image": [],
        "total_products_detected": 90, "total_bbox_area": 1000, "total_image_area": 921600,
        "overall_shelf_density_index": 0.5, "avg_detections_per_image": 30.0, "image_count": 3,
    }
    monkeypatch.setattr(pipeline, "extract_vision_features", lambda paths: dict(vision))
    monkeypatch.setattr(pipeline, "audit_image_batch", lambda *a, **k: {"flags": [], "overall_confidence": 1.0})
    monkeypatch.setattr(pipeline, "precheck_batch_integrity", lambda paths: {"passed": True})
    monkeypatch.setattr(pipeline, "validate_store_batch", lambda *a, **k: {"passed": True})
    photos = []
    for i in range(3):
        buf = io.BytesIO()
        Image.fromarray(np.random.default_rng(i).integers(0, 255, (480, 640, 3), dtype=np.uint8)).save(buf, "JPEG")
        photos.append(("store_photos", (f"s{i}.jpg", buf.getvalue(), "image/jpeg")))
    body = client.post("/predict", files=photos, data={"lat": "18.5204", "lon": "73.8567"}).json()
    assert body["decision_status"] != "AUTO_APPROVE" and body["review_route"] != "Auto Approved"
    assert body["recommended_action"] in ("AUTO_APPROVE", "MANUAL_REVIEW")
    assert body["estimate_label"] == "Unvalidated estimate"
    assert body["loan_sizing"]["assumptions"]["stock_value"] == 90_000
    assert body["model_estimate"]["used_for_loan"] is False
    assert len(body["model_estimate"]["features"]) == 14
