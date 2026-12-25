"""Phase 6 Offline Multi-Class Dataset Prep, Calibrated XGBoost Retraining & Benchmark CLI.

Capabilities:
1. Build/validate YOLO multi-class FMCG training manifests (`data_fmcg_multiclass.yaml`)
   with 10 Indian retail SKU categories + explicit >=15% hard-negative background checks.
2. Export real non-sandbox `(LoanOutcome, Assessment)` records into a 14-feature training
   dataframe aligned cleanly with `fusion_engine._build_feature_row`.
3. Train candidate `XGBRegressor` weighted by empirical repayment quality and enforce a strict
   shadow promotion gate (`candidate_mae < incumbent_mae` and `within_25pct >= incumbent`).
4. Run a deterministic Stage-1 gatekeeper non-store rejection benchmark using real local probes.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import joblib
import numpy as np
import pandas as pd
from PIL import Image
from sklearn.metrics import mean_absolute_error, root_mean_squared_error
from sklearn.model_selection import train_test_split
from xgboost import XGBRegressor

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from calibration import OUTCOME_STATUS_SCORES
from db import get_session_factory
from fusion_engine import _build_feature_row
from gatekeeper import evaluate_single_image, precheck_batch_integrity
from field_study import VERIFIED_METHODS
from models_db import Assessment, FieldRecord, LoanOutcome
from vision import FMCG_CATEGORY_PRICE_BANDS, extract_vision_features

FMCG_CLASSES: List[str] = [
    FMCG_CATEGORY_PRICE_BANDS[idx][0] for idx in sorted(FMCG_CATEGORY_PRICE_BANDS.keys())
]

FEATURE_NAMES: List[str] = [
    "shelf_density",
    "sku_diversity",
    "inventory_val",
    "freshness_score",
    "brand_visibility",
    "shelf_layers",
    "promo_presence",
    "footfall_nodes",
    "comp_density",
    "road_width",
    "dist_to_bank",
    "res_density",
    "comm_prox",
    "area_affluence",
]


def build_yolo_dataset_manifest(
    dataset_dir: Path,
    *,
    hard_negative_ratio: float = 0.15,
) -> Dict[str, Any]:
    """Generate `data_fmcg_multiclass.yaml` and verify hard-negative sampling balance."""
    dataset_dir = Path(dataset_dir).resolve()
    for split in ("train", "val"):
        (dataset_dir / split / "images").mkdir(parents=True, exist_ok=True)
        (dataset_dir / split / "labels").mkdir(parents=True, exist_ok=True)

    train_labels = list((dataset_dir / "train" / "labels").glob("*.txt"))
    val_labels = list((dataset_dir / "val" / "labels").glob("*.txt"))
    all_labels = train_labels + val_labels

    hard_negative_samples = sum(1 for lbl in all_labels if lbl.read_text(encoding="utf-8").strip() == "")
    total_samples = len(all_labels)
    actual_hn_ratio = round(hard_negative_samples / total_samples, 4) if total_samples > 0 else 0.0

    names_block = "\n".join(f"  {idx}: {name}" for idx, name in enumerate(FMCG_CLASSES))
    yaml_content = (
        f"path: {dataset_dir.as_posix()}\n"
        f"train: train/images\n"
        f"val: val/images\n"
        f"nc: {len(FMCG_CLASSES)}\n"
        f"names:\n{names_block}\n"
    )
    yaml_path = dataset_dir / "data_fmcg_multiclass.yaml"
    yaml_path.write_text(yaml_content, encoding="utf-8")

    return {
        "yaml_path": str(yaml_path),
        "nc": len(FMCG_CLASSES),
        "names": FMCG_CLASSES,
        "train_samples": len(train_labels),
        "val_samples": len(val_labels),
        "hard_negative_samples": hard_negative_samples,
        "hard_negative_ratio_target": hard_negative_ratio,
        "hard_negative_ratio_actual": actual_hn_ratio,
        "meets_hard_negative_target": total_samples > 0 and actual_hn_ratio >= hard_negative_ratio,
    }


def export_outcomes_training_dataframe(min_rows: int = 20) -> pd.DataFrame:
    """Export aligned 14-feature records paired with real post-disbursement observed revenues."""
    SessionLocal = get_session_factory()
    db = SessionLocal()
    try:
        rows = (
            db.query(LoanOutcome, Assessment)
            .join(Assessment, LoanOutcome.assessment_id == Assessment.id)
            .filter(
                LoanOutcome.is_sandbox.is_(False),
                LoanOutcome.observed_monthly_revenue.isnot(None),
                LoanOutcome.observed_monthly_revenue > 0,
            )
            .all()
        )
        records: List[Dict[str, Any]] = []
        # Held-out field stores measure accuracy, so nothing about them may train a model.
        held_out = {a for (a,) in db.query(FieldRecord.assessment_id).filter(FieldRecord.holdout.is_(True)).all()}
        held_out_stores = {
            (r.tenant_id, r.store_ref) for r in db.query(FieldRecord).filter(FieldRecord.holdout.is_(True)).all()
        }
        used = set()
        for outcome, asm in rows:
            if asm.id in held_out or (asm.tenant_id, asm.external_ref_id) in held_out_stores:
                continue
            used.add(asm.id)
            payload = dict(asm.payload_json or {})
            vf = payload.get("vision_features") or {}
            gf = payload.get("geo_features") or {}
            # Use the inputs saved at assessment time; older rows are rebuilt (several features are lost).
            saved = (payload.get("model_estimate") or {}).get("features")
            feats = dict(saved) if saved else _build_feature_row(None, vf, gf)
            feats["observed_monthly_revenue"] = float(outcome.observed_monthly_revenue)
            feats["repayment_ratio"] = float(
                OUTCOME_STATUS_SCORES.get(outcome.outcome_status, outcome.repayment_ratio)
            )
            records.append(feats)

        for field in db.query(FieldRecord).filter(FieldRecord.holdout.is_(False)).all():
            if field.assessment_id in used or field.verification_method not in VERIFIED_METHODS or not field.features_json:
                continue
            records.append(
                {**field.features_json, "observed_monthly_revenue": field.verified_monthly_sales, "repayment_ratio": 1.0}
            )

        df = pd.DataFrame(records)
        if len(df) < min_rows:
            raise ValueError(
                f"Found only {len(df)} non-sandbox outcome rows with observed revenue; need at least {min_rows}."
            )
        return df
    finally:
        db.close()


def _eval_regression(y_true: np.ndarray, y_pred: np.ndarray) -> Dict[str, float]:
    mae = float(mean_absolute_error(y_true, y_pred))
    rmse = float(root_mean_squared_error(y_true, y_pred))
    safe_true = np.maximum(1.0, np.abs(y_true))
    within_25 = float(np.mean((np.abs(y_pred - y_true) / safe_true) <= 0.25))
    return {
        "mae_inr": round(mae, 2),
        "rmse_inr": round(rmse, 2),
        "within_25pct_accuracy": round(within_25, 4),
    }


def train_and_shadow_evaluate(
    records_df: pd.DataFrame,
    incumbent_model_path: Path,
    candidate_out_path: Path,
    *,
    min_rows: int = 20,
) -> Dict[str, Any]:
    """Train outcome-calibrated candidate XGBRegressor and promote only on strictly better holdout error."""
    missing_cols = [c for c in FEATURE_NAMES + ["observed_monthly_revenue"] if c not in records_df.columns]
    if missing_cols:
        raise ValueError(f"Training dataframe missing required columns: {missing_cols}")

    clean_df = records_df.dropna(subset=FEATURE_NAMES + ["observed_monthly_revenue"]).copy()
    if len(clean_df) < min_rows:
        raise ValueError(f"Insufficient clean outcome records ({len(clean_df)} < {min_rows}).")

    X = clean_df[FEATURE_NAMES].astype(float)
    y = clean_df["observed_monthly_revenue"].astype(float).to_numpy()
    if "repayment_ratio" in clean_df.columns:
        weights = np.clip(0.5 + clean_df["repayment_ratio"].astype(float).to_numpy() * 0.5, 0.25, 1.0)
    else:
        weights = np.ones(len(clean_df), dtype=float)

    X_train, X_val, y_train, y_val, w_train, _ = train_test_split(
        X, y, weights, test_size=0.25, random_state=42
    )

    candidate = XGBRegressor(
        n_estimators=180,
        max_depth=4,
        learning_rate=0.06,
        subsample=0.85,
        colsample_bytree=0.85,
        random_state=42,
        n_jobs=2,
    )
    candidate.fit(X_train, y_train, sample_weight=w_train)
    cand_pred = candidate.predict(X_val)
    candidate_metrics = _eval_regression(y_val, cand_pred)

    incumbent_metrics: Optional[Dict[str, float]] = None
    promoted = True
    if Path(incumbent_model_path).exists():
        incumbent = joblib.load(str(incumbent_model_path))
        inc_pred = incumbent.predict(X_val[FEATURE_NAMES])
        incumbent_metrics = _eval_regression(y_val, inc_pred)
        promoted = (
            candidate_metrics["mae_inr"] < incumbent_metrics["mae_inr"]
            and candidate_metrics["within_25pct_accuracy"] >= incumbent_metrics["within_25pct_accuracy"]
        )

    candidate_out_path = Path(candidate_out_path)
    if promoted:
        candidate_out_path.parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(candidate, str(candidate_out_path))

    return {
        "promoted": promoted,
        "train_rows": int(len(X_train)),
        "holdout_rows": int(len(X_val)),
        "incumbent_model": str(incumbent_model_path),
        "candidate_path": str(candidate_out_path) if promoted else None,
        "incumbent_metrics": incumbent_metrics,
        "candidate_metrics": candidate_metrics,
    }


def _evaluate_probe_rejected(path: Path) -> Dict[str, Any]:
    integrity = precheck_batch_integrity([str(path)])
    if not integrity["passed"]:
        return {"rejected": True, "stage": "integrity_precheck", "reasons": integrity["reason_codes"]}
    vf = extract_vision_features([str(path)])
    per_img = (vf.get("per_image") or [{}])[0]
    gk = evaluate_single_image(
        str(path),
        retail_detections=per_img.get("detections"),
        retail_shelf_density=per_img.get("shelf_density"),
    )
    return {
        "rejected": not bool(gk["passed"]),
        "stage": "siglip_coco_vision_gatekeeper",
        "reasons": gk.get("reasons", []),
    }


def run_gatekeeper_benchmark() -> Dict[str, Any]:
    """Benchmark Stage-1 non-store rejection across synthetic corrupt/blank/screenshot probes and real assets."""
    probes: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)

        blank_white = tmp_dir / "blank_white.jpg"
        Image.new("RGB", (640, 480), color=(255, 255, 255)).save(blank_white, format="JPEG")
        probes.append({"name": "blank_white", "path": blank_white, "expected_reject": True})

        corrupt = tmp_dir / "corrupt.jpg"
        corrupt.write_bytes(b"not-a-valid-jpeg-stream")
        probes.append({"name": "corrupt_bytes", "path": corrupt, "expected_reject": True})

        wide_banner = tmp_dir / "wide_screenshot.jpg"
        rng = np.random.default_rng(7)
        Image.fromarray(rng.integers(20, 220, size=(120, 960, 3), dtype=np.uint8)).save(wide_banner, format="JPEG")
        probes.append({"name": "extreme_aspect_screenshot", "path": wide_banner, "expected_reject": True})

        noise_flat = tmp_dir / "random_noise.jpg"
        Image.fromarray(rng.integers(40, 200, size=(480, 640, 3), dtype=np.uint8)).save(noise_flat, format="JPEG")
        probes.append({"name": "random_noise_non_store", "path": noise_flat, "expected_reject": True})

        try:
            import ultralytics

            assets = Path(ultralytics.__file__).parent / "assets"
            for asset_name in ("bus.jpg", "zidane.jpg"):
                p = assets / asset_name
                if p.exists():
                    probes.append({"name": f"real_non_store_{asset_name}", "path": p, "expected_reject": True})
        except Exception:
            pass

        results: List[Dict[str, Any]] = []
        correct_rejects = 0
        expected_rejects = 0
        for item in probes:
            verdict = _evaluate_probe_rejected(item["path"])
            if item["expected_reject"]:
                expected_rejects += 1
                if verdict["rejected"]:
                    correct_rejects += 1
            results.append({"probe": item["name"], **verdict})

    rate = round(correct_rejects / expected_rejects, 4) if expected_rejects else 0.0
    return {
        "total_non_store_probes": expected_rejects,
        "rejected_count": correct_rejects,
        "non_store_rejection_rate": rate,
        "per_probe": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="KiranaFlow Phase 6 calibration, dataset & retraining CLI")
    parser.add_argument("--dataset-dir", type=Path, help="Prepare/validate YOLO multi-class dataset directory")
    parser.add_argument("--export-db-outcomes", action="store_true", help="Read live DB outcomes for retraining")
    parser.add_argument("--train-csv", type=Path, help="Train from an offline outcome CSV with 14 features")
    parser.add_argument(
        "--incumbent-pkl",
        type=Path,
        default=BACKEND_DIR / "models" / "kirana_model.pkl",
        help="Path to current production XGBoost model",
    )
    parser.add_argument(
        "--candidate-out",
        type=Path,
        default=BACKEND_DIR / "models" / "kirana_model_candidate.pkl",
        help="Output path if shadow evaluation promotes candidate",
    )
    parser.add_argument("--benchmark-gatekeeper", action="store_true", help="Run Stage-1 non-store rejection benchmark")
    parser.add_argument("--report-out", type=Path, help="Optional JSON path to save run report")
    args = parser.parse_args()

    report: Dict[str, Any] = {}
    if args.dataset_dir is not None:
        report["dataset_manifest"] = build_yolo_dataset_manifest(args.dataset_dir)
    if args.export_db_outcomes:
        df = export_outcomes_training_dataframe()
        report["retraining"] = train_and_shadow_evaluate(df, args.incumbent_pkl, args.candidate_out)
    elif args.train_csv is not None:
        df = pd.read_csv(args.train_csv)
        report["retraining"] = train_and_shadow_evaluate(df, args.incumbent_pkl, args.candidate_out)
    if args.benchmark_gatekeeper:
        report["gatekeeper_benchmark"] = run_gatekeeper_benchmark()

    if not report:
        parser.print_help()
        return 1

    rendered = json.dumps(report, indent=2)
    print(rendered)
    if args.report_out is not None:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(rendered, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
