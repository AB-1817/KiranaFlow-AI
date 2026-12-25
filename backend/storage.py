"""Media storage shared between the web service and the worker.

With STORAGE_BUCKET set, files go to private, server-side-encrypted S3-compatible
object storage. Without it, everything stays on local disk.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any, List, Optional

logger = logging.getLogger("kiranaflow.storage")


def remote_enabled() -> bool:
    return bool(os.getenv("STORAGE_BUCKET", "").strip())


def _bucket() -> str:
    return os.environ["STORAGE_BUCKET"].strip()


def _client() -> Any:
    import boto3

    return boto3.client(
        "s3",
        endpoint_url=os.getenv("STORAGE_ENDPOINT_URL") or None,
        region_name=os.getenv("STORAGE_REGION") or None,
        aws_access_key_id=os.getenv("STORAGE_ACCESS_KEY_ID") or None,
        aws_secret_access_key=os.getenv("STORAGE_SECRET_ACCESS_KEY") or None,
    )


def _put(path: Path, key: str) -> None:
    _client().upload_file(str(path), _bucket(), key, ExtraArgs={"ServerSideEncryption": "AES256"})


def _list(prefix: str) -> List[dict]:
    pages = _client().get_paginator("list_objects_v2").paginate(Bucket=_bucket(), Prefix=prefix)
    return [obj for page in pages for obj in page.get("Contents", [])]


def _delete(keys: List[str]) -> None:
    client = _client()
    for key in keys:
        client.delete_object(Bucket=_bucket(), Key=key)


# ── Report thumbnails ────────────────────────────────────────────────────────


def publish_thumbnail(path: Path) -> None:
    if remote_enabled() and path.exists():
        _put(path, f"thumbs/{path.name}")


def fetch_thumbnail(thumbs_dir: Path, item_id: str) -> Optional[str]:
    path = thumbs_dir / f"{item_id}.jpg"
    if remote_enabled():
        # Always ask the bucket, so an erased thumbnail is never served from a local copy.
        key = f"thumbs/{path.name}"
        if not any(obj["Key"] == key for obj in _list(key)):
            path.unlink(missing_ok=True)
            return None
        thumbs_dir.mkdir(parents=True, exist_ok=True)
        _client().download_file(_bucket(), key, str(path))
    return str(path) if path.exists() else None


def delete_thumbnail(item_id: str) -> bool:
    """Delete the remote copy. Returns True if one existed."""
    if not remote_enabled():
        return False
    key = f"thumbs/{item_id}.jpg"
    if not any(obj["Key"] == key for obj in _list(key)):
        return False
    _delete([key])
    return True


# ── Uploads waiting for the worker ───────────────────────────────────────────


def publish_job_files(job_key: str, session_dir: Path) -> None:
    if remote_enabled():
        for path in session_dir.iterdir():
            if path.is_file():
                _put(path, f"uploads/{job_key}/{path.name}")


def fetch_job_files(job_key: str, session_dir: Path, names: List[str]) -> bool:
    """Make sure every named upload is on local disk. False if any is gone."""
    session_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        path = session_dir / name
        if path.exists():
            continue
        if not remote_enabled():
            return False
        try:
            _client().download_file(_bucket(), f"uploads/{job_key}/{name}", str(path))
        except Exception as exc:
            logger.warning(f"Upload {job_key}/{name} unavailable: {exc}")
            return False
    return True


def delete_job_files(job_key: str) -> None:
    if remote_enabled():
        _delete([obj["Key"] for obj in _list(f"uploads/{job_key}/")])


def purge_remote(ttl_seconds: int) -> int:
    """Apply the media retention limit to object storage."""
    if not remote_enabled():
        return 0
    cutoff = time.time() - max(ttl_seconds, 0)
    stale = [
        obj["Key"]
        for prefix in ("thumbs/", "uploads/")
        for obj in _list(prefix)
        if obj["LastModified"].timestamp() < cutoff
    ]
    _delete(stale)
    return len(stale)


# ── Field study photos (kept with research consent until withdrawn) ──────────


def publish_field_photos(record_id: str, folder: Path) -> None:
    if remote_enabled():
        for path in folder.iterdir():
            _put(path, f"field/{record_id}/{path.name}")


def delete_field_photos(record_id: str) -> None:
    if remote_enabled():
        _delete([obj["Key"] for obj in _list(f"field/{record_id}/")])
