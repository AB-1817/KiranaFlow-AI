"""Upload limits: request size, per-file size, image pixel count and PDF page count."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import HTTPException, UploadFile
from PIL import Image
from starlette.responses import JSONResponse

_MB = 1024 * 1024
_CHUNK = 256 * 1024

_IMAGE_EXTS = {".jpg", ".jpeg", ".png"}
_VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv"}


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, "") or default))
    except ValueError:
        return default


def max_bytes(kind: str) -> int:
    defaults = {"image": 10, "pdf": 10, "video": 50}
    return _env_int(f"MAX_{kind.upper()}_MB", defaults[kind]) * _MB


def _too_large(message: str) -> HTTPException:
    return HTTPException(status_code=413, detail={"error": "UPLOAD_TOO_LARGE", "message": message})


def _kind_of(dest: Path) -> str:
    ext = dest.suffix.lower()
    if ext == ".pdf":
        return "pdf"
    if ext in _VIDEO_EXTS:
        return "video"
    return "image"


def save_upload(upload: UploadFile, dest: Path) -> Path:
    """Copy an upload to disk, refusing oversized files, huge images and long PDFs."""
    kind = _kind_of(dest)
    limit = max_bytes(kind)
    dest.parent.mkdir(parents=True, exist_ok=True)
    upload.file.seek(0)
    written = 0
    with dest.open("wb") as out:
        while True:
            chunk = upload.file.read(_CHUNK)
            if not chunk:
                break
            written += len(chunk)
            if written > limit:
                raise _too_large(f"{kind} file exceeds {limit // _MB} MB.")
            out.write(chunk)

    if kind == "image":
        _check_image_pixels(dest)
    elif kind == "pdf":
        _check_pdf_pages(dest)
    return dest


def _check_image_pixels(path: Path) -> None:
    max_pixels = _env_int("MAX_IMAGE_MEGAPIXELS", 40) * 1_000_000
    try:
        with Image.open(path) as img:
            width, height = img.size
    except Image.DecompressionBombError:
        raise _too_large("Image has too many pixels.")
    except Exception:
        return  # Unreadable files are rejected by the integrity pre-check.
    if width * height > max_pixels:
        raise _too_large(f"Image exceeds {max_pixels // 1_000_000} megapixels.")


def _check_pdf_pages(path: Path) -> None:
    max_pages = _env_int("MAX_PDF_PAGES", 40)
    try:
        import pypdf

        pages = len(pypdf.PdfReader(str(path)).pages)
    except Exception:
        return  # Unreadable PDFs are reported by the bank parser.
    if pages > max_pages:
        raise _too_large(f"PDF exceeds {max_pages} pages.")


class RequestSizeLimitMiddleware:
    """Stop oversized request bodies before they are spooled to disk."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        limit = _env_int("MAX_REQUEST_MB", 130) * _MB
        refusal = JSONResponse(
            {"detail": {"error": "UPLOAD_TOO_LARGE", "message": f"Request exceeds {limit // _MB} MB."}},
            status_code=413,
        )
        headers = dict(scope.get("headers") or [])
        declared = headers.get(b"content-length")
        if declared and declared.isdigit() and int(declared) > limit:
            return await refusal(scope, receive, send)

        received = 0
        over = False
        started = False

        async def limited_receive():
            nonlocal received, over
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    over = True
                    return {"type": "http.disconnect"}
            return message

        async def tracking_send(message):
            nonlocal started
            if over:
                return
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except Exception:
            if not over:
                raise
        if over and not started:
            await refusal(scope, receive, send)
