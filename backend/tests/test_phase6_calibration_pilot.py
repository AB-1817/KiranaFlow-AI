"""Phase 6 Verification Suite: Empirical Repayment Calibration, Multi-Class Valuation & Retraining Gate."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import joblib
import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from sqlalchemy import create_engine, inspect

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import api  # noqa: E402
from underwriting import paths, pipeline  # noqa: E402
import calibration  # noqa: E402
import db as db_mod  # noqa: E402
import gatekeeper  # noqa: E402
import geoutils  # noqa: E402
import osm_cache  # noqa: E402
import security  # noqa: E402
import vision  # noqa: E402
from scripts import retrain_calibrated_model as trainer  # noqa: E402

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
        "category_value_breakdown": {
            "general_fmcg_retail_unit": {
                "class_id": 0,
                "count": 110,
                "unit_price_band_inr": [80, 180],
                "unit_price_mid_inr": 120,
                "estimated_value_inr": 13200,
            }
        },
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
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "kiranaflow_phase6.db"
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
        lambda paths, claimed_lat=None, claimed_lon=None, original_filenames=None: {
            "overall_confidence": 0.95,
            "flags": [],
            "hard_fraud_veto": False,
        },
    )
    yield db_url
    gatekeeper.set_gatekeeper_test_hooks(semantic_fn=None, coco_fn=None)
    security.rate_limiter.reset()


def _create_tenant_and_key(client: TestClient, name: str, env: str = "live"):
    t_resp = client.post(
        "/v1/tenants",
        headers=ADMIN_HEADERS,
        json={"name": name, "business_type": "nbfc", "plan_tier": "growth", "monthly_quota": 500},
    )
    assert t_resp.status_code == 201
    tenant_id = t_resp.json()["id"]
    k_resp = client.post(
        "/v1/keys",
        headers=ADMIN_HEADERS,
        json={"tenant_id": tenant_id, "name": f"{name} {env}", "environment": env},
    )
    assert k_resp.status_code == 201
    return tenant_id, k_resp.json()["api_key"]


def _upload_assessment(client: TestClient, api_key: str, imgs: List[Path], ref_id: str) -> Dict[str, Any]:
    files = [("store_photos", (p.name, p.read_bytes(), "image/jpeg")) for p in imgs]
    resp = client.post(
        "/v1/assessments",
        headers={"X-API-Key": api_key},
        files=files,
        data={"lat": "18.5204", "lon": "73.8567", "external_ref_id": ref_id},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


# ── 1. Alembic 0002 Migration Test ────────────────────────────────────────────

def test_alembic_upgrade_creates_loan_outcomes_table(tmp_path: Path):
    db_file = tmp_path / "alembic_mig.db"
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
        tables = set(inspect(engine).get_table_names())
        assert {"tenants", "api_keys", "assessments", "loan_outcomes", "audit_logs"}.issubset(tables)
    finally:
        engine.dispose()


# ── 2. Empirical Repayment Feedback & Confidence Calibration Tests ────────────

def test_outcomes_feedback_unlocks_empirical_calibration_at_five_live_samples(isolated_env, tmp_path: Path):
    client = TestClient(api.app)
    _, live_key = _create_tenant_and_key(client, "Phase6 Lender A", "live")
    _, sandbox_key = _create_tenant_and_key(client, "Phase6 Lender A Sandbox", "test")
    _, other_key = _create_tenant_and_key(client, "Phase6 Lender B", "live")

    imgs = [_make_store_img(tmp_path / f"cal_store_base_{i}.jpg", seed=900 + i) for i in range(3)]
    baseline = _upload_assessment(client, live_key, imgs, "KIR-CAL-0")
    assert baseline["decision_status"] != "REJECTED_FRAUD"
    baseline_conf = float(baseline["confidence_score"])
    assert baseline["data_provenance"]["calibration_status"] == "uncalibrated_proxy_v1"
    assert baseline["data_provenance"]["calibration_multiplier"] == 1.0

    # Cross-tenant outcome attempt returns 404
    cross = client.post(
        "/v1/outcomes",
        headers={"X-API-Key": other_key},
        json={"assessment_id": baseline["assessment_id"], "outcome_status": "REPAID_ON_TIME"},
    )
    assert cross.status_code == 404

    # Sandbox outcomes never unlock live empirical calibration
    sbx_imgs = [_make_store_img(tmp_path / f"sbx_store_{i}.jpg", seed=910 + i) for i in range(3)]
    sbx_asm = _upload_assessment(client, sandbox_key, sbx_imgs, "SBX-CAL-1")
    for idx in range(6):
        sbx_out = client.post(
            "/v1/outcomes",
            headers={"X-API-Key": sandbox_key},
            json={
                "assessment_id": sbx_asm["assessment_id"],
                "outcome_status": "REPAID_ON_TIME",
                "observed_monthly_revenue": int(sbx_asm["monthly_revenue"]),
            },
        )
        assert sbx_out.status_code == 201
        assert sbx_out.json()["is_sandbox"] is True
        assert sbx_out.json()["calibration"]["calibration_status"] == "uncalibrated_proxy_v1"

    # Log 4 live outcomes (<5): remains uncalibrated_proxy_v1
    for idx in range(4):
        batch_imgs = [_make_store_img(tmp_path / f"live_{idx}_{i}.jpg", seed=920 + idx * 10 + i) for i in range(3)]
        asm = _upload_assessment(client, live_key, batch_imgs, f"LIVE-{idx}")
        assert asm["decision_status"] != "REJECTED_FRAUD"
        res = client.post(
            "/v1/outcomes",
            headers={"X-API-Key": live_key},
            json={
                "assessment_id": asm["assessment_id"],
                "outcome_status": "DEFAULT_NPA",
                "dpd_max": 95,
                "observed_monthly_revenue": int(asm["monthly_revenue"] * 0.50),
            },
        )
        assert res.status_code == 201
        assert res.json()["calibration"]["calibration_status"] == "uncalibrated_proxy_v1"

    # 5th live default outcome triggers empirical calibration downward (<1.0)
    res5 = client.post(
        "/v1/outcomes",
        headers={"X-API-Key": live_key},
        json={
            "assessment_id": baseline["assessment_id"],
            "outcome_status": "DEFAULT_NPA",
            "dpd_max": 120,
            "observed_monthly_revenue": int(baseline["monthly_revenue"] * 0.45),
        },
    )
    assert res5.status_code == 201
    cal5 = res5.json()["calibration"]
    assert cal5["calibration_status"] == "outcome_calibrated_empirical"
    assert cal5["sample_count"] == 5
    assert cal5["npa_rate"] == 1.0
    assert cal5["confidence_multiplier"] < 0.90

    # New non-duplicate assessment applies multiplier cleanly
    post_imgs = [_make_store_img(tmp_path / f"post_cal_{i}.jpg", seed=980 + i) for i in range(3)]
    post_cal = _upload_assessment(client, live_key, post_imgs, "KIR-POST-CAL")
    assert post_cal["decision_status"] != "REJECTED_FRAUD"
    assert post_cal["data_provenance"]["calibration_status"] == "outcome_calibrated_empirical"
    assert post_cal["confidence_score"] < baseline_conf

    # Rejected decisions remain uncalibrated/zero-safe
    rej_conf, rej_meta = calibration.apply_dynamic_confidence_calibration(
        0.0, db=None, tenant_id=None, decision_status="REJECTED_FRAUD"
    )
    assert rej_conf == 0.0
    assert rej_meta["calibration_status"] == "uncalibrated_proxy_v1"

    # Metrics endpoint summary check
    metrics_resp = client.get("/v1/outcomes/metrics", headers={"X-API-Key": live_key})
    assert metrics_resp.status_code == 200
    m = metrics_resp.json()
    assert m["live_outcome_count"] == 5
    assert m["by_outcome_status"]["DEFAULT_NPA"] == 5
    assert m["calibration"]["revenue_mae"] > 0
    assert m["calibration"]["within_25pct_accuracy"] == 0.0


# ── 3. Multi-Class FMCG Category Valuation vs Single-Class Fallback ──────────

def test_vision_multiclass_category_valuation_and_singleclass_fallback(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(vision, "load_model", lambda: object())

    # Case A: Single-class SKU-110K detections (class_id=0) preserve 120 INR unit proxy
    monkeypatch.setattr(
        vision,
        "_run_inference_on_image",
        lambda model, path: {
            "detections": 10,
            "bbox_area_px": 150000,
            "image_area_px": 307200,
            "shelf_density": 0.488,
            "confidence_mean": 0.85,
            "image_width": 640,
            "image_height": 480,
            "class_ids": [0] * 10,
            "mean_bbox_area_ratio": 0.048,
        },
    )
    single_res = vision.extract_vision_features(["img_a.jpg"])
    assert single_res["inventory_value_proxy"] == 1200
    assert single_res["calibration_note"] == "uncalibrated_unit_proxy_120_inr"
    assert single_res["category_value_breakdown"]["general_fmcg_retail_unit"]["count"] == 10

    # Case B: Multi-class detections sum exact category mid prices cleanly
    # 2x biscuits_snacks (35 INR) + 3x edible_oil_ghee (210 INR) + 1x home_care_detergent (140 INR) = 840 INR
    monkeypatch.setattr(
        vision,
        "_run_inference_on_image",
        lambda model, path: {
            "detections": 6,
            "bbox_area_px": 180000,
            "image_area_px": 307200,
            "shelf_density": 0.585,
            "confidence_mean": 0.88,
            "image_width": 640,
            "image_height": 480,
            "class_ids": [1, 1, 5, 5, 5, 8],
            "mean_bbox_area_ratio": 0.097,
        },
    )
    multi_res = vision.extract_vision_features(["img_b.jpg"])
    assert multi_res["calibration_note"] == "multiclass_fmcg_price_band_v1"
    assert multi_res["inventory_value_proxy"] == 2 * 35 + 3 * 210 + 1 * 140
    assert set(multi_res["category_value_breakdown"].keys()) == {
        "biscuits_snacks",
        "edible_oil_ghee",
        "home_care_detergent",
    }


# ── 4. Offline Retraining, Shadow Gate & Gatekeeper Non-Store Benchmark ──────

def test_multiclass_dataset_manifest_shadow_retraining_and_gatekeeper_benchmark(tmp_path: Path):
    # 4a. Multi-class YOLO manifest + >=15% hard-negative check
    ds_dir = tmp_path / "fmcg_ds"
    (ds_dir / "train" / "labels").mkdir(parents=True)
    for idx in range(17):
        (ds_dir / "train" / "labels" / f"pos_{idx}.txt").write_text("1 0.5 0.5 0.2 0.2\n", encoding="utf-8")
    for idx in range(3):
        (ds_dir / "train" / "labels" / f"hn_{idx}.txt").write_text("", encoding="utf-8")

    manifest = trainer.build_yolo_dataset_manifest(ds_dir)
    assert manifest["nc"] == 10
    assert Path(manifest["yaml_path"]).exists()
    assert manifest["meets_hard_negative_target"] is True
    assert manifest["hard_negative_ratio_actual"] == 0.15

    # 4b. Outcome-calibrated XGBoost retraining & strict shadow promotion gate
    incumbent_pkl = BACKEND_DIR / "models" / "kirana_model.pkl"
    incumbent = joblib.load(str(incumbent_pkl))
    rng = np.random.default_rng(42)
    rows = []
    for _ in range(60):
        feats = {
            "shelf_density": float(rng.uniform(0.15, 0.90)),
            "sku_diversity": float(rng.integers(20, 140)),
            "inventory_val": float(rng.integers(15000, 140000)),
            "freshness_score": float(rng.uniform(0.55, 0.98)),
            "brand_visibility": float(rng.uniform(0.20, 0.95)),
            "shelf_layers": float(rng.uniform(2.0, 7.0)),
            "promo_presence": float(rng.integers(0, 2)),
            "footfall_nodes": float(rng.uniform(80.0, 900.0)),
            "comp_density": float(rng.uniform(0.2, 8.0)),
            "road_width": float(rng.uniform(6.0, 22.0)),
            "dist_to_bank": float(rng.uniform(80.0, 1500.0)),
            "res_density": float(rng.uniform(0.15, 0.95)),
            "comm_prox": float(rng.uniform(0.15, 0.95)),
            "area_affluence": float(rng.uniform(0.20, 0.90)),
        }
        inc_pred = float(incumbent.predict(pd.DataFrame([feats])[trainer.FEATURE_NAMES])[0])
        # Shift observed revenues systematically (e.g. calibrated ground-truth ledger) so candidate outperforms
        feats["observed_monthly_revenue"] = max(25000.0, inc_pred * 1.42 + float(rng.normal(0.0, 3500.0)))
        feats["repayment_ratio"] = 1.0
        rows.append(feats)

    df = pd.DataFrame(rows)
    cand_path = tmp_path / "kirana_model_candidate.pkl"
    res = trainer.train_and_shadow_evaluate(df, incumbent_pkl, cand_path)
    assert res["promoted"] is True
    assert cand_path.exists()
    assert res["candidate_metrics"]["mae_inr"] < res["incumbent_metrics"]["mae_inr"]
    assert res["candidate_metrics"]["within_25pct_accuracy"] >= res["incumbent_metrics"]["within_25pct_accuracy"]

    # 4c. Real Stage-1 gatekeeper non-store benchmark (no mocks!)
    gatekeeper.set_gatekeeper_test_hooks(semantic_fn=None, coco_fn=None)
    bench = trainer.run_gatekeeper_benchmark()
    assert bench["total_non_store_probes"] >= 4
    assert bench["non_store_rejection_rate"] == 1.0
