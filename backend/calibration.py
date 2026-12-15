"""Dynamic confidence recalibration & repayment outcome metrics for KiranaFlow AI."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from models_db import Assessment, LoanOutcome

OUTCOME_STATUS_SCORES = {
    "REPAID_ON_TIME": 1.0,
    "LATE_1_30": 0.70,
    "LATE_31_60": 0.35,
    "DEFAULT_NPA": 0.0,
}

DEFAULT_MIN_CALIBRATION_SAMPLES = 5


def compute_empirical_calibration(
    db: Session,
    *,
    tenant_id: Optional[str] = None,
    min_samples: int = DEFAULT_MIN_CALIBRATION_SAMPLES,
) -> Dict[str, Any]:
    """Compute empirical repayment & revenue error calibration metrics from non-sandbox outcomes."""
    rows: List[Tuple[LoanOutcome, Assessment]] = []

    if tenant_id:
        rows = (
            db.query(LoanOutcome, Assessment)
            .join(Assessment, LoanOutcome.assessment_id == Assessment.id)
            .filter(LoanOutcome.tenant_id == tenant_id, LoanOutcome.is_sandbox.is_(False))
            .all()
        )

    scope = "tenant"
    if len(rows) < min_samples:
        rows = (
            db.query(LoanOutcome, Assessment)
            .join(Assessment, LoanOutcome.assessment_id == Assessment.id)
            .filter(LoanOutcome.is_sandbox.is_(False))
            .all()
        )
        scope = "platform"

    sample_count = len(rows)
    if sample_count == 0:
        return {
            "sample_count": 0,
            "scope": scope,
            "calibration_status": "uncalibrated_proxy_v1",
            "confidence_multiplier": 1.0,
            "repayment_on_time_rate": None,
            "npa_rate": None,
            "mean_repayment_score": None,
            "revenue_mae": None,
            "within_25pct_accuracy": None,
        }

    scores = [OUTCOME_STATUS_SCORES.get(o.outcome_status, float(o.repayment_ratio)) for o, _ in rows]
    on_time = sum(1 for o, _ in rows if o.outcome_status == "REPAID_ON_TIME")
    npas = sum(1 for o, _ in rows if o.outcome_status == "DEFAULT_NPA")
    mean_score = sum(scores) / sample_count

    rev_errors: List[float] = []
    within_25 = 0
    rev_ratios: List[float] = []
    for o, asm in rows:
        if o.observed_monthly_revenue is not None and o.observed_monthly_revenue > 0 and asm.monthly_revenue > 0:
            obs = float(o.observed_monthly_revenue)
            pred = float(asm.monthly_revenue)
            err = abs(pred - obs)
            rev_errors.append(err)
            rev_ratios.append(obs / pred)
            if (err / obs) <= 0.25:
                within_25 += 1

    mae = round(sum(rev_errors) / len(rev_errors), 2) if rev_errors else None
    within_25_rate = round(within_25 / len(rev_errors), 4) if rev_errors else None

    if sample_count < min_samples:
        return {
            "sample_count": sample_count,
            "scope": scope,
            "calibration_status": "uncalibrated_proxy_v1",
            "confidence_multiplier": 1.0,
            "repayment_on_time_rate": round(on_time / sample_count, 4),
            "npa_rate": round(npas / sample_count, 4),
            "mean_repayment_score": round(mean_score, 4),
            "revenue_mae": mae,
            "within_25pct_accuracy": within_25_rate,
        }

    # Empirical multiplier: anchor 1.0 around 85% mean repayment quality, damped cleanly inside [0.75, 1.10]
    raw_mult = 0.75 + (mean_score * 0.35)
    if rev_ratios:
        avg_ratio = sum(rev_ratios) / len(rev_ratios)
        if avg_ratio < 0.70:
            raw_mult *= max(0.85, avg_ratio / 0.80)
    multiplier = round(max(0.75, min(1.10, raw_mult)), 4)

    return {
        "sample_count": sample_count,
        "scope": scope,
        "calibration_status": "outcome_calibrated_empirical",
        "confidence_multiplier": multiplier,
        "repayment_on_time_rate": round(on_time / sample_count, 4),
        "npa_rate": round(npas / sample_count, 4),
        "mean_repayment_score": round(mean_score, 4),
        "revenue_mae": mae,
        "within_25pct_accuracy": within_25_rate,
    }


def apply_dynamic_confidence_calibration(
    raw_confidence: float,
    *,
    db: Optional[Session],
    tenant_id: Optional[str],
    decision_status: str,
) -> Tuple[float, Dict[str, Any]]:
    """Adjust confidence score cleanly using empirical repayment calibration when sufficient samples exist."""
    if decision_status.startswith("REJECTED_") or db is None:
        return round(raw_confidence, 3), {
            "calibration_status": "uncalibrated_proxy_v1",
            "confidence_multiplier": 1.0,
            "sample_count": 0,
        }

    metrics = compute_empirical_calibration(db, tenant_id=tenant_id)
    mult = float(metrics.get("confidence_multiplier", 1.0))
    if metrics["calibration_status"] == "outcome_calibrated_empirical":
        adjusted = round(max(0.05, min(0.96, raw_confidence * mult)), 3)
        return adjusted, metrics
    return round(raw_confidence, 3), metrics
