"""Phase 3 Verification Suite: Multi-Tenant B2B API Keys, Auth, Quotas, Webhooks & DPDP."""

from __future__ import annotations

import json
import os
import time
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import api  # noqa: E402
from underwriting import paths, pipeline  # noqa: E402
import assessment_service  # noqa: E402
import db as db_mod  # noqa: E402
import gatekeeper  # noqa: E402
import geoutils  # noqa: E402
import models_db  # noqa: E402
import osm_cache  # noqa: E402
import security  # noqa: E402

ADMIN_HEADERS = {"X-Admin-Token": "kf_admin_dev_token"}


@pytest.fixture(autouse=True)
def isolate_b2b_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "kiranaflow_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    db_mod.init_db(db_url)
    security.rate_limiter.reset()

    temp_uploads = tmp_path / "temp_uploads"
    thumbs_dir = temp_uploads / "_report_thumbs"
    temp_uploads.mkdir(parents=True, exist_ok=True)
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(paths, "TEMP_UPLOADS_DIR", temp_uploads)
    monkeypatch.setattr(paths, "REPORT_THUMBS_DIR", thumbs_dir)
    monkeypatch.setattr(osm_cache, "_CACHE_DIR", tmp_path / "osm_cache")
    monkeypatch.setattr(geoutils, "OSMNX_AVAILABLE", False)

    # Fast deterministic mocks for Gatekeeper + Vision + EXIF unless overridden per test
    gatekeeper.set_gatekeeper_test_hooks(
        semantic_fn=lambda _: {
            "store_score": 0.90,
            "top_negative_score": 0.02,
            "store_softmax": 0.96,
            "negative_softmax": 0.04,
        },
        coco_fn=lambda _: [],
    )
    monkeypatch.setattr(
        pipeline,
        "extract_vision_features",
        lambda paths: {
            "shelf_density_index": 0.68,
            "sku_diversity_proxy": 110,
            "inventory_value_proxy": 85000,
            "refill_signal_proxy": "active",
            "freshness_score": 0.86,
            "brand_visibility": 0.78,
            "shelf_layers": 5,
            "promo_presence": 1,
            "total_product_detections": 110,
            "total_products_detected": 110,
            "total_bbox_area": 195000,
            "total_image_area": 921600,
            "overall_shelf_density_index": 0.68,
            "avg_detections_per_image": 36.67,
            "images_analyzed": len(paths),
            "image_count": len(paths),
            "model_path": "best.pt",
            "per_image": [
                {
                    "file": Path(p).name,
                    "detections": 36,
                    "shelf_density": 0.68,
                    "confidence_mean": 0.78,
                    "image_width": 640,
                    "image_height": 480,
                    "class_ids": [0, 1],
                }
                for p in paths
            ],
        },
    )
    monkeypatch.setattr(
        pipeline,
        "audit_image_batch",
        lambda paths, claimed_lat=None, claimed_lon=None, original_filenames=None: {
            "overall_confidence": 0.95,
            "flags": [],
            "hard_fraud_veto": False,
        },
    )
    assessment_service.set_webhook_test_sender(None)
    yield
    assessment_service.set_webhook_test_sender(None)
    gatekeeper.set_gatekeeper_test_hooks(semantic_fn=None, coco_fn=None)
    security.rate_limiter.reset()


def _make_store_img(path: Path, seed: int) -> Path:
    rng = np.random.default_rng(seed)
    arr = rng.integers(30, 225, size=(480, 640, 3), dtype=np.uint8)
    img = Image.fromarray(arr, mode="RGB")
    draw = ImageDraw.Draw(img)
    for row in range(3):
        y = 35 + row * 125
        draw.rectangle([20, y, 620, y + 85], outline=(245, 245, 245), width=3)
        for col in range(5):
            x = 30 + col * 115
            color = tuple(int(c) for c in rng.integers(40, 235, size=3))
            draw.rectangle([x, y + 8, x + 90, y + 75], fill=color, outline=(20, 20, 20), width=2)
    img.save(path, format="JPEG", quality=92)
    return path


def _provision_tenant_and_key(
    client: TestClient,
    *,
    name: str = "Acme Lending",
    quota: int = 100,
    environment: str = "live",
    scopes: List[str] | None = None,
    rpm: int = 60,
) -> tuple[str, Dict[str, Any]]:
    t_resp = client.post(
        "/v1/tenants",
        json={"name": name, "business_type": "nbfc", "plan_tier": "growth", "monthly_quota": quota},
        headers=ADMIN_HEADERS,
    )
    assert t_resp.status_code == 201, t_resp.text
    tenant_id = t_resp.json()["id"]

    payload: Dict[str, Any] = {
        "tenant_id": tenant_id,
        "name": f"{name} {environment} key",
        "environment": environment,
        "rate_limit_rpm": rpm,
    }
    if scopes is not None:
        payload["scopes"] = scopes
    k_resp = client.post("/v1/keys", json=payload, headers=ADMIN_HEADERS)
    assert k_resp.status_code == 201, k_resp.text
    return tenant_id, k_resp.json()


def _photo_files(paths: List[Path]):
    opened = [("store_photos", (p.name, open(p, "rb"), "image/jpeg")) for p in paths]
    return opened


def _close_files(opened):
    for _, tup in opened:
        tup[1].close()


# ── Tests ─────────────────────────────────────────────────────────────────────


def test_key_lifecycle_auth_scopes_and_revocation():
    client = TestClient(api.app)

    # Missing key -> 401
    assert client.get("/v1/assessments").status_code == 401
    # Bad key -> 401
    assert client.get("/v1/assessments", headers={"X-API-Key": "kf_live_invalid123"}).status_code == 401

    tenant_id, key_data = _provision_tenant_and_key(
        client, scopes=["assessments:read"], rpm=60
    )
    raw_key = key_data["api_key"]
    assert raw_key.startswith("kf_live_")

    # Plaintext never stored in DB and never returned by list endpoint
    list_resp = client.get("/v1/keys", headers=ADMIN_HEADERS)
    assert raw_key not in json.dumps(list_resp.json())

    SessionLocal = db_mod.get_session_factory()
    with SessionLocal() as session:
        db_row = session.query(models_db.ApiKey).filter_by(id=key_data["key_id"]).first()
        assert db_row is not None
        assert db_row.key_hash == security.hash_secret(raw_key)
        assert db_row.key_hash != raw_key

    # Bearer token works for assessments:read
    ok_read = client.get("/v1/assessments", headers={"Authorization": f"Bearer {raw_key}"})
    assert ok_read.status_code == 200

    # Missing assessments:write scope -> 403
    no_write = client.post("/v1/assessments", headers={"X-API-Key": raw_key})
    assert no_write.status_code == 403
    assert no_write.json()["detail"]["error"] == "INSUFFICIENT_SCOPE"

    # Revoke key -> subsequent call rejected with 403 KEY_REVOKED
    rev = client.delete(f"/v1/keys/{key_data['key_id']}", headers=ADMIN_HEADERS)
    assert rev.status_code == 200
    after_rev = client.get("/v1/assessments", headers={"X-API-Key": raw_key})
    assert after_rev.status_code == 403
    assert after_rev.json()["detail"]["error"] == "KEY_REVOKED"

    # Expired key check -> 403 KEY_EXPIRED
    _, exp_key = _provision_tenant_and_key(client, name="Expired Co", scopes=["assessments:read"])
    with SessionLocal() as session:
        row = session.query(models_db.ApiKey).filter_by(id=exp_key["key_id"]).first()
        row.expires_at = security.utcnow() - timedelta(minutes=5)
        session.commit()
    exp_resp = client.get("/v1/assessments", headers={"X-API-Key": exp_key["api_key"]})
    assert exp_resp.status_code == 403
    assert exp_resp.json()["detail"]["error"] == "KEY_EXPIRED"


def test_rate_limit_429_and_monthly_quota_402_with_sandbox_isolation(tmp_path: Path):
    client = TestClient(api.app)
    tenant_id, low_rpm_key = _provision_tenant_and_key(
        client, name="Burst Broker", quota=1, rpm=2
    )
    hdr = {"X-API-Key": low_rpm_key["api_key"]}

    r1 = client.get("/v1/assessments", headers=hdr)
    r2 = client.get("/v1/assessments", headers=hdr)
    r3 = client.get("/v1/assessments", headers=hdr)
    assert r1.status_code == 200
    assert r1.headers["X-RateLimit-Limit"] == "2"
    assert r1.headers["X-RateLimit-Remaining"] == "1"
    assert r2.status_code == 200
    assert r2.headers["X-RateLimit-Remaining"] == "0"
    assert r3.status_code == 429
    assert int(r3.headers["Retry-After"]) >= 1

    # Reset limiter to test monthly_quota = 1 enforcement
    security.rate_limiter.reset()
    imgs = [_make_store_img(tmp_path / f"q_{i}.jpg", seed=500 + i) for i in range(3)]
    opened = _photo_files(imgs)
    try:
        a1 = client.post(
            "/v1/assessments",
            files=opened,
            data={"lat": "18.5204", "lon": "73.8567", "external_ref_id": "LOAN-001"},
            headers=hdr,
        )
    finally:
        _close_files(opened)
    assert a1.status_code == 200, a1.text

    # 2nd live request exceeds monthly_quota=1 -> HTTP 402
    opened2 = _photo_files(imgs)
    try:
        a2 = client.post(
            "/v1/assessments",
            files=opened2,
            data={"lat": "18.5204", "lon": "73.8567"},
            headers=hdr,
        )
    finally:
        _close_files(opened2)
    assert a2.status_code == 402
    assert a2.json()["detail"]["error"] == "MONTHLY_QUOTA_EXCEEDED"

    # Sandbox key for the SAME tenant still succeeds and charges 0 billable units
    sb_resp = client.post(
        "/v1/keys",
        json={"tenant_id": tenant_id, "name": "Sandbox Key", "environment": "test", "rate_limit_rpm": 60},
        headers=ADMIN_HEADERS,
    )
    assert sb_resp.status_code == 201
    sb_key = sb_resp.json()["api_key"]
    assert sb_key.startswith("kf_test_")

    sb_imgs = [_make_store_img(tmp_path / f"sb_{i}.jpg", seed=600 + i) for i in range(3)]
    opened_sb = _photo_files(sb_imgs)
    try:
        a_sb = client.post(
            "/v1/assessments",
            files=opened_sb,
            data={"lat": "18.5204", "lon": "73.8567"},
            headers={"X-API-Key": sb_key},
        )
    finally:
        _close_files(opened_sb)
    assert a_sb.status_code == 200
    assert a_sb.json()["is_sandbox"] is True


def test_idempotency_cross_broker_duplicate_fraud_and_sandbox_isolation(tmp_path: Path):
    client = TestClient(api.app)

    # Tenant A: live + sandbox keys
    t_a, key_a = _provision_tenant_and_key(client, name="Broker Alpha", quota=50, rpm=60)
    sb_a = client.post(
        "/v1/keys",
        json={"tenant_id": t_a, "name": "Alpha Sandbox", "environment": "test"},
        headers=ADMIN_HEADERS,
    ).json()["api_key"]

    # Tenant B: independent broker
    t_b, key_b = _provision_tenant_and_key(client, name="Broker Beta", quota=50, rpm=60)

    imgs_live = [_make_store_img(tmp_path / f"dup_{i}.jpg", seed=700 + i) for i in range(3)]
    imgs_sandbox = [_make_store_img(tmp_path / f"sbox_{i}.jpg", seed=800 + i) for i in range(3)]

    # Sandbox submission must NEVER pollute live cross-broker hash DB
    op_sb = _photo_files(imgs_sandbox)
    try:
        sb_run = client.post(
            "/v1/assessments",
            files=op_sb,
            data={"lat": "18.5204", "lon": "73.8567"},
            headers={"X-API-Key": sb_a},
        )
    finally:
        _close_files(op_sb)
    assert sb_run.status_code == 200

    # Broker Beta submits imgs_sandbox as a REAL live submission -> must NOT flag from Alpha's sandbox!
    op_b_clean = _photo_files(imgs_sandbox)
    try:
        beta_clean = client.post(
            "/v1/assessments",
            files=op_b_clean,
            data={"lat": "18.5204", "lon": "73.8567"},
            headers={"X-API-Key": key_b["api_key"]},
        )
    finally:
        _close_files(op_b_clean)
    assert beta_clean.status_code == 200
    assert beta_clean.json()["duplicate_detected"] is False

    # Broker Alpha submits imgs_live twice with Idempotency-Key -> same assessment_id, 1 unit billed
    idem_headers = {"X-API-Key": key_a["api_key"], "Idempotency-Key": "idem-alpha-001"}
    op_a1 = _photo_files(imgs_live)
    try:
        resp1 = client.post(
            "/v1/assessments",
            files=op_a1,
            data={"lat": "18.5204", "lon": "73.8567"},
            headers=idem_headers,
        )
    finally:
        _close_files(op_a1)
    assert resp1.status_code == 200

    op_a2 = _photo_files(imgs_live)
    try:
        resp2 = client.post(
            "/v1/assessments",
            files=op_a2,
            data={"lat": "18.5204", "lon": "73.8567"},
            headers=idem_headers,
        )
    finally:
        _close_files(op_a2)
    assert resp2.status_code == 200
    assert resp2.headers.get("X-Idempotency-Replayed") == "true"
    assert resp2.json()["assessment_id"] == resp1.json()["assessment_id"]

    # Usage confirms only 1 live billable unit consumed
    usage_a = client.get("/v1/usage", headers={"X-API-Key": key_a["api_key"]}).json()
    assert usage_a["used_this_month"] == 1

    # Now Broker Beta tries to reuse Broker Alpha's live photos (Cross-Broker Fraud Check!)
    op_b_fraud = _photo_files(imgs_live)
    try:
        beta_fraud = client.post(
            "/v1/assessments",
            files=op_b_fraud,
            data={"lat": "18.5204", "lon": "73.8567"},
            headers={"X-API-Key": key_b["api_key"]},
        )
    finally:
        _close_files(op_b_fraud)
    assert beta_fraud.status_code == 200
    fj = beta_fraud.json()
    assert fj["duplicate_detected"] is True
    assert fj["decision_status"] == "REJECTED_FRAUD"
    assert fj["recommended_loan_amount"] == 0
    assert "CROSS_BROKER_DUPLICATE_EVIDENCE" in fj["reason_codes"]

    # Verify tenant isolation on GET /v1/assessments/{id}
    cross_get = client.get(
        f"/v1/assessments/{resp1.json()['assessment_id']}",
        headers={"X-API-Key": key_b["api_key"]},
    )
    assert cross_get.status_code == 404


def test_async_webhook_hmac_pdf_override_csv_and_dpdp_ttl(tmp_path: Path):
    client = TestClient(api.app)
    proposal_tenant_id, key_data = _provision_tenant_and_key(
        client,
        name="Async NBFC",
        quota=25,
        scopes=[
            "assessments:write",
            "assessments:read",
            "reports:read",
            "webhooks:write",
            "usage:read",
            "admin",
        ],
    )
    hdr = {"X-API-Key": key_data["api_key"]}

    # Register webhook and capture HMAC secret shown once
    wh_resp = client.post(
        "/v1/webhooks",
        json={"url": "https://los.example.com/kf-hook", "events": ["assessment.completed", "assessment.rejected"]},
        headers=hdr,
    )
    assert wh_resp.status_code == 201
    signing_secret = wh_resp.json()["signing_secret"]
    assert signing_secret.startswith("whsec_")

    deliveries: List[Dict[str, Any]] = []

    def _capture_hook(url: str, *, content: bytes, headers: Dict[str, str], timeout: float = 5.0):
        deliveries.append({"url": url, "content": content, "headers": headers})
        return type("Resp", (), {"status_code": 200})()

    assessment_service.set_webhook_test_sender(_capture_hook)

    # Async assessment (?async=true -> 202 queued -> completed via background worker + webhook fired)
    imgs = [_make_store_img(tmp_path / f"async_{i}.jpg", seed=900 + i) for i in range(3)]
    op = _photo_files(imgs)
    try:
        queued_resp = client.post(
            "/v1/assessments?async=true",
            files=op,
            data={"lat": "18.5204", "lon": "73.8567", "external_ref_id": "LOS-9988"},
            headers=hdr,
        )
    finally:
        _close_files(op)
    assert queued_resp.status_code == 202
    qj = queued_resp.json()
    assert qj["status"] == "queued"
    asm_id = qj["assessment_id"]

    # Poll GET /v1/assessments/{id}
    poll = client.get(f"/v1/assessments/{asm_id}", headers=hdr)
    assert poll.status_code == 200
    pj = poll.json()
    assert pj["status"] == "completed"
    assert pj["external_ref_id"] == "LOS-9988"
    assert pj["recommended_loan_amount"] > 0

    # Verify raw temp upload directory was wiped immediately (DPDP compliance)
    assert not (paths.TEMP_UPLOADS_DIR / f"v1_{asm_id}").exists()

    # Verify HMAC-SHA256 webhook signature
    assert len(deliveries) >= 1
    d0 = deliveries[-1]
    assert d0["url"] == "https://los.example.com/kf-hook"
    sig_hdr = d0["headers"]["X-KiranaFlow-Signature"]
    assert security.verify_webhook_signature(signing_secret, d0["content"], sig_hdr) is True
    assert security.verify_webhook_signature("whsec_wrong", d0["content"], sig_hdr) is False

    # Download lender PDF memo directly from persisted assessment payload
    pdf_resp = client.get(f"/v1/assessments/{asm_id}/report.pdf", headers=hdr)
    assert pdf_resp.status_code == 200
    assert pdf_resp.content.startswith(b"%PDF-")

    # Override assessment decision & inspect immutable audit log + CSV usage export
    proposal = client.post(
        f"/v1/assessments/{asm_id}/override-requests",
        json={"decision_status": "MANUAL_REVIEW", "notes": "Branch manager requested site visit"},
        headers=hdr,
    )
    assert proposal.status_code == 201, proposal.text
    created = client.post(
        "/v1/auth/users",
        headers=ADMIN_HEADERS,
        json={
            "email": "checker@async-nbfc.in",
            "full_name": "Checker One",
            "password": "StrongPassword!123",
            "role": "senior_underwriter",
            "tenant_id": proposal_tenant_id,
        },
    )
    assert created.status_code == 201, created.text
    login = client.post(
        "/v1/auth/login", json={"email": "checker@async-nbfc.in", "password": "StrongPassword!123"}
    )
    ov = client.post(
        f"/v1/override-requests/{proposal.json()['request_id']}/review",
        json={"action": "approve", "review_notes": "Site visit confirmed"},
        headers={"Authorization": f"Bearer {login.json()['access_token']}"},
    )
    assert ov.status_code == 200, ov.text
    assert ov.json()["decision_status"] == "MANUAL_REVIEW"

    logs = client.get("/v1/audit-logs", headers=hdr).json()["audit_logs"]
    actions = {log["action"] for log in logs}
    assert "assessment.completed" in actions
    assert "webhook.delivered" in actions
    assert "assessment.override_approved" in actions

    csv_resp = client.get("/v1/usage?format=csv", headers=hdr)
    assert csv_resp.status_code == 200
    assert "billable_units" in csv_resp.text
    assert asm_id in csv_resp.text

    # Reject non-store on sync /v1/assessments -> 422 persisted cleanly, 0 billable units
    gatekeeper.set_gatekeeper_test_hooks(
        semantic_fn=lambda _: {
            "store_score": 0.01,
            "top_negative_score": 0.92,
            "store_softmax": 0.02,
            "negative_softmax": 0.98,
            "top_negative_code": "NON_STORE_ANIMAL_DETECTED",
        },
        coco_fn=lambda _: [{"class_id": 16, "area_ratio": 0.55, "conf": 0.95}],
    )
    bad_imgs = [_make_store_img(tmp_path / f"dog_{i}.jpg", seed=950 + i) for i in range(3)]
    op_bad = _photo_files(bad_imgs)
    try:
        rej = client.post("/v1/assessments", files=op_bad, headers=hdr)
    finally:
        _close_files(op_bad)
    assert rej.status_code == 422
    assert rej.json()["decision_status"] == "REJECTED_INVALID_EVIDENCE"
    assert rej.json()["recommended_loan_amount"] == 0

    # DPDP TTL purge clears stale temp uploads & aged thumbnails
    stale_dir = paths.TEMP_UPLOADS_DIR / "stale_session_dir"
    stale_dir.mkdir(parents=True, exist_ok=True)
    stale_thumb = paths.REPORT_THUMBS_DIR / "old_thumb.jpg"
    stale_thumb.write_bytes(b"old")
    old_ts = time.time() - 7200
    os.utime(stale_dir, (old_ts, old_ts))
    os.utime(stale_thumb, (old_ts, old_ts))

    purge_resp = client.post("/v1/maintenance/dpdp-purge?ttl_seconds=3600", headers=ADMIN_HEADERS)
    assert purge_resp.status_code == 200
    assert purge_resp.json()["purged_entries"] >= 2
    assert not stale_dir.exists()
    assert not stale_thumb.exists()
