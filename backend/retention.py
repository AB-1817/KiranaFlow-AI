"""Delete stored personal data once its retention period has passed (docs/DATA_RETENTION.md)."""

from __future__ import annotations

import os
from datetime import timedelta
from typing import Dict

from sqlalchemy.orm import Session

from models_db import Assessment, ReviewRequest
from security import record_audit_log, utcnow


def _days(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, "") or default))
    except ValueError:
        return default


def apply_retention(db: Session) -> Dict[str, int]:
    """0 days means keep. The assessment period has no default until a lender and legal review set one."""
    removed = {"assessments": 0, "review_contacts": 0}
    contact_days = _days("REVIEW_CONTACT_RETENTION_DAYS", 90)
    if contact_days:
        cutoff = utcnow() - timedelta(days=contact_days)
        removed["review_contacts"] = (
            db.query(ReviewRequest)
            .filter(ReviewRequest.resolved_at < cutoff, ReviewRequest.contact_encrypted != "")
            .update({"contact_encrypted": "", "message": ""}, synchronize_session=False)
        )
    record_days = _days("ASSESSMENT_RETENTION_DAYS", 0)
    if record_days:
        cutoff = utcnow() - timedelta(days=record_days)
        for row in db.query(Assessment).filter(Assessment.created_at < cutoff).all():
            if row.payload_json == {"purged": True}:
                continue
            # The decision, amount and codes stay so the audit trail still makes sense.
            row.payload_json = {"purged": True}
            row.external_ref_id = None
            removed["assessments"] += 1
    db.commit()
    if any(removed.values()):
        record_audit_log(
            db,
            tenant_id=None,
            actor_type="system",
            actor_id="retention",
            action="dpdp.records_purged",
            resource_type="records",
            resource_id="retention",
            details=removed,
        )
    return removed
