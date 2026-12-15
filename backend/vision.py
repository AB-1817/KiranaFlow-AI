"""
KiranaFlow AI — Vision Module
Uses trained YOLOv8 weights to extract interpretable shelf inventory signals
from Kirana store images for the underwriting pipeline.

Fail-closed design:
- Never fabricates synthetic detections (demo_mode removed).
- Raises VisionUnavailableError / VisionInferenceError on missing weights or unreadable media.
- Verifies optional shop videos independently without inflating store photo SKU counts.
"""

from __future__ import annotations

import importlib.util
import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import numpy as np
from PIL import Image

# ── Paths & Ultralytics writable cache directory ──────────────────────────────
BACKEND_DIR = Path(__file__).resolve().parent
MODELS_DIR = BACKEND_DIR / "models"
ONNX_MODEL_PATH = MODELS_DIR / "best.onnx"
MODEL_PATH = MODELS_DIR / "best.pt"
ULTRALYTICS_CACHE_DIR = BACKEND_DIR / ".ultralytics_cache"
(ULTRALYTICS_CACHE_DIR / "Ultralytics").mkdir(parents=True, exist_ok=True)
os.environ.setdefault("YOLO_CONFIG_DIR", str(ULTRALYTICS_CACHE_DIR))

ORT_AVAILABLE = importlib.util.find_spec("onnxruntime") is not None
ULTRALYTICS_AVAILABLE = importlib.util.find_spec("ultralytics") is not None
YOLO_AVAILABLE = ORT_AVAILABLE or ULTRALYTICS_AVAILABLE

try:
    import cv2
    CV2_AVAILABLE = True
except ImportError:
    cv2 = None  # type: ignore
    CV2_AVAILABLE = False
    logging.warning("cv2 not installed — video temporal extraction disabled")

try:
    import imagehash
    IMAGEHASH_AVAILABLE = True
except ImportError:
    imagehash = None  # type: ignore
    IMAGEHASH_AVAILABLE = False

logger = logging.getLogger("kiranaflow.vision")
logging.basicConfig(level=logging.INFO)

_yolo_model: Optional[Any] = None


class VisionUnavailableError(RuntimeError):
    """Raised when the retail object detection engine cannot be loaded."""


class VisionInferenceError(RuntimeError):
    """Raised when image decoding or model inference fails."""


def _resolve_model_path() -> Optional[Path]:
    """Return best.onnx when ONNX Runtime is available, else best.pt."""
    prefer_pt = os.getenv("KIRANAFLOW_USE_PT") == "1"
    if not prefer_pt and ORT_AVAILABLE and ONNX_MODEL_PATH.exists():
        return ONNX_MODEL_PATH
    if MODEL_PATH.exists():
        return MODEL_PATH
    if ONNX_MODEL_PATH.exists() and ORT_AVAILABLE:
        return ONNX_MODEL_PATH
    logger.error(f"Retail YOLO model not found at {ONNX_MODEL_PATH} or {MODEL_PATH}")
    return None


def get_vision_runtime() -> str:
    path = _resolve_model_path()
    if path is None:
        return "unavailable"
    return "onnxruntime" if path.suffix.lower() == ".onnx" else "ultralytics"


def load_model() -> Optional[Any]:
    """Load retail detector (preferring ONNX Runtime over PyTorch) once and cache singleton."""
    global _yolo_model, YOLO_AVAILABLE

    if _yolo_model is not None:
        return _yolo_model

    path = _resolve_model_path()
    if path is None:
        return None

    if path.suffix.lower() == ".onnx":
        try:
            from onnx_yolo import OnnxYoloDetector

            logger.info(f"Loading ONNX retail detector from {path} ...")
            _yolo_model = OnnxYoloDetector(path)
            YOLO_AVAILABLE = True
            _warmup_model(_yolo_model)
            logger.info("ONNX retail detector loaded and warmed up")
            return _yolo_model
        except Exception as e:
            logger.warning(f"Failed loading ONNX model ({e}), attempting PyTorch fallback ...")
            if not MODEL_PATH.exists():
                return None
            path = MODEL_PATH

    try:
        from ultralytics import YOLO
        YOLO_AVAILABLE = True
    except ImportError:
        YOLO_AVAILABLE = False
        logger.error("ultralytics package unavailable and ONNX failed")
        return None

    try:
        logger.info(f"Loading PyTorch YOLO retail model from {path} ...")
        _yolo_model = YOLO(str(path))
        _warmup_model(_yolo_model)
        logger.info("PyTorch YOLO retail model loaded and warmed up")
        return _yolo_model
    except Exception as e:
        logger.error(f"Failed to load YOLO model: {e}")
        return None


def _warmup_model(model: Any) -> None:
    """Run a silent warmup pass so first inference is not slow."""
    try:
        blank = np.zeros((640, 640, 3), dtype=np.uint8)
        model.predict(source=blank, verbose=False, conf=0.25)
    except Exception:
        pass


def _safe_div(num: float, denom: float, default: float = 0.0) -> float:
    return float(num) / float(denom) if denom else default


def _run_inference_on_image(model: Any, image_path: str) -> Dict[str, Any]:
    """Run YOLO inference on one verified image. Raises on missing model or decode failure."""
    if model is None:
        raise VisionUnavailableError("Retail YOLO model is unavailable; refusing synthetic fallback.")

    try:
        with Image.open(image_path) as raw_img:
            img = raw_img.convert("RGB")
            img_w, img_h = img.size
    except Exception as e:
        raise VisionInferenceError(f"Failed to decode image '{Path(image_path).name}': {e}") from e

    image_area = img_w * img_h
    if image_area <= 0:
        raise VisionInferenceError(f"Invalid zero-area image '{Path(image_path).name}'.")

    try:
        results = model.predict(
            source=image_path,
            verbose=False,
            conf=0.25,
            iou=0.45,
            imgsz=640,
        )
        result = results[0]
        boxes = result.boxes

        if boxes is None or len(boxes) == 0:
            return {
                "detections": 0,
                "bbox_area_px": 0,
                "image_width": img_w,
                "image_height": img_h,
                "image_area_px": image_area,
                "shelf_density": 0.0,
                "confidence_mean": 0.0,
                "class_ids": [],
                "mean_bbox_area_ratio": 0.0,
                "demo_mode": False,
                "status": "ok",
            }

        orig_h = result.orig_shape[0] if getattr(result, "orig_shape", None) else img_h
        orig_w = result.orig_shape[1] if getattr(result, "orig_shape", None) else img_w
        scale_x = img_w / orig_w if orig_w else 1.0
        scale_y = img_h / orig_h if orig_h else 1.0

        total_bbox_area = 0.0
        confidences: List[float] = []
        class_ids: List[int] = []

        for box in boxes:
            x1, y1, x2, y2 = box.xyxy[0].cpu().numpy()
            w = max(0.0, float(x2 - x1) * scale_x)
            h = max(0.0, float(y2 - y1) * scale_y)
            total_bbox_area += w * h
            confidences.append(float(box.conf[0].cpu().numpy()))
            if box.cls is not None:
                class_ids.append(int(box.cls[0].cpu().numpy()))

        shelf_density = min(1.0, total_bbox_area / image_area) if image_area > 0 else 0.0
        mean_box_ratio = (total_bbox_area / len(boxes)) / image_area if len(boxes) > 0 and image_area > 0 else 0.0

        return {
            "detections": int(len(boxes)),
            "bbox_area_px": int(total_bbox_area),
            "image_width": img_w,
            "image_height": img_h,
            "image_area_px": image_area,
            "shelf_density": round(shelf_density, 4),
            "confidence_mean": round(float(np.mean(confidences)), 4) if confidences else 0.0,
            "class_ids": class_ids,
            "mean_bbox_area_ratio": round(mean_box_ratio, 6),
            "demo_mode": False,
            "status": "ok",
        }
    except VisionInferenceError:
        raise
    except Exception as e:
        raise VisionInferenceError(f"YOLO inference failed on '{Path(image_path).name}': {e}") from e


def verify_shop_video(
    video_path: str,
    store_image_paths: List[str],
    store_detections: int,
    temp_dir: Path,
    frame_gatekeeper_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Audit a shop walkthrough video using up to 3 evenly spaced frames.

    Does NOT add video frames into store_image_paths so SKU counts are never inflated.
    Checks:
    - Aspect ratio and resolution alignment against the first store photo.
    - Product detection consistency across sampled frames.
    - Store-vs-video context match (catches unrelated/blank/non-store videos).
    """
    if not CV2_AVAILABLE or cv2 is None:
        return {
            "status": "cv2_unavailable",
            "frames_sampled": 0,
            "staged_video_upload": False,
            "context_mismatch": False,
            "trust_cap": 1.0,
            "flags": [],
        }

    ref_w: Optional[int] = None
    ref_h: Optional[int] = None
    if store_image_paths:
        try:
            with Image.open(store_image_paths[0]) as ref_im:
                ref_w, ref_h = ref_im.size
        except Exception:
            ref_w, ref_h = None, None

    cap = None
    extracted_paths: List[str] = []
    try:
        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return {
                "status": "decode_failed",
                "frames_sampled": 0,
                "staged_video_upload": False,
                "context_mismatch": False,
                "trust_cap": 0.70,
                "flags": ["VIDEO_DECODE_FAILED"],
            }

        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total_frames < 3:
            return {
                "status": "too_short",
                "frames_sampled": 0,
                "staged_video_upload": False,
                "context_mismatch": False,
                "trust_cap": 0.75,
                "flags": ["VIDEO_TOO_SHORT"],
            }

        target_indices = [0, total_frames // 2, max(0, total_frames - 2)]
        model = load_model()
        if model is None:
            raise VisionUnavailableError("Retail YOLO model unavailable during video check.")

        frame_stats: List[Dict[str, Any]] = []
        staged_video_upload = False
        frame_phashes: List[Any] = []
        non_store_frame_hit = False

        for i, frame_idx in enumerate(target_indices):
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(frame_idx))
            ok, frame_bgr = cap.read()
            if not ok or frame_bgr is None:
                frame_stats.append({"idx": int(frame_idx), "ok": False, "detections": 0})
                continue

            rgb_frame = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
            vh, vw = rgb_frame.shape[:2]
            out_path = temp_dir / f"_video_audit_frame_{i}.jpg"
            Image.fromarray(rgb_frame).save(out_path, format="JPEG", quality=90)
            extracted_paths.append(str(out_path))

            if IMAGEHASH_AVAILABLE and imagehash is not None:
                frame_phashes.append(imagehash.phash(Image.fromarray(rgb_frame)))

            if ref_w and ref_h and vw > 0 and vh > 0:
                ref_aspect = _safe_div(ref_w, ref_h, 1.0)
                vid_aspect = _safe_div(vw, vh, ref_aspect)
                aspect_delta = _safe_div(abs(ref_aspect - vid_aspect), max(1e-6, ref_aspect), 0.0)
                res_delta = _safe_div(abs((ref_w * ref_h) - (vw * vh)), max(1.0, float(ref_w * ref_h)), 0.0)
                if aspect_delta > 0.25 or res_delta > 0.70:
                    staged_video_upload = True

            res = model.predict(source=str(out_path), conf=0.30, verbose=False, imgsz=640)[0]
            det = int(len(res.boxes)) if res.boxes is not None else 0
            frame_stats.append({"idx": int(frame_idx), "ok": True, "detections": det, "width": vw, "height": vh})

            if frame_gatekeeper_fn is not None:
                gk_verdict = frame_gatekeeper_fn(str(out_path))
                if gk_verdict.get("hard_non_store_veto"):
                    non_store_frame_hit = True

        dets = [fs["detections"] for fs in frame_stats if fs.get("ok")]
        if not dets:
            return {
                "status": "decode_failed",
                "frames_sampled": 0,
                "staged_video_upload": False,
                "context_mismatch": False,
                "trust_cap": 0.70,
                "flags": ["VIDEO_DECODE_FAILED"],
            }

        max_det = max(dets)
        min_det = min(dets)
        det_gap = _safe_div(max_det - min_det, max(1, max_det), 1.0)

        # Check visual continuity across frames via pHash similarity
        min_phash_sim = 1.0
        if len(frame_phashes) >= 2:
            sims = []
            for a, b in zip(frame_phashes, frame_phashes[1:]):
                bit_len = a.hash.size
                sims.append(1.0 - ((a - b) / bit_len))
            min_phash_sim = float(min(sims))

        context_mismatch = non_store_frame_hit or (store_detections > 0 and max_det == 0)
        flags: List[str] = []
        trust_cap = 1.0

        if context_mismatch:
            flags.append("CRITICAL_FRAUD: VIDEO_CONTEXT_MISMATCH")
            trust_cap = 0.0
            status = "critical_video_context_mismatch"
        elif staged_video_upload:
            flags.append("STAGED_VIDEO_UPLOAD")
            trust_cap = min(trust_cap, 0.45)
            status = "staged_mismatch"
        elif det_gap > 0.55 and min_phash_sim < 0.35:
            flags.append("VIDEO_TEMPORAL_INCONSISTENCY")
            trust_cap = min(trust_cap, 0.55)
            status = "ok_inconsistent"
        else:
            status = "ok_consistent"

        return {
            "status": status,
            "frames_sampled": len(dets),
            "frame_stats": frame_stats,
            "det_gap": round(float(det_gap), 4),
            "min_frame_phash_similarity": round(float(min_phash_sim), 4),
            "staged_video_upload": staged_video_upload,
            "context_mismatch": context_mismatch,
            "trust_cap": trust_cap,
            "flags": flags,
        }
    except VisionUnavailableError:
        raise
    except Exception as e:
        logger.warning(f"Video verification error: {e}")
        return {
            "status": "error",
            "frames_sampled": 0,
            "staged_video_upload": False,
            "context_mismatch": False,
            "trust_cap": 0.75,
            "flags": ["VIDEO_AUDIT_ERROR"],
        }
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass
        for p in extracted_paths:
            try:
                os.remove(p)
            except OSError:
                pass


# ── Category-wise Indian FMCG unit valuation bands (INR per visible unit) ────
FMCG_CATEGORY_PRICE_BANDS: Dict[int, Any] = {
    0: ("general_fmcg_retail_unit", 80, 120, 180),
    1: ("biscuits_snacks", 20, 35, 60),
    2: ("noodles_ready_eat", 15, 30, 75),
    3: ("beverages_juices", 35, 65, 120),
    4: ("dairy_refrigerated", 30, 55, 110),
    5: ("edible_oil_ghee", 130, 210, 450),
    6: ("staples_grains_pulses", 70, 135, 250),
    7: ("personal_care_soap_shampoo", 45, 115, 240),
    8: ("home_care_detergent", 60, 140, 290),
    9: ("spices_masalas_condiments", 25, 60, 140),
}


def extract_vision_features(image_paths: List[str]) -> Dict[str, Any]:
    """Run retail YOLO inference on store photos and return structured inventory signals."""
    model = load_model()
    if model is None:
        raise VisionUnavailableError("YOLOv8 retail detector (best.pt) failed to load.")

    if not image_paths:
        logger.warning("extract_vision_features called with empty image list")
        return _empty_features()

    per_image_results: List[Dict[str, Any]] = []
    total_detections = 0
    total_bbox_area = 0
    total_image_area = 0
    all_class_ids: List[int] = []

    for path in image_paths:
        logger.info(f"  -> Analyzing {Path(path).name}")
        result = _run_inference_on_image(model, path)
        per_image_results.append({
            "file": Path(path).name,
            "detections": result["detections"],
            "shelf_density": result["shelf_density"],
            "confidence_mean": result["confidence_mean"],
            "image_width": result["image_width"],
            "image_height": result["image_height"],
            "class_ids": result["class_ids"],
            "mean_bbox_area_ratio": result["mean_bbox_area_ratio"],
        })
        total_detections += result["detections"]
        total_bbox_area += result["bbox_area_px"]
        total_image_area += result["image_area_px"]
        all_class_ids.extend(result["class_ids"])

    images_analyzed = len(image_paths)
    shelf_density_index = (
        round(min(1.0, total_bbox_area / total_image_area), 4) if total_image_area > 0 else 0.0
    )
    avg_detections = round(total_detections / images_analyzed, 2) if images_analyzed > 0 else 0.0

    # Distinct class proxy: honest zero when no detections
    unique_classes = set(all_class_ids)
    if total_detections <= 0:
        sku_diversity_proxy = 0
    elif len(unique_classes) > 1:
        sku_diversity_proxy = len(unique_classes)
    else:
        sku_diversity_proxy = max(1, int(total_detections * 0.25))

    category_counts: Dict[int, int] = {}
    for cid in all_class_ids:
        category_counts[int(cid)] = category_counts.get(int(cid), 0) + 1

    category_value_breakdown: Dict[str, Dict[str, Any]] = {}
    if len(unique_classes) > 1:
        multiclass_total = 0
        for cid, count in sorted(category_counts.items()):
            cat_name, low_p, mid_p, high_p = FMCG_CATEGORY_PRICE_BANDS.get(
                cid, (f"fmcg_class_{cid}", 80, 120, 180)
            )
            subtotal = int(count * mid_p)
            multiclass_total += subtotal
            category_value_breakdown[cat_name] = {
                "class_id": cid,
                "count": count,
                "unit_price_band_inr": [low_p, high_p],
                "unit_price_mid_inr": mid_p,
                "estimated_value_inr": subtotal,
            }
        inventory_value_proxy = multiclass_total
        calibration_note = "multiclass_fmcg_price_band_v1"
    else:
        inventory_value_proxy = int(total_detections * 120)
        if total_detections > 0:
            category_value_breakdown["general_fmcg_retail_unit"] = {
                "class_id": 0,
                "count": total_detections,
                "unit_price_band_inr": [80, 180],
                "unit_price_mid_inr": 120,
                "estimated_value_inr": inventory_value_proxy,
            }
        calibration_note = "uncalibrated_unit_proxy_120_inr"

    # Additional tabular features expected by kirana_model.pkl
    brand_visibility = round(min(1.0, avg_detections / 40.0), 4) if total_detections > 0 else 0.0
    shelf_layers = round(max(1.0, avg_detections / 8.0), 2) if total_detections > 0 else 0.0

    if total_detections == 0:
        refill_signal = "No Supply Detected"
    elif shelf_density_index < 0.45:
        refill_signal = "High Depletion (Restock needed)"
    elif shelf_density_index > 0.85:
        refill_signal = "Overstocked (Slow turnover / Staged)"
    else:
        refill_signal = "Healthy Turnover"

    logger.info(
        f"Vision summary: {total_detections} detections across {images_analyzed} images "
        f"| density={shelf_density_index:.3f}"
    )

    return {
        "total_product_detections": total_detections,
        "shelf_density_index": shelf_density_index,
        "inventory_value_proxy": inventory_value_proxy,
        "sku_diversity_proxy": sku_diversity_proxy,
        "refill_signal_proxy": refill_signal,
        "brand_visibility": brand_visibility,
        "shelf_layers": shelf_layers,
        "unique_class_ids": sorted(unique_classes),
        "images_analyzed": images_analyzed,
        "demo_mode": False,
        "model_path": str(_resolve_model_path()),
        "calibration_note": calibration_note,
        "category_value_breakdown": category_value_breakdown,
        "per_image": per_image_results,
        # Legacy-compatible fields
        "total_products_detected": total_detections,
        "total_bbox_area": total_bbox_area,
        "total_image_area": total_image_area,
        "overall_shelf_density_index": shelf_density_index,
        "avg_detections_per_image": avg_detections,
        "image_count": images_analyzed,
    }


def _empty_features() -> Dict[str, Any]:
    return {
        "total_product_detections": 0,
        "shelf_density_index": 0.0,
        "inventory_value_proxy": 0,
        "sku_diversity_proxy": 0,
        "refill_signal_proxy": "No Supply Detected",
        "brand_visibility": 0.0,
        "shelf_layers": 0.0,
        "unique_class_ids": [],
        "images_analyzed": 0,
        "demo_mode": False,
        "model_path": str(_resolve_model_path() or "unavailable"),
        "calibration_note": "uncalibrated_unit_proxy_120_inr",
        "category_value_breakdown": {},
        "per_image": [],
        "total_products_detected": 0,
        "total_bbox_area": 0,
        "total_image_area": 0,
        "overall_shelf_density_index": 0.0,
        "avg_detections_per_image": 0.0,
        "image_count": 0,
    }
