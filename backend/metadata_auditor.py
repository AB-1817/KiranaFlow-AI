"""EXIF metadata and image provenance auditor for KiranaFlow AI backend.

Extracts GPS coordinates, camera fingerprints, software tags, and capture
timestamps from store images and cross-checks them against declared GPS,
original filenames, and intra-batch device consistency.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from PIL import Image
from PIL.ExifTags import GPSTAGS, TAGS

logger = logging.getLogger("kiranaflow.metadata_auditor")

# Below the 0.80 trust needed for auto-approval: a human still reviews live captures.
LIVE_CAPTURE_TRUST_CAP = 0.75

_SUSPICIOUS_FILENAME_TOKENS = (
    "screenshot",
    "screen_shot",
    "screen-shot",
    "download",
    "whatsapp",
    "-wa0",
    "img-wa",
    "fb_img",
    "shutterstock",
    "istock",
    "getty",
    "depositphotos",
    "pinterest",
)

_GENERIC_FILENAMES = {
    "image.jpg",
    "image.jpeg",
    "image.png",
    "images.jpg",
    "images.jpeg",
    "images.png",
    "img.jpg",
    "img.jpeg",
    "img.png",
    "photo.jpg",
    "photo.jpeg",
    "photo.png",
    "pic.jpg",
    "picture.jpg",
    "unnamed.jpg",
    "unnamed.png",
}

_EDITING_SOFTWARE_TOKENS = (
    "photoshop",
    "canva",
    "gimp",
    "snapseed",
    "picsart",
    "lightroom",
    "facetune",
    "remini",
)

_COMMON_SCREEN_SIZES = {
    (1080, 1920), (1920, 1080),
    (1080, 2400), (2400, 1080),
    (1080, 2340), (2340, 1080),
    (1170, 2532), (2532, 1170),
    (1280, 720),  (720, 1280),
    (1366, 768),  (768, 1366),
    (1440, 900),  (900, 1440),
}


def _to_float(rational_value: Any) -> float:
    """Convert EXIF rational/tuple values to float safely."""
    if hasattr(rational_value, "numerator") and hasattr(rational_value, "denominator"):
        denom = float(rational_value.denominator)
        return float(rational_value.numerator) / denom if denom else 0.0
    if isinstance(rational_value, tuple) and len(rational_value) == 2 and rational_value[1] != 0:
        return float(rational_value[0]) / float(rational_value[1])
    return float(rational_value)


def _dms_to_decimal(dms: Any, ref: str) -> float:
    """Convert DMS EXIF GPS tuple to decimal degrees."""
    degrees = _to_float(dms[0])
    minutes = _to_float(dms[1])
    seconds = _to_float(dms[2])
    decimal = degrees + (minutes / 60.0) + (seconds / 3600.0)
    if str(ref).upper() in ("S", "W"):
        decimal = -decimal
    return decimal


def _extract_exif_and_meta(image_path: str) -> Dict[str, Any]:
    """Extract EXIF tags, GPS IFD, image dimensions, and format safely."""
    try:
        with Image.open(image_path) as image:
            width, height = image.size
            img_format = (image.format or "").upper()
            raw_exif = image.getexif()
            if not raw_exif:
                return {
                    "exif": {},
                    "gps_raw": None,
                    "has_any_exif": False,
                    "width": width,
                    "height": height,
                    "format": img_format,
                }
            exif_dict: Dict[str, Any] = {
                TAGS.get(tag_id, tag_id): value for tag_id, value in raw_exif.items()
            }
            gps_raw = None
            # Pillow >= 8 exposes GPS IFD via get_ifd(0x8825) or GPSInfo dict
            try:
                gps_ifd = raw_exif.get_ifd(0x8825)
                if gps_ifd:
                    gps_raw = dict(gps_ifd)
            except Exception:
                gps_raw = None
            if not gps_raw and isinstance(exif_dict.get("GPSInfo"), dict):
                gps_raw = exif_dict.get("GPSInfo")
            # Extract SubIFD DateTimeOriginal (0x8769) if not on IFD0
            try:
                exif_ifd = raw_exif.get_ifd(0x8769)
                if exif_ifd:
                    for k, v in exif_ifd.items():
                        exif_dict.setdefault(TAGS.get(k, k), v)
            except Exception:
                pass
            return {
                "exif": exif_dict,
                "gps_raw": gps_raw,
                "has_any_exif": len(raw_exif) > 0,
                "width": width,
                "height": height,
                "format": img_format,
            }
    except Exception as e:
        logger.debug(f"EXIF extraction failed for {image_path}: {e}")
        return {
            "exif": {},
            "gps_raw": None,
            "has_any_exif": False,
            "width": 0,
            "height": 0,
            "format": "",
        }


def _extract_gps_coords(gps_raw: Any) -> Optional[Tuple[float, float]]:
    """Return (lat, lon) decimal degrees from EXIF GPSInfo/IFD, or None."""
    if not gps_raw or not isinstance(gps_raw, dict):
        return None

    gps_data = {GPSTAGS.get(k, k): v for k, v in gps_raw.items()}
    required = ("GPSLatitude", "GPSLatitudeRef", "GPSLongitude", "GPSLongitudeRef")
    if not all(f in gps_data for f in required):
        return None

    try:
        lat = _dms_to_decimal(gps_data["GPSLatitude"], gps_data["GPSLatitudeRef"])
        lon = _dms_to_decimal(gps_data["GPSLongitude"], gps_data["GPSLongitudeRef"])
        if math.isnan(lat) or math.isnan(lon) or (lat == 0.0 and lon == 0.0):
            return None
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return None
        return lat, lon
    except Exception:
        return None


def _extract_timestamp_dt(exif_data: Dict[str, Any]) -> Optional[datetime]:
    """Parse EXIF capture datetime in UTC (naive EXIF assumed UTC for age comparison)."""
    timestamp = exif_data.get("DateTimeOriginal") or exif_data.get("DateTimeDigitized") or exif_data.get("DateTime")
    if not timestamp:
        return None
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(str(timestamp).strip(), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _haversine_distance_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate the Haversine distance in meters between two GPS points."""
    R = 6_371_000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _filename_suspicious(name: str) -> bool:
    lower = Path(name or "").name.lower()
    return any(tok in lower for tok in _SUSPICIOUS_FILENAME_TOKENS)


def _filename_generic(name: str) -> bool:
    lower = Path(name or "").name.strip().lower()
    return lower in _GENERIC_FILENAMES


def verify_location(
    image_path: str,
    declared_lat: Optional[float],
    declared_lon: Optional[float],
    original_filename: Optional[str] = None,
    stale_hours: float = 48.0,
    live_capture: bool = False,
) -> Dict[str, Any]:
    """Audit single image EXIF GPS, timestamps, camera tags, and filename provenance.

    Note: Missing EXIF is penalized (confidence <= 0.60, never 1.0) because
    WhatsApp forwards and web downloads strip EXIF tags.
    """
    meta = _extract_exif_and_meta(image_path)
    exif_data = meta["exif"]
    has_any_exif = bool(meta["has_any_exif"])
    image_coords = _extract_gps_coords(meta["gps_raw"])
    dt_taken = _extract_timestamp_dt(exif_data)
    timestamp_str = dt_taken.strftime("%Y-%m-%d %H:%M:%S") if dt_taken else None

    make = str(exif_data.get("Make") or "").strip()
    model = str(exif_data.get("Model") or "").strip()
    software = str(exif_data.get("Software") or "").strip()
    fname = original_filename or Path(image_path).name

    flags: List[str] = []
    confidence = 1.0
    age_hours: Optional[float] = None
    distance: Optional[float] = None
    image_lat: Optional[float] = None
    image_lon: Optional[float] = None

    # 1. Filename / source heuristics
    if _filename_suspicious(fname):
        flags.append("SUSPICIOUS_SOURCE")
        confidence = min(confidence, 0.45)

    if (not has_any_exif) and _filename_generic(fname):
        flags.append("INTERNET_SCRAPED_EVIDENCE")
        confidence = 0.0

    # 2. Editing software check
    if software and any(tok in software.lower() for tok in _EDITING_SOFTWARE_TOKENS):
        flags.append("EDITED_IMAGE_SOFTWARE")
        confidence = min(confidence, 0.50)

    # 3. Screenshot / re-encoded heuristic when EXIF is absent
    dims = (meta["width"], meta["height"])
    # In-app camera frames never carry EXIF and often use screen-like sizes.
    live_frame = live_capture and not has_any_exif
    if not has_any_exif and not live_frame and (dims in _COMMON_SCREEN_SIZES or (meta["format"] == "PNG" and not make and not model)):
        flags.append("POSSIBLE_SCREENSHOT_OR_REENCODED")
        confidence = min(confidence, 0.55)

    # 4. Capture timestamp staleness
    if dt_taken is not None:
        age_hours = (datetime.now(timezone.utc) - dt_taken).total_seconds() / 3600.0
        if age_hours > stale_hours:
            flags.append("STALE_EVIDENCE")
            confidence = min(confidence, 0.55)
        elif age_hours < -24.0:
            flags.append("FUTURE_EXIF_TIMESTAMP")
            confidence = min(confidence, 0.40)

    # 5. EXIF existence + GPS validation
    if live_frame:
        flags.append("live_capture_unverified")
        confidence = min(confidence, LIVE_CAPTURE_TRUST_CAP)
    elif not has_any_exif:
        flags.append("metadata_stripped_suspicious")
        confidence = min(confidence, 0.60)
    elif image_coords is None:
        flags.append("metadata_stripped_suspicious")
        confidence = min(confidence, 0.75)
    else:
        image_lat, image_lon = image_coords
        if declared_lat is not None and declared_lon is not None:
            distance = _haversine_distance_meters(image_lat, image_lon, declared_lat, declared_lon)
            if distance > 50_000.0:
                flags.append("LOCATION_MISMATCH_FRAUD")
                confidence = 0.0
            elif distance > 500.0:
                flags.append("location_spoofing_attempt")
                confidence = min(confidence, 0.20)

    return {
        "file": Path(fname).name,
        "timestamp": timestamp_str,
        "age_hours": round(age_hours, 2) if age_hours is not None else None,
        "image_lat": image_lat,
        "image_lon": image_lon,
        "distance_meters": round(distance, 2) if distance is not None else None,
        "has_any_exif": has_any_exif,
        "camera_make": make or None,
        "camera_model": model or None,
        "software": software or None,
        "flags": sorted(set(flags)),
        "confidence": round(max(0.0, min(1.0, confidence)), 3),
    }


def audit_image_batch(
    image_paths: List[str],
    declared_lat: Optional[float],
    declared_lon: Optional[float],
    original_filenames: Optional[List[str]] = None,
    live_capture: bool = False,
) -> Dict[str, Any]:
    """Run EXIF, GPS, timestamp, filename, and camera consistency checks across all store photos."""
    results: List[Dict[str, Any]] = []
    all_flags: List[str] = []
    min_confidence = 1.0
    # A capture token counts only together with a browser location.
    has_location = declared_lat is not None and declared_lon is not None
    live_capture = live_capture and has_location

    if not has_location:
        # Missing, not contradictory: lowers confidence (see api.py), not trust.
        all_flags.append("no_gps_provided")

    camera_devices: Set[Tuple[str, str]] = set()
    timestamps: List[datetime] = []
    stripped_count = 0

    for idx, path in enumerate(image_paths):
        orig_name = (
            original_filenames[idx]
            if original_filenames and idx < len(original_filenames)
            else None
        )
        try:
            r = verify_location(
                path, declared_lat, declared_lon, original_filename=orig_name, live_capture=live_capture
            )
        except Exception as e:
            logger.warning(f"audit_image_batch error on {path}: {e}")
            r = {
                "file": Path(orig_name or path).name,
                "timestamp": None,
                "age_hours": None,
                "image_lat": None,
                "image_lon": None,
                "distance_meters": None,
                "has_any_exif": False,
                "camera_make": None,
                "camera_model": None,
                "software": None,
                "flags": ["exif_read_failed"],
                "confidence": 0.60,
            }

        results.append(r)
        all_flags.extend(r.get("flags", []))
        min_confidence = min(min_confidence, float(r.get("confidence", 1.0)))

        if not r.get("has_any_exif"):
            stripped_count += 1
        if r.get("camera_make") or r.get("camera_model"):
            camera_devices.add((
                (r.get("camera_make") or "").lower(),
                (r.get("camera_model") or "").lower(),
            ))
        if r.get("timestamp"):
            try:
                timestamps.append(datetime.strptime(r["timestamp"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc))
            except ValueError:
                pass

    # Batch-level camera fingerprint consistency
    if len(camera_devices) > 1:
        all_flags.append("CAMERA_FINGERPRINT_MISMATCH")
        min_confidence = min(min_confidence, 0.45)

    # Batch-level capture timestamp spread (> 24h across single store inspection)
    if len(timestamps) >= 2:
        span_hours = (max(timestamps) - min(timestamps)).total_seconds() / 3600.0
        if span_hours > 24.0:
            all_flags.append("BATCH_TIMESTAMP_INCONSISTENCY")
            min_confidence = min(min_confidence, 0.55)

    # If every single photo in the batch has stripped EXIF, prevent dilution
    if image_paths and stripped_count == len(image_paths):
        min_confidence = min(min_confidence, LIVE_CAPTURE_TRUST_CAP if live_capture else 0.55)

    unique_flags = sorted(set(all_flags))
    hard_fraud_veto = any(
        flag in unique_flags
        for flag in ("INTERNET_SCRAPED_EVIDENCE", "LOCATION_MISMATCH_FRAUD")
    )

    return {
        "results": results,
        "overall_confidence": round(max(0.0, min(1.0, min_confidence)), 3),
        "flags": unique_flags,
        "hard_fraud_veto": hard_fraud_veto,
        "stripped_exif_count": stripped_count,
        "distinct_cameras": len(camera_devices),
    }
