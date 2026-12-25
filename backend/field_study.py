"""Field data rules: which stores are held out of training, and where study photos live."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import List

from PIL import Image

import storage
from app_config import is_local_env
from privacy import blur_faces_in_pil_image, face_blur_available

PHOTO_DIR = Path(__file__).resolve().parent / "data" / "field_photos"
# Owner-declared figures are recorded but never counted as verified.
VERIFIED_METHODS = ("upi_statement", "pos_records", "distributor_invoices", "sales_ledger")
ALL_METHODS = VERIFIED_METHODS + ("owner_declared",)
HOLDOUT_PERCENT = 30


def is_holdout(store_ref: str) -> bool:
    """Fixed by the store's reference, so repeat visits always land in the same group.

    Never change this rule once data is collected: it would leak test stores into training.
    """
    digest = hashlib.sha256(store_ref.strip().lower().encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % 100 < HOLDOUT_PERCENT


def photo_storage_ready() -> bool:
    """Photos need face blurring, and storage that survives a redeploy."""
    return face_blur_available() and (storage.remote_enabled() or is_local_env())


def save_photos(record_id: str, sources: List[Path]) -> int:
    """Blur faces and keep the study copies, outside the short-lived upload sweep."""
    folder = PHOTO_DIR / record_id
    folder.mkdir(parents=True, exist_ok=True)
    for index, source in enumerate(sources):
        with Image.open(source) as img:
            blurred, _ = blur_faces_in_pil_image(img.convert("RGB"))
        blurred.save(folder / f"{index}.jpg", "JPEG", quality=90)
    if storage.remote_enabled():
        storage.publish_field_photos(record_id, folder)
        shutil.rmtree(folder, ignore_errors=True)
    return len(sources)


def delete_photos(record_id: str) -> None:
    shutil.rmtree(PHOTO_DIR / record_id, ignore_errors=True)
    storage.delete_field_photos(record_id)
