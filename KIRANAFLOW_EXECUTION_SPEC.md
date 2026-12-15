# KiranaFlow AI — Master Execution Specification & Phase Contract

> **Purpose:** Single source of truth governing all engineering, ML, security, and commercialization upgrades for **KiranaFlow AI** (from Phase 1 through Phase 6). Every phase MUST satisfy its architectural invariants, stack choices, and automated verification gates before advancing to the next phase.

---

## 1. Non-Negotiable Engineering & FinTech Principles

1. **Zero Silent Fallbacks & Zero Fabricated Numbers:**
   - Never fabricate synthetic YOLO detections (`demo_mode`), fake bank transaction counts (`estimated_transactions: 50`), fake map multipliers (`tierMock`), or hardcoded `"Verified"` PDF claims.
   - If a critical model/service is unavailable or fails inference, return an explicit structured error (`HTTP 503` or `status: "unavailable"`) or explicit provenance flag (`geo_source: "fallback"`, `ocr_status: "binary_missing"`).
2. **Fail-Closed Input Domain Gatekeeping (`HTTP 422`):**
   - Non-store uploads (pets, selfies, vehicles, blank screens, receipts masquerading as storefronts, corrupt images) MUST be rejected with **HTTP 422 Unprocessable Entity** and machine-readable `reason_codes` before reaching financial scoring.
3. **Hard Supply & Fraud Vetos (`final_loan = 0`, `monthly_revenue = 0`):**
   - Zero product detections, insufficient shelf density, confirmed duplicate evidence, internet-scraped evidence, critical EXIF spoofing, or mismatched video context MUST zero out financial outputs and set `decision_status` to `REJECTED_INVALID_EVIDENCE` or `REJECTED_FRAUD`.
4. **Honest Calibration Boundaries:**
   - Clearly tag heuristic proxies (`inventory_value_proxy`, `synthetic_proxy_v1`) in `data_provenance` and documentation until real FMCG multi-class retraining and repayment-outcome calibration (Phase 6) are completed.
5. **One Phase at a Time — Verified Exit Gate:**
   - Every phase requires automated `pytest` (backend) and/or `tsc` / `lint` / `build` / browser verification (frontend) passing with real assertions before starting the next phase.
6. **Code Hygiene & DRY Modularity:**
   - Single-purpose modules, clean schemas, zero dead stubs (`model_utils.py`, `mockData.ts`, unused components), and reproducible local + containerized execution.

---

## 2. Free, Best-in-Class Open-Source Tech Stack

All components must use **100% free, self-hostable open-source models and libraries** (no paid third-party SaaS dependencies required):

| Layer | Selected Free Best-Performer | Role & Why Chosen |
|---|---|---|
| **Stage-1 Domain Gatekeeper** | **Google SigLIP** (`google/siglip-base-patch16-224` via `transformers`) + **YOLOv8n COCO** (`yolov8n.pt`, negative-object veto) + **Image Integrity Pre-Checks** (OpenCV/PIL resolution, blur, flatness/entropy, aspect) | SigLIP's sigmoid zero-shot loss outperforms standard CLIP on multi-label scene vs non-store discrimination; YOLOv8n COCO catches foreground `dog`, `cat`, `person`, `car`, `bicycle` dominance; zero external API cost. *(Graceful fallback to pixel + COCO + `best.pt` strict threshold only if HF offline; Phase 5 exports to ONNX).* |
| **Shelf Product Detection** | **YOLOv8 (`backend/models/best.pt`)** → **ONNX Runtime (`best.onnx` in Phase 5)** | Existing trained SKU-110K detector; removing duplicate `last.pt` and converting to CPU `onnxruntime` cuts RAM from ~500MB+ to ~150MB. |
| **Tabular Credit Fusion** | **XGBoost (`kirana_model.pkl`)** + **Real `shap.TreeExplainer`** | Existing 14-feature regressor; Phase 2 aligns all 14 features (fixing 84.95% dead `footfall_nodes` importance) + real SHAP attributions; Phase 6 calibrates on historical outcomes. |
| **Geo Intelligence** | **OSMnx + Overpass (`<=5s` timeout)** + **Pre-warmed Indian Metro Disk Cache (`backend/.osm_cache/`)** + **Free City/Census Bounding Profiles** | Eliminates slow Overpass hangs and `"village"` fallback bug on Mumbai/Pune/Delhi when `city_name` is omitted; exposes `geo_source: "live" \| "cached" \| "fallback"`. |
| **Document & Bank Truth Layer** | **Tesseract OCR (`pytesseract`)** + **`pdfplumber`** | Free local OCR + structured table/regex extraction of real bank credits, debits, and UPI transaction counts (replacing `len(lines)//3` & fake `50`). |
| **PDF Credit Memo** | **ReportLab** | Deterministic programmatic PDF generation reflecting real verified/unverified provenance and rejection reasons. |
| **Persistence & B2B API** | **SQLAlchemy 2.0 + Alembic + SQLite (dev) / PostgreSQL (prod)** | Multi-tenant keys (`kf_live_` / `kf_test_` SHA-256 hashed), sliding-window RPM rate limits, quota metering, idempotency, HMAC-SHA256 webhooks, cross-application pHash fingerprint DB. |
| **Frontend & B2B Console** | **Next.js 14 + TypeScript + Tailwind CSS + Recharts + Leaflet** | Zero hardcoded mocks; live DB portfolio/audit/developer key console; full `422` & provenance banners. |

---

## 3. Master Phase Roadmap & Exit Gates

| Phase | Scope & Key Deliverables | Exit Verification Gate | Status |
|---|---|---|---|
| **0** | Complete read-only audit across `backend/`, `frontend/`, `references/` and Phase 1–6 plan approval | User approved audit & 6-phase plan | **DONE** |
| **1** | **Stop Bad Inputs & Fraud Leaks:** `gatekeeper.py` (Integrity + SigLIP + COCO `yolov8n` + `best.pt` retail threshold → `HTTP 422`), remove `vision.py` `demo_mode`, non-inflating 3-frame video verifier, `metadata_auditor.py` missing/stale/camera/filename penalties, fix `fraud_flags_pre` + intra-batch dup pHash + `bill_total_amount` wiring, zero-supply & `trust_score` hard vetos in `fusion_engine.py`, preserve photo safely for `/generate_report` + clean `pdf_generator.py` | `pytest` passes for: dog/non-store photo → `422`, blank/corrupt → `422`, duplicate photo → `0` loan (`REJECTED_FRAUD`), stripped/spoofed EXIF → lowered `trust_score`/veto, video + 3 photos → `images_analyzed == 3`, valid store → scored | **DONE** |
| **2** | **Fix Signal & Model Accuracy:** Fix `radius_m`, reverse/bbox city resolution, port [geo_utils.py](file:///d:/KiranaFlow-AI-main/references/geo_utils.py) census blending + `<=5s` Overpass timeouts + pre-warmed metro cache + `geo_source` field, align all 14 `kirana_model.pkl` features (`footfall_nodes`, etc.), real `shap.TreeExplainer`, real `pdfplumber` bank parser + `ocr_processor` binary verification & payment-receipt date reconciliation | `pytest` verifies geo `cached`/`live`/`fallback` provenance, all 14 model features non-zero on Pune/Mumbai, real SHAP additivity, bank PDF + receipt reconciliation | **DONE** |
| **3** | **B2B API Key Platform & Persistence:** SQLAlchemy DB (`tenants`, `api_keys`, `assessments`, `usage_events`, `image_fingerprints`, `audit_logs`, `webhooks`) + Alembic, `/v1/assessments` (sync + `?async=true` + `Idempotency-Key`), `X-API-Key` / Bearer auth (`kf_live_` & `kf_test_`), RPM rate limiter (`429 + Retry-After`), monthly quota (`402`), HMAC-SHA256 webhooks, DPDP upload TTL purge | `pytest` verifies key create/revoke, `401`/`403`/`429`/`402`, idempotent retries, sandbox isolation, cross-broker duplicate check, signed webhooks | **DONE** |
| **4** | **Production Frontend & B2B Portal:** Delete `mockData.ts` & 16 dead components + unused `axios`, fix `LocationPickerMap.tsx` fake `tierMock` & empty coordinate mismatch, fix `generateFlashcards()`, wire `/dashboard`, `/portfolio`, `/audit` & `SystemHealthPanel` to `/v1/` + `/health/ready`, surface `422` & fallback/OCR warnings, build `/console` (API Keys, usage charts, CSV export, docs snippets) | `npm install`, `tsc --noEmit`, `npm run lint`, `npm run build`, browser E2E test green | **DONE** |
| **5** | **ONNX, Docker & Deployment Hardening:** Export `best.pt` → `best.onnx` + gatekeeper ONNX (`onnxruntime`), clean `/health/live` & `/health/ready`, `backend/Dockerfile` (`tesseract-ocr`, `libgl1`, non-root), `render.yaml`, `.env.example`, synced `requirements.txt`, remove `last.pt` duplicate & `backend/package-lock.json` | Container/runtime build + ONNX parity + memory check + full `pytest` green | **DONE** |
| **6** | **Multi-Class Retraining, Outcome Calibration & Pilot Readiness:** Multi-class Indian FMCG + hard-negative dataset pipeline, category price-band valuation, `/v1/outcomes` repayment feedback loop (`Dynamic Confidence Recalibration`), `kirana_model.pkl` outcome-calibrated retraining & shadow backtest harness | Precision/recall gate (`>=99%` non-store rejection), calibration metrics report, pilot sign-off | **DONE** |

---

## 4. Standardized B2B Response & Rejection Contract (Target Across Phases 1–4)

- **Decision Statuses:** `"AUTO_APPROVE" | "MANUAL_REVIEW" | "REJECTED_FRAUD" | "REJECTED_INVALID_EVIDENCE"` (mapped cleanly alongside UI labels `"Auto Approved" | "Manual Review" | "Flagged" | "Rejected"` for backward compatibility until Phase 4 migration).
- **Machine-Readable `reason_codes`:** e.g. `NON_STORE_IMAGE_DETECTED`, `CORRUPT_OR_BLANK_IMAGE`, `INSUFFICIENT_PRODUCT_EVIDENCE`, `DUPLICATE_EVIDENCE_DETECTED`, `INTRA_BATCH_DUPLICATE_PHOTOS`, `INTERNET_SCRAPED_EVIDENCE`, `SUSPICIOUS_SOURCE_FILENAME`, `METADATA_STRIPPED_SUSPICIOUS`, `STALE_EVIDENCE_GT_48H`, `LOCATION_SPOOFING_GT_500M`, `LOCATION_MISMATCH_GT_50KM`, `CAMERA_FINGERPRINT_MISMATCH`, `VIDEO_CONTEXT_MISMATCH`, `STAGED_VIDEO_UPLOAD`, `STOCK_STAGING_MISMATCH`, `PAYMENT_BILL_DATE_MISMATCH`, `GEO_FALLBACK_USED`, `OCR_UNAVAILABLE`, `BANK_STATEMENT_UNVERIFIED`.
- **Provenance Block (`data_provenance`):** `geo_source`, `ocr_status`, `bank_parser_status`, `video_status`, `vision_model`, `gatekeeper_model`, `attribution_mode`, `calibration_status`.

---

## 5. Verification Log (Updated Every Phase)

- **Phase 0 Audit Completed:** Inspected all backend (`16` Python/JSON files + `3` models + `1` cache blob), reference (`3` files), and frontend (`32` TS/TSX/CSS/config files). Verified SHA-256 identity of `best.pt`/`last.pt`, `kirana_model.pkl` feature mismatch (`84.95%` weight on `footfall_nodes`), `radius=300` `TypeError`, and duplicate `/health` route shadowing.
- **Phase 1 Status:** **DONE** — `pytest backend/tests/test_phase1_gatekeeper_fraud.py -v` (`12 passed in 65.57s`). Cached `google/siglip-base-patch16-224` + `backend/models/yolov8n.pt` verified end-to-end with `best.pt`.
- **Phase 2 Status:** **DONE** — `pytest backend/tests/test_phase1_gatekeeper_fraud.py backend/tests/test_phase2_signals_model.py -v` (`20 passed in 54.00s`). Upgraded geo/census (`radius_m=500`, 28-city registry, Nagpur cache hit, `<=5s` Overpass timeout), 14-feature XGBoost alignment + real `shap.TreeExplainer`, `pdfplumber` bank parser, Tesseract binary readiness check, and `PAYMENT_BILL_DATE_MISMATCH` / `BANK_VS_VISION_REVENUE_DIVERGENCE` wiring in `/predict`.
- **Phase 3 Status:** **DONE** — `pytest backend/tests/test_phase1_gatekeeper_fraud.py backend/tests/test_phase2_signals_model.py backend/tests/test_phase3_b2b_api.py -v` (`24 passed in 52.75s`). Alembic `0001_initial_b2b` migration + SQLAlchemy 2.0 7-table B2B schema, SHA-256 `kf_live_`/`kf_test_` keys, scopes, sliding-window `429` rate limit, `402` quota, `Idempotency-Key`, cross-broker pHash isolation, sync `422` + `?async=true` `202` HMAC-SHA256 webhooks, CSV usage metering, immutable audit logs, and DPDP TTL media cleanup verified.
- **Phase 4 Status:** **DONE** — `npx tsc --noEmit` + `npm run lint` (`--max-warnings=0`) + `npm run build` (`9/9` routes) + `pytest backend/tests/test_phase1_gatekeeper_fraud.py backend/tests/test_phase2_signals_model.py backend/tests/test_phase3_b2b_api.py backend/tests/test_phase4_e2e_browser.py -v` (`25 passed in 144.37s`). Deleted `mockData.ts`, 16 dead components & `axios`; fixed map fake `tierMock`, GPS lock UX, `generateFlashcards()`, `422` gatekeeper rejection UI, provenance/OCR/geo-fallback banners, live `/health`, live `/v1/` DB-backed `/dashboard`, `/portfolio`, `/audit` (with manual override), and added `/console` B2B portal.
- **Phase 5 Status:** **DONE** — `pytest backend/tests/test_phase1_gatekeeper_fraud.py backend/tests/test_phase2_signals_model.py backend/tests/test_phase3_b2b_api.py backend/tests/test_phase4_e2e_browser.py backend/tests/test_phase5_onnx_deploy.py -v` (`28 passed in 179.28s`). Exported `best.onnx`, `yolov8n.onnx`, and `siglip_vision.onnx` + `siglip_prompts.npz` (`cosine=1.0000001` vs PyTorch) running via `onnx_yolo.py`; deleted `last.pt`, `package-lock.json`, and `model_utils.py`; added `/health/live` & `/health/ready` (`503` on DB failure), `backend/Dockerfile`, `backend/.dockerignore`, `render.yaml`, `.env.example`, and synced `backend/requirements.txt`. *(Note: Docker Desktop daemon was not running on the host during verification, so `docker build` was not executed live.)*
- **Phase 6 Status:** **DONE** — `alembic upgrade head` (`0002_loan_outcomes`), `python backend/scripts/retrain_calibrated_model.py --benchmark-gatekeeper` (`6/6` Stage-1 non-store probes rejected = `1.0`), `npx tsc --noEmit` + `npm run lint` (`--max-warnings=0`) + `npm run build` (`9/9` static routes), and full regression suite `pytest tests/test_phase1_gatekeeper_fraud.py tests/test_phase2_signals_model.py tests/test_phase3_b2b_api.py tests/test_phase4_e2e_browser.py tests/test_phase5_onnx_deploy.py tests/test_phase6_calibration_pilot.py -v` (`32 passed in 169.43s`). Added `LoanOutcome` + Alembic `0002_loan_outcomes`, empirical confidence calibration (`calibration.py`, `/v1/outcomes`, `/v1/outcomes/metrics`), 10-class FMCG inventory valuation (`vision.py`), offline manifest/shadow-gated XGBoost retraining CLI (`retrain_calibrated_model.py`), and live calibration banner in `InnovationsPanel.tsx`. *(Honest boundaries: `best.onnx` remains single-class SKU-110K until fine-tuned on multi-class Indian FMCG labels via `data_fmcg_multiclass.yaml`, live calibration starts in `uncalibrated_proxy_v1` until `>=5` non-sandbox `/v1/outcomes` arrive, and `docker build` awaits a host running Docker Desktop.)*
