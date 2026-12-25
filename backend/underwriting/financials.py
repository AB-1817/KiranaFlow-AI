"""Signals to money: fraud flags, geo, financials and risk flags."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from underwriting.deps import (
    FRAUD_AVAILABLE,
    FUSION_AVAILABLE,
    GEO_AVAILABLE,
    assemble_from_heuristics,
    assemble_underwriting_output,
    build_geo_feature_bundle,
    fraud_detector,
    load_pkl_model,
)

logger = logging.getLogger("kiranaflow.api")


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
