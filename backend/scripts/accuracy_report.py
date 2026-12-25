"""Accuracy, drift and fairness from the pilot's field records.

  python scripts/accuracy_report.py --out report.md --summary ../docs/PILOT_SUMMARY.md

Accuracy is measured only on held-out stores with verified (not owner-declared) sales.
One record per store: the most recent.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from db import get_session_factory  # noqa: E402
from field_study import VERIFIED_METHODS  # noqa: E402
from models_db import Assessment, FieldRecord  # noqa: E402

MIN_GROUP = 10  # smaller groups are reported but too small to read anything into
MIN_STORES = 50
ESTIMATORS = (("Formula", "formula_revenue"), ("XGBoost", "model_revenue"))
DRIFT_FIELDS = ("trust_score", "confidence_score", "monthly_revenue", "recommended_loan_amount")


def size_band(sqft: int) -> str:
    return "under 150 sq ft" if sqft < 150 else "150-400 sq ft" if sqft <= 400 else "over 400 sq ft"


def errors(records: List[Any], column: str) -> Optional[Dict[str, float]]:
    """Errors relative to verified sales. An estimate of 0 means it was never produced."""
    pairs = [(float(getattr(r, column)), float(r.verified_monthly_sales)) for r in records if getattr(r, column) > 0]
    if not pairs:
        return None
    estimate, actual = (np.array(x) for x in zip(*pairs))
    relative = (estimate - actual) / actual
    return {
        "n": len(pairs),
        "average_error": float(np.mean(np.abs(relative))),
        "within_25": float(np.mean(np.abs(relative) <= 0.25)),
        "bias": float(np.median(relative)),
    }


def evaluation_set(records: List[Any]) -> List[Any]:
    latest: Dict[tuple, Any] = {}
    for record in sorted(records, key=lambda r: r.created_at):
        if record.holdout and record.verification_method in VERIFIED_METHODS:
            latest[(record.tenant_id, record.store_ref)] = record
    return list(latest.values())


def psi(baseline: List[float], recent: List[float], bins: int = 5) -> float:
    """Population stability index: under 0.1 stable, over 0.25 a clear shift."""
    edges = np.unique(np.quantile(baseline, np.linspace(0, 1, bins + 1)))
    if len(edges) < 2:
        return 0.0 if np.allclose(recent, edges[0]) else 1.0
    edges[0], edges[-1] = -np.inf, np.inf
    expected = np.histogram(baseline, edges)[0] / len(baseline)
    actual = np.histogram(recent, edges)[0] / len(recent)
    expected, actual = np.clip(expected, 1e-4, None), np.clip(actual, 1e-4, None)
    return float(np.sum((actual - expected) * np.log(actual / expected)))


def table(header: List[str], rows: List[List[str]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    return "\n".join(lines + ["| " + " | ".join(row) + " |" for row in rows])


def _row(label: str, result: Optional[Dict[str, float]]) -> List[str]:
    if result is None:
        return [label, "0", "-", "-", "-"]
    name = label if result["n"] >= MIN_GROUP else f"{label} (too few)"
    return [name, str(result["n"]), f"{result['average_error']:.0%}", f"{result['within_25']:.0%}", f"{result['bias']:+.0%}"]


def by_group(records: List[Any], key: Callable[[Any], str]) -> str:
    rows = []
    for group in sorted({key(r) for r in records}):
        members = [r for r in records if key(r) == group]
        for name, column in ESTIMATORS:
            rows.append(_row(f"{group}: {name}", errors(members, column)))
    return table(["Group", "Stores", "Average error", "Within 25%", "Bias"], rows) if rows else "No data yet."


def more_accurate(records: List[Any]) -> str:
    """Compare on the same stores only, and say nothing below the minimum."""
    both = [r for r in records if r.formula_revenue > 0 and r.model_revenue > 0]
    if len(both) < MIN_STORES:
        return f"Not decided: {len(both)} unseen stores have both estimates; at least {MIN_STORES} are needed."
    formula, model = errors(both, "formula_revenue"), errors(both, "model_revenue")
    name = "formula" if formula["average_error"] <= model["average_error"] else "XGBoost model"
    return f"On {len(both)} unseen stores the {name} has the lower average error."


def drift_section(assessments: List[Any]) -> str:
    live = sorted((a for a in assessments if not a.is_sandbox), key=lambda a: a.created_at)
    if len(live) < 2 * MIN_STORES:
        return f"Needs {2 * MIN_STORES} live assessments; there are {len(live)}."
    baseline, recent = live[:-MIN_STORES], live[-MIN_STORES:]
    rows = []
    for name in DRIFT_FIELDS:
        value = psi([float(getattr(a, name)) for a in baseline], [float(getattr(a, name)) for a in recent])
        verdict = "stable" if value < 0.1 else "watch" if value <= 0.25 else "shifted"
        rows.append([name, f"{value:.2f}", verdict])
    return f"Last {len(recent)} assessments against the {len(baseline)} before them.\n\n" + table(["Measure", "PSI", "Reading"], rows)


def decision_rates(records: List[Any], decisions: Dict[str, str]) -> str:
    rows = []
    for city in sorted({r.city for r in records}):
        seen = Counter(decisions.get(r.assessment_id, "unknown") for r in records if r.city == city)
        total = sum(seen.values())
        rejected = sum(n for status, n in seen.items() if status.startswith("REJECTED_"))
        rows.append([city, str(total), f"{rejected / total:.0%}"])
    return table(["City", "Records", "Rejected"], rows) if rows else "No data yet."


def build_report(records: List[Any], assessments: List[Any]) -> str:
    test = evaluation_set(records)
    overall = table(["Estimate", "Stores", "Average error", "Within 25%", "Bias"],
                    [_row(name, errors(test, column)) for name, column in ESTIMATORS])
    return "\n\n".join([
        "# Pilot accuracy, drift and fairness report",
        f"{len(records)} field records; {len(test)} held-out stores with verified sales.",
        "## Accuracy on unseen stores", overall, more_accurate(test),
        "## By city", by_group(test, lambda r: r.city),
        "## By store size", by_group(test, lambda r: size_band(r.store_size_sqft)),
        "## By store category", by_group(test, lambda r: r.store_category),
        "## Rejection rate by city", decision_rates(records, {a.id: a.decision_status for a in assessments}),
        "Rejections before an assessment is saved (failed photo checks) are not counted here.",
        "## Drift", drift_section(assessments),
    ]) + "\n"


def build_summary(records: List[Any]) -> str:
    test = evaluation_set(records)
    formula = errors(test, "formula_revenue")
    if len(test) < MIN_STORES or formula is None:
        evidence = f"**No accuracy figure yet.** {len(test)} of the {MIN_STORES} unseen stores needed for a first one."
    else:
        evidence = (f"On {formula['n']} stores never used for training, the revenue estimate was off by "
                    f"{formula['average_error']:.0%} on average and within 25% for {formula['within_25']:.0%}.")
    return f"""# KiranaFlow AI: pilot summary for lenders

**What it is.** A tool that helps your credit officer assess a kirana store from shop photos, location and optional documents. It suggests a loan amount and shows every assumption. Your officer decides; in the pilot nothing is approved automatically.

**Evidence so far.** {evidence}

**In place**
- A second operator must approve any override, and every action is logged.
- Checks for reused, edited and non-shop photos, and for altered bank statements.
- Uploaded files are deleted after about an hour. Applicants can ask for a review.

**Not proven**
- Accuracy on real stores, until the figure above exists.
- Repayment behaviour. That needs months of loans.
- No outside security test or legal review has been done.

**What we ask of a pilot lender**
1. Agree an accuracy target before seeing any result.
2. Visit 50 to 100 stores and record verified sales (UPI, billing or distributor records).
3. Keep your normal credit process for every decision.
4. Share repayment results over several months.

**Before real borrower data is used:** legal review (DPDP Act, RBI digital lending directions), a data-location decision and an independent security test.
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="Write the full report here (default: print it)")
    parser.add_argument("--summary", type=Path, help="Write the one-page lender summary here")
    args = parser.parse_args()
    db = get_session_factory()()
    try:
        records = db.query(FieldRecord).all()
        report = build_report(records, db.query(Assessment).all())
        if args.summary:
            args.summary.write_text(build_summary(records), encoding="utf-8")
        if args.out:
            args.out.write_text(report, encoding="utf-8")
        else:
            print(report)
    finally:
        db.close()


if __name__ == "__main__":
    main()
