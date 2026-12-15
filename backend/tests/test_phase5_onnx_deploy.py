"""Phase 5 Verification Suite: ONNX Parity, Health Probes & Deployment Packaging."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import api  # noqa: E402
import db as db_mod  # noqa: E402
import gatekeeper  # noqa: E402
import vision  # noqa: E402
from onnx_yolo import OnnxSiglipClassifier, OnnxYoloDetector  # noqa: E402


@pytest.fixture(autouse=True)
def clean_singletons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "phase5_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    db_mod.init_db(db_url)
    monkeypatch.setattr(vision, "_yolo_model", None)
    monkeypatch.setattr(gatekeeper, "_siglip_bundle", None)
    monkeypatch.setattr(gatekeeper, "_siglip_load_attempted", False)
    monkeypatch.setattr(gatekeeper, "_coco_model", None)
    monkeypatch.setattr(gatekeeper, "_coco_load_attempted", False)
    gatekeeper.set_gatekeeper_test_hooks(semantic_fn=None, coco_fn=None)
    yield
    gatekeeper.set_gatekeeper_test_hooks(semantic_fn=None, coco_fn=None)


def test_onnx_artifacts_and_cleanups_verified():
    assert (BACKEND_DIR / "models" / "best.onnx").exists()
    assert (BACKEND_DIR / "models" / "yolov8n.onnx").exists()
    assert (BACKEND_DIR / "models" / "siglip_prompts.npz").exists()

    # Duplicate/dead files removed
    assert not (BACKEND_DIR / "models" / "last.pt").exists()
    assert not (BACKEND_DIR / "package-lock.json").exists()
    assert not (BACKEND_DIR / "model_utils.py").exists()

    req_txt = (BACKEND_DIR / "requirements.txt").read_text(encoding="utf-8")
    assert "onnxruntime" in req_txt
    assert "pdfplumber" in req_txt
    assert "SQLAlchemy" in req_txt
    assert "PyPDF2" not in req_txt

    dockerfile = (BACKEND_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "tesseract-ocr" in dockerfile
    assert "libgl1" in dockerfile
    assert "USER kiranaflow" in dockerfile
    assert "/health/live" in dockerfile

    assert (ROOT_DIR / "render.yaml").exists()
    assert (ROOT_DIR / ".env.example").exists()
    assert "/health/ready" in (ROOT_DIR / "render.yaml").read_text(encoding="utf-8")


def test_onnx_vs_pytorch_parity_best_coco_and_siglip():
    import ultralytics
    from ultralytics import YOLO

    assets = Path(ultralytics.__file__).parent / "assets"
    bus_img = str(assets / "bus.jpg")
    zidane_img = str(assets / "zidane.jpg")

    # 1. best.onnx vs best.pt parity on real images
    assert vision.get_vision_runtime() == "onnxruntime"
    assert vision._resolve_model_path().name == "best.onnx"

    onnx_det = OnnxYoloDetector(BACKEND_DIR / "models" / "best.onnx")
    pt_det = YOLO(str(BACKEND_DIR / "models" / "best.pt"))
    for img_p in (bus_img, zidane_img):
        o_res = onnx_det.predict(source=img_p, conf=0.25, iou=0.45, imgsz=640, verbose=False)[0]
        p_res = pt_det.predict(source=img_p, conf=0.25, iou=0.45, imgsz=640, verbose=False)[0]
        o_n = len(o_res.boxes) if o_res.boxes is not None else 0
        p_n = len(p_res.boxes) if p_res.boxes is not None else 0
        assert abs(o_n - p_n) <= 1

    # 2. yolov8n.onnx vs yolov8n.pt COCO negative class parity
    coco_onnx = OnnxYoloDetector(BACKEND_DIR / "models" / "yolov8n.onnx")
    coco_pt = YOLO(str(BACKEND_DIR / "models" / "yolov8n.pt"))

    for img_p, expected_cls in ((bus_img, 5), (zidane_img, 0)):
        o_r = coco_onnx.predict(source=img_p, conf=0.35, iou=0.45, imgsz=640, verbose=False)[0]
        p_r = coco_pt.predict(source=img_p, conf=0.35, iou=0.45, imgsz=640, verbose=False)[0]
        o_cls = {int(b.cls[0].cpu().numpy()) for b in o_r.boxes}
        p_cls = {int(b.cls[0].cpu().numpy()) for b in p_r.boxes}
        assert expected_cls in o_cls
        assert expected_cls in p_cls

    # 3. SigLIP ONNX vs Gatekeeper ONNX end-to-end verdict on non-store photos
    siglip_onnx_path = BACKEND_DIR / "models" / "siglip_vision.onnx"
    siglip_prompts_path = BACKEND_DIR / "models" / "siglip_prompts.npz"
    assert siglip_onnx_path.exists() and siglip_prompts_path.exists()

    clf = OnnxSiglipClassifier(siglip_onnx_path, siglip_prompts_path)
    bus_verdict = clf.score_image(bus_img)
    zid_verdict = clf.score_image(zidane_img)
    assert bus_verdict["backend"] == "onnx"
    assert bus_verdict["negative_softmax"] >= 0.90
    assert bus_verdict["top_negative_code"] == "NON_STORE_OUTDOOR_OR_VEHICLE"
    assert zid_verdict["negative_softmax"] >= 0.90
    assert zid_verdict["top_negative_code"].startswith("NON_STORE_")

    # Also verify gatekeeper picks ONNX backend cleanly when invoking /predict
    client = TestClient(api.app)
    resp = client.post(
        "/predict",
        files=[("store_photos", (f"bus_{i}.jpg", Path(bus_img).read_bytes(), "image/jpeg")) for i in range(3)],
    )
    assert resp.status_code == 422
    codes = resp.json()["detail"]["reason_codes"]
    assert "NON_STORE_OUTDOOR_OR_VEHICLE" in codes
    gk_st = gatekeeper.get_gatekeeper_status()
    assert gk_st["siglip_backend"] == "onnx"
    assert gk_st["coco_backend"] == "onnx"


def test_health_live_and_ready_probes(monkeypatch: pytest.MonkeyPatch):
    client = TestClient(api.app)

    live = client.get("/health/live")
    assert live.status_code == 200
    assert live.json()["status"] == "alive"

    ready = client.get("/health/ready")
    assert ready.status_code == 200
    rj = ready.json()
    assert rj["ready"] is True
    assert rj["database"] == "ok"
    assert rj["vision_runtime"] == "onnxruntime"

    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["vision_runtime"] == "onnxruntime"

    # Simulate broken DB -> /health/ready MUST return 503 while /health/live stays 200
    class _BrokenEngine:
        def connect(self):
            raise RuntimeError("DB unreachable")

    monkeypatch.setattr(api, "get_engine", lambda: _BrokenEngine())
    assert client.get("/health/live").status_code == 200
    unready = client.get("/health/ready")
    assert unready.status_code == 503
    assert unready.json()["ready"] is False
