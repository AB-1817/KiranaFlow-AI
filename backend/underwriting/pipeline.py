"""The fail-closed underwriting pipeline used by /predict and /v1/assessments."""

from __future__ import annotations

import logging
import time
from borrower import explain
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import HTTPException
from PIL import Image

import storage
from calibration import apply_dynamic_confidence_calibration
from gatekeeper import (
    GatekeeperUnavailableError,
    evaluate_single_image,
    missing_models,
    precheck_batch_integrity,
    strict_models,
    validate_store_batch,
)
from privacy import blur_faces_in_pil_image, face_blur_available
from sizing import (
    bank_contradicts_stock,
    pilot_mode,
    size_loan,
    stock_based_revenue,
    usable_bank_inflow,
)
from underwriting import paths
from underwriting.deps import (
    AUDITOR_AVAILABLE,
    BANK_PARSER_AVAILABLE,
    FRAUD_AVAILABLE,
    OCR_AVAILABLE,
    _ocr_process_bill,
    _ocr_process_receipt,
    audit_batch_duplicates,
    audit_image_batch,
    parse_bank_statement_pdf,
    reconcile_bill_and_payment,
    run_truth_layer,
)
from underwriting.financials import (
    _build_risk_flags,
    _build_shap_contributions,
    _derive_financials,
    _get_fraud_flags,
    _get_geo_data,
    _loan_band_label,
)
from underwriting.schemas import (
    GeoFeatures,
    PredictionResponse,
    RawMetadata,
    RiskFlag,
    ShapContribution,
    VisionFeatures,
)
from vision import (
    VisionInferenceError,
    VisionUnavailableError,
    extract_vision_features,
    get_vision_runtime,
    verify_shop_video,
)

logger = logging.getLogger("kiranaflow.api")


# ── Utility functions ─────────────────────────────────────────────────────────
def _save_report_thumbnail(src_image_path: str, session_id: str) -> int:
    """Save a PII-blurred storefront thumbnail for /generate_report and purge stale thumbnails."""
    now = time.time()
    for p in paths.REPORT_THUMBS_DIR.glob("*.jpg"):
        try:
            if now - p.stat().st_mtime > paths.THUMB_TTL_SECONDS:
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
            thumb_path = paths.REPORT_THUMBS_DIR / f"{session_id}.jpg"
            blurred_thumb.save(thumb_path, format="JPEG", quality=85)
            storage.publish_thumbnail(thumb_path)
            return faces_blurred
    except Exception as e:
        logger.debug(f"[{session_id}] Could not create report thumbnail: {e}")
        return 0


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
                "borrower_explanation": explain(integrity_res["reason_codes"]),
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
                "borrower_explanation": explain(gatekeeper_res["reason_codes"]),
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
