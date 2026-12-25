"""Collect verified sales for assessed stores, with consent that can be withdrawn."""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from typing import List

from fastapi import Depends, File, Form, HTTPException, Response, UploadFile
from sqlalchemy.orm import Session

import field_study
from db import get_db
from models_db import Assessment, FieldRecord
from security import AuthContext, record_audit_log, require_scopes
from underwriting import paths
from uploads import save_upload
from v1.common import _apply_headers, router


def _public(row: FieldRecord) -> dict:
    # The estimates and the train/test group are left out so collectors stay unbiased.
    return {
        "record_id": row.id,
        "assessment_id": row.assessment_id,
        "store_ref": row.store_ref,
        "city": row.city,
        "store_size_sqft": row.store_size_sqft,
        "verified_monthly_sales": row.verified_monthly_sales,
        "verification_method": row.verification_method,
        "verification_days": row.verification_days,
        "photo_count": row.photo_count,
        "created_at": row.created_at.isoformat(),
    }


@router.post("/field-records", status_code=201)
def create_field_record(
    response: Response,
    assessment_id: str = Form(..., max_length=64),
    store_ref: str = Form(..., min_length=2, max_length=128),
    city: str = Form(..., min_length=2, max_length=80),
    store_size_sqft: int = Form(..., ge=20, le=20000),
    verified_monthly_sales: float = Form(..., gt=0, le=100_000_000),
    verification_method: str = Form(...),
    verification_days: int = Form(..., ge=1, le=366),
    consent_research: bool = Form(...),
    photos: List[UploadFile] = File(default=[]),
    auth: AuthContext = Depends(require_scopes("assessments:write")),
    db: Session = Depends(get_db),
):
    if not consent_research:
        raise HTTPException(400, {"error": "CONSENT_REQUIRED", "message": "The owner must agree to research use."})
    if verification_method not in field_study.ALL_METHODS:
        raise HTTPException(400, {"error": "INVALID_METHOD", "allowed": list(field_study.ALL_METHODS)})
    if len(photos) > 5:
        raise HTTPException(400, {"error": "TOO_MANY_PHOTOS"})
    if photos and not field_study.photo_storage_ready():
        raise HTTPException(503, {"error": "PHOTO_STORAGE_UNAVAILABLE", "message": "Photos cannot be kept safely."})
    assessment = (
        db.query(Assessment).filter(Assessment.id == assessment_id, Assessment.tenant_id == auth.tenant.id).first()
    )
    if assessment is None:
        raise HTTPException(404, {"error": "ASSESSMENT_NOT_FOUND"})
    if assessment.is_sandbox:
        raise HTTPException(400, {"error": "SANDBOX_ASSESSMENT", "message": "Use a live assessment."})
    if db.query(FieldRecord).filter(FieldRecord.assessment_id == assessment_id).first() is not None:
        raise HTTPException(409, {"error": "ALREADY_RECORDED"})

    payload = dict(assessment.payload_json or {})
    estimate = payload.get("model_estimate") or {}
    sizing = payload.get("loan_sizing") or {}
    geo = payload.get("geo_features") or {}
    row = FieldRecord(
        id=f"kf_fld_{uuid.uuid4().hex[:14]}",
        tenant_id=auth.tenant.id,
        assessment_id=assessment.id,
        store_ref=store_ref.strip(),
        city=city.strip().title(),
        store_size_sqft=store_size_sqft,
        store_category=(sizing.get("assumptions") or {}).get("store_category", "Balanced"),
        latitude=geo.get("latitude"),
        longitude=geo.get("longitude"),
        verified_monthly_sales=verified_monthly_sales,
        verification_method=verification_method,
        verification_days=verification_days,
        formula_revenue=float(sizing.get("monthly_revenue") or 0),
        model_revenue=float(estimate.get("monthly_revenue") or 0),
        features_json=estimate.get("features") or {},
        holdout=field_study.is_holdout(f"{auth.tenant.id}:{store_ref}"),
        collected_by=auth.actor_id,
    )

    if photos:
        session_dir = paths.TEMP_UPLOADS_DIR / uuid.uuid4().hex
        try:
            saved = []
            for index, photo in enumerate(photos):
                suffix = Path(photo.filename or "p.jpg").suffix.lower()
                if suffix not in (".jpg", ".jpeg", ".png"):
                    raise HTTPException(400, "Photos must be JPG or PNG.")
                saved.append(save_upload(photo, session_dir / f"{index}{suffix}"))
            row.photo_count = field_study.save_photos(row.id, saved)
        except OSError:
            raise HTTPException(400, {"error": "UNREADABLE_PHOTO"})
        finally:
            shutil.rmtree(session_dir, ignore_errors=True)

    db.add(row)
    db.commit()
    db.refresh(row)
    record_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type=auth.actor_type,
        actor_id=auth.actor_id,
        action="field_record.created",
        resource_type="field_record",
        resource_id=row.id,
        details={"assessment_id": assessment.id, "consent_research": True},
    )
    _apply_headers(response, auth)
    return _public(row)


@router.get("/field-records")
def list_field_records(
    response: Response,
    auth: AuthContext = Depends(require_scopes("assessments:read")),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(FieldRecord)
        .filter(FieldRecord.tenant_id == auth.tenant.id)
        .order_by(FieldRecord.created_at.desc())
        .limit(500)
        .all()
    )
    _apply_headers(response, auth)
    return {"records": [_public(r) for r in rows]}


@router.delete("/field-records/{record_id}")
def withdraw_field_record(
    record_id: str,
    response: Response,
    auth: AuthContext = Depends(require_scopes("assessments:write")),
    db: Session = Depends(get_db),
):
    """The owner withdraws consent: the record and its photos are removed."""
    row = db.query(FieldRecord).filter(FieldRecord.id == record_id, FieldRecord.tenant_id == auth.tenant.id).first()
    if row is None:
        raise HTTPException(404, {"error": "FIELD_RECORD_NOT_FOUND"})
    field_study.delete_photos(row.id)
    db.delete(row)
    db.commit()
    record_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type=auth.actor_type,
        actor_id=auth.actor_id,
        action="field_record.withdrawn",
        resource_type="field_record",
        resource_id=record_id,
        details={},
    )
    _apply_headers(response, auth)
    return {"deleted": True}
