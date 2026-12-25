"""Honest cases that must not be treated as fraud, next to the ones that still must be."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from underwriting import financials  # noqa: E402
import capture  # noqa: E402
import fraudengine  # noqa: E402
import metadata_auditor  # noqa: E402
import ocr_processor  # noqa: E402
from db import configure_database, init_db  # noqa: E402


@pytest.fixture()
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    url = f"sqlite:///{(tmp_path / 'fair.db').as_posix()}"
    configure_database(url)
    init_db(url)


def _frames(tmp_path: Path, size=(1280, 720)):
    """Like camera canvas output: JPEG with no EXIF."""
    paths = []
    for i in range(3):
        path = tmp_path / f"live_capture_{i}.jpg"
        arr = np.random.default_rng(i).integers(0, 255, (size[1], size[0], 3), dtype=np.uint8)
        Image.fromarray(arr).save(path, "JPEG")
        paths.append(str(path))
    return paths


def test_live_capture_gets_a_moderate_cap(tmp_path: Path):
    paths = _frames(tmp_path)
    plain = metadata_auditor.audit_image_batch(paths, 18.52, 73.85)
    live = metadata_auditor.audit_image_batch(paths, 18.52, 73.85, live_capture=True)
    assert plain["overall_confidence"] == 0.55
    assert live["overall_confidence"] == 0.75  # below the 0.80 needed to auto-approve
    assert "metadata_stripped_suspicious" not in live["flags"]


def test_capture_token_needs_a_location(tmp_path: Path):
    no_gps = metadata_auditor.audit_image_batch(_frames(tmp_path), None, None, live_capture=True)
    assert no_gps["overall_confidence"] <= 0.55


def test_scraped_files_are_still_rejected_with_a_token(tmp_path: Path):
    path = tmp_path / "images.jpg"
    Image.new("RGB", (640, 480), (90, 90, 90)).save(path, "JPEG")
    audit = metadata_auditor.audit_image_batch([str(path)], 18.52, 73.85, live_capture=True)
    assert audit["hard_fraud_veto"]


def test_capture_token_is_single_use_and_unforgeable(database):
    token = capture.issue_capture_token()
    nonce = capture.consume_capture_token(token)
    assert nonce and capture.consume_capture_token(token) is None
    capture.release_capture_token(nonce)
    assert capture.consume_capture_token(token) == nonce
    expiry, other, signature = capture.issue_capture_token().split(".")
    assert capture.consume_capture_token(f"{int(expiry) + 60}.{other}.{signature}") is None
    assert capture.consume_capture_token("garbage") is None


def _reconcile(paid_on: str, payable_days=None, billed=50000.0, paid=50000.0):
    return ocr_processor.reconcile_bill_and_payment(
        {"document_date": "2026-02-10", "total_amount": billed},
        {"payment_date": paid_on, "total_amount": paid, "status": "parsed"},
        payable_days=payable_days,
    )


def test_supplier_credit_is_normal():
    assert _reconcile("2026-02-25", payable_days=15)["status"] == "matched"
    assert _reconcile("2026-02-15")["status"] == "matched"  # inside the grace period


@pytest.mark.parametrize(
    "kwargs, reason",
    [
        ({"paid_on": "2026-02-01", "payable_days": 15}, "paid_before_bill"),
        ({"paid_on": "2026-04-20", "payable_days": 15}, "paid_very_late"),
        ({"paid_on": "2026-02-12", "paid": 9000.0}, "amount_differs"),
    ],
)
def test_contradictory_payments_are_still_flagged(kwargs, reason):
    result = _reconcile(**kwargs)
    assert result["status"] == "mismatch" and reason in result["reasons"]


def test_demo_compares_only_within_one_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    seen = tmp_path / "seen.json"
    monkeypatch.setattr(fraudengine, "SEEN_HASHES_PATH", seen)
    paths = _frames(tmp_path)
    seen.write_text("[]", encoding="utf-8")
    fraudengine.audit_batch_duplicates(paths)  # history now holds these photos
    retry = fraudengine.audit_batch_duplicates(paths, persist_new=False, check_history=False)
    assert retry["duplicate_detected"] is False
    copies = fraudengine.audit_batch_duplicates([paths[0]] * 3, persist_new=False, check_history=False)
    assert copies["duplicate_detected"] is True


def test_missing_documents_do_not_lower_trust():
    result = financials._get_fraud_flags({"shelf_density_index": 0.4, "total_product_detections": 60,
                                   "inventory_value_proxy": 9000}, {}, False, False, None)
    assert result["stock_trust"] == 1.0
    assert not any("Bank statement" in f or "Supplier bill" in f for f in result["flags"])
