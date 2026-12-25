"""Working directories for uploads and report thumbnails."""

from __future__ import annotations

from vision import (
    BACKEND_DIR,
)

TEMP_UPLOADS_DIR = BACKEND_DIR / "temp_uploads"


TEMP_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)


REPORT_THUMBS_DIR = TEMP_UPLOADS_DIR / "_report_thumbs"


REPORT_THUMBS_DIR.mkdir(parents=True, exist_ok=True)


THUMB_TTL_SECONDS = 3600
