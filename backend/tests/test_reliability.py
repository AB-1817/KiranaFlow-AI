"""Fail-closed models, durable job queue, object storage and request ids."""

from __future__ import annotations

import io
import shutil
import sys
from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import api  # noqa: E402
from underwriting import paths, pipeline  # noqa: E402
import assessment_service as jobs  # noqa: E402
import gatekeeper  # noqa: E402
import storage  # noqa: E402
from db import configure_database, get_session_factory, init_db  # noqa: E402
from models_db import AsyncJob  # noqa: E402
from security import rate_limiter, utcnow  # noqa: E402

ADMIN = {"X-Admin-Token": "kf_admin_dev_token"}


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for name in ("DATABASE_URL", "KIRANAFLOW_ADMIN_TOKEN", "ENVIRONMENT", "STORAGE_BUCKET"):
        monkeypatch.delenv(name, raising=False)
    url = f"sqlite:///{(tmp_path / 'reliability.db').as_posix()}"
    configure_database(url)
    init_db(url)
    rate_limiter.reset()
    monkeypatch.setattr(paths, "TEMP_UPLOADS_DIR", tmp_path / "uploads")
    monkeypatch.setattr(paths, "REPORT_THUMBS_DIR", tmp_path / "thumbs")
    (tmp_path / "uploads").mkdir()
    (tmp_path / "thumbs").mkdir()
    yield TestClient(api.app)
    gatekeeper.set_gatekeeper_test_hooks()
    rate_limiter.reset()


def _photo(seed: int) -> bytes:
    arr = np.random.default_rng(seed).integers(0, 255, (480, 640, 3), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, "JPEG")
    return buf.getvalue()


def _photos():
    return [("store_photos", (f"s{i}.jpg", _photo(i), "image/jpeg")) for i in range(3)]


def _tenant_key(client: TestClient) -> str:
    tenant = client.post(
        "/v1/tenants",
        headers=ADMIN,
        json={"name": "Queue Co", "business_type": "nbfc", "plan_tier": "growth", "monthly_quota": 50},
    ).json()["id"]
    return client.post(
        "/v1/keys",
        headers=ADMIN,
        json={"tenant_id": tenant, "name": "k", "environment": "live", "rate_limit_rpm": 60},
    ).json()["api_key"]


def test_production_refuses_to_run_without_gatekeeper_models(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("REQUIRE_GATEKEEPER", "1")
    monkeypatch.setattr(gatekeeper, "_load_siglip", lambda: None)
    ready = client.get("/health/ready")
    assert ready.status_code == 503 and "siglip" in ready.json()["missing"]
    resp = client.post("/predict", files=_photos())
    assert resp.status_code == 503
    assert resp.json()["detail"]["error"] == "GATEKEEPER_UNAVAILABLE"


def test_model_failing_at_run_time_is_refused_not_skipped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("REQUIRE_GATEKEEPER", "1")
    path = tmp_path / "a.jpg"
    path.write_bytes(_photo(1))
    gatekeeper.set_gatekeeper_test_hooks(semantic_fn=lambda _: None, coco_fn=lambda _: [])
    try:
        with pytest.raises(gatekeeper.GatekeeperUnavailableError):
            gatekeeper.validate_store_batch([str(path)])
    finally:
        gatekeeper.set_gatekeeper_test_hooks()


def test_a_job_is_claimed_only_once(client: TestClient):
    db = get_session_factory()()
    try:
        job = jobs.enqueue_async_job(db, job_type="x", tenant_id=None, resource_id="r", payload={})
        assert jobs.claim_job(db, job.id) is not None
        assert jobs.claim_job(db, job.id) is None
    finally:
        db.close()


def test_worker_restart_mid_run_still_completes_the_assessment(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ASSESSMENT_QUEUE", "worker")
    key = _tenant_key(client)
    queued = client.post("/v1/assessments?async=true", headers={"X-API-Key": key}, files=_photos())
    assert queued.status_code == 202, queued.text
    job_id, asm_id = queued.json()["job_id"], queued.json()["assessment_id"]

    # A worker takes the job and dies: it stays 'running'.
    db = get_session_factory()()
    try:
        assert jobs.claim_job(db, job_id) is not None
        db.query(AsyncJob).filter(AsyncJob.id == job_id).update({"updated_at": utcnow() - timedelta(hours=1)})
        db.commit()
        stats = jobs.process_pending_jobs(db)
    finally:
        db.close()

    assert stats["succeeded"] == 1
    result = client.get(f"/v1/assessments/{asm_id}", headers={"X-API-Key": key}).json()
    assert result["status"] == "completed"
    assert not (paths.TEMP_UPLOADS_DIR / f"v1_{asm_id}").exists()


def test_job_that_keeps_failing_marks_the_assessment_failed(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ASSESSMENT_QUEUE", "worker")
    key = _tenant_key(client)
    queued = client.post("/v1/assessments?async=true", headers={"X-API-Key": key}, files=_photos()).json()

    def _boom(**_kwargs):
        raise RuntimeError("model crashed")

    monkeypatch.setattr(pipeline, "execute_underwriting_session", _boom)
    db = get_session_factory()()
    try:
        for _ in range(3):
            db.query(AsyncJob).filter(AsyncJob.id == queued["job_id"]).update({"run_after": utcnow()})
            db.commit()
            jobs.process_pending_jobs(db)
        job = db.query(AsyncJob).filter(AsyncJob.id == queued["job_id"]).first()
        assert job.status == "dead_letter"
    finally:
        db.close()
    result = client.get(f"/v1/assessments/{queued['assessment_id']}", headers={"X-API-Key": key}).json()
    assert result["status"] == "failed"


class _FakeS3:
    def __init__(self):
        self.objects, self.encryption = {}, set()

    def upload_file(self, path, bucket, key, ExtraArgs=None):
        self.objects[key] = Path(path).read_bytes()
        self.encryption.add(ExtraArgs["ServerSideEncryption"])

    def download_file(self, bucket, key, path):
        Path(path).write_bytes(self.objects[key])

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)

    def get_paginator(self, _name):
        fake = self

        class _Pages:
            def paginate(self, Bucket, Prefix):
                return [{"Contents": [{"Key": k} for k in fake.objects if k.startswith(Prefix)]}]

        return _Pages()


def test_uploads_reach_a_worker_on_another_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake = _FakeS3()
    monkeypatch.setenv("STORAGE_BUCKET", "private-bucket")
    monkeypatch.setattr(storage, "_client", lambda: fake)
    web = tmp_path / "web"
    web.mkdir()
    (web / "store_0.jpg").write_bytes(b"photo")
    storage.publish_job_files("asm1", web)
    shutil.rmtree(web)

    worker = tmp_path / "worker"
    assert storage.fetch_job_files("asm1", worker, ["store_0.jpg"])
    assert (worker / "store_0.jpg").read_bytes() == b"photo"
    assert fake.encryption == {"AES256"}
    storage.delete_job_files("asm1")
    assert fake.objects == {}


def test_every_response_carries_a_request_id(client: TestClient):
    assert client.get("/health/live").headers["x-request-id"]
    assert client.get("/health/live", headers={"X-Request-ID": "abc-123"}).headers["x-request-id"] == "abc-123"
