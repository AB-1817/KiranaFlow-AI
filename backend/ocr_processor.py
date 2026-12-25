"""OCR processor for KiranaFlow AI backend.

Runs Tesseract OCR on supplier bills and payment receipts to extract amounts,
supplier names, and dates for truth-layer verification. Verifies the host
tesseract binary explicitly so /health never reports false readiness.
"""

from __future__ import annotations

from datetime import date, datetime

import logging
import os
import re
import shutil
from datetime import date
from typing import Any, Dict, Optional

logger = logging.getLogger("kiranaflow.ocr")

try:
    import pytesseract
    from PIL import Image as _PilImage

    _win_path = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
    if os.path.exists(_win_path):
        pytesseract.pytesseract.tesseract_cmd = _win_path

    PYTESSERACT_IMPORTED = True
except ImportError:
    pytesseract = None  # type: ignore
    _PilImage = None  # type: ignore
    PYTESSERACT_IMPORTED = False
    logger.warning("pytesseract not installed — OCR extraction disabled")


def is_ocr_ready() -> bool:
    """Verify both pytesseract AND an executable tesseract binary are available."""
    if not PYTESSERACT_IMPORTED or pytesseract is None:
        return False
    cmd = getattr(pytesseract.pytesseract, "tesseract_cmd", "tesseract")
    if not (os.path.exists(cmd) or shutil.which(cmd)):
        return False
    try:
        pytesseract.get_tesseract_version()
        return True
    except Exception:
        return False


OCR_AVAILABLE = is_ocr_ready()

TOTAL_KEYWORDS = ("total", "net amount", "grand total", "amount payable", "bill amount")
AMOUNT_REGEX = re.compile(r"(?:rs\.?|inr|₹)?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", re.IGNORECASE)
DATE_REGEXES = (
    re.compile(r"\b(20\d{2})[-/](0?[1-9]|1[0-2])[-/](0?[1-9]|[12]\d|3[01])\b"),
    re.compile(r"\b(0?[1-9]|[12]\d|3[01])[-/](0?[1-9]|1[0-2])[-/](20\d{2})\b"),
)


def _normalize_text(text: str) -> str:
    return re.sub(r"[ \t]+", " ", text).strip()


def _extract_amount_from_line(line: str) -> Optional[float]:
    matches = AMOUNT_REGEX.findall(line)
    if not matches:
        return None
    cleaned = matches[-1].replace(",", "")
    try:
        return float(cleaned)
    except ValueError:
        return None


def extract_total_amount(ocr_text: str) -> Optional[float]:
    """Extract payable amount from OCR text."""
    lines = [_normalize_text(line) for line in (ocr_text or "").splitlines() if line.strip()]
    for line in lines:
        if any(kw in line.lower() for kw in TOTAL_KEYWORDS):
            value = _extract_amount_from_line(line)
            if value is not None:
                return value

    amounts = [_extract_amount_from_line(ln) for ln in lines]
    valid = [a for a in amounts if a is not None]
    return max(valid) if valid else None


def extract_document_date(ocr_text: str) -> Optional[str]:
    """Best-effort ISO date extraction (YYYY-MM-DD) from OCR text."""
    lines = [_normalize_text(line) for line in (ocr_text or "").splitlines() if line.strip()]
    candidate_lines = [ln for ln in lines if "date" in ln.lower()] + lines[:20]

    for line in candidate_lines:
        for rx in DATE_REGEXES:
            m = rx.search(line)
            if not m:
                continue
            groups = m.groups()
            try:
                if len(groups[0]) == 4:
                    yyyy, mm, dd = int(groups[0]), int(groups[1]), int(groups[2])
                else:
                    dd, mm, yyyy = int(groups[0]), int(groups[1]), int(groups[2])
                return date(yyyy, mm, dd).isoformat()
            except Exception:
                continue
    return None


def extract_supplier_name(ocr_text: str) -> Optional[str]:
    """Extract supplier/vendor name from top lines heuristically."""
    lines = [_normalize_text(line) for line in (ocr_text or "").splitlines() if line.strip()]
    if not lines:
        return None

    blocked = ("invoice", "bill", "date", "gst", "phone", "mobile", "total", "amount", "receipt")
    for line in lines[:8]:
        if any(term in line.lower() for term in blocked):
            continue
        if len(line) < 3:
            continue
        return line
    return lines[0] if lines else None


def process_supplier_bill(image_path: str) -> Dict[str, Any]:
    """Run OCR on a supplier bill image with explicit binary/status reporting."""
    if not is_ocr_ready():
        logger.warning("Tesseract binary unavailable — returning explicit binary_missing status")
        return {
            "supplier_name": None,
            "total_amount": None,
            "document_date": None,
            "raw_text": None,
            "status": "binary_missing",
        }

    try:
        with _PilImage.open(image_path) as image:
            ocr_text = pytesseract.image_to_string(image)
    except Exception as e:
        logger.warning(f"Tesseract OCR failed on {image_path}: {e}")
        return {
            "supplier_name": None,
            "total_amount": None,
            "document_date": None,
            "raw_text": None,
            "status": "ocr_error",
        }

    amount = extract_total_amount(ocr_text)
    doc_date = extract_document_date(ocr_text)
    supplier = extract_supplier_name(ocr_text)
    status = "parsed" if (amount is not None or doc_date is not None) else "no_fields_extracted"

    return {
        "supplier_name": supplier,
        "total_amount": amount,
        "document_date": doc_date,
        "raw_text": ocr_text,
        "status": status,
    }


def process_payment_receipt(image_path: str) -> Dict[str, Any]:
    """Run OCR on a payment receipt image and extract payment date + amount."""
    if not is_ocr_ready():
        return {
            "payment_date": None,
            "total_amount": None,
            "raw_text": None,
            "status": "binary_missing",
        }
    try:
        with _PilImage.open(image_path) as image:
            ocr_text = pytesseract.image_to_string(image)
        pdate = extract_document_date(ocr_text)
        pamt = extract_total_amount(ocr_text)
        return {
            "payment_date": pdate,
            "total_amount": pamt,
            "raw_text": ocr_text,
            "status": "parsed" if (pdate or pamt) else "no_fields_extracted",
        }
    except Exception as e:
        logger.warning(f"Receipt OCR failed: {e}")
        return {
            "payment_date": None,
            "total_amount": None,
            "raw_text": None,
            "status": "ocr_error",
        }


def _as_date(value: Any) -> Optional[date]:
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def reconcile_bill_and_payment(
    bill_data: Optional[Dict[str, Any]],
    receipt_data: Optional[Dict[str, Any]],
    payable_days: Optional[float] = None,
) -> Dict[str, Any]:
    """Accept payment within the declared supplier credit plus a grace period.

    Flags payment before the bill, very late payment and a different amount.
    """
    bill_date = (bill_data or {}).get("document_date")
    if not receipt_data:
        return {"status": "not_provided", "bill_date": bill_date, "payment_date": None}
    if receipt_data.get("status") == "binary_missing":
        return {"status": "ocr_binary_missing", "bill_date": bill_date, "payment_date": None}

    payment_date = receipt_data.get("payment_date")
    result: Dict[str, Any] = {"bill_date": bill_date, "payment_date": payment_date}
    reasons = []

    billed = (bill_data or {}).get("total_amount")
    paid = receipt_data.get("total_amount")
    if billed and paid and abs(float(billed) - float(paid)) > max(1.0, 0.01 * float(billed)):
        reasons.append("amount_differs")

    bill_day, pay_day = _as_date(bill_date), _as_date(payment_date)
    if bill_day and pay_day:
        allowed = int(max(payable_days or 0, 0)) + int(os.getenv("PAYMENT_GRACE_DAYS", "7") or 7)
        delta = (pay_day - bill_day).days
        if delta < 0:
            reasons.append("paid_before_bill")
        elif delta > allowed:
            reasons.append("paid_very_late")

    if reasons:
        return {"status": "mismatch", "reasons": reasons, **result}
    if bill_day and pay_day:
        return {"status": "matched", **result}
    return {"status": "insufficient_data", **result}
