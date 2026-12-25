"""Loan sizing from visible assumptions a credit officer can check and correct.

No machine-learned value decides the amount. Revenue is the lowest credible of
stock turnover and bank inflow, and the loan is the present value of an
affordable instalment. None of this is validated against real store outcomes.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

from fusion_engine import CATEGORY_MARGINS
from logicengine import adjust_loan_based_on_ccc

ESTIMATE_LABEL = "Unvalidated estimate"
STORE_CATEGORIES = tuple(CATEGORY_MARGINS)
MIN_TURNOVER_DAYS, MAX_TURNOVER_DAYS = 10.0, 90.0
MIN_BANK_DAYS = 25
MAX_MONTHLY_REVENUE = 600_000
EMI_SHARE_OF_NET_INCOME = 0.40


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def pilot_mode() -> bool:
    """On by default: nothing is auto-approved during the pilot."""
    return os.getenv("PILOT_MODE", "1") != "0"


def usable_bank_inflow(bank_data: Dict[str, Any]) -> Optional[float]:
    """Monthly inflow from a statement that is long enough and not suspected of tampering."""
    inflow = float(bank_data.get("estimated_monthly_inflow") or 0.0)
    if not bank_data.get("parsed") or bank_data.get("tamper_suspected") or inflow <= 0:
        return None
    if int(bank_data.get("date_span_days") or 0) < MIN_BANK_DAYS:
        return None
    return inflow


def stock_based_revenue(stock_value: float, turnover_days: Optional[float]) -> float:
    days = turnover_days if turnover_days and turnover_days > 0 else _env_float("DEFAULT_TURNOVER_DAYS", 20)
    days = min(MAX_TURNOVER_DAYS, max(MIN_TURNOVER_DAYS, float(days)))
    return max(0.0, float(stock_value)) * 30.0 / days


def present_value(instalment: float, annual_rate: float, months: int) -> float:
    """Principal repaid by a fixed monthly instalment (standard annuity formula)."""
    rate = annual_rate / 12.0
    if rate <= 0:
        return instalment * months
    return instalment * (1.0 - (1.0 + rate) ** -months) / rate


def size_loan(
    *,
    stock_value: float,
    turnover_days: Optional[float] = None,
    bank_monthly_inflow: Optional[float] = None,
    store_category: str = "Balanced",
    ccc_days: float = 0.0,
    population_density: float = 1000.0,
    trust_score: float = 1.0,
    location_verified: bool = True,
    shelf_density: float = 1.0,
) -> Dict[str, Any]:
    category = store_category if store_category in CATEGORY_MARGINS else "Balanced"
    margin = CATEGORY_MARGINS[category]
    annual_rate = _env_float("LOAN_ANNUAL_RATE", 0.24)
    months = max(1, int(_env_float("LOAN_TENURE_MONTHS", 12)))
    days = turnover_days if turnover_days and turnover_days > 0 else _env_float("DEFAULT_TURNOVER_DAYS", 20)
    days = min(MAX_TURNOVER_DAYS, max(MIN_TURNOVER_DAYS, float(days)))

    estimates = {"stock_turnover": round(stock_based_revenue(stock_value, days))}
    if bank_monthly_inflow and bank_monthly_inflow > 0:
        estimates["bank_inflow"] = round(bank_monthly_inflow)
    basis = min(estimates, key=estimates.get)
    revenue = min(float(estimates[basis]), MAX_MONTHLY_REVENUE)
    if shelf_density < 0.15:
        revenue *= max(0.25, shelf_density * 4.0)

    net_income = revenue * margin
    instalment = net_income * EMI_SHARE_OF_NET_INCOME
    ccc = adjust_loan_based_on_ccc(ccc_days, 1.0, population_density=population_density)
    # A good cash cycle never lifts the instalment above the affordable share.
    ccc_factor = min(1.0, float(ccc["adjustment_factor"]))
    trust = max(0.0, min(1.0, float(trust_score)))
    loan = present_value(instalment, annual_rate, months) * ccc_factor * trust

    capped = False
    cap = _env_float("LOAN_CAP_UNVERIFIED_LOCATION", 50_000)
    if not location_verified and loan > cap:
        loan, capped = cap, True

    return {
        "label": ESTIMATE_LABEL,
        "monthly_revenue": int(round(revenue)),
        "net_monthly_income": int(round(net_income)),
        "monthly_instalment": int(round(instalment * ccc_factor * trust)),
        "recommended_loan_amount": int(round(loan)),
        "revenue_basis": basis,
        "revenue_estimates": estimates,
        "assumptions": {
            "stock_value": int(round(stock_value)),
            "turnover_days": days,
            "bank_monthly_inflow": int(round(bank_monthly_inflow)) if bank_monthly_inflow else None,
            "store_category": category,
            "margin": margin,
            "instalment_share_of_income": EMI_SHARE_OF_NET_INCOME,
            "annual_interest_rate": annual_rate,
            "tenure_months": months,
            "cash_cycle_days": ccc_days,
            "cash_cycle_factor": ccc_factor,
            "trust_score": trust,
            "location_verified": location_verified,
            "location_cap_applied": capped,
            "population_density": population_density,
            "shelf_density": shelf_density,
        },
    }


def bank_contradicts_stock(bank_inflow: float, stock_revenue: float) -> bool:
    """Photos show only part of the stock, so inflow above the stock estimate is expected."""
    if bank_inflow <= 0 or stock_revenue <= 0:
        return False
    return (
        stock_revenue / bank_inflow > _env_float("BANK_BELOW_STOCK_RATIO", 3.0)
        or bank_inflow / stock_revenue > _env_float("BANK_ABOVE_STOCK_RATIO", 15.0)
    )
