"""Approval needs an officer's own photos, and drawn or screen pictures are refused."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import api  # noqa: E402
import gatekeeper  # noqa: E402
import site_visit  # noqa: E402
from assessment_service import audit_db_fingerprints, persist_db_fingerprints  # noqa: E402
from db import configure_database, get_session_factory, init_db  # noqa: E402
from models_db import Assessment  # noqa: E402
from security import rate_limiter  # noqa: E402
from v1.jobs import _complete_assessment_row  # noqa: E402

ADMIN = {"X-Admin-Token": "kf_admin_dev_token"}
PASSWORD = "StrongPassword!123"
ALL_TICKED = list(site_visit.CHECKLIST)


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for name in ("DATABASE_URL", "KIRANAFLOW_ADMIN_TOKEN", "ENVIRONMENT", "REQUIRE_MFA"):
        monkeypatch.delenv(name, raising=False)
    url = f"sqlite:///{(tmp_path / 'visit.db').as_posix()}"
    configure_database(url)
    init_db(url)
    rate_limiter.reset()
    yield TestClient(api.app)
    rate_limiter.reset()


def _tenant(client: TestClient) -> str:
    return client.post(
        "/v1/tenants",
        headers=ADMIN,
        json={"name": f"L{uuid.uuid4().hex[:6]}", "business_type": "nbfc", "plan_tier": "growth", "monthly_quota": 50},
    ).json()["id"]


def _operator(client: TestClient, tenant: str) -> tuple[str, dict]:
    email = f"{uuid.uuid4().hex[:8]}@lender.test"
    user = client.post(
        "/v1/auth/users",
        headers=ADMIN,
        json={"email": email, "full_name": "Officer", "password": PASSWORD, "role": "senior_underwriter", "tenant_id": tenant},
    ).json()
    token = client.post("/v1/auth/login", json={"email": email, "password": PASSWORD}).json()["access_token"]
    return user["user_id"], {"Authorization": f"Bearer {token}"}


def _assessment(tenant: str, visit=None, external_ref_id: str | None = None) -> str:
    db = get_session_factory()()
    row = Assessment(
        id=f"kf_asm_{uuid.uuid4().hex[:14]}",
        request_id="r",
        tenant_id=tenant,
        external_ref_id=external_ref_id,
        payload_json={"decision_status": "MANUAL_REVIEW"},
        site_visit_json=visit,
    )
    db.add(row)
    db.commit()
    made = row.id
    db.close()
    return made


def _approve(client, maker: dict, checker: dict, assessment_id: str, checklist, status="AUTO_APPROVE"):
    request_id = client.post(
        f"/v1/assessments/{assessment_id}/override-requests",
        headers=maker,
        json={"decision_status": status, "notes": "Checked the ledger"},
    ).json()["request_id"]
    return client.post(
        f"/v1/override-requests/{request_id}/review",
        headers=checker,
        json={"action": "approve", "review_notes": "Looked at it", "checklist": checklist},
    )


def test_approval_needs_a_visit_a_checklist_and_a_second_person(client: TestClient):
    tenant = _tenant(client)
    officer_id, officer = _operator(client, tenant)
    _, maker = _operator(client, tenant)
    _, checker = _operator(client, tenant)
    visit = {"verified": True, "officer_id": officer_id}

    refused = _approve(client, maker, checker, _assessment(tenant), ALL_TICKED)
    assert (refused.status_code, refused.json()["detail"]["error"]) == (409, "SITE_VISIT_REQUIRED")

    failed_visit = _assessment(tenant, {"verified": False, "officer_id": officer_id})
    assert _approve(client, maker, checker, failed_visit, ALL_TICKED).status_code == 409

    visited = _assessment(tenant, visit)
    own = _approve(client, maker, officer, visited, ALL_TICKED)
    assert (own.status_code, own.json()["detail"]["error"]) == (403, "OFFICER_CANNOT_APPROVE")

    partial = _approve(client, maker, checker, visited, ALL_TICKED[:2])
    assert partial.json()["detail"]["missing"] == ["photos_show_one_shop"]

    approved = _approve(client, maker, checker, visited, ALL_TICKED)
    assert approved.json()["decision_status"] == "AUTO_APPROVE"


def test_refusing_a_loan_needs_no_visit(client: TestClient):
    tenant = _tenant(client)
    _, maker = _operator(client, tenant)
    _, checker = _operator(client, tenant)
    done = _approve(client, maker, checker, _assessment(tenant), [], status="REJECTED_FRAUD")
    assert done.status_code == 200


def test_only_an_officers_in_app_photos_count_as_a_visit(tmp_path: Path):
    frame = tmp_path / "live_capture_1.jpg"
    Image.new("RGB", (640, 480), (90, 90, 90)).save(frame)
    saved = tmp_path / "gallery.jpg"
    exif = Image.Exif()
    exif[271] = "PhoneMaker"
    Image.new("RGB", (640, 480), (90, 90, 90)).save(saved, exif=exif)
    officer = SimpleNamespace(operator_user=SimpleNamespace(id="u1", full_name="Officer", mfa_enabled=False))

    def record(auth, path, **changes):
        args = {"capture_id": "c", "lat": 21.1, "lon": 79.0, **changes}
        return site_visit.record(auth, image_paths=[str(path)], filenames=[path.name], **args)

    assert record(officer, frame)["verified"] is True
    assert record(SimpleNamespace(operator_user=None), frame) is None  # an API key is not a person
    assert record(officer, frame, capture_id=None) is None
    assert record(officer, frame, lat=None)["problems"] == ["location_missing"]
    assert record(officer, saved)["problems"] == ["photos_not_from_in_app_camera"]


def test_rejected_photos_do_not_count_as_a_visit(client: TestClient, tmp_path: Path):
    tenant = _tenant(client)
    _, officer = _operator(client, tenant)
    blank = tmp_path / "live_capture.jpg"
    Image.new("RGB", (640, 480), (90, 90, 90)).save(blank)
    response = client.post(
        "/v1/assessments",
        headers=officer,
        files=[("store_photos", (f"live_capture_{i}.jpg", blank.read_bytes(), "image/jpeg")) for i in range(3)],
        data={"lat": "21.1", "lon": "79.0", "capture_token": client.post("/capture-token").json()["capture_token"]},
    )
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["site_visit_required"] is True
    assert body["site_visit"]["problems"] == ["photos_did_not_pass"]


@pytest.mark.parametrize("decision", ["REJECTED_INVALID_EVIDENCE", "REJECTED_FRAUD"])
def test_a_completed_rejection_also_voids_the_visit(client: TestClient, decision: str):
    tenant = _tenant(client)
    db = get_session_factory()()
    row = db.get(Assessment, _assessment(tenant, {"verified": True, "problems": [], "officer_id": "u1"}))
    result = _complete_assessment_row(
        db, assessment=row, pred_dict={"decision_status": decision}, dup_audit={"duplicate_detected": True},
        api_key_id=None, latency_ms=1.0, endpoint="/v1/assessments",
    )
    assert result["site_visit_required"] is True
    db.close()


def _shelves(path: Path, shift: int = 0) -> str:
    image = Image.new("RGB", (640, 480), (200, 190, 170))
    draw = ImageDraw.Draw(image)
    for i in range(12):
        draw.rectangle([i * 53 + shift, 100 + i % 3 * 90, i * 53 + 40 + shift, 180 + i % 3 * 90], fill=(i * 20, 90, 200 - i * 15))
    image.save(path, quality=90)
    return str(path)


def test_an_officer_revisit_is_not_a_duplicate_of_the_same_shops_upload(client: TestClient, tmp_path: Path):
    tenant = _tenant(client)
    first = _assessment(tenant, external_ref_id="shop-1")
    db = get_session_factory()()
    original = audit_db_fingerprints(db, [_shelves(tmp_path / "a.jpg")], tenant_id=tenant, is_sandbox=False)
    persist_db_fingerprints(
        db, tenant_id=tenant, assessment_id=first,
        hashes=original["hashes"], sha256s=original["sha256s"], is_sandbox=False,
    )
    again = [_shelves(tmp_path / "b.jpg", shift=1)]

    def duplicate(external_ref_id, visit, paths=again):
        row = db.get(Assessment, _assessment(tenant, visit, external_ref_id))
        return audit_db_fingerprints(db, paths, tenant_id=tenant, is_sandbox=False, revisit=row)["duplicate_detected"]

    visit = {"verified": True, "officer_id": "u1"}
    assert duplicate("shop-1", visit) is False
    assert duplicate("shop-2", visit) is True  # another shop's shelves
    assert duplicate("shop-1", None) is True  # not a visit
    assert duplicate("shop-1", visit, paths=[str(tmp_path / "a.jpg")]) is True  # the very same file
    db.close()


def test_a_picture_that_looks_drawn_is_refused(tmp_path: Path):
    picture = _shelves(tmp_path / "s.jpg")

    def verdict(margin: float):
        gatekeeper.set_gatekeeper_test_hooks(
            semantic_fn=lambda _: {
                "store_score": 0.9,
                "store_softmax": 0.9,
                "artificial_margin": margin,
                "artificial_code": "NON_STORE_DRAWN_OR_RENDERED",
            },
            coco_fn=lambda _: [],
        )
        return gatekeeper.evaluate_single_image(picture)

    try:
        drawn = verdict(5.0)
        assert drawn["hard_non_store_veto"] and "NON_STORE_DRAWN_OR_RENDERED" in drawn["reasons"]
        assert verdict(-2.1)["passed"]
    finally:
        gatekeeper.set_gatekeeper_test_hooks()
