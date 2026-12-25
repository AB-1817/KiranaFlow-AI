"""Stage-1 Store Domain Gatekeeper for KiranaFlow AI.

Prevents non-store uploads (animals, selfies, cars, documents, screenshots,
blank/corrupt frames) from entering financial underwriting.

Three-layer free open-source architecture:
1. Pixel & file integrity pre-check (decode, min resolution, blank/flatness, blur, aspect).
2. Zero-shot visual-semantic verification via Google SigLIP
   (`google/siglip-base-patch16-224`) + COCO negative-object detection via YOLOv8n.
3. Retail supply verification using primary `best.pt` product detections.
"""

from __future__ import annotations

from app_config import is_local_env
import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image

from vision import BACKEND_DIR, MODELS_DIR, ULTRALYTICS_CACHE_DIR

os.environ.setdefault("YOLO_CONFIG_DIR", str(ULTRALYTICS_CACHE_DIR))

try:
    import cv2
    CV2_AVAILABLE = True
except ImportError:
    cv2 = None  # type: ignore
    CV2_AVAILABLE = False

logger = logging.getLogger("kiranaflow.gatekeeper")

SIGLIP_MODEL_ID = "google/siglip-base-patch16-224"
SIGLIP_ONNX_PATH = MODELS_DIR / "siglip_vision.onnx"
SIGLIP_PROMPTS_PATH = MODELS_DIR / "siglip_prompts.npz"
COCO_ONNX_PATH = MODELS_DIR / "yolov8n.onnx"
COCO_MODEL_PATH = MODELS_DIR / "yolov8n.pt"

STORE_PROMPTS = [
    "grocery store shelves stocked with snacks and bottles",
    "interior of a small retail shop or convenience store",
    "retail store counter displaying packaged merchandise",
]

NEGATIVE_PROMPTS: List[Tuple[str, str]] = [
    ("photo of a dog, cat, or pet animal", "NON_STORE_ANIMAL_DETECTED"),
    ("selfie or portrait of a person", "NON_STORE_SELFIE_OR_PORTRAIT"),
    ("printed paper receipt, invoice, or document", "NON_STORE_DOCUMENT_IMAGE"),
    ("bus, car, motorcycle, or outdoor street", "NON_STORE_OUTDOOR_OR_VEHICLE"),
    ("phone screenshot or chat message screen", "NON_STORE_SCREENSHOT"),
    ("blank wall or solid dark screen", "NON_STORE_EMPTY_OR_SURFACE"),
]

# Pictures that are not a camera looking at a real place. Kept apart from the lists above
# so they do not change the other scores. Compared only with the best store prompt.
ARTIFICIAL_PROMPTS: List[Tuple[str, str]] = [
    ("a flat digital drawing made of coloured rectangles", "NON_STORE_DRAWN_OR_RENDERED"),
    ("a cartoon or illustration of shop shelves", "NON_STORE_DRAWN_OR_RENDERED"),
    ("a computer generated 3d render of a store", "NON_STORE_DRAWN_OR_RENDERED"),
    ("a photograph of a computer monitor or phone screen", "NON_STORE_SCREEN_PHOTO"),
]
# In logits. On 2026-12-25 real shop photos scored -2.1 or lower and drawings +5 or higher.
ARTIFICIAL_MARGIN = 2.0

# COCO class indices for negative domain filtering
_COCO_ANIMAL_IDS = {14: "bird", 15: "cat", 16: "dog", 17: "horse", 18: "sheep", 19: "cow", 20: "elephant", 21: "bear"}
_COCO_VEHICLE_IDS = {1: "bicycle", 2: "car", 3: "motorcycle", 5: "bus", 7: "truck"}
_COCO_PERSON_ID = 0

_siglip_bundle: Optional[Tuple[Any, Any, Any]] = None  # (processor, model, cached_text_embeds)
_siglip_load_attempted = False
_coco_model: Optional[Any] = None
_coco_load_attempted = False

# Optional test-injection hooks for deterministic offline unit tests
_custom_semantic_fn: Optional[Callable[[str], Dict[str, Any]]] = None
_custom_coco_fn: Optional[Callable[[str], List[Dict[str, Any]]]] = None


def set_gatekeeper_test_hooks(
    *,
    semantic_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
    coco_fn: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
) -> None:
    """Allow tests to inject deterministic semantic / COCO verdicts."""
    global _custom_semantic_fn, _custom_coco_fn
    _custom_semantic_fn = semantic_fn
    _custom_coco_fn = coco_fn


def _extract_tensor(out: Any) -> Any:
    """Handle transformers 5.x BaseModelOutputWithPooling vs raw Tensor."""
    if hasattr(out, "pooler_output") and out.pooler_output is not None:
        return out.pooler_output
    if hasattr(out, "text_embeds"):
        return out.text_embeds
    if hasattr(out, "image_embeds"):
        return out.image_embeds
    return out


# Without the lock a second thread sees "load attempted" and silently skips the check.
_model_load_lock = threading.RLock()


def strict_models() -> bool:
    """In production every gatekeeper model must be present; otherwise requests are refused."""
    flag = os.environ.get("REQUIRE_GATEKEEPER", "").strip()
    if flag:
        return flag == "1"
    return not is_local_env()


def missing_models() -> List[str]:
    """Load the gatekeeper models and name any that cannot be used."""
    missing = []
    if _custom_semantic_fn is None and _load_siglip() is None:
        missing.append("siglip")
    if _custom_coco_fn is None and _load_coco_yolo() is None:
        missing.append("coco")
    return missing


def _load_siglip() -> Optional[Any]:
    with _model_load_lock:
        return _load_siglip_unlocked()


def _load_coco_yolo() -> Optional[Any]:
    with _model_load_lock:
        return _load_coco_yolo_unlocked()


def _load_siglip_unlocked() -> Optional[Any]:
    """Lazily load SigLIP ONNX classifier (fast CPU path) or HF PyTorch fallback."""
    global _siglip_bundle, _siglip_load_attempted
    if _siglip_bundle is not None:
        return _siglip_bundle
    if _siglip_load_attempted or os.environ.get("KIRANAFLOW_DISABLE_SIGLIP") == "1":
        return None

    _siglip_load_attempted = True
    prefer_pt = os.environ.get("KIRANAFLOW_USE_PT") == "1"

    if not prefer_pt and SIGLIP_ONNX_PATH.exists() and SIGLIP_PROMPTS_PATH.exists():
        try:
            from onnx_yolo import OnnxSiglipClassifier

            clf = OnnxSiglipClassifier(SIGLIP_ONNX_PATH, SIGLIP_PROMPTS_PATH)
            _siglip_bundle = ("onnx", clf)
            logger.info("Stage-1 Gatekeeper loaded SigLIP ONNX Runtime encoder")
            return _siglip_bundle
        except Exception as e:
            logger.warning(f"SigLIP ONNX load failed ({e}), falling back to PyTorch SigLIP ...")

    try:
        import torch
        local_only = os.environ.get("KIRANAFLOW_ALLOW_MODEL_DOWNLOAD") != "1"
        if local_only:
            os.environ.setdefault("HF_HUB_OFFLINE", "1")
        from transformers.models.siglip import SiglipModel, SiglipProcessor

        processor = SiglipProcessor.from_pretrained(SIGLIP_MODEL_ID, local_files_only=local_only, use_fast=False)
        model = SiglipModel.from_pretrained(SIGLIP_MODEL_ID, local_files_only=local_only)
        model.eval()

        prompts = STORE_PROMPTS + [p for p, _ in NEGATIVE_PROMPTS]
        text_inputs = processor(text=prompts, padding="max_length", truncation=True, return_tensors="pt")
        with torch.no_grad():
            txt_raw = model.get_text_features(**text_inputs)
            text_embeds = _extract_tensor(txt_raw)
            text_embeds = text_embeds / text_embeds.norm(p=2, dim=-1, keepdim=True)
            art_inputs = processor(
                text=[p for p, _ in ARTIFICIAL_PROMPTS], padding="max_length", truncation=True, return_tensors="pt"
            )
            art_embeds = _extract_tensor(model.get_text_features(**art_inputs))
            art_embeds = art_embeds / art_embeds.norm(p=2, dim=-1, keepdim=True)

        _siglip_bundle = ("torch", processor, model, text_embeds, art_embeds)
        logger.info("Stage-1 Gatekeeper loaded PyTorch SigLIP and prompt embeddings")
        return _siglip_bundle
    except Exception as e:
        logger.warning(f"SigLIP gatekeeper unavailable (using COCO + pixel + YOLO thresholds): {e}")
        return None


def _load_coco_yolo_unlocked() -> Optional[Any]:
    """Lazily load YOLOv8n COCO ONNX (fast CPU path) or PyTorch fallback."""
    global _coco_model, _coco_load_attempted
    if _coco_model is not None:
        return _coco_model
    if _coco_load_attempted or os.environ.get("KIRANAFLOW_DISABLE_COCO") == "1":
        return None

    _coco_load_attempted = True
    prefer_pt = os.environ.get("KIRANAFLOW_USE_PT") == "1"

    if not prefer_pt and COCO_ONNX_PATH.exists():
        try:
            from onnx_yolo import OnnxYoloDetector

            _coco_model = OnnxYoloDetector(COCO_ONNX_PATH)
            logger.info("Stage-1 Gatekeeper loaded YOLOv8n COCO ONNX detector")
            return _coco_model
        except Exception as e:
            logger.warning(f"COCO ONNX load failed ({e}), falling back to PyTorch YOLOv8n ...")

    if not COCO_MODEL_PATH.exists() and os.environ.get("KIRANAFLOW_ALLOW_MODEL_DOWNLOAD") != "1":
        logger.warning(f"COCO negative filter weights not found at {COCO_MODEL_PATH}")
        return None

    try:
        from ultralytics import YOLO
        _coco_model = YOLO(str(COCO_MODEL_PATH))
        logger.info("Stage-1 Gatekeeper loaded PyTorch YOLOv8n COCO filter")
        return _coco_model
    except Exception as e:
        logger.warning(f"YOLOv8n COCO gatekeeper unavailable: {e}")
        return None


def get_gatekeeper_status() -> Dict[str, Any]:
    """Report which gatekeeper backends are available on disk/cache."""
    hf_snap = Path.home() / ".cache" / "huggingface" / "hub" / f"models--{SIGLIP_MODEL_ID.replace('/', '--')}" / "snapshots"
    siglip_onnx_ready = SIGLIP_ONNX_PATH.exists() and SIGLIP_PROMPTS_PATH.exists()
    siglip_torch_cached = any(hf_snap.rglob("model.safetensors")) if hf_snap.exists() else False
    siglip_cached = _siglip_bundle is not None or siglip_onnx_ready or siglip_torch_cached
    coco_cached = _coco_model is not None or COCO_ONNX_PATH.exists() or COCO_MODEL_PATH.exists()

    siglip_backend = (
        _siglip_bundle[0]
        if isinstance(_siglip_bundle, tuple) and _siglip_bundle
        else ("onnx" if siglip_onnx_ready else ("torch" if siglip_torch_cached else "none"))
    )
    coco_backend = (
        "onnx"
        if (_coco_model is not None and type(_coco_model).__name__ == "OnnxYoloDetector")
        or (COCO_ONNX_PATH.exists() and _coco_model is None)
        else ("torch" if (_coco_model is not None or COCO_MODEL_PATH.exists()) else "none")
    )
    return {
        "pixel_integrity": True,
        "siglip_cached": siglip_cached,
        "siglip_loaded": _siglip_bundle is not None,
        "siglip_backend": siglip_backend,
        "coco_cached": coco_cached,
        "coco_loaded": _coco_model is not None,
        "coco_backend": coco_backend,
    }


# ── Layer 1: Pixel & File Integrity Pre-Check ─────────────────────────────────

def check_image_integrity(image_path: str) -> Dict[str, Any]:
    """Verify image decodes cleanly and meets resolution, entropy, blur, and aspect rules."""
    reasons: List[str] = []
    fname = Path(image_path).name

    try:
        with Image.open(image_path) as raw:
            raw.load()
            rgb = raw.convert("RGB")
            w, h = rgb.size
            arr = np.asarray(rgb, dtype=np.uint8)
    except Exception as e:
        return {
            "passed": False,
            "file": fname,
            "width": 0,
            "height": 0,
            "reasons": ["CORRUPT_OR_UNREADABLE_IMAGE"],
            "error": str(e),
        }

    if w < 200 or h < 200:
        reasons.append("IMAGE_RESOLUTION_TOO_LOW")

    aspect = max(w / max(1, h), h / max(1, w))
    if aspect > 4.0:
        reasons.append("EXTREME_ASPECT_RATIO_SCREENSHOT")

    gray = np.mean(arr, axis=2)
    std_val = float(np.std(gray))
    if std_val < 8.0:
        reasons.append("BLANK_OR_SOLID_IMAGE")

    if CV2_AVAILABLE and cv2 is not None and w >= 64 and h >= 64:
        try:
            lap_var = float(cv2.Laplacian(gray.astype(np.uint8), cv2.CV_64F).var())
            if lap_var < 6.0 and std_val < 18.0:
                reasons.append("SEVERE_BLUR_OR_EMPTY_FRAME")
        except Exception:
            pass

    return {
        "passed": len(reasons) == 0,
        "file": fname,
        "width": w,
        "height": h,
        "std_luma": round(std_val, 2),
        "reasons": reasons,
    }


def precheck_batch_integrity(image_paths: List[str]) -> Dict[str, Any]:
    """Run Layer-1 integrity check across all uploaded store images before heavy ML inference."""
    per_image = [check_image_integrity(p) for p in image_paths]
    all_reasons: List[str] = []
    for item in per_image:
        all_reasons.extend(item["reasons"])
    passed = all(item["passed"] for item in per_image)
    return {
        "passed": passed,
        "reason_codes": list(dict.fromkeys(all_reasons)),
        "per_image": per_image,
    }


# ── Layer 2A: Zero-Shot SigLIP Classification ─────────────────────────────────

def _score_siglip(image_path: str) -> Optional[Dict[str, Any]]:
    if _custom_semantic_fn is not None:
        return _custom_semantic_fn(image_path)

    bundle = _load_siglip()
    if bundle is None:
        return None

    if bundle[0] == "onnx":
        try:
            return bundle[1].score_image(image_path)
        except Exception as e:
            logger.warning(f"SigLIP ONNX scoring failed on {Path(image_path).name}: {e}")
            return None

    _, processor, model, text_embeds, art_embeds = bundle
    try:
        import torch
        with Image.open(image_path) as raw:
            pil_img = raw.convert("RGB")

        img_inputs = processor(images=pil_img, return_tensors="pt")
        with torch.no_grad():
            img_raw = model.get_image_features(**img_inputs)
            img_embeds = _extract_tensor(img_raw)
            img_embeds = img_embeds / img_embeds.norm(p=2, dim=-1, keepdim=True)
            logits = (
                torch.matmul(img_embeds, text_embeds.t()) * model.logit_scale.exp() + model.logit_bias
            )[0]
            sig_probs = torch.sigmoid(logits).cpu().tolist()
            sm_probs = torch.softmax(logits, dim=-1).cpu().tolist()
            art_logits = (torch.matmul(img_embeds, art_embeds.t()) * model.logit_scale.exp() + model.logit_bias)[0]
            art_idx = int(torch.argmax(art_logits))
            art_margin = float(art_logits[art_idx] - logits[: len(STORE_PROMPTS)].max())

        n_store = len(STORE_PROMPTS)
        store_sig = float(max(sig_probs[:n_store]))
        store_sm = float(sum(sm_probs[:n_store]))

        neg_sm_list = sm_probs[n_store:]
        neg_sig_list = sig_probs[n_store:]
        best_neg_idx = int(np.argmax(neg_sm_list))
        neg_sm = float(sum(neg_sm_list))
        neg_sig = float(neg_sig_list[best_neg_idx])
        neg_code = NEGATIVE_PROMPTS[best_neg_idx][1]

        return {
            "store_score": round(store_sig, 4),
            "store_softmax": round(store_sm, 4),
            "top_negative_score": round(neg_sig, 4),
            "negative_softmax": round(neg_sm, 4),
            "top_negative_code": neg_code,
            "artificial_margin": round(art_margin, 4),
            "artificial_code": ARTIFICIAL_PROMPTS[art_idx][1],
        }
    except Exception as e:
        logger.warning(f"SigLIP scoring failed on {Path(image_path).name}: {e}")
        return None


# ── Layer 2B: COCO Negative Object Detection ──────────────────────────────────

def _detect_coco_objects(image_path: str) -> Optional[List[Dict[str, Any]]]:
    if _custom_coco_fn is not None:
        return _custom_coco_fn(image_path)

    coco = _load_coco_yolo()
    if coco is None:
        return None

    try:
        with Image.open(image_path) as im:
            w, h = im.size
        img_area = max(1.0, float(w * h))
        res = coco.predict(source=image_path, verbose=False, conf=0.35, imgsz=640)[0]
        if res.boxes is None or len(res.boxes) == 0:
            return []

        scale_x = w / (res.orig_shape[1] if getattr(res, "orig_shape", None) else w)
        scale_y = h / (res.orig_shape[0] if getattr(res, "orig_shape", None) else h)

        dets: List[Dict[str, Any]] = []
        for box in res.boxes:
            x1, y1, x2, y2 = box.xyxy[0].cpu().numpy()
            area_ratio = (max(0.0, float(x2 - x1) * scale_x) * max(0.0, float(y2 - y1) * scale_y)) / img_area
            cls_id = int(box.cls[0].cpu().numpy()) if box.cls is not None else -1
            conf = float(box.conf[0].cpu().numpy())
            dets.append({"class_id": cls_id, "conf": round(conf, 4), "area_ratio": round(area_ratio, 4)})
        return dets
    except Exception as e:
        logger.warning(f"COCO negative filter failed on {Path(image_path).name}: {e}")
        return None


# ── Unified Single-Image & Batch Gatekeeper ───────────────────────────────────

def evaluate_single_image(
    image_path: str,
    retail_detections: Optional[int] = None,
    retail_shelf_density: Optional[float] = None,
) -> Dict[str, Any]:
    """Evaluate one image across Integrity + SigLIP + COCO + retail product counts."""
    integrity = check_image_integrity(image_path)
    reasons: List[str] = list(integrity["reasons"])
    hard_non_store_veto = not integrity["passed"]

    semantic = _score_siglip(image_path) if integrity["passed"] else None
    coco_dets = _detect_coco_objects(image_path) if integrity["passed"] else None

    if semantic is not None:
        s_sig = float(semantic.get("store_score", 0.0))
        n_sig = float(semantic.get("top_negative_score", 0.0))
        s_sm = float(semantic.get("store_softmax", 0.5))
        n_sm = float(semantic.get("negative_softmax", 0.0))
        n_code = str(semantic.get("top_negative_code", "NON_STORE_IMAGE_DETECTED"))

        # Softmax cancels SigLIP's negative logit_bias cleanly; sigmoid catches absolute confidence
        softmax_veto = (n_sm >= 0.65 and s_sm <= 0.35)
        sigmoid_veto = (n_sig > s_sig * 1.15 and n_sig >= 0.05) or (s_sig < 0.01 and n_sig > s_sig)
        if softmax_veto or sigmoid_veto:
            reasons.append(n_code)
            reasons.append("NON_STORE_IMAGE_DETECTED")
            hard_non_store_veto = True

    if semantic is not None and float(semantic.get("artificial_margin", float("-inf"))) >= ARTIFICIAL_MARGIN:
        reasons.append(str(semantic.get("artificial_code", "NON_STORE_DRAWN_OR_RENDERED")))
        reasons.append("NON_STORE_IMAGE_DETECTED")
        hard_non_store_veto = True

    if coco_dets:
        retail_cnt = int(retail_detections or 0)
        for det in coco_dets:
            cid = det["class_id"]
            area = det["area_ratio"]
            conf = det["conf"]
            if cid in _COCO_ANIMAL_IDS and (area >= 0.08 or (conf >= 0.45 and retail_cnt < 3)):
                reasons.append("NON_STORE_ANIMAL_DETECTED")
                reasons.append("NON_STORE_IMAGE_DETECTED")
                hard_non_store_veto = True
            elif cid in _COCO_VEHICLE_IDS and (area >= 0.15 and retail_cnt < 3):
                reasons.append("NON_STORE_OUTDOOR_OR_VEHICLE")
                reasons.append("NON_STORE_IMAGE_DETECTED")
                hard_non_store_veto = True
            elif cid == _COCO_PERSON_ID and area >= 0.45 and retail_cnt < 3:
                reasons.append("NON_STORE_SELFIE_OR_PORTRAIT")
                reasons.append("NON_STORE_IMAGE_DETECTED")
                hard_non_store_veto = True

    if retail_detections is not None and integrity["passed"]:
        siglip_store_ok = (
            semantic is not None
            and (float(semantic.get("store_softmax", 0.0)) >= 0.60 or float(semantic.get("store_score", 0.0)) >= 0.30)
            and not hard_non_store_veto
        )
        if retail_detections == 0 and not siglip_store_ok:
            reasons.append("INSUFFICIENT_RETAIL_OBJECTS")
        elif retail_detections < 2 and (retail_shelf_density or 0.0) < 0.02 and not siglip_store_ok:
            reasons.append("INSUFFICIENT_RETAIL_OBJECTS")

    unique_reasons = list(dict.fromkeys(reasons))
    return {
        "file": Path(image_path).name,
        "passed": len(unique_reasons) == 0,
        "hard_non_store_veto": hard_non_store_veto,
        "reasons": unique_reasons,
        "integrity": integrity,
        "semantic": semantic,
        "coco_objects_count": len(coco_dets) if coco_dets is not None else None,
        "retail_detections": retail_detections,
    }


class GatekeeperUnavailableError(RuntimeError):
    pass


def validate_store_batch(
    image_paths: List[str],
    vision_features: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Validate an uploaded batch of 3–5 store photos before financial underwriting."""
    per_image_vision = {
        idx: item
        for idx, item in enumerate((vision_features or {}).get("per_image", []))
    }

    per_image_verdicts: List[Dict[str, Any]] = []
    batch_reasons: List[str] = []
    valid_store_count = 0
    any_hard_veto = False

    for idx, path in enumerate(image_paths):
        v_item = per_image_vision.get(idx, {})
        verdict = evaluate_single_image(
            path,
            retail_detections=v_item.get("detections"),
            retail_shelf_density=v_item.get("shelf_density"),
        )
        per_image_verdicts.append(verdict)
        if verdict["passed"]:
            valid_store_count += 1
        if verdict["hard_non_store_veto"]:
            any_hard_veto = True
        batch_reasons.extend(verdict["reasons"])

    # A model that fails at run time must not turn into a silently weaker check.
    degraded = strict_models() and any(
        v["integrity"]["passed"] and (v["semantic"] is None or v["coco_objects_count"] is None)
        for v in per_image_verdicts
    )

    total_detections = int((vision_features or {}).get("total_product_detections", 0))
    overall_density = float((vision_features or {}).get("shelf_density_index", 0.0))

    if valid_store_count < 2:
        batch_reasons.append("INSUFFICIENT_VALID_STORE_IMAGES")
    if vision_features is not None and (total_detections < 5 or overall_density < 0.02):
        batch_reasons.append("INSUFFICIENT_SUPPLY_EVIDENCE")

    unique_reasons = list(dict.fromkeys(batch_reasons))
    if degraded:
        raise GatekeeperUnavailableError("A store-verification model is unavailable.")
    passed = (not any_hard_veto) and (valid_store_count >= 2) and (
        vision_features is None or (total_detections >= 5 and overall_density >= 0.02)
    )

    if passed:
        message = "Store evidence passed Stage-1 domain gatekeeper."
    else:
        message = (
            "Upload rejected by Stage-1 Store Domain Gatekeeper: "
            + ", ".join(unique_reasons)
            + ". Please upload 3-5 clear, unedited photos of stocked kirana store shelves or storefront."
        )

    return {
        "passed": passed,
        "valid_store_images": valid_store_count,
        "total_images": len(image_paths),
        "reason_codes": unique_reasons,
        "message": message,
        "per_image": per_image_verdicts,
        "gatekeeper_backends": get_gatekeeper_status(),
    }
