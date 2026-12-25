"""KiranaFlow AI — FastAPI Backend
Remote cash-flow underwriting for Kirana stores via Vision + Geo Intelligence.

Run with:
    uvicorn api:app --reload --host 0.0.0.0 --port 8000"""

from __future__ import annotations

import logging
import os
import shutil
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Optional

import uvicorn
from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text

import storage
from assessment_service import process_pending_jobs, purge_expired_media_artifacts
from capture import consume_capture_token, issue_capture_token, release_capture_token
from concurrency import run_heavy
from db import get_engine, get_session_factory, init_db
from demo import (
    demo_rate_limit,
    load_demo_result,
    purge_expired_demo_results,
    save_demo_result,
)
from gatekeeper import (
    evaluate_single_image,
    get_gatekeeper_status,
    missing_models,
    precheck_batch_integrity,
    strict_models,
)
from observability import RequestIdMiddleware, configure_error_alerts, configure_logging
from privacy import face_blur_available
from sizing import (
    STORE_CATEGORIES,
)
from underwriting import paths
from underwriting.deps import (
    AUDITOR_AVAILABLE,
    BANK_PARSER_AVAILABLE,
    FRAUD_AVAILABLE,
    FUSION_AVAILABLE,
    GEO_AVAILABLE,
    OCR_AVAILABLE,
    PDFPLUMBER_AVAILABLE,
    is_ocr_ready,
    load_pkl_model,
)
from underwriting.pipeline import _process_bank_statement, execute_underwriting_session
from underwriting.schemas import PredictionResponse
from uploads import RequestSizeLimitMiddleware, save_upload
from v1 import router as v1_router
from vision import (
    YOLO_AVAILABLE,
    VisionInferenceError,
    VisionUnavailableError,
    _resolve_model_path,
    extract_vision_features,
    get_vision_runtime,
)

configure_logging()


logger = logging.getLogger("kiranaflow.api")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logger.info("KiranaFlow AI backend starting up...")
    configure_error_alerts()
    init_db()
    purge_expired_media_artifacts(paths.TEMP_UPLOADS_DIR, paths.REPORT_THUMBS_DIR)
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
            storefront_image_path=storage.fetch_thumbnail(paths.REPORT_THUMBS_DIR, body.session_id),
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
    session_dir = paths.TEMP_UPLOADS_DIR / session_id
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

    session_dir = paths.TEMP_UPLOADS_DIR / uuid.uuid4().hex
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

    session_dir = paths.TEMP_UPLOADS_DIR / uuid.uuid4().hex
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
