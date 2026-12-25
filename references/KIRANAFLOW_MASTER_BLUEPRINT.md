# KiranaFlow AI — Master Audit, Hardening & B2B API Commercialization Guide

Use this document inside the extracted **`KiranaFlow-AI`** repository (`AB-1817/KiranaFlow-AI`) together with your reference modules from **`kirana_proto`** (`geo_utils.py`, `app.py`, `fraud_engine.py`, `ocr_processor.py`).

> **Core Rule for the AI Coding Agent:**  
> **DO NOT edit code immediately.** First run a complete read-only inspection across the entire codebase, verify every real vs. fake/stubbed component, research compatibility constraints, and present a locked phase-by-phase plan for approval. Only after approval should you implement **one phase at a time**, verifying tests and runtime behavior at the end of each step before moving forward.

---

## 1. Copy-Pasteable Master Prompt (Start a Fresh Chat With This)

Copy everything inside the prompt block below when starting a new session inside the extracted `KiranaFlow-AI` folder:

```text
You are acting as a Principal AI Systems Architect, FinTech Underwriting Engineer, and Full-Stack Tech Lead upgrading KiranaFlow AI into a production-grade, commercially sellable B2B API product for Brokers, DSAs, and NBFC Lenders.

Before writing or modifying ANY code, follow this strict protocol:

### STEP 1: Complete Read-Only Codebase Audit & Verification (NO EDITS YET)
Inspect every file across `backend/` and `frontend/` (and inspect any reference files I provide from `kirana_proto`) and produce an honest, line-cited verification report covering:
1. **What actually works end-to-end today** (verified from code, not README claims).
2. **Everything that is fake, hardcoded, mocked, bypassed, or dead code** — check explicitly for:
   - `backend/vision.py`: `demo_mode` synthetic fallback counts, lack of a Store vs. Non-Store Stage-1 Domain Gatekeeper (dogs/selfies/random objects), unused `class_ids`, single-class `best.pt` (`product`), identical `best.pt` / `last.pt` weights, flat ₹120/detection heuristic.
   - `backend/fusion_engine.py` + `backend/models/kirana_model.pkl`: missing zero-supply floor (`detections == 0` / low SDI still predicting positive revenue/loan), and inspect `kirana_model.pkl` `feature_names_in_` vs. `geoutils.py` output keys (verify whether geo features default to `0.0`).
   - `backend/api.py`: `trust_score=1.0` hardcoding, `_get_geo_data` `radius=300` vs `radius_m=300` mismatch causing silent fallback, video frames appended into `image_paths` inflating SKU totals, unused `fraud_flags_pre` duplicate bug, placeholder `_process_bank_statement()`, heuristic `_build_shap_contributions()`, duplicate `/health` route & misleading readiness flags.
   - `backend/geoutils.py` & `osm_cache.py`: Overpass timeout duration, lack of pre-warmed city caches, dropping `osm_mode_used` (`live`/`cache`/`fallback`) from `GeoFeatures` API schema.
   - `backend/fraudengine.py` & `metadata_auditor.py`: missing EXIF returning `confidence=1.0` without penalty, README claiming "10 checks" (`store_identity_mismatch`, `fake_depth_destillation`, etc.) vs. what actually exists in code, unported checks from `kirana_proto/app.py` (`INTERNET_SCRAPED_EVIDENCE`, `STALE_EVIDENCE`, `SUSPICIOUS_SOURCE`, payment-receipt date reconciliation, video frame consistency).
   - `backend/requirements.txt` & model/runtime dependencies: missing `xgboost` / `opencv-python` / `shap` if required, heavy PyTorch+Ultralytics RAM vs. ONNX Runtime, missing `Dockerfile` / `tesseract-ocr` binary setup.
   - `frontend/`: inspect `lib/mockData.ts`, `lib/store.ts`, `lib/api.ts`, `LocationPickerMap.tsx`, `SystemHealthPanel.tsx`, `FraudFlashcardModal.tsx`, `/underwrite`, `/dashboard`, `/portfolio`, `/audit` for mock data, static Pune map vs. empty coords, un-surfaced HTTP 422 / geo-fallback alerts.
3. **Architecture & Business Gaps for Commercial B2B API Monetization** (selling API keys to Brokers, DSAs & NBFC Lenders).

### STEP 2: Deep Research & Phased Master Plan (Wait for My Approval)
After presenting the audit report, research and propose a concrete, step-by-step migration & implementation plan across **Phases 1 to 6** (listed below), specifying exact files, schemas, edge cases, and acceptance tests for each step. **Stop and ask for my approval before implementing Phase 1.**

### STEP 3: Execute One Phase at a Time — Verify Every Fix
Once I approve the plan:
- Implement only the current phase cleanly with modular, DRY code.
- Write and run automated verification tests (`pytest` for backend endpoints/edge cases, schema checks, build/typecheck/lint for frontend, actual sample image tests including a dog/non-store photo, missing EXIF image, duplicate photo, and valid kirana store photo).
- Report exact command outputs and test results before moving to the next phase.
- Never silently swallow errors or fabricate fallback financial numbers when evidence is invalid or missing.
```

---

## 2. Known Findings to Verify First (Pre-Audit Checklist)

When inspecting the extracted `AB-1817/KiranaFlow-AI` codebase, verify every item below against actual source files before changing anything:

### A. Vision & Anti-Hallucination Gaps
- **`backend/vision.py` fake fallback (`demo_mode`):** When YOLO is missing or fails, `_run_inference_on_image` fabricates `20+` detections and `0.20–0.22` `shelf_density`. Delete fabricated scores completely—failed or unavailable inference must return an explicit failure/abstain state.
- **No Input Domain Gatekeeper:** `best.pt` is trained on SKU-110K with a single class (`product`). Passing a photo of a dog, selfie, car, or blank receipt produces either `0` detections or false textures, and still enters `fusion_engine.py`. Add a Stage-1 Gatekeeper (zero-shot CLIP/MobileCLIP or COCO `yolov8n` negative class filter + minimum valid retail object count & shelf density check) returning **HTTP 422 Unprocessable Entity** with structured reason codes before underwriting runs.
- **Identical `best.pt` and `last.pt`:** Check SHA-256 hashes; if identical, remove redundant dual inference or replace with distinct model roles.
- **Flat ₹120/unit Inventory Proxy:** Document clearly that `total_detections * 120` is a heuristic proxy—not calibrated SKU valuation. Add optional category-mix/price-band calibration hooks and never present uncalibrated counts as audited stock value.

### B. Fusion Engine & Model Integrity Gaps
- **`kirana_model.pkl` Feature Mismatch:** Inspect `model.feature_names_in_` inside `kirana_model.pkl`! In the baseline repo, the XGBoost model expects `footfall_nodes`, `comp_density`, `road_width`, `dist_to_bank`, `res_density`, `comm_prox`, `area_affluence`, while `geoutils.py` produces `node_density`, `competition_density`, `poi_count`, `demand_anchor_count`, `population_density`, `household_density`, `income_proxy`—causing **all 7 geo columns to evaluate to `0.0`**. Either rebuild/align feature mapping honestly or retrain on verified schemas.
- **No Zero-Supply Cutoff (`backend/fusion_engine.py`):** Even with `0` detections and `0.0` shelf density, the XGBoost model (trained on targets clipped to `50,000–1,500,000`) predicts positive baseline revenue and a loan band. Add a hard multiplicative gate: if `valid_store_verified == False` or `SKU_count == 0` or `SDI < min_threshold`, force `revenue = 0`, `loan_amount = 0`, `decision_status = "REJECTED_INVALID_EVIDENCE"`.
- **Fake SHAP Explanations (`backend/api.py` `_build_shap_contributions`):** Replace hardcoded arithmetic weights with actual `shap.TreeExplainer` values derived from the real model input vector (or mark explicitly as heuristic attribution if running rule-based fallback).
- **`trust_score` Bypassed (`backend/api.py` `_derive_financials`):** Passing `trust_score=1.0` lets fraud flags appear in output without lowering or blocking the loan recommendation. Wire actual security/fraud trust into `final_loan` AND enforce hard rejection gates.

### C. Geo, Video, OCR & Bank Parsing Gaps
- **`radius=300` Bug (`backend/api.py` `_get_geo_data`):** Calling `build_geo_feature_bundle(..., radius=300)` raises `TypeError` (`geoutils.py` expects `radius_m=300`), silently hitting `METRO_BOXES` bounding-box fallback. Upgrade `geoutils.py` using your newer `kirana_proto/geo_utils.py` (`PopulationDatasetManager`, density blending, `osm_mode_used`), enforce strict Overpass timeouts (`<= 5s`), pre-warm Indian city caches, and expose `geo_source` (`"live" | "cached" | "fallback"`) in the API response.
- **Video Inflation (`backend/api.py` `predict`):** Appending video keyframes to `image_paths` inflates SKU detection sums. Sample up to 3 keyframes strictly for temporal/store consistency + aspect-ratio verification + gatekeeper validation (port logic from `kirana_proto/app.py`), without inflating product counts.
- **Fake/Stubbed Bank Statement Parser (`backend/api.py` `_process_bank_statement`):** Inspect what it actually extracts! On failure it returns hardcoded `{"pages": 1, "estimated_transactions": 50, "text_length": 0, "parsed": False}`, and on success it only counts lines (`len(text.split("\n")) // 3`). Either implement real transaction/UPI credit/debit extraction (`pdfplumber` + structured regex/table parser) or clearly mark bank parsing as `"status": "partial_line_count_only"` until calibrated.
- **OCR Truth Layer (`backend/ocr_processor.py`):** Port payment-receipt vs. supplier-bill date reconciliation from `kirana_proto/app.py` and handle missing `tesseract` binary explicitly via status flags rather than silent `None`.

### D. Fraud Detection Hard Gates
- **Missing EXIF Penalty (`backend/metadata_auditor.py`):** Returning `confidence=1.0` when EXIF is stripped allows WhatsApp/web screenshots to pass cleanly. Pair missing EXIF with resolution/aspect/filename/source heuristics and camera-fingerprint consistency across the 3–5 store photos to prevent score dilution.
- **Duplicate Hash Bug (`backend/api.py` line 778):** Fix the unused `fraud_flags_pre` variable, reject or quarantine duplicate evidence cleanly, and store perceptual hashes in a database instead of a single unindexed JSON file.
- **README vs. Reality Check:** Compare the 10-check table in `README.md` against `backend/fraudengine.py`. Implement every real, deterministic check you advertise (pHash duplicate check, EXIF GPS match, EXIF timestamp freshness, intra-batch camera/device consistency, visual similarity across uploaded shop photos to ensure same storefront, resolution/screenshot heuristics, stock-vs-bill staging check, video-vs-photo class/aspect check, geo-vs-inventory plausibility check), and remove unimplemented buzzword names (`fake_depth_destillation`, etc.) unless genuinely implemented.

### E. Frontend Audit (`frontend/`)
- Check `frontend/lib/mockData.ts`, `frontend/lib/store.ts`, `frontend/app/portfolio/page.tsx`, `frontend/app/audit/page.tsx`, `frontend/components/SystemHealthPanel.tsx`, and `frontend/components/LocationPickerMap.tsx`.
- Remove hardcoded mock records from production lender views; surface real HTTP `422` gatekeeper rejections, `geo_source === "fallback"` warnings, OCR unavailability banners, and explicit Pune map vs. user-selected pin state.

---

## 3. Turning KiranaFlow AI into a Sellable B2B API Platform (Brokers, DSAs & Lenders)

To sell API keys commercially to **loan brokers, DSAs (Direct Selling Agents), fintechs, and NBFC lenders**, the codebase needs an enterprise API layer wrapped cleanly around the fixed underwriting engine:

### 1. Target B2B API Product Design (`/v1/...`)
- **Versioned REST Endpoints:**
  - `POST /v1/assessments` — Synchronous or async (`?async=true` returning `job_id` + webhook delivery) assessment returning standardized JSON.
  - `GET /v1/assessments/{assessment_id}` — Fetch status, evidence audit, decision, reason codes, and SHAP breakdown.
  - `GET /v1/assessments/{assessment_id}/report.pdf` — Download lender-ready PDF credit memo.
  - `POST /v1/webhooks` & `GET /v1/usage` — Tenant webhook registration and metered usage tracking.
- **Standardized Lender Response Contract:**
  - `assessment_id` (`kf_asm_...`), `request_id`, `idempotency_key`
  - `decision_status`: `"AUTO_APPROVE" | "MANUAL_REVIEW" | "REJECTED_FRAUD" | "REJECTED_INVALID_EVIDENCE"`
  - `reason_codes`: machine-readable list (e.g., `["NON_STORE_IMAGE_DETECTED", "EXIF_GPS_MISMATCH_GT_500M"]`)
  - `confidence_band`, `trust_score`, `data_provenance` (`geo_source`, `ocr_status`, `video_status`, `model_version`, `calibration_status`)
  - Financial outputs (`estimated_revenue_band`, `net_income_band`, `ccc_days`, `recommended_loan_band`) **gated strictly to `0` / `INELIGIBLE` when checks fail**

### 2. Multi-Tenant Database Schema (SQLite for Dev → PostgreSQL for Production)
Replace ephemeral memory (`store.ts`) and flat files (`seen_hashes.json`) with SQLAlchemy/SQLModel + Alembic migrations:
- `tenants`: `id`, `name`, `business_type` (`broker | dsa | nbfc | fintech`), `plan_tier`, `monthly_quota`, `status`, `created_at`
- `api_keys`: `id`, `tenant_id`, `key_prefix` (`kf_live_xxxx` / `kf_test_xxxx`), `key_hash` (SHA-256/HMAC — **never store plaintext keys**), `scopes` (`assessments:write`, `assessments:read`, `reports:read`, `admin`), `rate_limit_rpm`, `is_active`, `expires_at`, `last_used_at`
- `assessments`: `id`, `tenant_id`, `api_key_id`, `external_ref_id` (lender's loan application ID), `idempotency_key`, `decision_status`, `trust_score`, `payload_json`, `model_version`, `created_at`
- `usage_events`: `id`, `tenant_id`, `api_key_id`, `endpoint`, `assessment_id`, `status_code`, `billable_units`, `latency_ms`, `created_at`
- `image_fingerprints`: `id`, `tenant_id`, `assessment_id`, `phash`, `sha256`, `created_at` (for cross-application duplicate fraud checks across broker submissions!)
- `audit_logs`: immutable append-only log of API calls, key changes, manual overrides, and webhook deliveries
- `webhooks`: `id`, `tenant_id`, `url`, `secret_hash`, `events`, `is_active`

### 3. API Security, Billing & Commercial Controls
- **Authentication Middleware:** Require `X-API-Key` (or `Authorization: Bearer kf_live_...`), verify hashed key, enforce key scopes, support Sandbox keys (`kf_test_...` that skip billing / don't pollute live fraud hash DB).
- **Rate Limiting & Quota Guard:** Sliding-window rate limit per API key (`429 Too Many Requests` + `Retry-After` header) + monthly quota metering (`402/429` when quota exhausted).
- **Idempotency:** Support `Idempotency-Key` header so broker/lender retry logic never double-charges or duplicates an assessment.
- **Webhook Signing:** Sign webhook payloads (`X-KiranaFlow-Signature` HMAC-SHA256) so lender LOS (Loan Origination System) backends can verify authenticity.
- **DPDP Act / PII Compliance:** Avoid leaking uploaded store photos publicly; add automated TTL cleanup for raw media uploads (retaining only assessment JSON + hashes unless retention opt-in is configured), and document calibration boundaries clearly so lenders treat scores as decision-support until validated against repayment outcomes.

### 4. Developer & Broker/Lender Portal (Frontend Upgrade)
Add clean pages/panels alongside the Underwriting & Portfolio tools:
- **API Keys & Usage Console:** Create/revoke API keys (display secret once on creation), view live call volume, latency, error rates, remaining monthly quota, and export CSV usage logs for invoicing.
- **Interactive Underwriting + Live Portfolio/Audit Logs:** Backed by the real database (`GET /v1/assessments`), replacing `mockData.ts`.
- **Developer Quickstart Docs:** Copyable `curl`, Python, and Node.js snippets pointed at `/docs` (OpenAPI 3.1).

---

## 4. Ordered Implementation Roadmap (Execute & Verify Phase by Phase)

| Phase | Goal | Key Deliverables | Exit Verification Gate |
|---|---|---|---|
| **0** | **Full Audit & Plan Sign-off** | Verified inventory of working vs. fake/stubbed/broken code across backend & frontend | User approves findings & roadmap |
| **1** | **Stop Bad Inputs & Fraud Leaks** | Stage-1 Store Gatekeeper (`422`), delete `demo_mode`, zero-supply cutoff in `fusion_engine.py`, non-inflating 3-frame video audit, EXIF/source/duplicate hard vetos, wire `trust_score` | Automated `pytest` suite proves dog photo → `422`, duplicate/spoofed photo → `0` loan, valid kirana photo → scored |
| **2** | **Fix Signal & Model Accuracy** | Fix `radius_m`, port census-blending `geo_utils.py`, strict Overpass timeouts + pre-warmed cache, align `kirana_model.pkl` 14 features, real SHAP `TreeExplainer`, real receipt/bank parsing flags | Integration tests verify live vs. cached vs. fallback geo provenance + aligned SHAP feature vector |
| **3** | **B2B API Key Platform & Persistence** | SQLAlchemy DB models + migrations, `/v1/` endpoints, `X-API-Key` auth, scopes, rate limiting, metering ledger, idempotency, HMAC webhooks, DPDP upload TTL purge | End-to-end API tests for key creation, revocation, `401`/`403`/`429`, idempotent retries, persistent audit logs |
| **4** | **Production Frontend & B2B Portal** | Remove `mockData.ts`, wire Portfolio/Audit pages to DB, surface `422` & fallback alerts, fix map coordinate defaults, add API Key + Usage/Billing dashboard | `npm run build` + typecheck + Playwright/browser smoke test across full flow |
| **5** | **ONNX, Docker & Deployment Hardening** | Export `best.pt` → `best.onnx` (`onnxruntime`), clean single `/health/live` & `/health/ready`, `Dockerfile` (`tesseract-ocr`, `libgl1`), `.env.example`, updated `requirements.txt` | Clean container build + memory footprint check + full test suite green |

---

## 5. Honest Model Calibration Note (What Requires Data Beyond Code)
Even after all code fixes above are complete, keep two boundaries explicit in documentation and API responses until dataset retraining is done:
1. **SKU Inventory Valuation:** True category-wise rupee valuation requires retraining `best.pt` on multi-class retail datasets (e.g., SKU-110K + Grozi-120 / Indian FMCG packages + 15–20% hard-negative background photos).
2. **Credit / Revenue Calibration:** `kirana_model.pkl` is currently trained on synthetic distributions; before autonomous NBFC disbursal, calibrate against historical store cash-flow and loan repayment outcomes.
