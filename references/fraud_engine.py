"""Fraud detection rules for KiranaFlow AI with population-aware calibration."""

from __future__ import annotations

from typing import Any, Dict, Optional

import json
from pathlib import Path

import imagehash
from PIL import Image


def _safe_float(value: Any, default: float = 0.0) -> float:
    """Convert an input to float safely."""
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _get_population_tier(population_density: Any) -> str:
    """Classify location by population density.

    Args:
        population_density: Population per sq km.

    Returns:
        Tier: "urban", "suburban", "rural"
    """
    density = _safe_float(population_density, 0.0)
    if density > 5000:
        return "urban"
    elif density > 1000:
        return "suburban"
    else:
        return "rural"


def get_fraud_thresholds(population_density: Any = 1000.0) -> Dict[str, float]:
    """Get fraud detection thresholds calibrated by population density.

    Urban areas have stricter thresholds (more competitors, more scrutiny).
    Rural areas have looser thresholds (fewer reference points).

    Args:
        population_density: Population per sq km.

    Returns:
        Dict with mismatch_multiplier and confidence_levels.
    """
    tier = _get_population_tier(population_density)

    thresholds = {
        "urban": {
            "mismatch_multiplier": 2.5,  # Stricter: urban stores have better standards
            "high_confidence_threshold": 0.85,
            "medium_confidence_threshold": 0.60,
            "low_confidence_threshold": 0.30,
        },
        "suburban": {
            "mismatch_multiplier": 3.0,  # Medium: mixed standards
            "high_confidence_threshold": 0.75,
            "medium_confidence_threshold": 0.50,
            "low_confidence_threshold": 0.25,
        },
        "rural": {
            "mismatch_multiplier": 4.0,  # Looser: limited reference points
            "high_confidence_threshold": 0.65,
            "medium_confidence_threshold": 0.40,
            "low_confidence_threshold": 0.20,
        },
    }

    return thresholds.get(tier, thresholds["suburban"])


def verify_stock_authenticity(
    detected_stock_value: Any,
    receipt_bill_value: Any,
    population_density: Any = 1000.0,
    node_density: Any = 500.0,
    competition_density: Any = 50.0,
) -> Dict[str, Any]:
    """Run inventory-vs-bill mismatch check with population-aware calibration.

    Enhanced logic:
    - Urban stores with high competition: stricter (2.5x) threshold
    - Suburban: medium (3.0x) threshold
    - Rural with low competition: looser (4.0x) threshold
    - Confidence adjusted by population tier

    Args:
        detected_stock_value: Inventory value estimated from vision.
        receipt_bill_value: Inventory/supplier bill value from receipts.
        population_density: Location population density (persons/sq km).
        node_density: Road network density (foot traffic proxy).
        competition_density: Number of nearby competitors.

    Returns:
        Fraud assessment dictionary with:
        - fraud_flag
        - confidence_score
        - mismatch_ratio
        - population_tier
        - applied_threshold
    """
    detected = max(_safe_float(detected_stock_value, 0.0), 0.0)
    receipt = max(_safe_float(receipt_bill_value, 0.0), 0.0)
    pop_density = _safe_float(population_density, 1000.0)
    node_dens = _safe_float(node_density, 500.0)
    comp_dens = _safe_float(competition_density, 50.0)

    tier = _get_population_tier(pop_density)
    thresholds = get_fraud_thresholds(pop_density)

    if receipt <= 0:
        # Missing or invalid receipt is treated as high uncertainty.
        return {
            "fraud_flag": "insufficient_receipt_data",
            "confidence_score": 0.5,
            "mismatch_ratio": None,
            "population_tier": tier,
            "applied_threshold": thresholds["mismatch_multiplier"],
            "reason": "no_receipt_data",
        }

    ratio = detected / receipt
    mismatch_multiplier = thresholds["mismatch_multiplier"]

    # Adjust threshold based on context (higher competition = expect better controls)
    if comp_dens > 100 and tier == "urban":
        mismatch_multiplier = max(mismatch_multiplier - 0.5, 2.0)  # Stricter
    elif comp_dens < 10 and tier == "rural":
        mismatch_multiplier = min(mismatch_multiplier + 0.5, 5.0)  # Looser

    if detected > mismatch_multiplier * receipt:
        # High fraud risk
        return {
            "fraud_flag": "inventory_staging_mismatch",
            "confidence_score": thresholds["high_confidence_threshold"],
            "mismatch_ratio": ratio,
            "population_tier": tier,
            "applied_threshold": mismatch_multiplier,
            "reason": f"ratio_{ratio:.2f}_exceeds_threshold_{mismatch_multiplier}",
        }
    elif detected > 2.0 * receipt:
        # Medium fraud risk
        return {
            "fraud_flag": "inventory_anomaly_medium",
            "confidence_score": thresholds["medium_confidence_threshold"],
            "mismatch_ratio": ratio,
            "population_tier": tier,
            "applied_threshold": mismatch_multiplier,
            "reason": f"moderate_mismatch_{ratio:.2f}",
        }
    elif detected > receipt and node_dens > 1000:
        # Low fraud risk (could just be restocking cycle)
        return {
            "fraud_flag": "inventory_restocking_cycle",
            "confidence_score": thresholds["low_confidence_threshold"],
            "mismatch_ratio": ratio,
            "population_tier": tier,
            "applied_threshold": mismatch_multiplier,
            "reason": "minor_excess_high_traffic",
        }

    return {
        "fraud_flag": None,
        "confidence_score": 1.0,
        "mismatch_ratio": ratio,
        "population_tier": tier,
        "applied_threshold": mismatch_multiplier,
        "reason": "passed_all_checks",
    }


def generate_image_fingerprint(image_path: str) -> str:
    """Generate a perceptual hash (pHash) for an image file path.

    Kept for backwards compatibility with the Streamlit app.
    """
    with Image.open(image_path) as img:
        return str(imagehash.phash(img))


def _hash_similarity(hash_a: str, hash_b: str) -> float:
    """Similarity score in [0,1] based on Hamming distance."""
    image_hash_a = imagehash.hex_to_hash(str(hash_a))
    image_hash_b = imagehash.hex_to_hash(str(hash_b))
    distance = image_hash_a - image_hash_b
    bit_length = image_hash_a.hash.size
    return 1.0 - (distance / bit_length)


def check_for_duplicates(new_hash: str, seen_hashes_path: str = "seen_hashes.json") -> Dict[str, Any]:
    """Compare a new pHash against prior hashes (persistent JSON list).

    If >=90% similar, returns a critical duplicate flag with confidence=0.1.
    """
    seen_path = Path(seen_hashes_path)
    existing_hashes: list[str] = []

    if seen_path.exists():
        try:
            data = json.loads(seen_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                existing_hashes = [str(item) for item in data]
        except Exception:
            existing_hashes = []

    best_similarity = 0.0
    best_match: Optional[str] = None
    for existing_hash in existing_hashes:
        try:
            similarity = _hash_similarity(new_hash, existing_hash)
        except Exception:
            continue
        if similarity > best_similarity:
            best_similarity = similarity
            best_match = existing_hash

    if best_match is not None and best_similarity >= 0.90:
        return {
            "is_duplicate": True,
            "fraud_flag": "duplicate_evidence_detected",
            "system_confidence": 0.1,
            "similarity": float(best_similarity),
            "matched_hash": best_match,
        }

    # Persist hash for future comparisons (best-effort).
    existing_hashes.append(str(new_hash))
    try:
        seen_path.write_text(json.dumps(existing_hashes, indent=2), encoding="utf-8")
    except Exception:
        pass

    return {
        "is_duplicate": False,
        "fraud_flag": None,
        "system_confidence": 1.0,
        "similarity": float(best_similarity),
        "matched_hash": None,
    }


def run_truth_layer(vision_stock_value: float, supplier_bill_image_path: str) -> Dict[str, Any]:
    """OCR supplier bill and compare with vision-derived stock value.

    Backwards-compatible helper used by `app.py`.
    """
    from ocr_processor import process_supplier_bill

    bill_data = process_supplier_bill(supplier_bill_image_path)
    total_amount = bill_data.get("total_amount")

    flags: list[str] = []
    try:
        if total_amount is not None and float(total_amount) > 0 and float(vision_stock_value) >= (5.0 * float(total_amount)):
            flags.append("potential_stock_staging")
    except Exception:
        pass

    return {
        "supplier_name": bill_data.get("supplier_name"),
        "bill_total_amount": total_amount,
        "bill_document_date": bill_data.get("document_date"),
        "truth_flags": flags,
        "ocr_text": bill_data.get("raw_text"),
    }
