"""Fraud detection engine for KiranaFlow AI backend.

Provides deterministic, auditable fraud signals:
- Population-aware inventory-vs-bill mismatch thresholds
- Intra-batch and persisted perceptual hash (pHash) + SHA-256 duplicate checks
- Thread-safe atomic seen_hashes persistence (with optional DB override in Phase 3)
- OCR-based supplier bill truth layer
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("kiranaflow.fraudengine")

try:
    import imagehash
    from PIL import Image as _PilImage
    IMAGEHASH_AVAILABLE = True
except ImportError:
    imagehash = None  # type: ignore
    _PilImage = None  # type: ignore
    IMAGEHASH_AVAILABLE = False
    logger.warning("imagehash not installed — duplicate image detection disabled")

SEEN_HASHES_PATH = Path(__file__).resolve().parent / "seen_hashes.json"
_HASH_LOCK = threading.Lock()


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _get_population_tier(population_density: Any) -> str:
    """Classify location by population density (persons/sq km)."""
    density = _safe_float(population_density, 0.0)
    if density > 5000:
        return "urban"
    elif density > 1000:
        return "suburban"
    return "rural"


def get_fraud_thresholds(population_density: Any = 1000.0) -> Dict[str, float]:
    """Return fraud detection thresholds calibrated by population density."""
    tier = _get_population_tier(population_density)
    thresholds = {
        "urban": {
            "mismatch_multiplier": 2.5,
            "high_confidence_threshold": 0.25,
            "medium_confidence_threshold": 0.55,
            "low_confidence_threshold": 0.80,
        },
        "suburban": {
            "mismatch_multiplier": 3.0,
            "high_confidence_threshold": 0.30,
            "medium_confidence_threshold": 0.60,
            "low_confidence_threshold": 0.85,
        },
        "rural": {
            "mismatch_multiplier": 4.0,
            "high_confidence_threshold": 0.35,
            "medium_confidence_threshold": 0.65,
            "low_confidence_threshold": 0.90,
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
    """Run inventory-vs-bill mismatch check with population-aware calibration."""
    detected = max(_safe_float(detected_stock_value, 0.0), 0.0)
    receipt = max(_safe_float(receipt_bill_value, 0.0), 0.0)
    pop_density = _safe_float(population_density, 1000.0)
    node_dens = _safe_float(node_density, 500.0)
    comp_dens = _safe_float(competition_density, 50.0)

    tier = _get_population_tier(pop_density)
    thresholds = get_fraud_thresholds(pop_density)

    if receipt <= 0:
        return {
            "fraud_flag": None,
            "info_flag": "supplier_bill_not_verified",
            "confidence_score": 0.90,
            "mismatch_ratio": None,
            "population_tier": tier,
            "applied_threshold": thresholds["mismatch_multiplier"],
            "reason": "no_receipt_amount_provided",
        }

    ratio = detected / receipt
    mismatch_multiplier = thresholds["mismatch_multiplier"]

    if comp_dens > 100 and tier == "urban":
        mismatch_multiplier = max(mismatch_multiplier - 0.5, 2.0)
    elif comp_dens < 10 and tier == "rural":
        mismatch_multiplier = min(mismatch_multiplier + 0.5, 5.0)

    if detected > mismatch_multiplier * receipt:
        return {
            "fraud_flag": "inventory_staging_mismatch",
            "confidence_score": thresholds["high_confidence_threshold"],
            "mismatch_ratio": round(ratio, 3),
            "population_tier": tier,
            "applied_threshold": mismatch_multiplier,
            "reason": f"ratio_{ratio:.2f}_exceeds_threshold_{mismatch_multiplier}",
        }
    elif detected > 2.0 * receipt:
        return {
            "fraud_flag": "inventory_anomaly_medium",
            "confidence_score": thresholds["medium_confidence_threshold"],
            "mismatch_ratio": round(ratio, 3),
            "population_tier": tier,
            "applied_threshold": mismatch_multiplier,
            "reason": f"moderate_mismatch_{ratio:.2f}",
        }
    elif detected > receipt and node_dens > 1000:
        return {
            "fraud_flag": "inventory_restocking_cycle",
            "confidence_score": thresholds["low_confidence_threshold"],
            "mismatch_ratio": round(ratio, 3),
            "population_tier": tier,
            "applied_threshold": mismatch_multiplier,
            "reason": "minor_excess_high_traffic",
        }

    return {
        "fraud_flag": None,
        "confidence_score": 1.0,
        "mismatch_ratio": round(ratio, 3),
        "population_tier": tier,
        "applied_threshold": mismatch_multiplier,
        "reason": "passed_all_checks",
    }


def generate_image_fingerprint(image_path: str) -> Optional[str]:
    """Generate a perceptual hash (pHash) for an image file."""
    if not IMAGEHASH_AVAILABLE or _PilImage is None or imagehash is None:
        return None
    try:
        with _PilImage.open(image_path) as img:
            return str(imagehash.phash(img))
    except Exception as e:
        logger.warning(f"Image fingerprint failed for {image_path}: {e}")
        return None


def generate_sha256(image_path: str) -> str:
    """Compute SHA-256 hex digest for exact byte duplicate checking."""
    h = hashlib.sha256()
    with open(image_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _hash_similarity(hash_a: str, hash_b: str) -> float:
    """Similarity score in [0, 1] based on Hamming distance."""
    h_a = imagehash.hex_to_hash(str(hash_a))
    h_b = imagehash.hex_to_hash(str(hash_b))
    distance = h_a - h_b
    bit_length = h_a.hash.size
    return 1.0 - (distance / bit_length)


def _read_seen_hashes() -> List[str]:
    if not SEEN_HASHES_PATH.exists():
        return []
    try:
        data = json.loads(SEEN_HASHES_PATH.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [str(item) for item in data]
    except Exception as e:
        logger.warning(f"Failed reading seen_hashes.json: {e}")
    return []


def _write_seen_hashes(hashes: List[str]) -> None:
    SEEN_HASHES_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = SEEN_HASHES_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(hashes, indent=2), encoding="utf-8")
    os.replace(tmp_path, SEEN_HASHES_PATH)


def check_for_duplicates(new_hash: str, *, persist: bool = True) -> Dict[str, Any]:
    """Compare a single pHash against persisted prior hashes."""
    if not IMAGEHASH_AVAILABLE or not new_hash:
        return {
            "is_duplicate": False,
            "fraud_flag": None,
            "system_confidence": 1.0,
            "similarity": 0.0,
            "matched_hash": None,
        }

    with _HASH_LOCK:
        existing_hashes = _read_seen_hashes()
        best_similarity = 0.0
        best_match: Optional[str] = None

        for existing in existing_hashes:
            try:
                sim = _hash_similarity(new_hash, existing)
            except Exception:
                continue
            if sim > best_similarity:
                best_similarity = sim
                best_match = existing

        if best_match is not None and best_similarity >= 0.90:
            return {
                "is_duplicate": True,
                "fraud_flag": "duplicate_evidence_detected",
                "system_confidence": 0.0,
                "similarity": round(float(best_similarity), 4),
                "matched_hash": best_match,
            }

        if persist and str(new_hash) not in existing_hashes:
            existing_hashes.append(str(new_hash))
            try:
                _write_seen_hashes(existing_hashes)
            except Exception as e:
                logger.warning(f"Failed persisting seen_hashes.json: {e}")

    return {
        "is_duplicate": False,
        "fraud_flag": None,
        "system_confidence": 1.0,
        "similarity": round(float(best_similarity), 4),
        "matched_hash": None,
    }


def audit_batch_duplicates(image_paths: List[str], *, persist_new: bool = True) -> Dict[str, Any]:
    """Check both intra-batch duplicates (same upload repeated) and historical duplicates.

    Prevents partial-batch pollution of seen_hashes.json when duplicates exist.
    """
    if not IMAGEHASH_AVAILABLE:
        return {
            "duplicate_detected": False,
            "intra_batch_duplicate": False,
            "historical_duplicate": False,
            "flags": [],
            "trust_score": 1.0,
            "hashes": [],
            "sha256s": [],
        }

    phashes: List[str] = []
    sha256s: List[str] = []
    for p in image_paths:
        fp = generate_image_fingerprint(p)
        if fp:
            phashes.append(fp)
        try:
            sha256s.append(generate_sha256(p))
        except Exception:
            pass

    # 1. Intra-batch duplicate check (3 copies of same photo in one upload)
    intra_dup = len(sha256s) != len(set(sha256s))
    if not intra_dup and len(phashes) >= 2:
        for i in range(len(phashes)):
            for j in range(i + 1, len(phashes)):
                if _hash_similarity(phashes[i], phashes[j]) >= 0.92:
                    intra_dup = True
                    break
            if intra_dup:
                break

    flags: List[str] = []
    if intra_dup:
        flags.append("INTRA_BATCH_DUPLICATE_PHOTOS")

    # 2. Historical check against persisted hashes (atomic read before write)
    historical_dup = False
    matched_hashes: List[str] = []
    with _HASH_LOCK:
        existing_hashes = _read_seen_hashes()
        for fp in phashes:
            for existing in existing_hashes:
                try:
                    if _hash_similarity(fp, existing) >= 0.90:
                        historical_dup = True
                        matched_hashes.append(existing)
                        break
                except Exception:
                    continue
            if historical_dup:
                break

        if historical_dup:
            flags.append("duplicate_evidence_detected")

        # Persist ONLY when the batch is clean (neither intra-dup nor historical-dup)
        if persist_new and not intra_dup and not historical_dup:
            updated = list(existing_hashes)
            for fp in phashes:
                if fp not in updated:
                    updated.append(fp)
            try:
                _write_seen_hashes(updated)
            except Exception as e:
                logger.warning(f"Failed updating seen_hashes.json: {e}")

    duplicate_detected = intra_dup or historical_dup
    return {
        "duplicate_detected": duplicate_detected,
        "intra_batch_duplicate": intra_dup,
        "historical_duplicate": historical_dup,
        "matched_hashes": matched_hashes,
        "flags": flags,
        "trust_score": 0.0 if duplicate_detected else 1.0,
        "hashes": phashes,
        "sha256s": sha256s,
    }


def run_truth_layer(vision_stock_value: float, supplier_bill_image_path: str) -> Dict[str, Any]:
    """OCR the supplier bill and cross-check with vision-derived stock value."""
    try:
        from ocr_processor import process_supplier_bill
        bill_data = process_supplier_bill(supplier_bill_image_path)
    except Exception as e:
        logger.warning(f"OCR truth layer failed: {e}")
        return {
            "supplier_name": None,
            "bill_total_amount": None,
            "bill_document_date": None,
            "truth_flags": ["ocr_unavailable"],
            "ocr_text": None,
        }

    total_amount = bill_data.get("total_amount")
    flags: List[str] = []
    try:
        if total_amount is not None and float(total_amount) > 0:
            if float(vision_stock_value) >= 5.0 * float(total_amount):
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


class _FraudDetector:
    """Wrapper orchestrating stock authenticity & document consistency flags."""

    def detect_fraud(self, store_data: Dict[str, Any]) -> Dict[str, Any]:
        vision = store_data.get("vision_features", {})
        bank_parsed = bool(store_data.get("bank_parsed", False))
        bill_parsed = bool(store_data.get("bill_parsed", False))
        pop_density = _safe_float(store_data.get("population_density"), 1000.0)
        node_density = _safe_float(store_data.get("node_density"), 500.0)
        comp_density = _safe_float(store_data.get("competition_density"), 50.0)

        detected_val = _safe_float(vision.get("inventory_value_proxy"), 0.0)
        receipt_val = _safe_float(store_data.get("bill_total_amount"), 0.0)

        stock_check = verify_stock_authenticity(
            detected_val,
            receipt_val,
            population_density=pop_density,
            node_density=node_density,
            competition_density=comp_density,
        )

        flags: List[str] = []
        is_suspicious = False

        if stock_check.get("fraud_flag"):
            flags.append(str(stock_check["fraud_flag"]))
            is_suspicious = True

        if not bank_parsed:
            flags.append("Bank statement parsing incomplete")
        if not bill_parsed:
            flags.append("Supplier bill value unverified")

        return {
            "fraud_score": round(1.0 - float(stock_check["confidence_score"]), 3),
            "is_suspicious": is_suspicious,
            "flags": flags,
            "confidence": float(stock_check["confidence_score"]),
            "stock_check": stock_check,
        }


fraud_detector = _FraudDetector()
