"""Fusion engine for KiranaFlow AI backend.

Assembles all 14 aligned features for kirana_model.pkl, runs XGBoost prediction,
computes true shap.TreeExplainer attributions, applies CCC adjustment, and
enforces zero-supply and fraud trust vetos.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from logicengine import adjust_loan_based_on_ccc, calculate_ccc

logger = logging.getLogger("kiranaflow.fusion")

BACKEND_DIR = Path(__file__).resolve().parent
MODEL_PKL_PATH = BACKEND_DIR / "models" / "kirana_model.pkl"

_pkl_model: Optional[Any] = None
_shap_explainer: Optional[Any] = None

MIN_VALID_SHELF_DENSITY = 0.02
MIN_TRUST_ELIGIBLE = 0.15

_FEATURE_DISPLAY_NAMES = {
    "shelf_density": "Shelf Density",
    "sku_diversity": "SKU Diversity",
    "inventory_val": "Inventory Proxy",
    "freshness_score": "Stock Freshness",
    "brand_visibility": "Brand / Product Visibility",
    "shelf_layers": "Shelf Layers",
    "promo_presence": "Promo Presence",
    "footfall_nodes": "Footfall & Road Nodes",
    "comp_density": "Competition Density",
    "road_width": "Road Width",
    "dist_to_bank": "Distance to Bank/ATM",
    "res_density": "Residential Density",
    "comm_prox": "Commercial Activity Proximity",
    "area_affluence": "Area Affluence (Income)",
}


def load_pkl_model() -> Optional[Any]:
    """Load kirana_model.pkl once and cache the singleton."""
    global _pkl_model
    if _pkl_model is not None:
        return _pkl_model

    try:
        import joblib
    except ImportError:
        logger.warning("joblib not installed — pkl model unavailable")
        return None

    if not MODEL_PKL_PATH.exists():
        logger.warning(f"kirana_model.pkl not found at {MODEL_PKL_PATH}")
        return None

    try:
        _pkl_model = joblib.load(str(MODEL_PKL_PATH))
        logger.info(f"kirana_model.pkl loaded from {MODEL_PKL_PATH}")
        return _pkl_model
    except Exception as e:
        logger.error(f"Failed to load kirana_model.pkl: {e}")
        return None


def _get_tree_explainer(model: Any) -> Optional[Any]:
    """Lazily initialize shap.TreeExplainer for kirana_model.pkl."""
    global _shap_explainer
    if _shap_explainer is not None:
        return _shap_explainer
    try:
        import shap
        _shap_explainer = shap.TreeExplainer(model)
        return _shap_explainer
    except Exception as e:
        logger.warning(f"SHAP TreeExplainer unavailable: {e}")
        return None


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        val = float(value)
        return default if math.isnan(val) else val
    except (TypeError, ValueError):
        return default


CATEGORY_MARGINS = {
    "Staples-heavy": 0.055,
    "Balanced": 0.10,
    "FMCG-dominant": 0.15,
    "Specialist": 0.18,
}


def calculate_net_income(revenue: float, category_mix: str) -> float:
    rate = CATEGORY_MARGINS.get(category_mix, 0.10)
    return float(revenue) * float(rate)


def _model_feature_names(model: Any) -> List[str]:
    names = getattr(model, "feature_names_in_", None)
    if names is not None:
        return [str(x) for x in list(names)]
    return [
        "shelf_density",
        "sku_diversity",
        "inventory_val",
        "freshness_score",
        "brand_visibility",
        "shelf_layers",
        "promo_presence",
        "footfall_nodes",
        "comp_density",
        "road_width",
        "dist_to_bank",
        "res_density",
        "comm_prox",
        "area_affluence",
    ]


def _build_feature_row(
    model: Any,
    vision_features: Dict[str, Any],
    geo_features: Dict[str, Any],
) -> Dict[str, float]:
    """Map vision + geo bundles onto the exact 14 scales expected by kirana_model.pkl."""
    vf = vision_features or {}
    gf = geo_features or {}
    signals = gf.get("signal_scores") or {}

    detections = _safe_float(vf.get("total_product_detections", vf.get("total_products_detected")), 0.0)
    shelf_density = min(1.0, max(0.0, _safe_float(vf.get("shelf_density_index", vf.get("shelf_density")), 0.0)))
    sku_diversity = max(0.0, _safe_float(vf.get("sku_diversity_proxy", vf.get("sku_diversity")), 0.0))
    inventory_val = max(0.0, _safe_float(vf.get("inventory_value_proxy", vf.get("inventory_val")), 0.0))
    brand_visibility = min(1.0, max(0.0, _safe_float(vf.get("brand_visibility"), min(1.0, detections / 120.0))))
    shelf_layers = max(0.0, _safe_float(vf.get("shelf_layers"), max(1.0, min(9.0, detections / 24.0)) if detections > 0 else 0.0))
    freshness_score = _safe_float(
        vf.get("freshness_score"),
        round(min(1.0, 0.65 + shelf_density * 0.5), 4) if detections > 0 else 0.0,
    )
    promo_presence = _safe_float(vf.get("promo_presence"), 1.0 if detections >= 15 else 0.0)

    # Geo mapping calibrated to kirana_model.pkl tree split ranges
    raw_nodes = _safe_float(gf.get("footfall_nodes", gf.get("node_density")), 0.0)
    footfall_nodes = round(min(995.0, max(0.0, raw_nodes)), 2)

    raw_comp = _safe_float(gf.get("comp_density", gf.get("competition_density")), 0.0)
    # Tree splits for comp_density span [0.04 .. 9.95]
    comp_density = round(min(10.0, max(0.0, raw_comp * 0.4 if raw_comp > 10.0 else raw_comp)), 3)

    road_width = _safe_float(gf.get("road_width"), 0.0)
    if road_width <= 0 and footfall_nodes > 0:
        road_width = round(min(28.0, max(5.5, 6.0 + (footfall_nodes / 50.0))), 2)

    dist_to_bank = _safe_float(gf.get("dist_to_bank"), 1000.0)
    dist_to_bank = round(max(20.0, min(1990.0, dist_to_bank)), 1)

    pop_density = _safe_float(gf.get("population_density", gf.get("pop_density")), 0.0)
    res_density = _safe_float(
        gf.get("res_density"),
        _safe_float(signals.get("population_score"), math.sqrt(min(max(pop_density, 0.0) / 30000.0, 1.0))),
    )

    poi_count = _safe_float(gf.get("poi_count"), 0.0)
    comm_prox = _safe_float(
        gf.get("comm_prox"),
        _safe_float(signals.get("commercial_activity_score"), math.sqrt(min(max(poi_count, 0.0) / 2000.0, 1.0))),
    )

    area_affluence = _safe_float(
        gf.get("area_affluence"),
        _safe_float(gf.get("income_proxy"), _safe_float(signals.get("income_score"), 0.35)),
    )

    mapped = {
        "shelf_density": shelf_density,
        "sku_diversity": sku_diversity,
        "inventory_val": inventory_val,
        "freshness_score": freshness_score,
        "brand_visibility": brand_visibility,
        "shelf_layers": shelf_layers,
        "promo_presence": promo_presence,
        "footfall_nodes": footfall_nodes,
        "comp_density": comp_density,
        "road_width": road_width,
        "dist_to_bank": dist_to_bank,
        "res_density": round(min(1.0, max(0.0, res_density)), 4),
        "comm_prox": round(min(1.0, max(0.0, comm_prox)), 4),
        "area_affluence": round(min(1.0, max(0.0, area_affluence)), 4),
    }

    feature_names = _model_feature_names(model)
    return {name: _safe_float(mapped.get(name), 0.0) for name in feature_names}


def compute_real_shap(
    model: Any,
    feature_row: Dict[str, float],
    feature_names: List[str],
) -> Dict[str, Any]:
    """Compute exact TreeExplainer SHAP values on the 14-feature vector."""
    explainer = _get_tree_explainer(model)
    if explainer is None or not feature_names:
        return {
            "attribution_mode": "heuristic_proxy",
            "base_value": 0.0,
            "contributions": [],
            "raw_shap": {},
        }

    X = pd.DataFrame([feature_row], columns=feature_names)
    shap_vals = np.asarray(explainer.shap_values(X), dtype=float)[0]
    exp_val = explainer.expected_value
    if isinstance(exp_val, (np.ndarray, list)):
        base_val = float(np.asarray(exp_val).ravel()[0])
    else:
        base_val = float(exp_val)

    denom = max(abs(base_val), 1.0)
    raw_shap: Dict[str, float] = {}
    items: List[Dict[str, Any]] = []

    for fname, sv in zip(feature_names, shap_vals):
        sv_f = float(sv)
        raw_shap[fname] = round(sv_f, 2)
        items.append({
            "feature": _FEATURE_DISPLAY_NAMES.get(fname, fname),
            "raw_feature": fname,
            "value": round(sv_f / denom, 4),
            "shap_inr": round(sv_f, 2),
        })

    # Return top impactful drivers sorted by magnitude (plus exact additivity check)
    items.sort(key=lambda x: abs(x["shap_inr"]), reverse=True)
    return {
        "attribution_mode": "tree_shap",
        "base_value": round(base_val, 2),
        "prediction_check": round(base_val + float(np.sum(shap_vals)), 2),
        "contributions": items,
        "raw_shap": raw_shap,
    }


def _rejected_output(
    *,
    decision_status: str,
    reason_codes: List[str],
    feature_names: List[str],
    feature_vector: Dict[str, float],
    ccc_value: float,
    trust_score: float,
    fraud_flag: Optional[str],
    heuristic_mode: bool = False,
) -> Dict[str, Any]:
    return {
        "feature_names": feature_names,
        "feature_vector": feature_vector,
        "estimated_revenue": 0.0,
        "net_income": 0.0,
        "base_loan": 0.0,
        "ccc": float(ccc_value),
        "ccc_adjustment": {
            "adjusted_loan": 0.0,
            "adjustment_factor": 0.0,
            "population_tier": "N/A",
            "ccc_tier": "ineligible",
            "base_loan": 0.0,
        },
        "ccc_adjusted_loan": 0.0,
        "trust_score": float(trust_score),
        "final_loan": 0.0,
        "adjusted_loan": 0.0,
        "ccc_tier": "ineligible",
        "fraud_flag": fraud_flag,
        "decision_status": decision_status,
        "reason_codes": list(dict.fromkeys(reason_codes)),
        "heuristic_mode": heuristic_mode,
        "shap_details": {
            "attribution_mode": "none_rejected",
            "base_value": 0.0,
            "contributions": [],
            "raw_shap": {},
        },
    }


def assemble_underwriting_output(
    *,
    model: Any,
    category_mix: str = "Balanced",
    vision_features: Dict[str, Any],
    geo_features: Dict[str, Any],
    trust_score: float = 1.0,
    ccc_value: Optional[Any] = None,
    fraud_flag: Optional[str] = None,
    inventory_days: Optional[Any] = None,
    receivable_days: Optional[Any] = None,
    payable_days: Optional[Any] = None,
    store_verified: bool = True,
    fraud_veto: bool = False,
    veto_reasons: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Assemble full underwriting result with 14-feature alignment, real SHAP, and hard vetos."""
    trust = float(max(0.0, min(1.0, _safe_float(trust_score, 1.0))))
    feature_names = _model_feature_names(model)
    row = _build_feature_row(model, vision_features, geo_features)

    if ccc_value is None:
        ccc_value = calculate_ccc(inventory_days, receivable_days, payable_days)
    ccc_value_f = float(_safe_float(ccc_value, 0.0))

    detections = int(_safe_float(
        vision_features.get("total_product_detections", vision_features.get("total_products_detected")),
        0,
    ))
    shelf_density = _safe_float(
        vision_features.get("shelf_density_index", vision_features.get("shelf_density")),
        0.0,
    )

    if not store_verified or detections <= 0 or shelf_density < MIN_VALID_SHELF_DENSITY:
        reasons = list(veto_reasons or [])
        if not store_verified and "NON_STORE_IMAGE_DETECTED" not in reasons:
            reasons.append("STORE_VERIFICATION_FAILED")
        if detections <= 0 or shelf_density < MIN_VALID_SHELF_DENSITY:
            reasons.append("INSUFFICIENT_SUPPLY_EVIDENCE")
        return _rejected_output(
            decision_status="REJECTED_INVALID_EVIDENCE",
            reason_codes=reasons,
            feature_names=feature_names,
            feature_vector=row,
            ccc_value=ccc_value_f,
            trust_score=trust,
            fraud_flag=fraud_flag or "REJECTED_INVALID_EVIDENCE",
        )

    if fraud_veto or trust <= MIN_TRUST_ELIGIBLE:
        reasons = list(veto_reasons or [])
        if not reasons:
            reasons.append("CRITICAL_FRAUD_TRUST_VETO")
        return _rejected_output(
            decision_status="REJECTED_FRAUD",
            reason_codes=reasons,
            feature_names=feature_names,
            feature_vector=row,
            ccc_value=ccc_value_f,
            trust_score=trust,
            fraud_flag=fraud_flag or "CRITICAL_FRAUD_TRUST_SCORE_ZERO",
        )

    X = pd.DataFrame([row], columns=feature_names)
    final_input = X.to_numpy(dtype=float)

    est_revenue = max(0.0, float(model.predict(final_input)[0]))
    shap_details = compute_real_shap(model, row, feature_names)
    net_income = calculate_net_income(est_revenue, category_mix)
    max_emi = net_income * 0.40
    base_loan = float(max_emi * 12)

    pop_density = _safe_float(
        geo_features.get("population_density", geo_features.get("pop_density", 1000.0)),
        1000.0,
    )
    ccc_result = adjust_loan_based_on_ccc(ccc_value_f, base_loan, population_density=pop_density)
    ccc_adjusted_loan = float(ccc_result.get("adjusted_loan", base_loan))
    final_loan = float(ccc_adjusted_loan * trust)

    decision_status = "AUTO_APPROVE" if trust >= 0.80 else "MANUAL_REVIEW"

    return {
        "feature_names": feature_names,
        "feature_vector": row,
        "estimated_revenue": est_revenue,
        "net_income": net_income,
        "base_loan": base_loan,
        "ccc": ccc_value_f,
        "ccc_adjustment": ccc_result,
        "ccc_adjusted_loan": ccc_adjusted_loan,
        "trust_score": trust,
        "final_loan": final_loan,
        "adjusted_loan": final_loan,
        "ccc_tier": str(ccc_result.get("ccc_tier", "")),
        "fraud_flag": fraud_flag,
        "decision_status": decision_status,
        "reason_codes": list(veto_reasons or []),
        "heuristic_mode": False,
        "shap_details": shap_details,
    }


def assemble_from_heuristics(
    vision_features: Dict[str, Any],
    geo_features: Dict[str, Any],
    category_mix: str = "Balanced",
    ccc_value: float = 0.0,
    trust_score: float = 1.0,
    store_verified: bool = True,
    fraud_veto: bool = False,
    veto_reasons: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Rule-based fallback when kirana_model.pkl is unavailable."""
    trust = float(max(0.0, min(1.0, _safe_float(trust_score, 1.0))))
    detections = _safe_float(
        vision_features.get("total_product_detections", vision_features.get("total_products_detected")),
        0.0,
    )
    density = _safe_float(
        vision_features.get("shelf_density_index", vision_features.get("shelf_density")),
        0.0,
    )

    if not store_verified or detections <= 0 or density < MIN_VALID_SHELF_DENSITY:
        reasons = list(veto_reasons or []) + ["INSUFFICIENT_SUPPLY_EVIDENCE"]
        return _rejected_output(
            decision_status="REJECTED_INVALID_EVIDENCE",
            reason_codes=reasons,
            feature_names=[],
            feature_vector={},
            ccc_value=ccc_value,
            trust_score=trust,
            fraud_flag="REJECTED_INVALID_EVIDENCE",
            heuristic_mode=True,
        )

    if fraud_veto or trust <= MIN_TRUST_ELIGIBLE:
        reasons = list(veto_reasons or []) + ["CRITICAL_FRAUD_TRUST_VETO"]
        return _rejected_output(
            decision_status="REJECTED_FRAUD",
            reason_codes=reasons,
            feature_names=[],
            feature_vector={},
            ccc_value=ccc_value,
            trust_score=trust,
            fraud_flag="CRITICAL_FRAUD_TRUST_SCORE_ZERO",
            heuristic_mode=True,
        )

    geo_mult = _safe_float(
        geo_features.get("location_multiplier", geo_features.get("geo_multiplier", 1.0)), 1.0
    )
    pop_density = _safe_float(geo_features.get("population_density", 1000.0), 1000.0)

    density_lift = 1.0 + density * 2.0
    est_revenue = int(detections * 1_200 * density_lift * geo_mult)
    est_revenue = max(25_000, min(est_revenue, 600_000))

    margin = CATEGORY_MARGINS.get(category_mix, 0.10)
    net_income = est_revenue * margin
    base_loan = net_income * 0.40 * 12

    ccc_result = adjust_loan_based_on_ccc(ccc_value, base_loan, population_density=pop_density)
    ccc_adjusted_loan = float(ccc_result.get("adjusted_loan", base_loan))
    final_loan = ccc_adjusted_loan * trust
    decision_status = "AUTO_APPROVE" if trust >= 0.80 else "MANUAL_REVIEW"

    return {
        "feature_names": [],
        "feature_vector": {},
        "estimated_revenue": float(est_revenue),
        "net_income": float(net_income),
        "base_loan": float(base_loan),
        "ccc": ccc_value,
        "ccc_adjustment": ccc_result,
        "ccc_adjusted_loan": ccc_adjusted_loan,
        "trust_score": trust,
        "final_loan": final_loan,
        "adjusted_loan": final_loan,
        "ccc_tier": str(ccc_result.get("ccc_tier", "")),
        "fraud_flag": None,
        "decision_status": decision_status,
        "reason_codes": list(veto_reasons or []),
        "heuristic_mode": True,
        "shap_details": {
            "attribution_mode": "heuristic_proxy",
            "base_value": 0.0,
            "contributions": [],
            "raw_shap": {},
        },
    }
