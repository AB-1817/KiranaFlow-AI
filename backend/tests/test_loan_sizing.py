"""Sensitivity and pilot-mode checks for the loan formula."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import sizing  # noqa: E402


def _loan(**overrides):
    inputs = {"stock_value": 100_000, "turnover_days": 20, "population_density": 3000}
    return sizing.size_loan(**{**inputs, **overrides})


def test_more_stock_never_lowers_the_loan():
    for bank in (None, 90_000):
        amounts = [_loan(stock_value=v, bank_monthly_inflow=bank)["recommended_loan_amount"]
                   for v in range(0, 1_000_001, 25_000)]
        assert amounts == sorted(amounts)


def test_footfall_is_not_an_input():
    with pytest.raises(TypeError):
        _loan(footfall_nodes=995)


def test_lowest_credible_revenue_is_used():
    assert _loan(bank_monthly_inflow=40_000)["revenue_basis"] == "bank_inflow"
    assert _loan(bank_monthly_inflow=900_000)["revenue_basis"] == "stock_turnover"


def test_unusable_statements_are_ignored():
    base = {"parsed": True, "estimated_monthly_inflow": 5000, "date_span_days": 60}
    assert sizing.usable_bank_inflow(base) == 5000
    assert sizing.usable_bank_inflow({**base, "date_span_days": 5}) is None
    assert sizing.usable_bank_inflow({**base, "tamper_suspected": True}) is None
    assert sizing.usable_bank_inflow({**base, "parsed": False}) is None


def test_a_short_claimed_turnover_is_bounded():
    assert _loan(turnover_days=1)["assumptions"]["turnover_days"] == sizing.MIN_TURNOVER_DAYS


def test_annuity_formula_and_configurable_terms(monkeypatch: pytest.MonkeyPatch):
    assert sizing.present_value(1000, 0.0, 12) == 12_000
    assert round(sizing.present_value(1000, 0.24, 12)) == 10_575
    short = _loan()["recommended_loan_amount"]
    monkeypatch.setenv("LOAN_TENURE_MONTHS", "24")
    assert _loan()["recommended_loan_amount"] > short


def test_unverified_location_caps_the_loan():
    result = _loan(stock_value=5_000_000, location_verified=False)
    assert result["recommended_loan_amount"] == 50_000
    assert result["assumptions"]["location_cap_applied"]


def test_lower_trust_lowers_the_loan():
    assert _loan(trust_score=0.5)["recommended_loan_amount"] < _loan()["recommended_loan_amount"]


def test_large_gap_between_bank_and_stock_is_still_a_contradiction():
    assert sizing.bank_contradicts_stock(10_000, 80_000)
    assert sizing.bank_contradicts_stock(2_000_000, 80_000)
    assert not sizing.bank_contradicts_stock(150_000, 80_000)  # cash shops bank less than they sell


def test_pilot_mode_is_on_by_default(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("PILOT_MODE", raising=False)
    assert sizing.pilot_mode()
