"""DPDP privacy protection helpers: automatic face/PII blurring for stored images."""

from __future__ import annotations

import logging
import os
from typing import Tuple

import numpy as np
from PIL import Image

logger = logging.getLogger("kiranaflow.privacy")

try:
    import cv2

    CV2_AVAILABLE = True
    _HAAR_PATH = os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
    _FACE_CASCADE = cv2.CascadeClassifier(_HAAR_PATH) if os.path.exists(_HAAR_PATH) else None
except Exception:
    cv2 = None  # type: ignore
    CV2_AVAILABLE = False
    _FACE_CASCADE = None


def face_blur_available() -> bool:
    return bool(CV2_AVAILABLE and _FACE_CASCADE is not None and not _FACE_CASCADE.empty())


def blur_faces_in_pil_image(img: Image.Image) -> Tuple[Image.Image, int]:
    """Blur human faces detected in a storefront image before persisting thumbnails."""
    rgb = img.convert("RGB")
    if not CV2_AVAILABLE or cv2 is None or _FACE_CASCADE is None or _FACE_CASCADE.empty():
        return rgb, 0

    arr = np.array(rgb)
    gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
    faces = _FACE_CASCADE.detectMultiScale(
        gray,
        scaleFactor=1.15,
        minNeighbors=4,
        minSize=(24, 24),
    )
    if faces is None or len(faces) == 0:
        return rgb, 0

    h, w = arr.shape[:2]
    blurred_count = 0
    for (x, y, fw, fh) in faces:
        pad_x = max(4, int(fw * 0.15))
        pad_y = max(4, int(fh * 0.15))
        x1 = max(0, int(x) - pad_x)
        y1 = max(0, int(y) - pad_y)
        x2 = min(w, int(x + fw) + pad_x)
        y2 = min(h, int(y + fh) + pad_y)
        roi = arr[y1:y2, x1:x2]
        if roi.size == 0:
            continue
        k = max(15, ((min(x2 - x1, y2 - y1) // 3) | 1))
        arr[y1:y2, x1:x2] = cv2.GaussianBlur(roi, (k, k), 0)
        blurred_count += 1

    return Image.fromarray(arr, mode="RGB"), blurred_count
