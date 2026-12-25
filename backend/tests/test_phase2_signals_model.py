"""Phase 2 Verification Suite: Geo/Census, 14-Feature Alignment, Real SHAP, Bank PDF & OCR Reconciliation."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import api  # noqa: E402
from underwriting import paths, pipeline  # noqa: E402
import bank_parser  # noqa: E402
import fraudengine  # noqa: E402
import fusion_engine  # noqa: E402
import gatekeeper  # noqa: E402
import geoutils  # noqa: E402
import ocr_processor  # noqa: E402
import osm_cache  # noqa: E402
from population_data import PopulationDatasetManager  # noqa: E402
from scripts.prewarm_osm_cache import import_nagpur_overpass_dump  # noqa: E402


# ── Helpers & Isolation ───────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def isolate_runtime_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    test_hashes = tmp_path / "seen_hashes.json"
    test_hashes.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(fraudengine, "SEEN_HASHES_PATH", test_hashes)

    thumbs_dir = tmp_path / "_report_thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(paths, "REPORT_THUMBS_DIR", thumbs_dir)
    monkeypatch.setattr(paths, "TEMP_UPLOADS_DIR", tmp_path / "temp_uploads")
    (tmp_path / "temp_uploads").mkdir(parents=True, exist_ok=True)

    gatekeeper.set_gatekeeper_test_hooks(semantic_fn=None, coco_fn=None)
    yield
    gatekeeper.set_gatekeeper_test_hooks(semantic_fn=None, coco_fn=None)


def _make_textured_image(path: Path, seed: int = 10, size=(640, 480)) -> Path:
    rng = np.random.default_rng(seed)
    arr = rng.integers(30, 230, size=(size[1], size[0], 3), dtype=np.uint8)
    img = Image.fromarray(arr, mode="RGB")
    draw = ImageDraw.Draw(img)
    for row in range(3):
        y = 40 + row * 120
        draw.rectangle([20, y, size[0] - 20, y + 85], outline=(240, 240, 240), width=3)
        for col in range(5):
            x = 30 + col * 115
            c = tuple(int(v) for v in rng.integers(50, 230, size=3))
            draw.rectangle([x, y + 8, x + 95, y + 75], fill=c, outline=(15, 15, 15), width=2)
    img.save(path, format="JPEG", quality=92)
    return path


def _make_synthetic_bank_pdf(pdf_path: Path) -> Path:
    """Create a realistic Indian merchant bank statement PDF via reportlab."""
    c = canvas.Canvas(str(pdf_path), pagesize=letter)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(50, 760, "HDFC BANK LIMITED - CURRENT ACCOUNT STATEMENT")
    c.setFont("Helvetica", 9)
    c.drawString(50, 742, "Account Name: SHREE GANESH KIRANA STORE")
    c.drawString(50, 728, "Statement Period: 01/01/2026 to 28/02/2026")
    y = 700
    rows = [
        "02/01/2026  UPI/CR/99881234/RAMESH        CR   2,450.00   42,450.00",
        "05/01/2026  UPI/CR/99881235/SURESH        CR   4,800.00   47,250.00",
        "08/01/2026  NEFT/DR/METRO WHOLESALE       DR  18,500.00   28,750.00",
        "12/01/2026  UPI/CR/99881236/ANITA         CR   3,150.00   31,900.00",
        "18/01/2026  POS/CR/CARD SETTLEMENT        CR  12,600.00   44,500.00",
        "24/01/2026  IMPS/CR/RETAIL SALES          CR   8,200.00   52,700.00",
        "29/01/2026  UPI/DR/ITC DISTRIBUTOR        DR  11,000.00   41,700.00",
        "03/02/2026  UPI/CR/99881237/KIRAN         CR   5,400.00   47,100.00",
        "10/02/2026  UPI/CR/99881238/PRIYA         CR   6,200.00   53,300.00",
        "15/02/2026  NEFT/DR/HUL STOCKIST          DR  14,200.00   39,100.00",
        "22/02/2026  UPI/CR/99881239/VIKAS         CR   7,800.00   46,900.00",
        "27/02/2026  UPI/CR/99881240/MEERA         CR   9,400.00   56,300.00",
    ]
    for line in rows:
        c.drawString(50, y, line)
        y -= 18
    c.save()
    return pdf_path


def _make_blank_pdf(pdf_path: Path) -> Path:
    c = canvas.Canvas(str(pdf_path), pagesize=letter)
    c.showPage()
    c.save()
    return pdf_path


# ── 1. Geo, Census Resolution & Cache/Live/Fallback Provenance ────────────────


def test_pune_and_mumbai_resolve_census_profiles_without_city_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(osm_cache, "_CACHE_DIR", tmp_path / "empty_cache")

    pune_bundle = geoutils.build_geo_feature_bundle(
        lat=18.5204,
        lon=73.8567,
        city_name=None,
        use_live_osm=False,
        radius_m=500,
    )
    mumbai_bundle = geoutils.build_geo_feature_bundle(
        lat=19.0760,
        lon=72.8777,
        city_name=None,
        use_live_osm=False,
        radius_m=500,
    )

    assert pune_bundle["city_name"] == "pune"
    assert pune_bundle["area_type"] != "rural"
    assert pune_bundle["population_density"] > 5000.0
    assert pune_bundle["road_width"] >= 6.0
    assert pune_bundle["dist_to_bank"] > 0.0
    assert pune_bundle["geo_source"] == "fallback"

    assert mumbai_bundle["city_name"] == "mumbai"
    assert mumbai_bundle["area_type"] == "metro"
    assert mumbai_bundle["population_density"] > 15000.0
    assert mumbai_bundle["demand_score"] > pune_bundle["demand_score"]
    assert mumbai_bundle["location_tier"] in ("medium", "high")
    assert mumbai_bundle["geo_source"] == "fallback"


def test_geo_provenance_cached_and_live_timeout_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cache_dir = tmp_path / "osm_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(osm_cache, "_CACHE_DIR", cache_dir)

    # Cached hit via spatial anchor (< 1.5km)
    osm_cache.write_osm_cache(
        "geo",
        21.1458,
        79.0882,
        500,
        {
            "node_density": 780.0,
            "poi_count": 120.0,
            "demand_anchor_count": 28.0,
            "competition_density": 8.0,
            "road_width": 18.0,
            "dist_to_bank": 250.0,
            "osm_cache_hit": True,
        },
    )
    cached_bundle = geoutils.build_geo_feature_bundle(
        lat=21.1470,
        lon=79.0890,
        city_name=None,
        use_live_osm=True,
        fast_live_mode=True,
        radius_m=500,
    )
    assert cached_bundle["city_name"] == "nagpur"
    assert cached_bundle["geo_source"] == "cached"
    assert cached_bundle["node_density"] == 780.0
    assert cached_bundle["road_width"] == 18.0
    assert cached_bundle["dist_to_bank"] == 250.0

    # Live OSM path on uncached Bangalore coordinates with mocked OSMnx verifying <=5s timeout
    mock_settings = SimpleNamespace(requests_timeout=180, timeout=180, overpass_rate_limit=True)

    class _Point:
        def __init__(self, y: float, x: float):
            self.centroid = SimpleNamespace(y=y, x=x)

    mock_df = pd.DataFrame(
        [
            {"amenity": "bank", "shop": None, "highway": "primary", "geometry": _Point(12.9720, 77.5950)},
            {"amenity": "school", "shop": None, "highway": "secondary", "geometry": _Point(12.9730, 77.5960)},
            {"amenity": None, "shop": "convenience", "highway": None, "geometry": _Point(12.9725, 77.5955)},
            {"amenity": None, "shop": "supermarket", "highway": None, "geometry": _Point(12.9728, 77.5958)},
        ]
    )

    recorded_timeouts: List[int] = []

    def _fake_features_from_point(point, tags=None, dist=500):
        recorded_timeouts.append(mock_settings.requests_timeout)
        return mock_df

    fake_ox = SimpleNamespace(settings=mock_settings, features_from_point=_fake_features_from_point)
    monkeypatch.setattr(geoutils, "OSMNX_AVAILABLE", True)
    monkeypatch.setattr(geoutils, "ox", fake_ox)

    assert geoutils.OVERPASS_TIMEOUT_SECONDS <= 5
    live_bundle = geoutils.build_geo_feature_bundle(
        lat=12.9716,
        lon=77.5946,
        city_name=None,
        use_live_osm=True,
        fast_live_mode=True,
        radius_m=500,
    )
    assert live_bundle["geo_source"] == "live"
    assert live_bundle["city_name"] == "bangalore"
    assert live_bundle["road_width"] == 24.0
    assert live_bundle["competition_density"] == 2.0
    assert 0.0 < live_bundle["dist_to_bank"] < 500.0
    assert recorded_timeouts and max(recorded_timeouts) <= 5


def test_real_nagpur_snapshot_in_repo_cache_matches(tmp_path, monkeypatch):
    # .osm_cache/ is gitignored, so build it from the committed Overpass snapshot.
    monkeypatch.setattr(osm_cache, "_CACHE_DIR", tmp_path / "osm_cache")
    assert import_nagpur_overpass_dump()
    bundle = geoutils.build_geo_feature_bundle(
        lat=21.1458,
        lon=79.0882,
        city_name=None,
        use_live_osm=True,
        fast_live_mode=True,
        radius_m=500,
    )
    assert bundle["city_name"] == "nagpur"
    assert bundle["geo_source"] == "cached"
    assert bundle["poi_count"] >= 100.0
    assert bundle["dist_to_bank"] > 0.0


def test_population_manager_unknown_coords_returns_none():
    mgr = PopulationDatasetManager()
    assert mgr.resolve_city_name(20.0, 76.0) is None


# ── 2. 14-Feature Model Alignment & Exact TreeExplainer SHAP ──────────────────


def test_fusion_14_feature_alignment_differentiation_and_real_shap():
    model = fusion_engine.load_pkl_model()
    assert model is not None, "backend/models/kirana_model.pkl must load cleanly"

    rural_vision = {
        "total_product_detections": 32,
        "shelf_density_index": 0.25,
        "sku_diversity_proxy": 32,
        "inventory_value_proxy": 18000,
        "freshness_score": 0.55,
        "brand_visibility": 0.20,
        "shelf_layers": 2,
        "promo_presence": 0,
    }
    rural_geo = {
        "node_density": 95.0,
        "competition_density": 1.0,
        "road_width": 6.5,
        "dist_to_bank": 1650.0,
        "population_density": 450.0,
        "poi_count": 12.0,
        "income_proxy": 0.32,
        "location_tier": "low",
        "geo_multiplier": 0.90,
    }

    metro_vision = {
        "total_product_detections": 145,
        "shelf_density_index": 0.82,
        "sku_diversity_proxy": 145,
        "inventory_value_proxy": 125000,
        "freshness_score": 0.88,
        "brand_visibility": 0.85,
        "shelf_layers": 6,
        "promo_presence": 1,
    }
    metro_geo = {
        "node_density": 860.0,
        "competition_density": 4.5,
        "road_width": 22.0,
        "dist_to_bank": 120.0,
        "population_density": 20694.0,
        "poi_count": 1150.0,
        "income_proxy": 0.92,
        "location_tier": "high",
        "geo_multiplier": 1.25,
    }

    rural_out = fusion_engine.assemble_underwriting_output(
        model=model,
        vision_features=rural_vision,
        geo_features=rural_geo,
        trust_score=0.95,
        inventory_days=30,
        receivable_days=5,
        payable_days=20,
    )
    metro_out = fusion_engine.assemble_underwriting_output(
        model=model,
        vision_features=metro_vision,
        geo_features=metro_geo,
        trust_score=0.95,
        inventory_days=30,
        receivable_days=5,
        payable_days=20,
    )

    fnames = fusion_engine._model_feature_names(model)
    assert len(fnames) == 14
    for col in fnames:
        assert col in metro_out["feature_vector"]
        assert col in rural_out["feature_vector"]

    vec_metro = metro_out["feature_vector"]
    assert vec_metro["footfall_nodes"] == 860.0
    assert 0.0 < vec_metro["res_density"] <= 1.0
    assert 0.0 < vec_metro["comm_prox"] <= 1.0
    assert 0.0 < vec_metro["comp_density"] <= 10.0

    # Meaningful differentiation between rural and metro kirana stores
    assert metro_out["estimated_revenue"] > rural_out["estimated_revenue"] * 1.5

    # Exact TreeExplainer SHAP additivity
    shap_details = metro_out["shap_details"]
    assert shap_details["attribution_mode"] == "tree_shap"
    assert len(shap_details["contributions"]) == 14
    assert all("shap_inr" in item and "raw_feature" in item for item in shap_details["contributions"])
    assert abs(shap_details["prediction_check"] - metro_out["estimated_revenue"]) < 5.0


# ── 3. Real pdfplumber Bank Statement Parser ──────────────────────────────────


def test_bank_parser_extracts_transactions_and_never_fabricates_on_bad_pdfs(tmp_path: Path):
    good_pdf = _make_synthetic_bank_pdf(tmp_path / "good_stmt.pdf")
    parsed = bank_parser.parse_bank_statement_pdf(str(good_pdf))

    assert parsed["parsed"] is True
    assert parsed["status"] == "parsed"
    assert parsed["pages"] == 1
    assert parsed["transaction_count"] >= 10
    assert parsed["upi_transaction_count"] >= 7
    assert parsed["credit_count"] >= 7
    assert parsed["debit_count"] >= 3
    assert parsed["total_credits"] == pytest.approx(60000.0, abs=1.0)
    assert parsed["total_debits"] == pytest.approx(43700.0, abs=1.0)
    assert parsed["date_span_days"] >= 50
    assert parsed["estimated_monthly_inflow"] > 20000.0

    blank_pdf = _make_blank_pdf(tmp_path / "blank_scan.pdf")
    blank_res = bank_parser.parse_bank_statement_pdf(str(blank_pdf))
    assert blank_res["parsed"] is False
    assert blank_res["status"] == "scanned_no_text"
    assert blank_res["estimated_transactions"] == 0

    corrupt_pdf = tmp_path / "corrupt.pdf"
    corrupt_pdf.write_bytes(b"NOT_A_PDF_12345")
    bad_res = bank_parser.parse_bank_statement_pdf(str(corrupt_pdf))
    assert bad_res["parsed"] is False
    assert bad_res["status"] == "parse_failed"
    assert bad_res["estimated_transactions"] == 0


# ── 4. OCR Readiness + Bill/Payment Reconciliation + /predict Integration ────


def test_ocr_readiness_and_payment_reconciliation(monkeypatch: pytest.MonkeyPatch):
    assert ocr_processor.reconcile_bill_and_payment(
        {"document_date": "2026-02-10"},
        {"payment_date": "2026-02-10", "status": "parsed"},
    )["status"] == "matched"

    assert ocr_processor.reconcile_bill_and_payment(
        {"document_date": "2026-02-10"},
        {"payment_date": "2026-02-19", "status": "parsed"},
    )["status"] == "mismatch"

    assert ocr_processor.reconcile_bill_and_payment(
        {"document_date": "2026-02-10"},
        {"payment_date": None, "status": "binary_missing"},
    )["status"] == "ocr_binary_missing"

    if ocr_processor.PYTESSERACT_IMPORTED and ocr_processor.pytesseract is not None:
        monkeypatch.setattr(
            ocr_processor.pytesseract.pytesseract,
            "tesseract_cmd",
            r"Z:\nonexistent\tesseract_missing.exe",
        )
        assert ocr_processor.is_ocr_ready() is False


def test_predict_wires_real_shap_pune_geo_bank_and_payment_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    imgs = [_make_textured_image(tmp_path / f"s_{i}.jpg", seed=30 + i) for i in range(3)]
    bill_img = _make_textured_image(tmp_path / "bill.jpg", seed=99)
    receipt_img = _make_textured_image(tmp_path / "receipt.jpg", seed=100)
    bank_pdf = _make_synthetic_bank_pdf(tmp_path / "stmt.pdf")

    gatekeeper.set_gatekeeper_test_hooks(
        semantic_fn=lambda _: {
            "store_score": 0.90,
            "top_negative_score": 0.02,
            "store_softmax": 0.95,
            "negative_softmax": 0.05,
        },
        coco_fn=lambda _: [],
    )
    monkeypatch.setattr(
        pipeline,
        "extract_vision_features",
        lambda paths: {
            "shelf_density_index": 0.65,
            "sku_diversity_proxy": 95,
            "inventory_value_proxy": 65000,
            "refill_signal_proxy": "active",
            "freshness_score": 0.82,
            "brand_visibility": 0.72,
            "shelf_layers": 5,
            "promo_presence": 1,
            "total_product_detections": 95,
            "total_products_detected": 95,
            "total_bbox_area": 180000,
            "total_image_area": 921600,
            "overall_shelf_density_index": 0.65,
            "avg_detections_per_image": 31.67,
            "images_analyzed": len(paths),
            "image_count": len(paths),
            "model_path": "best.pt",
            "per_image": [
                {
                    "file": Path(p).name,
                    "detections": 32,
                    "shelf_density": 0.65,
                    "confidence_mean": 0.74,
                    "image_width": 640,
                    "image_height": 480,
                    "class_ids": [0, 1, 2],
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
    monkeypatch.setattr(osm_cache, "_CACHE_DIR", tmp_path / "no_osm_cache")
    monkeypatch.setattr(geoutils, "OSMNX_AVAILABLE", False)

    monkeypatch.setattr(pipeline, "OCR_AVAILABLE", True)
    monkeypatch.setattr(
        pipeline,
        "_ocr_process_bill",
        lambda _: {
            "supplier_name": "METRO CASH & CARRY",
            "total_amount": 55000.0,
            "document_date": "2026-02-10",
            "raw_text": "TOTAL 55000",
            "status": "parsed",
        },
    )
    monkeypatch.setattr(
        pipeline,
        "_ocr_process_receipt",
        lambda _: {
            "payment_date": "2026-02-18",
            "total_amount": 55000.0,
            "raw_text": "PAID 18/02/2026",
            "status": "parsed",
        },
    )
    monkeypatch.setattr(
        pipeline,
        "run_truth_layer",
        lambda stock_val, bill_path: {
            "supplier_name": "METRO CASH & CARRY",
            "bill_total_amount": 55000.0,
            "bill_document_date": "2026-02-10",
            "truth_flags": [],
            "ocr_text": "TOTAL 55000",
        },
    )

    client = TestClient(api.app)
    files = [("store_photos", (p.name, open(p, "rb"), "image/jpeg")) for p in imgs]
    files.append(("bank_statement", (bank_pdf.name, open(bank_pdf, "rb"), "application/pdf")))
    files.append(("supplier_bill", (bill_img.name, open(bill_img, "rb"), "image/jpeg")))
    files.append(("payment_receipt", (receipt_img.name, open(receipt_img, "rb"), "image/jpeg")))

    try:
        resp = client.post(
            "/predict",
            files=files,
            data={"lat": "18.5204", "lon": "73.8567", "inventory_days": "25", "receivable_days": "5", "payable_days": "0"},
        )
    finally:
        for _, tup in files:
            tup[1].close()

    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["geo_features"]["city_name"] == "pune"
    assert body["geo_features"]["area_type"] != "rural"
    assert body["data_provenance"]["attribution_mode"] == "tree_shap"
    assert body["data_provenance"]["bank_parser_status"] == "parsed"
    assert body["data_provenance"]["payment_reconciliation"] == "mismatch"

    assert body["bank_analysis"]["transaction_count"] >= 10
    assert body["payment_reconciliation"]["status"] == "mismatch"
    assert "PAYMENT_BILL_DATE_MISMATCH" in body["reason_codes"]
    # The lower bank figure sizes the loan; a 2.5x gap to the stock estimate is not flagged.
    assert body["loan_sizing"]["revenue_basis"] == "bank_inflow"
    assert "BANK_VS_VISION_REVENUE_DIVERGENCE" not in body["reason_codes"]
    assert body["trust_score"] <= 0.45
    assert body["decision_status"] == "MANUAL_REVIEW"

    # Real TreeExplainer contributions returned
    assert len(body["shap_contributions"]) == 14
    assert all(c["shap_inr"] is not None and c["raw_feature"] is not None for c in body["shap_contributions"])
