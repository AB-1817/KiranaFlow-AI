"""Phase 7 & 8 Verification Suite: Enterprise Hardening, Bank PDF Forensics, DPDP Privacy, SSRF, RBAC & Maker-Checker."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from pypdf import PdfWriter
from sqlalchemy import create_engine, inspect

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import api  # noqa: E402
from underwriting import paths, pipeline  # noqa: E402
import assessment_service  # noqa: E402
import bank_parser  # noqa: E402
import db as db_mod  # noqa: E402
import gatekeeper  # noqa: E402
import geoutils  # noqa: E402
import models_db  # noqa: E402
import osm_cache  # noqa: E402
import privacy  # noqa: E402
import security  # noqa: E402

ADMIN_HEADERS = {"X-Admin-Token": "kf_admin_dev_token"}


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


def _make_pdf_with_text(path: Path, lines: List[str], *, producer: str = "BankCore Engine") -> Path:
    """Create a real text-bearing PDF via reportlab (with controllable Producer metadata)."""
    from reportlab.pdfgen import canvas

    raw_path = path.with_suffix(".raw.pdf")
    c = canvas.Canvas(str(raw_path))
    y = 780
    for ln in lines:
        c.drawString(40, y, ln)
        y -= 18
    c.save()

    writer = PdfWriter(clone_from=str(raw_path))
    writer.add_metadata({"/Producer": producer, "/Creator": producer})
    with open(path, "wb") as f:
        writer.write(f)
    raw_path.unlink(missing_ok=True)
    return path


def _mock_vision_payload(paths: List[str]) -> Dict[str, Any]:
    return {
        "shelf_density_index": 0.68,
        "sku_diversity_proxy": 110,
        "inventory_value_proxy": 85000,
        "refill_signal_proxy": "Healthy Turnover",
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
        "model_path": "best.onnx",
        "calibration_note": "uncalibrated_unit_proxy_120_inr",
        "category_value_breakdown": {},
        "per_image": [
            {
                "file": Path(p).name,
                "detections": 36,
                "shelf_density": 0.68,
                "confidence_mean": 0.78,
                "image_width": 640,
                "image_height": 480,
                "class_ids": [0],
            }
            for p in paths
        ],
    }


@pytest.fixture
def enterprise_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "kiranaflow_enterprise.db"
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

    gatekeeper.set_gatekeeper_test_hooks(
        semantic_fn=lambda _: {
            "store_score": 0.90,
            "top_negative_score": 0.02,
            "store_softmax": 0.96,
            "negative_softmax": 0.04,
        },
        coco_fn=lambda _: [],
    )
    monkeypatch.setattr(pipeline, "extract_vision_features", _mock_vision_payload)
    monkeypatch.setattr(
        pipeline,
        "audit_image_batch",
        lambda paths, claimed_lat=None, claimed_lon=None, original_filenames=None, live_capture=False: {
            "overall_confidence": 0.95,
            "flags": [],
            "hard_fraud_veto": False,
        },
    )
    assessment_service.set_webhook_test_sender(None)
    yield db_url
    assessment_service.set_webhook_test_sender(None)
    gatekeeper.set_gatekeeper_test_hooks(semantic_fn=None, coco_fn=None)
    security.rate_limiter.reset()


def _create_tenant_and_key(client: TestClient, name: str, rpm: int = 60):
    t_resp = client.post(
        "/v1/tenants",
        headers=ADMIN_HEADERS,
        json={"name": name, "business_type": "nbfc", "plan_tier": "enterprise", "monthly_quota": 500},
    )
    assert t_resp.status_code == 201, t_resp.text
    tid = t_resp.json()["id"]
    k_resp = client.post(
        "/v1/keys",
        headers=ADMIN_HEADERS,
        json={"tenant_id": tid, "name": f"{name} key", "environment": "live", "rate_limit_rpm": rpm},
    )
    assert k_resp.status_code == 201, k_resp.text
    return tid, k_resp.json()["api_key"]


# ── 1. Alembic 0003 Enterprise Schema Migration ──────────────────────────────

def test_alembic_0003_migration_creates_enterprise_tables(tmp_path: Path):
    db_file = tmp_path / "mig_0003.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    env = dict(os.environ, DATABASE_URL=db_url)
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0
    engine = create_engine(db_url)
    try:
        insp = inspect(engine)
        tables = set(insp.get_table_names())
        assert {
            "operator_users",
            "decision_approval_requests",
            "rate_limit_events",
            "async_jobs",
        }.issubset(tables)
        asm_cols = {c["name"] for c in insp.get_columns("assessments")}
        assert {"consent_id", "consent_granted", "media_erased_at"}.issubset(asm_cols)
    finally:
        engine.dispose()


# ── 2. Bank PDF Tamper Forensics & Balance Continuity ────────────────────────

def test_bank_pdf_forensics_tamper_and_balance_continuity_vetos(enterprise_env, tmp_path: Path):
    forged_pdf = _make_pdf_with_text(
        tmp_path / "forged_canva.pdf",
        [
            "01/12/2026 CR BY UPI merchant@okaxis 15000.00 50000.00",
            "02/12/2026 CR BY UPI shop@ybl 12000.00 62000.00",
            "03/12/2026 DR TO SUPPLIER 5000.00 57000.00",
        ],
        producer="Canva PDF Export",
    )
    parsed_forged = bank_parser.parse_bank_statement_pdf(str(forged_pdf))
    assert parsed_forged["tamper_suspected"] is True
    assert parsed_forged["upi_vpa_handles_detected"] == 2
    assert parsed_forged["balance_continuity_ok"] is True
    assert any("SUSPICIOUS_PDF_PRODUCER" in s for s in parsed_forged["tamper_signals"])

    # Also verify broken running-balance continuity triggers mismatch signal
    broken_bal_pdf = _make_pdf_with_text(
        tmp_path / "broken_balance.pdf",
        [
            "01/12/2026 CR BY UPI 10000.00 50000.00",
            "02/12/2026 CR BY UPI 10000.00 95000.00",  # should be 60000
            "03/12/2026 DR BY UPI 2000.00 120000.00",  # should be 93000
        ],
        producer="HDFC Core Statement Engine",
    )
    parsed_broken = bank_parser.parse_bank_statement_pdf(str(broken_bal_pdf))
    assert parsed_broken["balance_continuity_ok"] is False
    assert parsed_broken["tamper_suspected"] is True

    # End-to-end API hard veto on forged Canva bank PDF
    client = TestClient(api.app)
    _, key = _create_tenant_and_key(client, "Forensic Bank NBFC")
    imgs = [_make_store_img(tmp_path / f"bank_s_{i}.jpg", seed=30 + i) for i in range(3)]
    files = [("store_photos", (p.name, p.read_bytes(), "image/jpeg")) for p in imgs]
    files.append(("bank_statement", ("forged.pdf", forged_pdf.read_bytes(), "application/pdf")))

    resp = client.post(
        "/v1/assessments",
        headers={"X-API-Key": key},
        files=files,
        data={"lat": "18.5204", "lon": "73.8567"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["decision_status"] == "REJECTED_FRAUD"
    assert body["recommended_loan_amount"] == 0
    assert "BANK_STATEMENT_TAMPER_SUSPECTED" in body["reason_codes"]
    assert body["data_provenance"]["bank_tamper_suspected"] is True


# ── 3. DPDP Auto Face Blurring, Consent Enforcement & Erasure ────────────────

def test_dpdp_face_blur_consent_and_erasure_lifecycle(enterprise_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Verify real Haar face blurring against bundled Ultralytics portrait asset
    import ultralytics

    zidane_path = Path(ultralytics.__file__).parent / "assets" / "zidane.jpg"
    assert zidane_path.exists()
    with Image.open(zidane_path) as im:
        blurred, faces_blurred = privacy.blur_faces_in_pil_image(im)
        assert faces_blurred >= 1
        assert np.any(np.array(blurred) != np.array(im.convert("RGB")))

    client = TestClient(api.app)
    _, key = _create_tenant_and_key(client, "DPDP Compliant Lender")
    imgs = [_make_store_img(tmp_path / f"dpdp_s_{i}.jpg", seed=50 + i) for i in range(3)]

    # Strict consent mode blocks consent_granted=false
    monkeypatch.setenv("REQUIRE_DPDP_CONSENT", "1")
    files = [("store_photos", (p.name, p.read_bytes(), "image/jpeg")) for p in imgs]
    bad_consent = client.post(
        "/v1/assessments",
        headers={"X-API-Key": key},
        files=files,
        data={"lat": "18.5204", "lon": "73.8567", "consent_granted": "false"},
    )
    assert bad_consent.status_code == 400
    assert bad_consent.json()["detail"]["error"] == "DPDP_CONSENT_REQUIRED"

    # Explicit consent + retain_media=true writes thumbnail, then DELETE /media erases it
    files_ok = [("store_photos", (p.name, p.read_bytes(), "image/jpeg")) for p in imgs]
    ok_resp = client.post(
        "/v1/assessments",
        headers={"X-API-Key": key},
        files=files_ok,
        data={"lat": "18.5204", "lon": "73.8567", "retain_media": "true", "consent_granted": "true", "consent_id": "dpdp_rcpt_99"},
    )
    assert ok_resp.status_code == 200, ok_resp.text
    asm_id = ok_resp.json()["assessment_id"]
    assert ok_resp.json()["consent_id"] == "dpdp_rcpt_99"
    thumb_path = paths.REPORT_THUMBS_DIR / f"{asm_id}.jpg"
    assert thumb_path.exists()

    del_resp = client.delete(
        f"/v1/assessments/{asm_id}/media?purge_fingerprints=true",
        headers={"X-API-Key": key},
    )
    assert del_resp.status_code == 200
    assert del_resp.json()["thumb_deleted"] is True
    assert del_resp.json()["fingerprints_removed"] == 3
    assert not thumb_path.exists()

    fetched = client.get(f"/v1/assessments/{asm_id}", headers={"X-API-Key": key})
    assert fetched.status_code == 200
    assert fetched.json()["media_erased_at"] is not None


# ── 4. Webhook SSRF Guard & Durable Retry Job Recovery ───────────────────────

def test_webhook_ssrf_block_and_durable_retry_recovery(enterprise_env, tmp_path: Path):
    client = TestClient(api.app)
    _, key = _create_tenant_and_key(client, "SSRF Guarded Lender")

    # Blocked SSRF targets
    for bad_url in (
        "http://127.0.0.1:8080/hook",
        "http://169.254.169.254/latest/meta-data",
        "http://localhost:9000/internal",
        "http://10.0.0.12/admin",
    ):
        r = client.post(
            "/v1/webhooks",
            headers={"X-API-Key": key},
            json={"url": bad_url, "events": ["assessment.completed"]},
        )
        assert r.status_code == 400, f"Expected SSRF block for {bad_url}"
        assert r.json()["detail"]["error"] == "INVALID_WEBHOOK_URL"

    # Register valid external webhook & simulate temporary 500 failure -> queued retry -> recovery
    reg = client.post(
        "/v1/webhooks",
        headers={"X-API-Key": key},
        json={"url": "https://los.example.com/webhooks/kf", "events": ["assessment.completed"]},
    )
    assert reg.status_code == 201

    attempt_state = {"fail": True, "delivered_urls": []}

    class _DummyResp:
        def __init__(self, code: int):
            self.status_code = code

    def _mock_sender(url, *, content, headers, timeout=5.0):
        attempt_state["delivered_urls"].append((url, attempt_state["fail"]))
        return _DummyResp(500 if attempt_state["fail"] else 200)

    assessment_service.set_webhook_test_sender(_mock_sender)

    imgs = [_make_store_img(tmp_path / f"wh_s_{i}.jpg", seed=75 + i) for i in range(3)]
    files = [("store_photos", (p.name, p.read_bytes(), "image/jpeg")) for p in imgs]
    resp = client.post(
        "/v1/assessments",
        headers={"X-API-Key": key},
        files=files,
        data={"lat": "18.5204", "lon": "73.8567"},
    )
    assert resp.status_code == 200

    # Make queued retry immediately due and flip endpoint healthy
    sess = db_mod.get_session_factory()()
    try:
        jobs = sess.query(models_db.AsyncJob).filter(models_db.AsyncJob.job_type == "webhook_retry").all()
        assert len(jobs) == 1
        assert jobs[0].status == "queued"
        jobs[0].run_after = security.utcnow() - timedelta(seconds=1)
        sess.add(jobs[0])
        sess.commit()
    finally:
        sess.close()

    attempt_state["fail"] = False
    proc_resp = client.post("/v1/jobs/process", headers=ADMIN_HEADERS)
    assert proc_resp.status_code == 200
    assert proc_resp.json()["succeeded"] == 1

    jobs_after = client.get("/v1/jobs?status=completed", headers=ADMIN_HEADERS)
    assert jobs_after.status_code == 200
    assert any(j["job_type"] == "webhook_retry" for j in jobs_after.json()["jobs"])


# ── 5. RBAC JWT Auth, Maker-Checker Separation & DB-Backed Rate Limit ────────

def test_rbac_jwt_maker_checker_separation_and_persistent_rate_limit(enterprise_env, tmp_path: Path):
    client = TestClient(api.app)
    tid, rpm_key = _create_tenant_and_key(client, "Maker Checker Bank", rpm=2)

    # DB-backed sliding-window persistence survives clearing process-local memory buckets
    imgs = [_make_store_img(tmp_path / f"rl_s_{i}.jpg", seed=110 + i) for i in range(3)]
    assert client.get("/v1/assessments", headers={"X-API-Key": rpm_key}).status_code == 200
    assert client.get("/v1/assessments", headers={"X-API-Key": rpm_key}).status_code == 200
    security.rate_limiter._buckets.clear()  # Simulate multi-worker routing to fresh worker
    rl_3 = client.get("/v1/assessments", headers={"X-API-Key": rpm_key})
    assert rl_3.status_code == 429
    assert rl_3.json()["detail"]["error"] == "RATE_LIMIT_EXCEEDED"

    # Provision RBAC operator users
    users_spec = [
        ("viewer@bank.in", "Read Viewer", "viewer"),
        ("analyst@bank.in", "Credit Analyst", "credit_analyst"),
        ("checker1@bank.in", "Senior Underwriter 1", "senior_underwriter"),
        ("checker2@bank.in", "Senior Underwriter 2", "senior_underwriter"),
    ]
    tokens: Dict[str, str] = {}
    for email, name, role in users_spec:
        cu = client.post(
            "/v1/auth/users",
            headers=ADMIN_HEADERS,
            json={"email": email, "full_name": name, "password": "StrongPassword!123", "role": role, "tenant_id": tid},
        )
        assert cu.status_code == 201, cu.text
        lg = client.post("/v1/auth/login", json={"email": email, "password": "StrongPassword!123"})
        assert lg.status_code == 200
        tokens[email] = lg.json()["access_token"]

    # Tampered JWT -> 401
    assert client.get("/v1/auth/me", headers={"Authorization": f"Bearer {tokens['analyst@bank.in']}tamper"}).status_code == 401

    # Credit Analyst creates an assessment
    files = [("store_photos", (p.name, p.read_bytes(), "image/jpeg")) for p in imgs]
    asm_resp = client.post(
        "/v1/assessments",
        headers={"Authorization": f"Bearer {tokens['analyst@bank.in']}"},
        files=files,
        data={
            "lat": "18.5204",
            "lon": "73.8567",
            "capture_token": client.post("/capture-token").json()["capture_token"],
        },
    )
    assert asm_resp.status_code == 200
    assert asm_resp.json()["site_visit"]["verified"] is True, asm_resp.json()["site_visit"]
    asm_id = asm_resp.json()["assessment_id"]

    # Viewer cannot propose override -> 403
    v_prop = client.post(
        f"/v1/assessments/{asm_id}/override-requests",
        headers={"Authorization": f"Bearer {tokens['viewer@bank.in']}"},
        json={"decision_status": "AUTO_APPROVE", "notes": "Viewer trying override"},
    )
    assert v_prop.status_code == 403

    # Underwriter 1 proposes override (Maker) and attempts to self-approve (Checker) -> 403 SELF_APPROVAL_FORBIDDEN
    m_prop = client.post(
        f"/v1/assessments/{asm_id}/override-requests",
        headers={"Authorization": f"Bearer {tokens['checker1@bank.in']}"},
        json={"decision_status": "AUTO_APPROVE", "notes": "Site visit confirmed turnover"},
    )
    assert m_prop.status_code == 201
    req_id = m_prop.json()["request_id"]

    self_rev = client.post(
        f"/v1/override-requests/{req_id}/review",
        headers={"Authorization": f"Bearer {tokens['checker1@bank.in']}"},
        json={"action": "approve", "review_notes": "Trying self-approval"},
    )
    assert self_rev.status_code == 403
    assert self_rev.json()["detail"]["error"] == "SELF_APPROVAL_FORBIDDEN"

    # Underwriter 2 cleanly approves Maker proposal -> updates assessment!
    good_rev = client.post(
        f"/v1/override-requests/{req_id}/review",
        headers={"Authorization": f"Bearer {tokens['checker2@bank.in']}"},
        json={
            "action": "approve",
            "review_notes": "Dual-verified physical shop ledger",
            "checklist": ["sign_matches_applicant", "stock_looks_real", "photos_show_one_shop"],
        },
    )
    assert good_rev.status_code == 200
    assert good_rev.json()["status"] == "approved"
    assert good_rev.json()["decision_status"] == "AUTO_APPROVE"

    # Verify assessment persisted new status
    asm_after = client.get(
        f"/v1/assessments/{asm_id}",
        headers={"Authorization": f"Bearer {tokens['viewer@bank.in']}"},
    )
    assert asm_after.status_code == 200
    assert asm_after.json()["decision_status"] == "AUTO_APPROVE"
