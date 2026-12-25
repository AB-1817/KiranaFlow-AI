"""Optional components: each sets an *_AVAILABLE flag when it cannot be imported."""

from __future__ import annotations

import logging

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
        reconcile_bill_and_payment,
    )
    from ocr_processor import process_payment_receipt as _ocr_process_receipt
    from ocr_processor import process_supplier_bill as _ocr_process_bill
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
