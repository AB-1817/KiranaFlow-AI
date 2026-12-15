import re
from datetime import date, datetime
from typing import Dict, Optional

from PIL import Image
import pytesseract
import os

# Manual Link to Tesseract Engine
pytesseract.pytesseract.tesseract_cmd = r'C:\Program Files\Tesseract-OCR\tesseract.exe'


TOTAL_KEYWORDS = ("total", "net amount", "grand total")
AMOUNT_REGEX = re.compile(r"(?:rs\.?|inr)?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", re.IGNORECASE)
DATE_REGEXES = (
    # 2026-05-01 or 2026/05/01
    re.compile(r"\b(20\d{2})[-/](0?[1-9]|1[0-2])[-/](0?[1-9]|[12]\d|3[01])\b"),
    # 01-05-2026 or 1/5/2026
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
    """
    Extract payable amount from supplier bill OCR text.
    Prioritizes lines containing common total keywords.
    """
    lines = [_normalize_text(line) for line in ocr_text.splitlines() if line.strip()]

    for line in lines:
        lower_line = line.lower()
        if any(keyword in lower_line for keyword in TOTAL_KEYWORDS):
            value = _extract_amount_from_line(line)
            if value is not None:
                return value

    # Fallback: use max amount visible in bill
    all_amounts = []
    for line in lines:
        value = _extract_amount_from_line(line)
        if value is not None:
            all_amounts.append(value)
    return max(all_amounts) if all_amounts else None


def extract_document_date(ocr_text: str) -> Optional[str]:
    """
    Best-effort extraction of a document date from OCR text.
    Returns an ISO date string (YYYY-MM-DD) when possible.
    """
    text = ocr_text or ""
    # Prefer lines containing "date"
    lines = [_normalize_text(line) for line in text.splitlines() if line.strip()]
    candidate_lines = [line for line in lines if "date" in line.lower()] + lines[:20]

    for line in candidate_lines:
        for rx in DATE_REGEXES:
            m = rx.search(line)
            if not m:
                continue
            groups = m.groups()
            try:
                if len(groups) == 3 and len(groups[0]) == 4:
                    yyyy, mm, dd = int(groups[0]), int(groups[1]), int(groups[2])
                else:
                    dd, mm, yyyy = int(groups[0]), int(groups[1]), int(groups[2])
                parsed = date(yyyy, mm, dd)
                return parsed.isoformat()
            except Exception:
                continue
    return None


def extract_supplier_name(ocr_text: str) -> Optional[str]:
    """
    Extract supplier/vendor name using top-of-document heuristics.
    """
    lines = [_normalize_text(line) for line in ocr_text.splitlines() if line.strip()]
    if not lines:
        return None

    blocked_terms = (
        "invoice",
        "bill",
        "date",
        "gst",
        "phone",
        "mobile",
        "total",
        "amount",
        "receipt",
    )

    for line in lines[:8]:
        line_lower = line.lower()
        if any(term in line_lower for term in blocked_terms):
            continue
        if len(line) < 3:
            continue
        return line

    return lines[0]


def process_supplier_bill(image_path: str) -> Dict[str, Optional[object]]:
    """
    Run OCR on supplier bill image and return extracted values.
    """
    image = Image.open(image_path)
    ocr_text = pytesseract.image_to_string(image)

    total_amount = extract_total_amount(ocr_text)
    supplier_name = extract_supplier_name(ocr_text)
    document_date = extract_document_date(ocr_text)

    return {
        "supplier_name": supplier_name,
        "total_amount": total_amount,
        "document_date": document_date,
        "raw_text": ocr_text,
    }


def process_payment_receipt(image_path: str) -> Dict[str, Optional[object]]:
    """
    Run OCR on supplier payment receipt and return extracted values.
    Currently focuses on extracting a payment date for reconciliation.
    """
    image = Image.open(image_path)
    ocr_text = pytesseract.image_to_string(image)
    payment_date = extract_document_date(ocr_text)

    return {
        "payment_date": payment_date,
        "raw_text": ocr_text,
    }
