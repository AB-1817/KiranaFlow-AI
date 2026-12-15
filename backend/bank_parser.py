"""Bank Statement PDF Parser for KiranaFlow AI backend.

Uses pdfplumber (with table + line extraction) to parse real transactions,
UPI activity, credits, debits, and monthly cash inflow. Never fabricates
transaction counts on missing/scanned/unparseable PDFs.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

logger = logging.getLogger("kiranaflow.bank_parser")

try:
    import pdfplumber
    PDFPLUMBER_AVAILABLE = True
except ImportError:
    pdfplumber = None  # type: ignore
    PDFPLUMBER_AVAILABLE = False

try:
    import PyPDF2
    PYPDF2_AVAILABLE = True
except ImportError:
    PyPDF2 = None  # type: ignore
    PYPDF2_AVAILABLE = False

_DATE_RX = re.compile(
    r"\b(\d{1,2}[-/]\d{1,2}[-/]\d{2,4}|\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{2,4})\b",
    re.IGNORECASE,
)
_AMOUNT_RX = re.compile(r"(?:rs\.?|inr|₹)?\s*([0-9][0-9,]*\.[0-9]{2})\b", re.IGNORECASE)
_UPI_RX = re.compile(r"\b(upi|gpay|phonepe|paytm|bhim|imps|neft|rtgs)\b", re.IGNORECASE)
_CR_RX = re.compile(r"\b(cr|credit|deposit|by\s+upi|received)\b", re.IGNORECASE)
_DR_RX = re.compile(r"\b(dr|debit|withdraw|withdrawal|to\s+upi|paid)\b", re.IGNORECASE)


def _parse_date(date_str: str) -> Optional[datetime]:
    s = re.sub(r"\s+", " ", date_str.strip())
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _parse_amount(raw: str) -> Optional[float]:
    try:
        val = float(raw.replace(",", "").strip())
        return val if 0 < val < 10_000_000_000 else None
    except ValueError:
        return None


def _extract_transactions_from_rows(lines: List[str]) -> Dict[str, Any]:
    tx_count = 0
    upi_count = 0
    credit_count = 0
    debit_count = 0
    total_credits = 0.0
    total_debits = 0.0
    dates: List[datetime] = []

    for line in lines:
        d_match = _DATE_RX.search(line)
        amounts = _AMOUNT_RX.findall(line)
        if not d_match or not amounts:
            continue

        parsed_dt = _parse_date(d_match.group(1))
        if parsed_dt:
            dates.append(parsed_dt)

        tx_count += 1
        if _UPI_RX.search(line):
            upi_count += 1

        parsed_vals = [v for v in (_parse_amount(a) for a in amounts) if v is not None]
        if not parsed_vals:
            continue

        # Heuristic: when line has explicit CR/DR marker, use first transaction amount (last is often running balance)
        tx_amt = parsed_vals[0] if len(parsed_vals) >= 2 else parsed_vals[0]
        has_cr = bool(_CR_RX.search(line))
        has_dr = bool(_DR_RX.search(line))

        if has_cr and not has_dr:
            credit_count += 1
            total_credits += tx_amt
        elif has_dr and not has_cr:
            debit_count += 1
            total_debits += tx_amt

    span_days = 0
    if len(dates) >= 2:
        span_days = max(0, (max(dates) - min(dates)).days)

    months = max(1.0, span_days / 30.0) if span_days >= 20 else 1.0
    monthly_inflow = round(total_credits / months, 2) if total_credits > 0 else 0.0

    return {
        "transaction_count": tx_count,
        "upi_transaction_count": upi_count,
        "credit_count": credit_count,
        "debit_count": debit_count,
        "total_credits": round(total_credits, 2),
        "total_debits": round(total_debits, 2),
        "estimated_monthly_inflow": monthly_inflow,
        "date_span_days": span_days,
    }


def parse_bank_statement_pdf(pdf_path: str) -> Dict[str, Any]:
    """Parse bank statement PDF using pdfplumber tables + text, or honest failure status."""
    if not PDFPLUMBER_AVAILABLE and not PYPDF2_AVAILABLE:
        return {
            "pages": 0,
            "transaction_count": 0,
            "estimated_transactions": 0,
            "upi_transaction_count": 0,
            "total_credits": 0.0,
            "total_debits": 0.0,
            "estimated_monthly_inflow": 0.0,
            "text_length": 0,
            "parsed": False,
            "status": "pdf_parser_unavailable",
        }

    pages = 0
    all_lines: List[str] = []
    full_text_parts: List[str] = []

    try:
        if PDFPLUMBER_AVAILABLE and pdfplumber is not None:
            with pdfplumber.open(pdf_path) as pdf:
                pages = len(pdf.pages)
                for page in pdf.pages:
                    txt = page.extract_text() or ""
                    if txt:
                        full_text_parts.append(txt)
                        all_lines.extend(ln.strip() for ln in txt.splitlines() if ln.strip())
                    try:
                        tables = page.extract_tables() or []
                        for tbl in tables:
                            for row in tbl:
                                cleaned = " ".join(str(cell).strip() for cell in row if cell)
                                if cleaned:
                                    all_lines.append(cleaned)
                    except Exception:
                        pass
        elif PYPDF2_AVAILABLE and PyPDF2 is not None:
            with open(pdf_path, "rb") as f:
                reader = PyPDF2.PdfReader(f)
                pages = len(reader.pages)
                for p in reader.pages:
                    txt = p.extract_text() or ""
                    if txt:
                        full_text_parts.append(txt)
                        all_lines.extend(ln.strip() for ln in txt.splitlines() if ln.strip())
    except Exception as e:
        logger.warning(f"Bank statement PDF parse failed: {e}")
        return {
            "pages": 0,
            "transaction_count": 0,
            "estimated_transactions": 0,
            "upi_transaction_count": 0,
            "total_credits": 0.0,
            "total_debits": 0.0,
            "estimated_monthly_inflow": 0.0,
            "text_length": 0,
            "parsed": False,
            "status": "parse_failed",
        }

    full_text = "\n".join(full_text_parts)
    if not full_text.strip() and not all_lines:
        return {
            "pages": pages,
            "transaction_count": 0,
            "estimated_transactions": 0,
            "upi_transaction_count": 0,
            "total_credits": 0.0,
            "total_debits": 0.0,
            "estimated_monthly_inflow": 0.0,
            "text_length": 0,
            "parsed": False,
            "status": "scanned_no_text",
        }

    # Deduplicate lines while preserving order
    unique_lines = list(dict.fromkeys(all_lines))
    metrics = _extract_transactions_from_rows(unique_lines)
    tx_count = metrics["transaction_count"]

    if tx_count > 0:
        status = "parsed"
        parsed = True
    else:
        status = "partial_text_no_transactions"
        parsed = False

    return {
        "pages": pages,
        "transaction_count": tx_count,
        "estimated_transactions": tx_count,
        "upi_transaction_count": metrics["upi_transaction_count"],
        "credit_count": metrics["credit_count"],
        "debit_count": metrics["debit_count"],
        "total_credits": metrics["total_credits"],
        "total_debits": metrics["total_debits"],
        "estimated_monthly_inflow": metrics["estimated_monthly_inflow"],
        "date_span_days": metrics["date_span_days"],
        "text_length": len(full_text),
        "parsed": parsed,
        "status": status,
    }
