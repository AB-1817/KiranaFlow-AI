"""Phase 1 Verification Suite: Gatekeeper, Anti-Hallucination & Fraud Hard Vetos."""

from __future__ import annotations

import io
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from PIL.TiffImagePlugin import IFDRational

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import api  # noqa: E402
import fraudengine  # noqa: E402
import fusion_engine  # noqa: E402
import gatekeeper  # noqa: E402
import metadata_auditor  # noqa: E402
import vision  # noqa: E402


# ── Helpers & Isolation Fixtures ──────────────────────────────────────────────

@pytest.fixture(autouse=True)
def isolate_persistent_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Ensure tests never read or mutate the repository's real seen_hashes.json or thumbs."""
    test_hashes = tmp_path / "seen_hashes.json"
    test_hashes.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(fraudengine, "SEEN_HASHES_PATH", test_hashes)

    thumbs_dir = tmp_path / "_report_thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(api, "REPORT_THUMBS_DIR", thumbs_dir)
    monkeypatch.setattr(api, "TEMP_UPLOADS_DIR", tmp_path / "temp_uploads")
    (tmp_path / "temp_uploads").mkdir(parents=True, exist_ok=True)

    # Disable real SigLIP/COCO model loading by default for fast deterministic unit tests;
    # specific real-model tests below explicitly exercise them when cached.
    gatekeeper.set_gatekeeper_test_hooks(semantic_fn=None, coco_fn=None)
    yield
    gatekeeper.set_gatekeeper_test_hooks(semantic_fn=None, coco_fn=None)


def _make_textured_image(path: Path, seed: int = 1, size=(640, 480)) -> Path:
    rng = np.random.default_rng(seed)
    arr = rng.integers(30, 230, size=(size[1], size[0], 3), dtype=np.uint8)
    img = Image.fromarray(arr, mode="RGB")
    draw = ImageDraw.Draw(img)
    for row in range(4):
        y = 40 + row * 100
        draw.rectangle([20, y, size[0] - 20, y + 70], outline=(240, 240, 240), width=3)
        for col in range(6):
            x = 30 + col * 95
            color = tuple(int(c) for c in rng.integers(40, 240, size=3))
            draw.rectangle([x, y + 8, x + 75, y + 62], fill=color, outline=(20, 20, 20), width=2)
    img.save(path, format="JPEG", quality=92)
    return path


def _make_blank_image(path: Path, color=(255, 255, 255), size=(640, 480)) -> Path:
    img = Image.new("RGB", size, color=color)
    img.save(path, format="JPEG")
    return path


def _dms_rational(decimal_deg: float):
    d = int(abs(decimal_deg))
    m_float = (abs(decimal_deg) - d) * 60.0
    m = int(m_float)
    s = round((m_float - m) * 60.0 * 100)
    return (IFDRational(d, 1), IFDRational(m, 1), IFDRational(s, 100))


def _make_exif_image(
    path: Path,
    *,
    seed: int = 10,
    lat: float = 18.5204,
    lon: float = 73.8567,
    make: str = "Samsung",
    model_name: str = "Galaxy A54",
    dt: datetime | None = None,
    software: str | None = None,
) -> Path:
    _make_textured_image(path, seed=seed)
    with Image.open(path) as im:
        exif = Image.Exif()
        exif[0x010F] = make
        exif[0x0110] = model_name
        if software:
            exif[0x0131] = software
        capture_dt = dt or datetime.now(timezone.utc)
        dt_str = capture_dt.strftime("%Y:%m:%d %H:%M:%S")
        exif[0x0132] = dt_str
        exif[0x9003] = dt_str

        # GPS IFD (0x8825)
        gps_ifd = {
            1: "N" if lat >= 0 else "S",
            2: _dms_rational(lat),
            3: "E" if lon >= 0 else "W",
            4: _dms_rational(lon),
        }
        exif[0x8825] = gps_ifd
        im.save(path, format="JPEG", quality=92, exif=exif)
    return path


def _make_video(path: Path, width: int = 640, height: int = 480, frames: int = 12, textured: bool = True) -> Path:
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(path), fourcc, 10.0, (width, height))
    rng = np.random.default_rng(99)
    for idx in range(frames):
        if textured:
            frame = rng.integers(30, 220, size=(height, width, 3), dtype=np.uint8)
        else:
            frame = np.full((height, width, 3), 240, dtype=np.uint8)
        writer.write(frame)
    writer.release()
    return path


def _mock_valid_vision(image_paths: List[str], detections_per_img: int = 25, density: float = 0.35) -> Dict:
    per_image = []
    for p in image_paths:
        with Image.open(p) as im:
            w, h = im.size
        per_image.append({
            "file": Path(p).name,
            "detections": detections_per_img,
            "shelf_density": density,
            "confidence_mean": 0.78,
            "image_width": w,
            "image_height": h,
            "class_ids": [0] * detections_per_img,
            "mean_bbox_area_ratio": density / max(1, detections_per_img),
        })
    total_det = detections_per_img * len(image_paths)
    return {
        "total_product_detections": total_det,
        "shelf_density_index": density,
        "inventory_value_proxy": total_det * 120,
        "sku_diversity_proxy": max(1, int(total_det * 0.25)) if total_det else 0,
        "refill_signal_proxy": "Healthy Turnover",
        "brand_visibility": min(1.0, detections_per_img / 40.0),
        "shelf_layers": round(max(1.0, detections_per_img / 8.0), 2),
        "unique_class_ids": [0] if total_det else [],
        "images_analyzed": len(image_paths),
        "demo_mode": False,
        "model_path": "best.pt",
        "calibration_note": "uncalibrated_unit_proxy_120_inr",
        "per_image": per_image,
        "total_products_detected": total_det,
        "total_bbox_area": int(640 * 480 * density * len(image_paths)),
        "total_image_area": 640 * 480 * len(image_paths),
        "overall_shelf_density_index": density,
        "avg_detections_per_image": float(detections_per_img),
        "image_count": len(image_paths),
    }


def _open_files_payload(paths: List[Path], names: List[str] | None = None):
    payload = []
    for idx, p in enumerate(paths):
        fn = names[idx] if names else p.name
        payload.append(("store_photos", (fn, p.read_bytes(), "image/jpeg")))
    return payload


# ── 1. Vision Anti-Hallucination Tests ────────────────────────────────────────

def test_vision_no_demo_mode_on_missing_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    imgs = [_make_textured_image(tmp_path / f"s_{i}.jpg", seed=i + 1) for i in range(3)]
    monkeypatch.setattr(vision, "load_model", lambda: None)

    with pytest.raises(vision.VisionUnavailableError):
        vision.extract_vision_features([str(p) for p in imgs])

    client = TestClient(api.app)
    resp = client.post("/predict", files=_open_files_payload(imgs))
    assert resp.status_code == 503
    assert resp.json()["detail"]["error"] == "VISION_ENGINE_UNAVAILABLE"


def test_corrupt_image_rejected_with_422_not_demo_mode(tmp_path: Path):
    bad_files = []
    for i in range(3):
        p = tmp_path / f"corrupt_{i}.jpg"
        p.write_bytes(b"not-a-real-jpeg-file")
        bad_files.append(p)

    client = TestClient(api.app)
    resp = client.post("/predict", files=_open_files_payload(bad_files))
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert "CORRUPT_OR_UNREADABLE_IMAGE" in detail["reason_codes"]


# ── 2. Stage-1 Store Domain Gatekeeper Tests ──────────────────────────────────

def test_blank_and_tiny_images_rejected_with_422(tmp_path: Path):
    blanks = [_make_blank_image(tmp_path / f"blank_{i}.jpg") for i in range(3)]
    client = TestClient(api.app)
    resp = client.post("/predict", files=_open_files_payload(blanks))
    assert resp.status_code == 422
    assert "BLANK_OR_SOLID_IMAGE" in resp.json()["detail"]["reason_codes"]

    tinys = [_make_textured_image(tmp_path / f"tiny_{i}.jpg", seed=i + 5, size=(120, 120)) for i in range(3)]
    resp2 = client.post("/predict", files=_open_files_payload(tinys))
    assert resp2.status_code == 422
    assert "IMAGE_RESOLUTION_TOO_LOW" in resp2.json()["detail"]["reason_codes"]


def test_non_store_dog_photo_rejected_with_422_and_no_hash_leak(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    imgs = [_make_textured_image(tmp_path / f"dog_{i}.jpg", seed=i + 20) for i in range(3)]
    # Even if best.pt had noisy textures, SigLIP + COCO negative vetoes catch the dog
    monkeypatch.setattr(api, "extract_vision_features", lambda paths: _mock_valid_vision(paths, detections_per_img=15))
    gatekeeper.set_gatekeeper_test_hooks(
        semantic_fn=lambda _: {
            "store_score": 0.04,
            "top_negative_score": 0.78,
            "top_negative_code": "NON_STORE_ANIMAL_DETECTED",
        },
        coco_fn=lambda _: [{"class_id": 16, "conf": 0.91, "area_ratio": 0.35}],
    )

    client = TestClient(api.app)
    resp = client.post("/predict", files=_open_files_payload(imgs))
    assert resp.status_code == 422
    codes = resp.json()["detail"]["reason_codes"]
    assert "NON_STORE_ANIMAL_DETECTED" in codes
    assert "NON_STORE_IMAGE_DETECTED" in codes
    # Rejected uploads must NEVER pollute seen_hashes.json
    assert json.loads(fraudengine.SEEN_HASHES_PATH.read_text(encoding="utf-8")) == []


def test_zero_detection_non_store_rejected_with_422(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    imgs = [_make_textured_image(tmp_path / f"wall_{i}.jpg", seed=i + 30) for i in range(3)]
    monkeypatch.setattr(api, "extract_vision_features", lambda paths: _mock_valid_vision(paths, detections_per_img=0, density=0.0))
    gatekeeper.set_gatekeeper_test_hooks(
        semantic_fn=lambda _: {
            "store_score": 0.08,
            "top_negative_score": 0.22,
            "top_negative_code": "NON_STORE_EMPTY_OR_SURFACE",
        },
        coco_fn=lambda _: [],
    )

    client = TestClient(api.app)
    resp = client.post("/predict", files=_open_files_payload(imgs))
    assert resp.status_code == 422
    codes = resp.json()["detail"]["reason_codes"]
    assert "NON_STORE_EMPTY_OR_SURFACE" in codes or "INSUFFICIENT_SUPPLY_EVIDENCE" in codes


# ── 3. Fusion Engine Zero-Supply & Trust Hard Vetos ───────────────────────────

def test_fusion_engine_zero_supply_and_trust_vetos():
    pkl = fusion_engine.load_pkl_model()
    assert pkl is not None

    # Zero detections -> revenue=0, loan=0, REJECTED_INVALID_EVIDENCE (never ₹58,825 baseline!)
    zero_res = fusion_engine.assemble_underwriting_output(
        model=pkl,
        vision_features={"total_product_detections": 0, "shelf_density_index": 0.0},
        geo_features={"location_multiplier": 1.15, "population_density": 10000.0},
    )
    assert zero_res["estimated_revenue"] == 0.0
    assert zero_res["net_income"] == 0.0
    assert zero_res["final_loan"] == 0.0
    assert zero_res["decision_status"] == "REJECTED_INVALID_EVIDENCE"

    # Heuristic fallback also rejects zero supply cleanly
    heur_zero = fusion_engine.assemble_from_heuristics(
        vision_features={"total_product_detections": 0, "shelf_density_index": 0.0},
        geo_features={"location_multiplier": 1.0},
    )
    assert heur_zero["estimated_revenue"] == 0.0
    assert heur_zero["final_loan"] == 0.0
    assert heur_zero["decision_status"] == "REJECTED_INVALID_EVIDENCE"

    # Fraud veto / low trust -> final_loan == 0.0, REJECTED_FRAUD
    fraud_res = fusion_engine.assemble_underwriting_output(
        model=pkl,
        vision_features={"total_product_detections": 100, "shelf_density_index": 0.40},
        geo_features={"location_multiplier": 1.15, "population_density": 10000.0},
        trust_score=0.10,
        fraud_veto=True,
    )
    assert fraud_res["final_loan"] == 0.0
    assert fraud_res["decision_status"] == "REJECTED_FRAUD"

    # Trust multiplier is genuinely applied to valid cases
    full_trust = fusion_engine.assemble_underwriting_output(
        model=pkl,
        vision_features={"total_product_detections": 100, "shelf_density_index": 0.40},
        geo_features={"location_multiplier": 1.0, "population_density": 6000.0},
        trust_score=1.0,
    )
    half_trust = fusion_engine.assemble_underwriting_output(
        model=pkl,
        vision_features={"total_product_detections": 100, "shelf_density_index": 0.40},
        geo_features={"location_multiplier": 1.0, "population_density": 6000.0},
        trust_score=0.5,
    )
    assert full_trust["final_loan"] > 0
    assert pytest.approx(half_trust["final_loan"], rel=1e-3) == full_trust["final_loan"] * 0.5


# ── 4. EXIF Metadata, Missing EXIF, Stale, Camera & Duplicate Fraud Vetos ─────

def test_metadata_auditor_penalizes_missing_stale_and_camera_mismatch(tmp_path: Path):
    # 1. Stripped EXIF no longer returns confidence=1.0
    no_exif = _make_textured_image(tmp_path / "whatsapp_img.jpg", seed=51)
    res_missing = metadata_auditor.verify_location(str(no_exif), 18.5204, 73.8567, original_filename="whatsapp_img.jpg")
    assert "metadata_stripped_suspicious" in res_missing["flags"]
    assert "SUSPICIOUS_SOURCE" in res_missing["flags"]
    assert res_missing["confidence"] <= 0.45

    # 2. Generic filename + no EXIF -> INTERNET_SCRAPED_EVIDENCE (confidence 0.0)
    generic_img = _make_textured_image(tmp_path / "image.jpg", seed=52)
    res_internet = metadata_auditor.verify_location(str(generic_img), 18.5204, 73.8567, original_filename="image.jpg")
    assert "INTERNET_SCRAPED_EVIDENCE" in res_internet["flags"]
    assert res_internet["confidence"] == 0.0

    # 3. Stale EXIF (>48h old)
    stale_img = _make_exif_image(
        tmp_path / "stale.jpg",
        seed=53,
        dt=datetime.now(timezone.utc) - timedelta(days=10),
    )
    res_stale = metadata_auditor.verify_location(str(stale_img), 18.5204, 73.8567)
    assert "STALE_EVIDENCE" in res_stale["flags"]
    assert res_stale["confidence"] <= 0.55

    # 4. Different camera models in batch -> CAMERA_FINGERPRINT_MISMATCH
    cam1 = _make_exif_image(tmp_path / "cam1.jpg", seed=54, make="Apple", model_name="iPhone 14")
    cam2 = _make_exif_image(tmp_path / "cam2.jpg", seed=55, make="Xiaomi", model_name="Redmi Note 12")
    batch = metadata_auditor.audit_image_batch([str(cam1), str(cam2)], 18.5204, 73.8567)
    assert "CAMERA_FINGERPRINT_MISMATCH" in batch["flags"]
    assert batch["overall_confidence"] <= 0.45


def test_duplicate_and_spoofed_submissions_zero_loan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Setup valid EXIF store photos passing gatekeeper
    imgs = [
        _make_exif_image(tmp_path / f"shop_{i}.jpg", seed=100 + i, lat=18.5204, lon=73.8567)
        for i in range(3)
    ]
    monkeypatch.setattr(api, "extract_vision_features", lambda paths: _mock_valid_vision(paths, detections_per_img=30))
    gatekeeper.set_gatekeeper_test_hooks(
        semantic_fn=lambda _: {"store_score": 0.92, "top_negative_score": 0.02, "top_negative_code": "NON_STORE_ANIMAL_DETECTED"},
        coco_fn=lambda _: [],
    )

    client = TestClient(api.app)

    # First submission succeeds and records hashes
    r1 = client.post(
        "/predict",
        files=_open_files_payload(imgs),
        data={"lat": "18.5204", "lon": "73.8567"},
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["duplicate_detected"] is False
    assert d1["recommended_loan_amount"] > 0
    assert d1["decision_status"] in ("AUTO_APPROVE", "MANUAL_REVIEW")
    assert d1["trust_score"] > 0.8

    # Second submission of same images MUST trigger duplicate veto -> 0 loan & REJECTED_FRAUD
    r2 = client.post(
        "/predict",
        files=_open_files_payload(imgs),
        data={"lat": "18.5204", "lon": "73.8567"},
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["duplicate_detected"] is True
    assert "duplicate_evidence_detected" in d2["fraud_flags"]
    assert d2["trust_score"] == 0.0
    assert d2["recommended_loan_amount"] == 0
    assert d2["monthly_revenue"] == 0
    assert d2["safe_loan_band"] == "INELIGIBLE"
    assert d2["decision_status"] == "REJECTED_FRAUD"

    # Intra-batch duplicate (3 copies of same fresh image) -> 0 loan & REJECTED_FRAUD
    fresh = _make_exif_image(tmp_path / "fresh_copy.jpg", seed=205, lat=18.5204, lon=73.8567)
    r3 = client.post(
        "/predict",
        files=_open_files_payload([fresh, fresh, fresh], names=["a.jpg", "b.jpg", "c.jpg"]),
        data={"lat": "18.5204", "lon": "73.8567"},
    )
    assert r3.status_code == 200
    d3 = r3.json()
    assert d3["duplicate_detected"] is True
    assert "INTRA_BATCH_DUPLICATE_PHOTOS" in d3["fraud_flags"]
    assert d3["recommended_loan_amount"] == 0
    assert d3["decision_status"] == "REJECTED_FRAUD"

    # Spoofed GPS (>50km away) on fresh images -> 0 loan & REJECTED_FRAUD
    spoof_imgs = [
        _make_exif_image(tmp_path / f"spoof_{i}.jpg", seed=300 + i, lat=19.0760, lon=72.8777)  # Mumbai EXIF
        for i in range(3)
    ]
    r4 = client.post(
        "/predict",
        files=_open_files_payload(spoof_imgs),
        data={"lat": "18.5204", "lon": "73.8567"},  # Declared Pune (>120km away)
    )
    assert r4.status_code == 200
    d4 = r4.json()
    assert "LOCATION_MISMATCH_FRAUD" in d4["exif_flags"]
    assert d4["trust_score"] == 0.0
    assert d4["recommended_loan_amount"] == 0
    assert d4["decision_status"] == "REJECTED_FRAUD"


# ── 5. Video Non-Inflation & Context Mismatch Tests ───────────────────────────

def test_video_does_not_inflate_sku_counts_and_catches_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    imgs = [
        _make_exif_image(tmp_path / f"vid_shop_{i}.jpg", seed=400 + i, lat=18.5204, lon=73.8567)
        for i in range(3)
    ]
    vid_ok = _make_video(tmp_path / "walkthrough.mp4", width=640, height=480, frames=9, textured=True)

    class _FakeBoxes:
        def __init__(self, n: int):
            self.n = n
            self._arr = np.zeros((n, 4), dtype=float)

        def __len__(self):
            return self.n

    class _FakeRes:
        def __init__(self, n: int):
            self.boxes = _FakeBoxes(n)

    class _FakeYolo:
        def __init__(self, n_det: int):
            self.n_det = n_det

        def predict(self, **kwargs):
            return [_FakeRes(self.n_det)]

    monkeypatch.setattr(api, "extract_vision_features", lambda paths: _mock_valid_vision(paths, detections_per_img=25))
    monkeypatch.setattr(vision, "load_model", lambda: _FakeYolo(20))
    gatekeeper.set_gatekeeper_test_hooks(
        semantic_fn=lambda _: {"store_score": 0.90, "top_negative_score": 0.01, "top_negative_code": "NON_STORE_ANIMAL_DETECTED"},
        coco_fn=lambda _: [],
    )

    client = TestClient(api.app)
    resp = client.post(
        "/predict",
        files=_open_files_payload(imgs) + [("shop_video", ("walkthrough.mp4", vid_ok.read_bytes(), "video/mp4"))],
        data={"lat": "18.5204", "lon": "73.8567"},
    )
    assert resp.status_code == 200
    data = resp.json()
    # Critical check: 3 store photos ONLY, NOT 3 + 3 video frames = 6!
    assert data["vision_features"]["images_analyzed"] == 3
    assert data["vision_features"]["total_product_detections"] == 75
    assert "metadata_stripped_suspicious" not in data["exif_flags"]
    assert data["video_analysis"]["status"] == "ok_consistent"

    # Now test mismatched video (0 products in video while store photos have 75)
    imgs2 = [
        _make_exif_image(tmp_path / f"vid_bad_{i}.jpg", seed=500 + i, lat=18.5204, lon=73.8567)
        for i in range(3)
    ]
    monkeypatch.setattr(vision, "load_model", lambda: _FakeYolo(0))
    resp_bad = client.post(
        "/predict",
        files=_open_files_payload(imgs2) + [("shop_video", ("bad.mp4", vid_ok.read_bytes(), "video/mp4"))],
        data={"lat": "18.5204", "lon": "73.8567"},
    )
    assert resp_bad.status_code == 200
    bad_data = resp_bad.json()
    assert bad_data["video_analysis"]["context_mismatch"] is True
    assert "CRITICAL_FRAUD: VIDEO_CONTEXT_MISMATCH" in bad_data["fraud_flags"]
    assert bad_data["recommended_loan_amount"] == 0
    assert bad_data["decision_status"] == "REJECTED_FRAUD"


# ── 6. Health & Honest PDF Generation Tests ───────────────────────────────────

def test_single_health_and_honest_pdf_generation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    client = TestClient(api.app)
    health_resp = client.get("/health")
    assert health_resp.status_code == 200
    h = health_resp.json()
    assert "status" in h
    assert "yolo_available" in h
    assert "gatekeeper" in h
    assert h["model_file_present"] is True

    imgs = [
        _make_exif_image(tmp_path / f"pdf_shop_{i}.jpg", seed=600 + i, lat=18.5204, lon=73.8567)
        for i in range(3)
    ]
    monkeypatch.setattr(api, "extract_vision_features", lambda paths: _mock_valid_vision(paths, detections_per_img=30))
    gatekeeper.set_gatekeeper_test_hooks(
        semantic_fn=lambda _: {"store_score": 0.91, "top_negative_score": 0.02, "top_negative_code": "NON_STORE_ANIMAL_DETECTED"},
        coco_fn=lambda _: [],
    )

    pred_resp = client.post(
        "/predict",
        files=_open_files_payload(imgs),
        data={"lat": "18.5204", "lon": "73.8567"},
    )
    assert pred_resp.status_code == 200
    pred_json = pred_resp.json()
    # Thumbnail preserved safely even after raw temp upload cleanup
    assert (api.REPORT_THUMBS_DIR / f"{pred_json['session_id']}.jpg").exists()

    pdf_resp = client.post("/generate_report", json={"session_id": pred_json["session_id"]})
    assert pdf_resp.status_code == 200
    assert pdf_resp.headers["content-type"] == "application/pdf"
    assert pdf_resp.content.startswith(b"%PDF-")


# ── 7. Real Model Integration Check (best.pt + SigLIP + YOLOv8n) ──────────────

def test_real_yolo_and_gatekeeper_reject_non_store(tmp_path: Path):
    """Uses actual best.pt + cached SigLIP/YOLOv8n weights on synthetic noise & real Ultralytics non-store assets."""
    imgs = [_make_textured_image(tmp_path / f"noise_{i}.jpg", seed=700 + i) for i in range(3)]
    client = TestClient(api.app)
    resp = client.post("/predict", files=_open_files_payload(imgs))
    assert resp.status_code == 422
    assert resp.json()["detail"]["error"] == "INVALID_STORE_EVIDENCE"


def test_real_siglip_and_coco_reject_vehicle_and_portrait(tmp_path: Path):
    """Exercises real cached SigLIP + YOLOv8n + best.pt with zero mocks on real photos (bus.jpg, zidane.jpg)."""
    import ultralytics
    assets = Path(ultralytics.__file__).parent / "assets"
    bus_path = assets / "bus.jpg"
    zidane_path = assets / "zidane.jpg"
    assert bus_path.exists() and zidane_path.exists()

    client = TestClient(api.app)

    # Real bus/street photo -> 422 NON_STORE_OUTDOOR_OR_VEHICLE
    bus_bytes = bus_path.read_bytes()
    resp_bus = client.post(
        "/predict",
        files=[("store_photos", (f"bus_{i}.jpg", bus_bytes, "image/jpeg")) for i in range(3)],
    )
    assert resp_bus.status_code == 422
    bus_codes = resp_bus.json()["detail"]["reason_codes"]
    assert "NON_STORE_IMAGE_DETECTED" in bus_codes
    assert "NON_STORE_OUTDOOR_OR_VEHICLE" in bus_codes

    # Real people portrait photo -> 422 NON_STORE_SELFIE_OR_PORTRAIT / NON_STORE_IMAGE_DETECTED
    zidane_bytes = zidane_path.read_bytes()
    resp_port = client.post(
        "/predict",
        files=[("store_photos", (f"portrait_{i}.jpg", zidane_bytes, "image/jpeg")) for i in range(3)],
    )
    assert resp_port.status_code == 422
    port_codes = resp_port.json()["detail"]["reason_codes"]
    assert "NON_STORE_IMAGE_DETECTED" in port_codes
    assert any(c in port_codes for c in ("NON_STORE_SELFIE_OR_PORTRAIT", "NON_STORE_ANIMAL_DETECTED"))
