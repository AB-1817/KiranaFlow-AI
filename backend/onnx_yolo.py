"""Pure ONNX Runtime inference engine for YOLOv8 + SigLIP gatekeeper (zero PyTorch at runtime)."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, List, Optional, Tuple

import numpy as np
from PIL import Image

logger = logging.getLogger("kiranaflow.onnx")


class _ArrayWrapper:
    """Compatibility shim so box attributes work cleanly with .cpu().numpy() or indexing."""

    def __init__(self, arr: np.ndarray):
        self._arr = np.asarray(arr, dtype=np.float32)

    def cpu(self) -> "_ArrayWrapper":
        return self

    def numpy(self) -> np.ndarray:
        return self._arr

    def __getitem__(self, item: Any) -> Any:
        return self._arr[item]

    def __float__(self) -> float:
        return float(self._arr.ravel()[0])


class OnnxBox:
    def __init__(self, xyxy: np.ndarray, conf: float, cls_id: int):
        self.xyxy = [_ArrayWrapper(xyxy)]
        self.conf = [_ArrayWrapper(np.array(conf, dtype=np.float32))]
        self.cls = [_ArrayWrapper(np.array(cls_id, dtype=np.float32))]


class OnnxBoxes:
    def __init__(self, items: List[OnnxBox]):
        self._items = items

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self):
        return iter(self._items)


class OnnxPredictResult:
    def __init__(self, orig_shape: Tuple[int, int], boxes: List[OnnxBox]):
        self.orig_shape = orig_shape  # (height, width) matching Ultralytics convention
        self.boxes = OnnxBoxes(boxes)


def _letterbox_image(
    source: Any,
    imgsz: int = 640,
) -> Tuple[np.ndarray, Tuple[int, int], float, Tuple[float, float]]:
    if isinstance(source, np.ndarray):
        # Assume RGB if ndarray
        pil_img = Image.fromarray(source.astype(np.uint8)).convert("RGB")
    else:
        with Image.open(str(source)) as raw:
            pil_img = raw.convert("RGB")

    orig_w, orig_h = pil_img.size
    ratio = min(imgsz / max(orig_w, 1), imgsz / max(orig_h, 1))
    new_w = int(round(orig_w * ratio))
    new_h = int(round(orig_h * ratio))

    if (orig_w, orig_h) != (new_w, new_h):
        resized = pil_img.resize((new_w, new_h), Image.Resampling.BILINEAR)
    else:
        resized = pil_img

    dw = (imgsz - new_w) / 2.0
    dh = (imgsz - new_h) / 2.0
    top = int(round(dh - 0.1))
    left = int(round(dw - 0.1))

    canvas = Image.new("RGB", (imgsz, imgsz), (114, 114, 114))
    canvas.paste(resized, (left, top))

    arr = np.asarray(canvas, dtype=np.float32) / 255.0
    nchw = np.transpose(arr, (2, 0, 1))[np.newaxis, ...].astype(np.float32)
    return nchw, (orig_h, orig_w), ratio, (float(left), float(top))


def _nms_numpy(boxes: np.ndarray, scores: np.ndarray, iou_thresh: float = 0.45, max_det: int = 500) -> List[int]:
    if len(boxes) == 0:
        return []
    x1 = boxes[:, 0]
    y1 = boxes[:, 1]
    x2 = boxes[:, 2]
    y2 = boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    order = scores.argsort()[::-1]

    keep: List[int] = []
    while order.size > 0 and len(keep) < max_det:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(x1[i], x1[rest])
        yy1 = np.maximum(y1[i], y1[rest])
        xx2 = np.minimum(x2[i], x2[rest])
        yy2 = np.minimum(y2[i], y2[rest])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        union = areas[i] + areas[rest] - inter + 1e-6
        iou = inter / union
        order = rest[iou <= iou_thresh]
    return keep


def cpu_limit(cpu_max: Path = Path("/sys/fs/cgroup/cpu.max")) -> int:
    """CPUs this process may use, or 0 when nothing limits it.

    ONNX Runtime starts one thread per host core. Inside a container limited to
    fewer CPUs those threads fight each other and inference slows many times over.
    ORT_NUM_THREADS overrides the value read from the container.
    """
    override = os.environ.get("ORT_NUM_THREADS", "")
    if override.isdigit():
        return int(override)
    try:
        quota, period = cpu_max.read_text().split()
        return max(1, int(quota) // int(period))
    except (OSError, ValueError):  # not Linux, or quota is "max"
        return 0


def session_options():
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    opts.intra_op_num_threads = cpu_limit()  # 0 keeps the ONNX Runtime default
    return opts


class OnnxYoloDetector:
    """Drop-in CPU ONNX Runtime replacement for Ultralytics YOLO .predict()."""

    def __init__(self, onnx_path: Path | str, imgsz: int = 640):
        import onnxruntime as ort

        self.model_path = Path(onnx_path)
        self.imgsz = imgsz
        self.session = ort.InferenceSession(
            str(self.model_path),
            sess_options=session_options(),
            providers=["CPUExecutionProvider"],
        )
        self.input_name = self.session.get_inputs()[0].name

    def predict(
        self,
        source: Any,
        conf: float = 0.25,
        iou: float = 0.45,
        imgsz: int = 640,
        verbose: bool = False,
    ) -> List[OnnxPredictResult]:
        _ = verbose
        nchw, (orig_h, orig_w), ratio, (pad_x, pad_y) = _letterbox_image(source, imgsz=imgsz)
        outputs = self.session.run(None, {self.input_name: nchw})
        raw = outputs[0]
        if raw.ndim == 3:
            raw = raw[0]

        # YOLOv8 export shape is (4 + nc, num_anchors) -> transpose to (num_anchors, 4 + nc)
        if raw.shape[0] < raw.shape[1]:
            preds = raw.T
        else:
            preds = raw

        if preds.shape[1] <= 4:
            return [OnnxPredictResult((orig_h, orig_w), [])]

        class_scores = preds[:, 4:]
        cls_ids = np.argmax(class_scores, axis=1)
        confs = np.max(class_scores, axis=1)

        mask = confs >= float(conf)
        if not np.any(mask):
            return [OnnxPredictResult((orig_h, orig_w), [])]

        filt_boxes = preds[mask, :4]
        filt_confs = confs[mask]
        filt_cls = cls_ids[mask]

        cx, cy, w, h = filt_boxes[:, 0], filt_boxes[:, 1], filt_boxes[:, 2], filt_boxes[:, 3]
        x1 = (cx - w / 2.0 - pad_x) / ratio
        y1 = (cy - h / 2.0 - pad_y) / ratio
        x2 = (cx + w / 2.0 - pad_x) / ratio
        y2 = (cy + h / 2.0 - pad_y) / ratio

        xyxy = np.stack([
            np.clip(x1, 0.0, float(orig_w)),
            np.clip(y1, 0.0, float(orig_h)),
            np.clip(x2, 0.0, float(orig_w)),
            np.clip(y2, 0.0, float(orig_h)),
        ], axis=1)

        # Offset boxes slightly per class for class-aware NMS matching Ultralytics
        max_wh = 4096.0
        offsets = (filt_cls.astype(np.float32) * max_wh)[:, np.newaxis]
        keep = _nms_numpy(xyxy + offsets, filt_confs, iou_thresh=float(iou))

        items = [
            OnnxBox(xyxy[idx], float(filt_confs[idx]), int(filt_cls[idx]))
            for idx in keep
        ]
        return [OnnxPredictResult((orig_h, orig_w), items)]


class OnnxSiglipClassifier:
    """Pure ONNX Runtime zero-shot SigLIP image-text scorer (no torch/transformers needed)."""

    def __init__(self, vision_onnx_path: Path | str, prompts_npz_path: Path | str):
        import onnxruntime as ort

        self.vision_onnx_path = Path(vision_onnx_path)
        data = np.load(str(prompts_npz_path), allow_pickle=False)
        self.text_embeds = np.asarray(data["text_embeds"], dtype=np.float32)
        self.n_store = int(data["n_store"].ravel()[0])
        self.neg_codes = [str(x) for x in data["neg_codes"].tolist()]
        self.artificial_embeds = np.asarray(data["artificial_embeds"], dtype=np.float32)
        self.artificial_codes = [str(x) for x in data["artificial_codes"].tolist()]
        self.logit_scale = float(data["logit_scale"].ravel()[0])
        self.logit_bias = float(data["logit_bias"].ravel()[0])

        self.session = ort.InferenceSession(
            str(self.vision_onnx_path),
            sess_options=session_options(),
            providers=["CPUExecutionProvider"],
        )
        self.input_name = self.session.get_inputs()[0].name

    def score_image(self, image_path: str) -> dict:
        with Image.open(image_path) as raw:
            pil_img = raw.convert("RGB").resize((224, 224), Image.Resampling.BICUBIC)
        arr = (np.asarray(pil_img, dtype=np.float32) / 255.0 - 0.5) / 0.5
        pixel_values = np.transpose(arr, (2, 0, 1))[np.newaxis, ...].astype(np.float32)

        img_embeds = self.session.run(None, {self.input_name: pixel_values})[0]
        norm = np.linalg.norm(img_embeds, ord=2, axis=-1, keepdims=True)
        img_embeds = img_embeds / np.maximum(norm, 1e-12)

        logits = (img_embeds @ self.text_embeds.T)[0] * self.logit_scale + self.logit_bias
        sig_probs = 1.0 / (1.0 + np.exp(-np.clip(logits, -50.0, 50.0)))
        shifted = logits - np.max(logits)
        exp_l = np.exp(shifted)
        sm_probs = exp_l / np.sum(exp_l)

        store_sig = float(np.max(sig_probs[: self.n_store]))
        store_sm = float(np.sum(sm_probs[: self.n_store]))

        neg_sm_arr = sm_probs[self.n_store :]
        neg_sig_arr = sig_probs[self.n_store :]
        best_neg_idx = int(np.argmax(neg_sm_arr))

        artificial = (img_embeds @ self.artificial_embeds.T)[0] * self.logit_scale + self.logit_bias
        art_idx = int(np.argmax(artificial))

        return {
            "artificial_margin": round(float(artificial[art_idx] - np.max(logits[: self.n_store])), 4),
            "artificial_code": self.artificial_codes[art_idx],
            "store_score": round(store_sig, 4),
            "store_softmax": round(store_sm, 4),
            "top_negative_score": round(float(neg_sig_arr[best_neg_idx]), 4),
            "negative_softmax": round(float(np.sum(neg_sm_arr)), 4),
            "top_negative_code": self.neg_codes[best_neg_idx],
            "backend": "onnx",
        }

