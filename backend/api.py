"""
KiranaFlow AI — FastAPI Backend
Remote cash-flow underwriting for Kirana stores via Vision + Geo Intelligence.

Run with:
    uvicorn api:app --reload --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import logging
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import uvicorn
from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from PIL import Image
from pydantic import BaseModel, Field
from sqlalchemy import text

from assessment_service import process_pending_jobs, purge_expired_media_artifacts
from calibration import apply_dynamic_confidence_calibration
from capture import consume_capture_token, issue_capture_token, release_capture_token
from concurrency import run_heavy
from db import get_engine, get_session_factory, init_db
from demo import demo_rate_limit, load_demo_result, purge_expired_demo_results, save_demo_result
from observability import RequestIdMiddleware, configure_error_alerts, configure_logging
from privacy import blur_faces_in_pil_image, face_blur_available
import storage
from sizing import (
    ESTIMATE_LABEL,
    STORE_CATEGORIES,
    bank_contradicts_stock,
    pilot_mode,
    size_loan,
    stock_based_revenue,
    usable_bank_inflow,
)
from routers_v1 import router as v1_router
from uploads import RequestSizeLimitMiddleware, save_upload

try:
    from bank_parser import PDFPLUMBER_AVAILABLE, parse_bank_statement_pdf
    BANK_PARSER_AVAILABLE = True
except Exception as _e:
    PDFPLUMBER_AVAILABLE = False
    parse_bank_statement_pdf = None  # type: ignore
    BANK_PARSER_AVAILABLE = False
    logging.getLogger("kiranaflow.api").warning(f"bank_parser unavailable: {_e}")

try:
    from geoutils import build_geo_feature_bundle, geo_intelligence
    GEO_AVAILABLE = True
except Exception as _e:
    build_geo_feature_bundle = None  # type: ignore
    geo_intelligence = None  # type: ignore
    GEO_AVAILABLE = False
    logging.getLogger("kiranaflow.api").warning(f"geoutils unavailable: {_e}")

try:
    from fraudengine import (
        audit_batch_duplicates,
        fraud_detector,
        run_truth_layer,
    )
    FRAUD_AVAILABLE = True
except Exception as _e:
    fraud_detector = None  # type: ignore
    audit_batch_duplicates = None  # type: ignore
    run_truth_layer = None  # type: ignore
    FRAUD_AVAILABLE = False
    logging.getLogger("kiranaflow.api").warning(f"fraudengine unavailable: {_e}")

try:
    from ocr_processor import (
        is_ocr_ready,
        process_payment_receipt as _ocr_process_receipt,
        process_supplier_bill as _ocr_process_bill,
        reconcile_bill_and_payment,
    )
    OCR_AVAILABLE = True
except Exception:
    is_ocr_ready = None  # type: ignore
    _ocr_process_bill = None  # type: ignore
    _ocr_process_receipt = None  # type: ignore
    reconcile_bill_and_payment = None  # type: ignore
    OCR_AVAILABLE = False

try:
    from metadata_auditor import audit_image_batch
    AUDITOR_AVAILABLE = True
except Exception:
    audit_image_batch = None  # type: ignore
    AUDITOR_AVAILABLE = False

try:
    from fusion_engine import (
        assemble_from_heuristics,
        assemble_underwriting_output,
        compute_real_shap,
        load_pkl_model,
    )
    FUSION_AVAILABLE = True
except Exception as _e:
    load_pkl_model = None  # type: ignore
    assemble_underwriting_output = None  # type: ignore
    assemble_from_heuristics = None  # type: ignore
    compute_real_shap = None  # type: ignore
    FUSION_AVAILABLE = False
    logging.getLogger("kiranaflow.api").warning(f"fusion_engine unavailable: {_e}")

from gatekeeper import (
    GatekeeperUnavailableError,
    evaluate_single_image,
    get_gatekeeper_status,
    missing_models,
    strict_models,
    precheck_batch_integrity,
    validate_store_batch,
)
from vision import (
    BACKEND_DIR,
    YOLO_AVAILABLE,
    VisionInferenceError,
    VisionUnavailableError,
    _resolve_model_path,
    extract_vision_features,
    get_vision_runtime,
    verify_shop_video,
)

TEMP_UPLOADS_DIR = BACKEND_DIR / "temp_uploads"
TEMP_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
REPORT_THUMBS_DIR = TEMP_UPLOADS_DIR / "_report_thumbs"
REPORT_THUMBS_DIR.mkdir(parents=True, exist_ok=True)
THUMB_TTL_SECONDS = 3600

configure_logging()
logger = logging.getLogger("kiranaflow.api")

@asynccontextmanager
async def lifespan(_app: FastAPI):
    logger.info("KiranaFlow AI backend starting up...")
    configure_error_alerts()
    init_db()
    purge_expired_media_artifacts(TEMP_UPLOADS_DIR, REPORT_THUMBS_DIR)
    try:
        sess = get_session_factory()()
        try:
            purge_expired_demo_results(sess)
            worker_mode = os.getenv("ASSESSMENT_QUEUE", "inline").lower() == "worker"
            job_stats = process_pending_jobs(
                sess, max_jobs=10, exclude_types=("assessment_run",) if worker_mode else ()
            )
            if job_stats["processed"] > 0:
                logger.info(f"Recovered startup async jobs: {job_stats}")
        finally:
            sess.close()
    except Exception as _je:
        logger.warning(f"Startup job recovery skipped: {_je}")
    logger.info("SQLAlchemy schema verified & DPDP TTL sweep complete.")
    yield


app = FastAPI(
    title="KiranaFlow AI API",
    version="2.1.0",
    description=(
        "Remote cash-flow underwriting for Kirana stores. "
        "Powered by YOLOv8 computer vision, Stage-1 domain gatekeeper, and geo intelligence."
    ),
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

_DEFAULT_CORS_ORIGINS = "http://localhost:3000,http://127.0.0.1:3000"
CORS_ALLOWED_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in (os.getenv("CORS_ALLOWED_ORIGINS") or _DEFAULT_CORS_ORIGINS).split(",")
    if origin.strip()
]

app.add_middleware(RequestSizeLimitMiddleware)
# Credentials travel in headers, never cookies, so credentialed CORS is not needed.
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(RequestIdMiddleware)
app.include_router(v1_router)


# ── Pydantic response models ──────────────────────────────────────────────────

class PerImageResult(BaseModel):
    file: str
    detections: int
    shelf_density: float
    confidence_mean: float
    image_width: int
    image_height: int
    class_ids: List[int] = Field(default_factory=list)


class VisionFeatures(BaseModel):
    total_product_detections: int
    shelf_density_index: float
    inventory_value_proxy: int
    sku_diversity_proxy: int
    refill_signal_proxy: str
    images_analyzed: int
    demo_mode: bool = False
    calibration_note: str = "uncalibrated_unit_proxy_120_inr"
    category_value_breakdown: Dict[str, Any] = Field(default_factory=dict)
    per_image: List[PerImageResult]
    # Legacy-compatible fields
    total_products_detected: int
    total_bbox_area: int
    total_image_area: int
    overall_shelf_density_index: float
    avg_detections_per_image: float
    image_count: int


class ShapContribution(BaseModel):
    feature: str
    value: float
    raw_feature: Optional[str] = None
    shap_inr: Optional[float] = None


class GeoFeatures(BaseModel):
    location_tier: str
    geo_multiplier: float
    area_type: str
    competition_density: float
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    geo_source: str = "fallback"
    demand_score: float = 0.0
    population_density: float = 0.0
    node_density: float = 0.0
    poi_count: float = 0.0
    data_confidence: str = "low"
    city_name: Optional[str] = None


class RiskFlag(BaseModel):
    flag: str
    severity: str     # "low" | "medium" | "high" | "cleared"
    source: str       # e.g. "vision", "geo", "document", "system"


class RawMetadata(BaseModel):
    mode: str
    processed_images: int
    yolo_model: str
    lat: Optional[float] = None
    lon: Optional[float] = None


class PredictionResponse(BaseModel):
    # Core financials
    monthly_revenue: int
    net_cash_flow: int
    daily_sales_range: List[int]
    monthly_revenue_range: List[int]
    monthly_income_range: List[int]
    safe_loan_band: str
    recommended_loan_amount: int = 0
    confidence_score: float
    trust_score: float = 1.0
    ccc_tier: str
    ccc_value: float

    session_id: Optional[str] = None
    inventory_days: Optional[float] = None
    receivable_days: Optional[float] = None
    payable_days: Optional[float] = None

    # Geo
    location_tier: str
    geo_multiplier: float

    # Status & decisioning
    decision_status: str = "MANUAL_REVIEW"
    reason_codes: List[str] = Field(default_factory=list)
    fraud_status: str
    review_route: str
    fraud_flags: List[str]
    exif_flags: List[str]
    duplicate_detected: bool

    # Structured data
    vision_features: VisionFeatures
    geo_features: GeoFeatures
    shap_contributions: List[ShapContribution]
    risk_flags: List[RiskFlag]
    raw_metadata: RawMetadata
    video_analysis: Optional[Dict[str, Any]] = None
    bank_analysis: Optional[Dict[str, Any]] = None
    payment_reconciliation: Optional[Dict[str, Any]] = None
    data_provenance: Dict[str, Any] = Field(default_factory=dict)

    # Credit sizing
    recommended_action: str = "MANUAL_REVIEW"
    estimate_label: str = ESTIMATE_LABEL
    loan_sizing: Optional[Dict[str, Any]] = None
    model_estimate: Optional[Dict[str, Any]] = None


# ── Endpoints ─────────────────────────────────────────────────────────────────


@app.get("/")
async def root():
    return {
        "service": "KiranaFlow AI API",
        "version": "2.1.0",
        "status": "running",
        "docs": "/docs",
    }


@app.get("/health")
async def health():
    """Real system health check (single canonical /health route)."""
    from vision import _yolo_model
    model_path = _resolve_model_path()
    pkl_ready = False
    if FUSION_AVAILABLE and load_pkl_model is not None:
        pkl_ready = load_pkl_model() is not None
    ocr_ready = bool(OCR_AVAILABLE and is_ocr_ready is not None and is_ocr_ready())
    pdf_ready = bool(BANK_PARSER_AVAILABLE and PDFPLUMBER_AVAILABLE)
    core_ok = (model_path is not None) and YOLO_AVAILABLE and pkl_ready and GEO_AVAILABLE and FUSION_AVAILABLE
    return {
        "status": "healthy" if core_ok else "degraded",
        "yolo_available": YOLO_AVAILABLE,
        "vision_runtime": get_vision_runtime(),
        "model_loaded": _yolo_model is not None,
        "model_file_present": model_path is not None,
        "model_path": str(model_path) if model_path else None,
        "pkl_model_loaded": pkl_ready,
        "geo_available": GEO_AVAILABLE,
        "fraud_available": FRAUD_AVAILABLE,
        "ocr_available": ocr_ready,
        "ocr_module_loaded": OCR_AVAILABLE,
        "auditor_available": AUDITOR_AVAILABLE,
        "fusion_available": FUSION_AVAILABLE,
        "bank_parser_available": BANK_PARSER_AVAILABLE,
        "pdf_available": pdf_ready,
        "gatekeeper": get_gatekeeper_status(),
    }


@app.get("/health/live")
async def health_live():
    """Lightweight liveness probe for container orchestrators."""
    return {"status": "alive", "service": "KiranaFlow AI API", "version": "2.1.0"}


@app.get("/health/ready")
def health_ready():
    """Strict readiness probe verifying ML models + database connectivity (503 when not ready)."""
    model_path = _resolve_model_path()
    pkl_ready = bool(FUSION_AVAILABLE and load_pkl_model is not None and load_pkl_model() is not None)
    db_ok = False
    try:
        eng = get_engine()
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
        db_ok = True
    except Exception as exc:
        logger.error(f"Readiness database check failed: {exc}")

    ready = bool((model_path is not None) and YOLO_AVAILABLE and pkl_ready and GEO_AVAILABLE and FUSION_AVAILABLE and db_ok)
    missing: List[str] = []
    if strict_models():
        missing = missing_models()
        if not face_blur_available():
            missing.append("face_blur")
        if os.getenv("ASSESSMENT_QUEUE", "").lower() == "worker" and not storage.remote_enabled():
            missing.append("object_storage")
        ready = ready and not missing
    payload = {
        "ready": ready,
        "missing": missing,
        "database": "ok" if db_ok else "error",
        "vision_runtime": get_vision_runtime(),
        "model_path": str(model_path) if model_path else None,
        "pkl_model_loaded": pkl_ready,
        "geo_available": GEO_AVAILABLE,
        "fusion_available": FUSION_AVAILABLE,
        "gatekeeper": get_gatekeeper_status(),
    }
    return JSONResponse(status_code=200 if ready else 503, content=payload)


# ── Utility functions ─────────────────────────────────────────────────────────

def _save_report_thumbnail(src_image_path: str, session_id: str) -> int:
    """Save a PII-blurred storefront thumbnail for /generate_report and purge stale thumbnails."""
    now = time.time()
    for p in REPORT_THUMBS_DIR.glob("*.jpg"):
        try:
            if now - p.stat().st_mtime > THUMB_TTL_SECONDS:
                p.unlink(missing_ok=True)
        except Exception:
            pass
    if not face_blur_available():
        logger.error("Face blurring is unavailable; no thumbnail is stored.")
        return 0
    try:
        with Image.open(src_image_path) as im:
            thumb = im.convert("RGB")
            thumb.thumbnail((512, 512))
            blurred_thumb, faces_blurred = blur_faces_in_pil_image(thumb)
            thumb_path = REPORT_THUMBS_DIR / f"{session_id}.jpg"
            blurred_thumb.save(thumb_path, format="JPEG", quality=85)
            storage.publish_thumbnail(thumb_path)
            return faces_blurred
    except Exception as e:
        logger.debug(f"[{session_id}] Could not create report thumbnail: {e}")
        return 0


def _get_geo_data(lat: Optional[float], lon: Optional[float], city_name: Optional[str] = None) -> Dict[str, Any]:
    """Return geo feature bundle with fallback provenance tagging."""
    if GEO_AVAILABLE and build_geo_feature_bundle is not None and lat is not None and lon is not None:
        try:
            bundle = build_geo_feature_bundle(
                lat=lat,
                lon=lon,
                city_name=city_name,
                use_live_osm=True,
                fast_live_mode=True,
                radius_m=500,
            )
            bundle.setdefault("geo_source", bundle.get("osm_mode_used", "live"))
            return bundle
        except Exception as e:
            logger.warning(f"Geo bundle failed: {e}")

    if lat is not None and lon is not None:
        METRO_BOXES = [
            (28.4, 76.8, 28.9, 77.4, "delhi"),
            (18.9, 72.7, 19.3, 73.0, "mumbai"),
            (12.8, 77.4, 13.1, 77.8, "bangalore"),
            (17.2, 78.2, 17.6, 78.7, "hyderabad"),
            (12.9, 80.1, 13.2, 80.3, "chennai"),
            (18.4, 73.7, 18.7, 74.0, "pune"),
            (22.4, 88.2, 22.7, 88.5, "kolkata"),
        ]
        for min_lat, min_lon, max_lat, max_lon, city in METRO_BOXES:
            if min_lat <= lat <= max_lat and min_lon <= lon <= max_lon:
                return {
                    "location_tier": "high",
                    "location_multiplier": 1.15,
                    "geo_multiplier": 1.15,
                    "area_type": "metro",
                    "population_density": 10000.0,
                    "node_density": 0.0,
                    "poi_count": 0.0,
                    "competition_density": 0.0,
                    "city_name": city,
                    "demand_score": 0.75,
                    "data_confidence": "low",
                    "geo_source": "fallback",
                }
        return {
            "location_tier": "medium",
            "location_multiplier": 1.00,
            "geo_multiplier": 1.00,
            "area_type": "urban",
            "population_density": 5000.0,
            "node_density": 0.0,
            "poi_count": 0.0,
            "competition_density": 0.0,
            "city_name": city_name,
            "demand_score": 0.45,
            "data_confidence": "low",
            "geo_source": "fallback",
        }

    return {
        "location_tier": "medium",
        "location_multiplier": 1.00,
        "geo_multiplier": 1.00,
        "area_type": "unknown",
        "population_density": 1000.0,
        "node_density": 0.0,
        "poi_count": 0.0,
        "competition_density": 0.0,
        "city_name": None,
        "demand_score": 0.30,
        "data_confidence": "low",
        "geo_source": "fallback",
    }


def _get_fraud_flags(
    vision: Dict[str, Any],
    geo_data: Dict[str, Any],
    bank_parsed: bool,
    bill_parsed: bool,
    bill_total_amount: Optional[float],
    inventory_days: Optional[float] = None,
) -> Dict[str, Any]:
    """Run fraud checks and return structured flags + stock trust score."""
    flags: List[str] = []
    stock_trust = 1.0

    if FRAUD_AVAILABLE and fraud_detector is not None:
        try:
            result = fraud_detector.detect_fraud({
                "vision_features": vision,
                "bank_parsed": bank_parsed,
                "bill_parsed": bill_parsed,
                "bill_total_amount": bill_total_amount,
                "population_density": geo_data.get("population_density", 1000.0),
                "node_density": geo_data.get("node_density", 500.0),
                "competition_density": geo_data.get("competition_density", 50.0),
            })
            flags.extend(result.get("flags", []))
            stock_trust = float(result.get("confidence", 1.0))
        except Exception as e:
            logger.warning(f"Fraud engine failed: {e}")
            flags.append("Fraud check incomplete — manual review recommended")
            stock_trust = 0.70

    density = float(vision.get("shelf_density_index", 0.0))
    detections = int(vision.get("total_product_detections", 0))

    if density > 0.85:
        flags.append("Unusually high shelf density — possible staging")
        stock_trust = min(stock_trust, 0.55)
    if detections > 500:
        flags.append("Product count outlier — verify store size")
    if density < 0.15 and inventory_days is not None and inventory_days > 15:
        flags.append("Visual Contradiction: Empty shelves but high claimed inventory days")
        stock_trust = min(stock_trust, 0.60)

    return {"flags": list(dict.fromkeys(flags)), "stock_trust": stock_trust}


def _build_shap_contributions(
    vision: Dict[str, Any],
    geo_multiplier: float,
    bill_parsed: bool,
    fraud_flags: List[str],
) -> List[Dict[str, Any]]:
    """Heuristic feature contributions (Phase 2 upgrades this to real TreeExplainer)."""
    density = float(vision.get("shelf_density_index", 0.0))
    detections = float(vision.get("total_product_detections", 0))

    shelf_contribution = round(min(density * 1.2, 0.40), 3)
    sku_contribution = round(min((detections / 300) * 0.30, 0.30), 3)
    supplier_contribution = 0.10 if bill_parsed else 0.03
    geo_contribution = round((geo_multiplier - 1.0) * 0.5 + 0.15, 3)
    active_critical = len([
        f for f in fraud_flags
        if "no fraud" not in f.lower() and "incomplete" not in f.lower() and "unverified" not in f.lower()
    ])
    penalty = round(-0.08 * active_critical if active_critical > 0 else 0.02, 3)

    return [
        {"feature": "Shelf Density", "value": shelf_contribution},
        {"feature": "Product Count / SKU Diversity", "value": sku_contribution},
        {"feature": "Supplier Bill Validation", "value": supplier_contribution},
        {"feature": "Geo Multiplier", "value": geo_contribution},
        {"feature": "Confidence Adjustment", "value": penalty},
    ]


def _loan_band_label(amount: float) -> str:
    """Convert a loan amount to a display band string."""
    if amount < 15_000:   return "INELIGIBLE"
    if amount < 50_000:   return "\u20b925K – \u20b950K"
    if amount < 100_000:  return "\u20b950K – \u20b91L"
    if amount < 200_000:  return "\u20b91L – \u20b92L"
    if amount < 300_000:  return "\u20b92L – \u20b93L"
    if amount < 500_000:  return "\u20b93L – \u20b95L"
    if amount < 800_000:  return "\u20b95L – \u20b98L"
    return "\u20b98L – \u20b915L"


def _derive_financials(
    vision: Dict[str, Any],
    geo_data: Dict[str, Any],
    bank_parsed: bool,
    bill_parsed: bool,
    *,
    trust_score: float = 1.0,
    store_verified: bool = True,
    fraud_veto: bool = False,
    veto_reasons: Optional[List[str]] = None,
    inventory_days: Optional[float] = None,
    receivable_days: Optional[float] = None,
    payable_days: Optional[float] = None,
    store_category: str = "Balanced",
) -> Dict[str, Any]:
    """Derive revenue, cash flow, loan band, and confidence with hard veto gates."""
    geo_multiplier = float(geo_data.get("location_multiplier", geo_data.get("geo_multiplier", 1.0)))

    result: Optional[Dict[str, Any]] = None
    model_used = "heuristic"

    if FUSION_AVAILABLE and load_pkl_model is not None and assemble_underwriting_output is not None:
        pkl_model = load_pkl_model()
        if pkl_model is not None:
            try:
                result = assemble_underwriting_output(
                    model=pkl_model,
                    category_mix=store_category,
                    vision_features=vision,
                    geo_features=geo_data,
                    trust_score=trust_score,
                    inventory_days=inventory_days,
                    receivable_days=receivable_days,
                    payable_days=payable_days,
                    store_verified=store_verified,
                    fraud_veto=fraud_veto,
                    veto_reasons=veto_reasons,
                )
                model_used = "kirana_model.pkl"
            except Exception as e:
                logger.warning(f"Fusion engine prediction failed: {e} — falling back to heuristic assembler")

    if result is None:
        from logicengine import calculate_ccc
        ccc_val = calculate_ccc(inventory_days, receivable_days, payable_days)
        if FUSION_AVAILABLE and assemble_from_heuristics is not None:
            result = assemble_from_heuristics(
                vision,
                geo_data,
                category_mix=store_category,
                ccc_value=ccc_val,
                trust_score=trust_score,
                store_verified=store_verified,
                fraud_veto=fraud_veto,
                veto_reasons=veto_reasons,
            )
        else:
            raise RuntimeError("Fusion engine unavailable")

    decision_status = str(result.get("decision_status", "MANUAL_REVIEW"))
    reason_codes = list(result.get("reason_codes") or [])

    if decision_status in ("REJECTED_INVALID_EVIDENCE", "REJECTED_FRAUD"):
        return {
            "monthly_revenue": 0,
            "net_cash_flow": 0,
            "recommended_loan_amount": 0,
            "safe_loan_band": "INELIGIBLE",
            "confidence_score": 0.0 if decision_status == "REJECTED_INVALID_EVIDENCE" else round(min(trust_score, 0.20), 3),
            "model_used": model_used,
            "ccc_tier": "ineligible",
            "decision_status": decision_status,
            "reason_codes": reason_codes,
            "shap_details": result.get("shap_details", {"attribution_mode": "none_rejected", "contributions": []}),
        }

    est_revenue = int(max(5_000, min(int(result["estimated_revenue"]), 600_000)))
    net_cash_flow = int(result["net_income"])
    final_loan = float(result["final_loan"])

    if vision.get("shelf_density_index", 0) < 0.15:
        penalty_factor = max(0.25, float(vision.get("shelf_density_index", 0)) * 4.0)
        est_revenue = int(est_revenue * penalty_factor)
        net_cash_flow = int(net_cash_flow * penalty_factor)
        final_loan = final_loan * penalty_factor

    loan_band = _loan_band_label(final_loan)

    base_conf = 0.75 if model_used == "kirana_model.pkl" else 0.65
    if vision.get("images_analyzed", 0) >= 4:
        base_conf += 0.06
    if bank_parsed:
        base_conf += 0.06
    if bill_parsed:
        base_conf += 0.05
    if geo_multiplier != 1.0:
        base_conf += 0.04
    if vision.get("shelf_density_index", 0) < 0.15:
        base_conf -= 0.25
    confidence = round(max(0.0, min(base_conf * trust_score, 0.95)), 3)

    return {
        "monthly_revenue": est_revenue,
        "net_cash_flow": net_cash_flow,
        "recommended_loan_amount": int(round(final_loan)),
        "safe_loan_band": loan_band,
        "confidence_score": confidence,
        "model_used": model_used,
        "ccc_tier": str(result.get("ccc_tier", "")),
        "decision_status": decision_status,
        "reason_codes": reason_codes,
        "shap_details": result.get("shap_details", {"attribution_mode": "heuristic_proxy", "contributions": []}),
        "model_features": result.get("feature_vector") or {},
    }


def _build_risk_flags(
    fraud_flags: List[str],
    geo_data: Dict[str, Any],
    vision: Dict[str, Any],
    confidence: float,
    duplicate_detected: bool,
    exif_flags: List[str],
) -> List[Dict[str, Any]]:
    """Build structured risk flag objects for the frontend ValidationPanel."""
    flags = []
    density = float(vision.get("shelf_density_index", 0))
    geo_mult = float(geo_data.get("geo_multiplier", 1.0))
    detections = int(vision.get("total_product_detections", 0))

    has_gps_spoof = any(
        f in exif_flags
        for f in ("location_spoofing_attempt", "LOCATION_MISMATCH_FRAUD")
    ) or any("address" in f.lower() or "location" in f.lower() for f in fraud_flags)
    flags.append({
        "flag": "Address Mismatch",
        "severity": "high" if has_gps_spoof else ("medium" if "metadata_stripped_suspicious" in exif_flags else "cleared"),
        "source": "document",
    })

    staging_hit = any("staging" in f.lower() for f in fraud_flags) or (density > 0.75 and geo_mult < 1.0)
    flags.append({
        "flag": "Inventory Staging Mismatch",
        "severity": "high" if any("staging" in f.lower() for f in fraud_flags) else ("medium" if staging_hit else "cleared"),
        "source": "vision",
    })

    geo_vision_mismatch = detections > 200 and geo_mult < 1.0
    flags.append({
        "flag": "Vision vs Geo Mismatch",
        "severity": "low" if geo_vision_mismatch else "cleared",
        "source": "vision",
    })

    has_entity = duplicate_detected or any(
        any(tok in f.lower() for tok in (
            "duplicate",
            "conflict",
            "internet_scraped",
            "camera_fingerprint",
            "video_context",
            "payment_bill_date_mismatch",
            "payment_bill_amount_mismatch",
            "bank_vs_vision_revenue_divergence",
        ))
        for f in fraud_flags
    )
    flags.append({
        "flag": "Entity Conflict",
        "severity": "high" if has_entity else "cleared",
        "source": "system",
    })

    flags.append({
        "flag": "Confidence Penalty",
        "severity": "high" if confidence < 0.50 else ("medium" if confidence < 0.70 else ("low" if confidence < 0.80 else "cleared")),
        "source": "model",
    })

    return flags


def _process_bank_statement(pdf_path: str) -> Dict[str, Any]:
    """Parse bank statement PDF using real pdfplumber transaction extractor."""
    if not BANK_PARSER_AVAILABLE or parse_bank_statement_pdf is None:
        return {
            "pages": 0,
            "transaction_count": 0,
            "estimated_transactions": 0,
            "upi_transaction_count": 0,
            "credit_count": 0,
            "debit_count": 0,
            "total_credits": 0.0,
            "total_debits": 0.0,
            "estimated_monthly_inflow": 0.0,
            "date_span_days": 0,
            "text_length": 0,
            "parsed": False,
            "status": "pdf_parser_unavailable",
        }
    return parse_bank_statement_pdf(pdf_path)


def _process_supplier_bill(image_path: str) -> Dict[str, Any]:
    """Basic supplier bill image verification."""
    try:
        with Image.open(image_path) as img:
            return {"width": img.width, "height": img.height, "format": img.format, "parsed": True}
    except Exception as e:
        logger.warning(f"Supplier bill parse failed: {e}")
        return {"width": 0, "height": 0, "format": "UNKNOWN", "parsed": False}


# ── API Endpoints ─────────────────────────────────────────────────────────────

class ReportRequest(BaseModel):
    """Only the session id is accepted; report figures come from the server's copy."""

    session_id: str = Field(..., pattern="^[a-f0-9]{32}$")


@app.post("/generate_report")
def generate_report(body: ReportRequest):
    """Generate a PDF from the stored demo result."""
    stored = load_demo_result(body.session_id)
    if stored is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "REPORT_NOT_FOUND", "message": "Demo result expired or unknown. Run the assessment again."},
        )
    try:
        from pdf_generator import generate_sanction_report

        pdf_buffer = generate_sanction_report(
            stored,
            storefront_image_path=storage.fetch_thumbnail(REPORT_THUMBS_DIR, body.session_id),
            demo=True,
        )
        return StreamingResponse(
            pdf_buffer,
            media_type="application/pdf",
            headers={"Content-Disposition": "attachment; filename=KiranaFlow_Report.pdf"},
        )
    except Exception as e:
        logger.error(f"PDF generation failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to generate PDF.")


def execute_underwriting_session(
    *,
    session_id: str,
    session_dir: Path,
    image_paths: List[str],
    original_filenames: List[str],
    bank_path: Optional[str] = None,
    bill_path: Optional[str] = None,
    receipt_path: Optional[str] = None,
    video_path: Optional[str] = None,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    inventory_days: Optional[float] = None,
    receivable_days: Optional[float] = None,
    payable_days: Optional[float] = None,
    duplicate_auditor: Optional[Callable[[List[str]], Dict[str, Any]]] = None,
    retain_thumbnail: bool = True,
    calibration_db: Optional[Any] = None,
    calibration_tenant_id: Optional[str] = None,
    consent_granted: bool = True,
    consent_id: Optional[str] = None,
    live_capture: bool = False,
    store_category: str = "Balanced",
) -> Tuple[PredictionResponse, Dict[str, Any]]:
    """Shared fail-closed underwriting pipeline used by both /predict and /v1/assessments."""
    # ── Step 1: Pixel & File Integrity Pre-Check ──────────────────────────
    integrity_res = precheck_batch_integrity(image_paths)
    if not integrity_res["passed"]:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "INVALID_STORE_EVIDENCE",
                "reason_codes": integrity_res["reason_codes"],
                "message": "Uploaded image(s) failed integrity validation (corrupt, blank, or low resolution).",
                "per_image": integrity_res["per_image"],
            },
        )

    if strict_models():
        unavailable = missing_models()
        if unavailable:
            logger.error(f"[{session_id}] Refusing assessment; models unavailable: {unavailable}")
            raise HTTPException(
                status_code=503,
                detail={"error": "GATEKEEPER_UNAVAILABLE", "message": "Store verification is unavailable."},
            )

    # ── Step 2: YOLO Vision Extraction (store photos only, fail-closed) ───
    try:
        vision = extract_vision_features(image_paths)
    except VisionUnavailableError as vue:
        raise HTTPException(
            status_code=503,
            detail={"error": "VISION_ENGINE_UNAVAILABLE", "message": str(vue)},
        )
    except VisionInferenceError as vie:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "INVALID_STORE_EVIDENCE",
                "reason_codes": ["CORRUPT_OR_UNREADABLE_IMAGE"],
                "message": str(vie),
            },
        )

    # ── Step 3: Stage-1 Store Domain Gatekeeper (HTTP 422) ────────────────
    try:
        gatekeeper_res = validate_store_batch(image_paths, vision_features=vision)
    except GatekeeperUnavailableError as gue:
        raise HTTPException(status_code=503, detail={"error": "GATEKEEPER_UNAVAILABLE", "message": str(gue)})
    if not gatekeeper_res["passed"]:
        logger.warning(f"[{session_id}] Stage-1 Gatekeeper rejected upload: {gatekeeper_res['reason_codes']}")
        raise HTTPException(
            status_code=422,
            detail={
                "error": "INVALID_STORE_EVIDENCE",
                "reason_codes": gatekeeper_res["reason_codes"],
                "message": gatekeeper_res["message"],
                "per_image": gatekeeper_res["per_image"],
            },
        )

    # ── Step 4: Non-Inflating 3-Frame Video Audit ─────────────────────────
    video_res: Dict[str, Any] = {
        "status": "not_provided",
        "frames_sampled": 0,
        "staged_video_upload": False,
        "context_mismatch": False,
        "trust_cap": 1.0,
        "flags": [],
    }
    if video_path is not None:
        video_res = verify_shop_video(
            video_path=video_path,
            store_image_paths=image_paths,
            store_detections=int(vision.get("total_product_detections", 0)),
            temp_dir=session_dir,
            frame_gatekeeper_fn=lambda fp: evaluate_single_image(fp),
        )

    # ── Step 5: EXIF Metadata & Filename Provenance Audit ─────────────────
    exif_audit: Dict[str, Any] = {
        "results": [],
        "overall_confidence": 1.0,
        "flags": [],
        "hard_fraud_veto": False,
    }
    if AUDITOR_AVAILABLE and audit_image_batch is not None:
        exif_audit = audit_image_batch(
            image_paths,
            lat,
            lon,
            original_filenames=original_filenames,
            **({"live_capture": True} if live_capture else {}),
        )

    # ── Step 6: Intra-Batch & Historical Duplicate Check ──────────────────
    dup_audit: Dict[str, Any] = {
        "duplicate_detected": False,
        "flags": [],
        "trust_score": 1.0,
        "hashes": [],
        "sha256s": [],
    }
    if duplicate_auditor is not None:
        dup_audit = duplicate_auditor(image_paths)
    elif FRAUD_AVAILABLE and audit_batch_duplicates is not None:
        # Public demo: compare within this upload only, so a retry is not called fraud.
        dup_audit = audit_batch_duplicates(image_paths, persist_new=False, check_history=False)

    duplicate_detected = bool(dup_audit.get("duplicate_detected", False))

    # ── Step 7: Document, OCR Truth Layer & Payment Reconciliation ──────────
    bank_data = _process_bank_statement(bank_path) if bank_path else {
        "parsed": False, "status": "not_provided",
    }
    bill_data = _process_supplier_bill(bill_path) if bill_path else {
        "parsed": False,
    }

    ocr_bill_amount: Optional[float] = None
    ocr_status = "not_provided"
    bill_ocr_res: Optional[Dict[str, Any]] = None
    truth_flags: List[str] = []
    if bill_path is not None:
        if OCR_AVAILABLE and _ocr_process_bill is not None:
            try:
                bill_ocr_res = _ocr_process_bill(bill_path)
                raw_amt = bill_ocr_res.get("total_amount")
                ocr_bill_amount = float(raw_amt) if raw_amt is not None else None
                bill_ocr_status = str(bill_ocr_res.get("status", "unknown"))
                if bill_ocr_status == "binary_missing":
                    ocr_status = "binary_missing"
                elif ocr_bill_amount is not None:
                    ocr_status = "parsed"
                    if FRAUD_AVAILABLE and run_truth_layer is not None:
                        truth_res = run_truth_layer(
                            float(vision.get("inventory_value_proxy", 0.0)),
                            bill_path,
                        )
                        truth_flags = list(truth_res.get("truth_flags", []))
                else:
                    ocr_status = bill_ocr_status
            except Exception as _oe:
                logger.warning(f"[{session_id}] OCR failed: {_oe}")
                ocr_status = "ocr_error"
        else:
            ocr_status = "ocr_unavailable"

    receipt_ocr_res: Optional[Dict[str, Any]] = None
    if receipt_path is not None:
        if OCR_AVAILABLE and _ocr_process_receipt is not None:
            try:
                receipt_ocr_res = _ocr_process_receipt(receipt_path)
            except Exception as _re:
                logger.warning(f"[{session_id}] Payment receipt OCR failed: {_re}")
                receipt_ocr_res = {"payment_date": None, "total_amount": None, "status": "ocr_error"}
        else:
            receipt_ocr_res = {"payment_date": None, "total_amount": None, "status": "ocr_unavailable"}

    payment_recon: Dict[str, Any] = {
        "status": "not_provided",
        "bill_date": (bill_ocr_res or {}).get("document_date"),
        "payment_date": None,
    }
    if (bill_ocr_res is not None or receipt_ocr_res is not None) and reconcile_bill_and_payment is not None:
        payment_recon = reconcile_bill_and_payment(bill_ocr_res, receipt_ocr_res, payable_days=payable_days)

    payment_trust = 1.0
    extra_doc_flags: List[str] = list(truth_flags)
    if payment_recon.get("status") == "mismatch":
        reasons = payment_recon.get("reasons", [])
        if "amount_differs" in reasons:
            extra_doc_flags.append("PAYMENT_BILL_AMOUNT_MISMATCH")
        if any(r != "amount_differs" for r in reasons) or not reasons:
            extra_doc_flags.append("PAYMENT_BILL_DATE_MISMATCH")
        payment_trust = 0.45

    # ── Step 8: Geo Intelligence ──────────────────────────────────────────
    geo_data = _get_geo_data(lat, lon)
    geo_multiplier = float(geo_data.get("location_multiplier", geo_data.get("geo_multiplier", 1.0)))

    # ── Step 9: Consolidated Fraud Flags & Trust Score ────────────────────
    fraud_check = _get_fraud_flags(
        vision,
        geo_data,
        bank_data["parsed"],
        bill_data["parsed"],
        ocr_bill_amount,
        inventory_days=inventory_days,
    )
    bank_trust = 1.0
    bank_tamper_signals: List[str] = list(bank_data.get("tamper_signals") or [])
    if bank_data.get("tamper_suspected"):
        if "BANK_STATEMENT_TAMPER_SUSPECTED" not in bank_tamper_signals:
            bank_tamper_signals.append("BANK_STATEMENT_TAMPER_SUSPECTED")
        if any("SUSPICIOUS_PDF_PRODUCER" in s for s in bank_tamper_signals):
            bank_trust = 0.15
        elif bank_data.get("balance_continuity_ok") is False:
            bank_trust = 0.40
        else:
            bank_trust = 0.25

    fraud_flags: List[str] = list(fraud_check["flags"])
    for extra in (
        exif_audit.get("flags", [])
        + dup_audit.get("flags", [])
        + video_res.get("flags", [])
        + extra_doc_flags
        + bank_tamper_signals
    ):
        if extra not in fraud_flags:
            fraud_flags.append(extra)

    if not fraud_flags:
        fraud_flags = ["No fraud indicators detected"]

    exif_trust = float(exif_audit.get("overall_confidence", 1.0))
    dup_trust = float(dup_audit.get("trust_score", 1.0))
    video_trust = float(video_res.get("trust_cap", 1.0))
    stock_trust = float(fraud_check.get("stock_trust", 1.0))
    if "potential_stock_staging" in truth_flags:
        stock_trust = min(stock_trust, 0.55)

    trust_score = round(
        max(0.0, min(exif_trust, dup_trust, video_trust, stock_trust, payment_trust, bank_trust)),
        3,
    )
    fraud_veto = bool(
        duplicate_detected
        or exif_audit.get("hard_fraud_veto")
        or video_res.get("context_mismatch")
        or trust_score <= 0.15
    )

    reason_codes = [
        f
        for f in (
            exif_audit.get("flags", [])
            + dup_audit.get("flags", [])
            + video_res.get("flags", [])
            + extra_doc_flags
            + bank_tamper_signals
        )
    ]
    if any("staging" in f.lower() for f in fraud_flags):
        reason_codes.append("STOCK_STAGING_MISMATCH")
    reason_codes = list(dict.fromkeys(reason_codes))

    # ── Step 10: CCC & Financial Underwriting ─────────────────────────────
    from logicengine import calculate_ccc
    ccc_value = calculate_ccc(inventory_days, receivable_days, payable_days)

    financials = _derive_financials(
        vision,
        geo_data,
        bank_data["parsed"],
        bill_data["parsed"],
        trust_score=trust_score,
        store_verified=True,
        fraud_veto=fraud_veto,
        veto_reasons=reason_codes,
        inventory_days=inventory_days,
        receivable_days=receivable_days,
        payable_days=payable_days,
        store_category=store_category,
    )

    # Absent documents lower confidence, never trust.
    missing_evidence = [
        label
        for label, absent in (
            ("bank_statement", not bank_data.get("parsed")),
            ("supplier_bill", not bill_data.get("parsed")),
            ("location", lat is None or lon is None),
        )
        if absent
    ]
    if "location" in missing_evidence:
        financials["confidence_score"] = round(min(float(financials["confidence_score"]), 0.70), 3)

    rejected = str(financials["decision_status"]).startswith("REJECTED_")
    model_estimate = None
    if not rejected:
        # Recorded for later comparison with real outcomes; it decides nothing.
        model_estimate = {
            "monthly_revenue": financials["monthly_revenue"],
            "features": financials.get("model_features", {}),
            "used_for_loan": False,
        }

    bank_inflow = float(bank_data.get("estimated_monthly_inflow") or 0.0)
    stock_value = float(vision.get("inventory_value_proxy", 0.0))
    if not rejected and bank_data.get("parsed") and bank_inflow > 0.0:
        if bank_contradicts_stock(bank_inflow, stock_based_revenue(stock_value, inventory_days)):
            if "No fraud indicators detected" in fraud_flags:
                fraud_flags = []
            if "BANK_VS_VISION_REVENUE_DIVERGENCE" not in fraud_flags:
                fraud_flags.append("BANK_VS_VISION_REVENUE_DIVERGENCE")
            if "BANK_VS_VISION_REVENUE_DIVERGENCE" not in reason_codes:
                reason_codes.append("BANK_VS_VISION_REVENUE_DIVERGENCE")
            trust_score = round(min(trust_score, 0.55), 3)
            financials["confidence_score"] = round(min(float(financials["confidence_score"]), 0.55), 3)

    # Sized last, so every trust penalty (including a bank mismatch) reaches the amount.
    loan_sizing = None
    if not rejected:
        loan_sizing = size_loan(
            stock_value=stock_value,
            turnover_days=inventory_days,
            bank_monthly_inflow=usable_bank_inflow(bank_data),
            store_category=store_category,
            ccc_days=float(ccc_value),
            population_density=float(geo_data.get("population_density", 1000.0) or 1000.0),
            trust_score=trust_score,
            location_verified=lat is not None and lon is not None and geo_data.get("geo_source") != "fallback",
            shelf_density=float(vision.get("shelf_density_index", 0.0)),
        )
        financials["monthly_revenue"] = loan_sizing["monthly_revenue"]
        financials["net_cash_flow"] = loan_sizing["net_monthly_income"]
        financials["recommended_loan_amount"] = loan_sizing["recommended_loan_amount"]
        financials["safe_loan_band"] = _loan_band_label(loan_sizing["recommended_loan_amount"])

    confidence = float(financials["confidence_score"])
    decision_status = str(financials["decision_status"])
    confidence, cal_meta = apply_dynamic_confidence_calibration(
        confidence,
        db=calibration_db,
        tenant_id=calibration_tenant_id,
        decision_status=decision_status,
    )

    shap_details = financials.get("shap_details") or {}
    attribution_mode = str(shap_details.get("attribution_mode", "heuristic_proxy"))
    if attribution_mode == "tree_shap" and shap_details.get("contributions"):
        shap = [
            {
                "feature": item["feature"],
                "value": float(item["value"]),
                "raw_feature": item.get("raw_feature"),
                "shap_inr": item.get("shap_inr"),
            }
            for item in shap_details["contributions"]
        ]
    elif decision_status.startswith("REJECTED_") or attribution_mode == "none_rejected":
        shap = []
        attribution_mode = "none_rejected"
    else:
        shap = _build_shap_contributions(vision, geo_multiplier, bill_data["parsed"], fraud_flags)
        attribution_mode = "heuristic_proxy"

    risk_flags = _build_risk_flags(
        fraud_flags,
        geo_data,
        vision,
        confidence,
        duplicate_detected=duplicate_detected,
        exif_flags=list(exif_audit.get("flags", [])),
    )

    high_risk_flags = [f for f in risk_flags if f["severity"] == "high"]
    if decision_status in ("REJECTED_FRAUD", "REJECTED_INVALID_EVIDENCE"):
        review_route = "Rejected"
        fraud_status = "Rejected — Critical Fraud / Evidence Veto"
    elif confidence >= 0.80 and trust_score >= 0.80 and not high_risk_flags:
        review_route = "Auto Approved"
        fraud_status = "No Flags Detected"
        decision_status = "AUTO_APPROVE"
    elif high_risk_flags or confidence < 0.55 or trust_score < 0.50:
        review_route = "Flagged"
        fraud_status = "Flags Detected — Investigation Required"
        decision_status = "MANUAL_REVIEW"
    else:
        review_route = "Manual Review"
        fraud_status = "No Critical Flags"
        decision_status = "MANUAL_REVIEW"

    recommended_action = decision_status
    if pilot_mode() and decision_status == "AUTO_APPROVE":
        decision_status = "MANUAL_REVIEW"
        review_route = "Manual Review"

    if decision_status.startswith("REJECTED_"):
        daily_sales_range = [0, 0]
        monthly_revenue_range = [0, 0]
        monthly_income_range = [0, 0]
    else:
        # Weaker evidence gives a wider range.
        margin = max(0.25, 1.0 - confidence) + (0.0 if bank_data.get("parsed") else 0.15)
        margin = min(margin, 0.90)
        rev = financials["monthly_revenue"]
        rev_min = int(rev * (1 - margin) / 1000) * 1000
        rev_max = int(rev * (1 + margin) / 1000) * 1000
        inc = financials["net_cash_flow"]
        inc_min = int(inc * (1 - margin) / 500) * 500
        inc_max = int(inc * (1 + margin) / 500) * 500
        daily_sales_range = [rev_min // 30, rev_max // 30]
        monthly_revenue_range = [rev_min, rev_max]
        monthly_income_range = [inc_min, inc_max]

    faces_blurred = 0
    if retain_thumbnail and image_paths:
        faces_blurred = _save_report_thumbnail(image_paths[0], session_id)

    data_provenance = {
        "geo_source": geo_data.get("geo_source", "fallback"),
        "ocr_status": ocr_status,
        "bank_parser_status": bank_data.get("status", "not_provided"),
        "bank_tamper_suspected": bool(bank_data.get("tamper_suspected", False)),
        "bank_balance_continuity_ok": bank_data.get("balance_continuity_ok"),
        "payment_reconciliation": payment_recon.get("status", "not_provided"),
        "video_status": video_res.get("status", "not_provided"),
        "vision_model": Path(str(vision.get("model_path") or "best.onnx")).name,
        "vision_runtime": get_vision_runtime(),
        "gatekeeper_backends": gatekeeper_res.get("gatekeeper_backends", {}),
        "attribution_mode": attribution_mode,
        "shap_base_value": shap_details.get("base_value"),
        "calibration_status": cal_meta.get("calibration_status", "uncalibrated_proxy_v1"),
        "calibration_multiplier": cal_meta.get("confidence_multiplier", 1.0),
        "calibration_samples": cal_meta.get("sample_count", 0),
        "vision_valuation_mode": vision.get("calibration_note", "uncalibrated_unit_proxy_120_inr"),
        "faces_blurred": faces_blurred,
        "missing_evidence": missing_evidence,
        "live_capture": "live_capture_unverified" in exif_audit.get("flags", []),
        "consent_granted": bool(consent_granted),
        "consent_id": consent_id,
    }

    resp = PredictionResponse(
        session_id=session_id,
        inventory_days=inventory_days,
        receivable_days=receivable_days,
        payable_days=payable_days,
        monthly_revenue=financials["monthly_revenue"],
        net_cash_flow=financials["net_cash_flow"],
        daily_sales_range=daily_sales_range,
        monthly_revenue_range=monthly_revenue_range,
        monthly_income_range=monthly_income_range,
        safe_loan_band=financials["safe_loan_band"],
        recommended_loan_amount=financials["recommended_loan_amount"],
        confidence_score=confidence,
        trust_score=trust_score,
        ccc_tier=str(financials.get("ccc_tier", "N/A")),
        ccc_value=float(ccc_value),
        location_tier=str(geo_data.get("location_tier", "medium")),
        geo_multiplier=geo_multiplier,
        decision_status=decision_status,
        reason_codes=list(dict.fromkeys(reason_codes + financials.get("reason_codes", []))),
        fraud_status=fraud_status,
        review_route=review_route,
        fraud_flags=fraud_flags,
        exif_flags=list(exif_audit.get("flags", [])),
        duplicate_detected=duplicate_detected,
        vision_features=VisionFeatures(**vision),
        geo_features=GeoFeatures(
            location_tier=str(geo_data.get("location_tier", "medium")),
            geo_multiplier=geo_multiplier,
            area_type=str(geo_data.get("area_type", "unknown")),
            competition_density=float(geo_data.get("competition_density", 0.0)),
            latitude=lat,
            longitude=lon,
            geo_source=str(geo_data.get("geo_source", "fallback")),
            demand_score=float(geo_data.get("demand_score", 0.0)),
            population_density=float(geo_data.get("population_density", 0.0)),
            node_density=float(geo_data.get("node_density", 0.0)),
            poi_count=float(geo_data.get("poi_count", 0.0)),
            data_confidence=str(geo_data.get("data_confidence", "low")),
            city_name=geo_data.get("city_name"),
        ),
        shap_contributions=[ShapContribution(**s) for s in shap],
        risk_flags=[RiskFlag(**r) for r in risk_flags],
        raw_metadata=RawMetadata(
            mode="yolo",
            processed_images=vision.get("images_analyzed", len(image_paths)),
            yolo_model=vision.get("model_path", "best.pt"),
            lat=lat,
            lon=lon,
        ),
        video_analysis=video_res,
        bank_analysis=bank_data if bank_path else None,
        payment_reconciliation=payment_recon if (bill_path or receipt_path) else None,
        data_provenance=data_provenance,
        recommended_action=recommended_action,
        loan_sizing=loan_sizing,
        model_estimate=model_estimate,
    )
    return resp, dup_audit


@app.post("/predict", response_model=PredictionResponse, dependencies=[Depends(demo_rate_limit)])
async def predict(
    store_photos: List[UploadFile] = File(..., description="3–5 store interior images (JPG/PNG)"),
    bank_statement: Optional[UploadFile] = File(None, description="Bank statement PDF (Optional)"),
    supplier_bill: Optional[UploadFile] = File(None, description="Supplier bill image (JPG/PNG) (Optional)"),
    payment_receipt: Optional[UploadFile] = File(None, description="Optional payment receipt image (JPG/PNG)"),
    lat: Optional[float] = Form(None, description="Store latitude"),
    lon: Optional[float] = Form(None, description="Store longitude"),
    inventory_days: Optional[float] = Form(None, description="Working capital: inventory days"),
    receivable_days: Optional[float] = Form(None, description="Working capital: receivable days"),
    payable_days: Optional[float] = Form(None, description="Working capital: payable days"),
    shop_video: Optional[UploadFile] = File(None, description="Optional 1-minute shop video (MP4/MOV/AVI/MKV)"),
    consent_granted: bool = Form(True, description="DPDP merchant consent confirmation"),
    consent_id: Optional[str] = Form(None, description="Client DPDP consent receipt ID"),
    capture_token: Optional[str] = Form(None, description="Token from /capture-token for in-app camera photos"),
    store_category: str = Form("Balanced", description="Store category; sets the margin assumption"),
):
    """Main underwriting endpoint with Stage-1 gatekeeper and hard fraud vetos."""
    if len(store_photos) < 3:
        raise HTTPException(status_code=400, detail=f"Minimum 3 store photos required. Got {len(store_photos)}.")
    if len(store_photos) > 5:
        raise HTTPException(status_code=400, detail=f"Maximum 5 store photos allowed. Got {len(store_photos)}.")
    if store_category not in STORE_CATEGORIES:
        raise HTTPException(400, f"store_category must be one of: {', '.join(STORE_CATEGORIES)}.")

    def _is_pdf(upload: UploadFile) -> bool:
        ct = (upload.content_type or "").lower()
        fn = (upload.filename or "").lower()
        return "pdf" in ct or fn.endswith(".pdf")

    def _is_image(upload: UploadFile) -> bool:
        ct = (upload.content_type or "").lower()
        fn = (upload.filename or "").lower()
        return any(x in ct for x in ["jpeg", "jpg", "png"]) or fn.endswith((".jpg", ".jpeg", ".png"))

    def _is_video(upload: UploadFile) -> bool:
        ct = (upload.content_type or "").lower()
        fn = (upload.filename or "").lower()
        return ct.startswith("video/") or fn.endswith((".mp4", ".mov", ".avi", ".mkv"))

    if bank_statement is not None and not _is_pdf(bank_statement):
        raise HTTPException(400, "bank_statement must be a PDF file.")
    if supplier_bill is not None and not _is_image(supplier_bill):
        raise HTTPException(400, "supplier_bill must be a JPG or PNG image.")
    if payment_receipt is not None and not _is_image(payment_receipt):
        raise HTTPException(400, "payment_receipt must be a JPG or PNG image.")
    if shop_video is not None and not _is_video(shop_video):
        raise HTTPException(400, "shop_video must be MP4, MOV, AVI, or MKV.")
    for i, photo in enumerate(store_photos):
        if not _is_image(photo):
            raise HTTPException(400, f"store_photos[{i}] must be JPG or PNG.")

    session_id = uuid.uuid4().hex
    session_dir = TEMP_UPLOADS_DIR / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    image_paths: List[str] = []
    original_filenames: List[str] = []
    bank_path: Optional[str] = None
    bill_path: Optional[str] = None
    receipt_path: Optional[str] = None
    video_path: Optional[str] = None

    try:
        for i, photo in enumerate(store_photos):
            orig = photo.filename or f"store_{i}.jpg"
            ext = Path(orig).suffix or ".jpg"
            dest = session_dir / f"store_{i}{ext}"
            save_upload(photo, dest)
            image_paths.append(str(dest))
            original_filenames.append(orig)

        if bank_statement is not None:
            bank_dest = session_dir / "bank_statement.pdf"
            save_upload(bank_statement, bank_dest)
            bank_path = str(bank_dest)

        if supplier_bill is not None:
            ext = Path(supplier_bill.filename or "bill.jpg").suffix or ".jpg"
            bill_dest = session_dir / f"supplier_bill{ext}"
            save_upload(supplier_bill, bill_dest)
            bill_path = str(bill_dest)

        if payment_receipt is not None:
            rec_ext = Path(payment_receipt.filename or "receipt.jpg").suffix or ".jpg"
            rec_dest = session_dir / f"payment_receipt{rec_ext}"
            save_upload(payment_receipt, rec_dest)
            receipt_path = str(rec_dest)

        if shop_video is not None:
            vid_ext = Path(shop_video.filename or "video.mp4").suffix or ".mp4"
            vid_dest = session_dir / f"shop_video{vid_ext}"
            save_upload(shop_video, vid_dest)
            video_path = str(vid_dest)

        cal_db = None
        try:
            from sqlalchemy import inspect as sa_inspect
            sess = get_session_factory()()
            if sa_inspect(sess.get_bind()).has_table("loan_outcomes"):
                cal_db = sess
            else:
                sess.close()
        except Exception:
            cal_db = None

        capture_id = consume_capture_token(capture_token)
        assessed = False
        try:
            resp, _ = await run_heavy(
                execute_underwriting_session,
                session_id=session_id,
                session_dir=session_dir,
                image_paths=image_paths,
                original_filenames=original_filenames,
                bank_path=bank_path,
                bill_path=bill_path,
                receipt_path=receipt_path,
                video_path=video_path,
                lat=lat,
                lon=lon,
                inventory_days=inventory_days,
                receivable_days=receivable_days,
                payable_days=payable_days,
                duplicate_auditor=None,
                retain_thumbnail=True,
                calibration_db=cal_db,
                calibration_tenant_id=None,
                consent_granted=consent_granted,
                consent_id=consent_id,
                live_capture=capture_id is not None,
                store_category=store_category,
            )
            assessed = True
            save_demo_result(session_id, resp.model_dump(mode="json"))
            return resp
        finally:
            if not assessed:
                release_capture_token(capture_id)
            if cal_db is not None:
                try:
                    cal_db.close()
                except Exception:
                    pass

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"[{session_id}] Unhandled error in /predict: {e}")
        raise HTTPException(status_code=500, detail="Underwriting pipeline error.")
    finally:
        try:
            shutil.rmtree(session_dir, ignore_errors=True)
        except Exception:
            pass


@app.post("/capture-token", dependencies=[Depends(demo_rate_limit)])
def create_capture_token():
    """Issued when the in-app camera opens; single use."""
    return {"capture_token": issue_capture_token()}


# ── Standalone utility endpoints ──────────────────────────────────────────────

@app.post("/vision/analyze", dependencies=[Depends(demo_rate_limit)])
def analyze_single_image(file: UploadFile = File(...)):
    """Standalone YOLO + Stage-1 gatekeeper endpoint for a single image."""
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(400, "File must be an image (JPG/PNG).")

    session_dir = TEMP_UPLOADS_DIR / uuid.uuid4().hex
    session_dir.mkdir(parents=True, exist_ok=True)

    try:
        ext = Path(file.filename or "img.jpg").suffix or ".jpg"
        img_path = session_dir / f"image{ext}"
        save_upload(file, img_path)

        if strict_models() and missing_models():
            raise HTTPException(503, {"error": "GATEKEEPER_UNAVAILABLE"})
        integrity = precheck_batch_integrity([str(img_path)])
        if not integrity["passed"]:
            raise HTTPException(
                status_code=422,
                detail={"error": "INVALID_IMAGE", "reason_codes": integrity["reason_codes"]},
            )
        features = extract_vision_features([str(img_path)])
        per_img = features["per_image"][0] if features.get("per_image") else {}
        gk = evaluate_single_image(
            str(img_path),
            retail_detections=per_img.get("detections"),
            retail_shelf_density=per_img.get("shelf_density"),
        )
        return {"status": "success", "gatekeeper": gk, "features": features}
    except VisionUnavailableError as vue:
        raise HTTPException(status_code=503, detail=str(vue))
    except VisionInferenceError as vie:
        raise HTTPException(status_code=422, detail=str(vie))
    finally:
        shutil.rmtree(session_dir, ignore_errors=True)


@app.post("/bank/parse", dependencies=[Depends(demo_rate_limit)])
def parse_bank_statement(file: UploadFile = File(...)):
    """Standalone bank statement parsing endpoint."""
    if not file.content_type or "pdf" not in file.content_type.lower():
        raise HTTPException(400, "File must be a PDF.")

    session_dir = TEMP_UPLOADS_DIR / uuid.uuid4().hex
    session_dir.mkdir(parents=True, exist_ok=True)

    try:
        dest = session_dir / "statement.pdf"
        save_upload(file, dest)
        result = _process_bank_statement(str(dest))
        return {"status": "success", "data": result}
    finally:
        shutil.rmtree(session_dir, ignore_errors=True)


if __name__ == "__main__":
    uvicorn.run(
        "api:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
        log_level="info",
    )
