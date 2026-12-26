# KiranaFlow AI

Remote cash-flow underwriting support for kirana (neighbourhood grocery) stores. From 3 to 5 shop photos, a location and optional documents, it produces a suggested loan amount, shows every assumption behind it, and flags evidence that looks wrong. **A credit officer decides every loan.**

> **Status: pilot-stage, unvalidated.** Nothing here has been checked against verified sales or repayment data from real stores. Read the [model card](docs/MODEL_CARD.md) before relying on any figure.

## How an assessment works

1. **Evidence.** 3 to 5 store photos and a location; optionally a bank statement PDF, a supplier bill, a payment receipt and a short video.
2. **Gatekeeper.** Rejects uploads that are not photos of a shop (selfies, documents, screenshots, empty frames, drawings and some photos of screens). It cannot tell whose shop it is.
3. **Fraud checks.** Image metadata, live-capture token, duplicate photos, batch consistency, bank PDF tampering, bill against payment, location mismatch.
4. **Loan sizing.** A formula in [backend/sizing.py](backend/sizing.py):
   - revenue = the lower of *visible stock value × 30 ÷ turnover days* and *monthly bank inflow*
   - net income = revenue × category margin
   - instalment = 40% of net income
   - loan = present value of the instalment (24% a year over 12 months by default), reduced for a slow cash cycle and low trust, capped at Rs 50,000 if the location is unverified
5. **Review.** In pilot mode (default) nothing is auto-approved. An officer can correct assumptions; a decision override needs one operator to propose it and another to approve it.

   **Approving a loan also needs a site visit.** A logged-in officer photographs the shop with the in-app camera on the Site Visit page (`/visit`), using the application's shop reference. An API key or an uploaded file does not count, the officer cannot approve their own visit, and the approver confirms a three-point checklist. Approve the visit's own assessment; the earlier upload stays unapproved.

An XGBoost model (`kirana_model.pkl`) is recorded next to each result for comparison. It does not affect the loan.

Expect figures well below a real shop's: each visible item counts as a flat Rs 120.

## What is in the box

| Part | Technology |
|---|---|
| API and worker | Python 3.11, FastAPI, SQLAlchemy, Alembic |
| Vision | YOLO and SigLIP run on ONNX Runtime |
| Location | OpenStreetMap (OSMnx), with a small shipped cache |
| Frontend | Next.js 15, React 19, TypeScript, Tailwind |
| Data | SQLite locally, PostgreSQL in production; local disk or S3-compatible storage |

```
backend/
  api.py            app setup and the public demo routes
  v1/               multi-tenant API (tenants, keys, assessments, operators, webhooks)
  underwriting/     assessment pipeline
  sizing.py         loan formula
  worker.py         background assessment worker
  models/           model files
  scripts/          model export, detector evaluation, retraining, map cache
  tests/
frontend/app/       underwrite, site visit, field collection, dashboard, portfolio, audit, console
docs/               model card, runbook, load test, data retention, pilot summary
render.yaml         Render deployment (web, worker, database)
```

## Architecture

![KiranaFlow AI architecture: the browser and lender systems call a FastAPI service, which runs the underwriting pipeline, with a worker for queued jobs and PostgreSQL and object storage behind them](docs/architecture.png)

## Run it locally

Needs Python 3.11, Node 22 and Git. Tesseract is optional (bill and receipt OCR).

### Backend

```bash
cd backend
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn api:app --reload --port 8000
```

API reference: http://localhost:8000/docs

The app reads environment variables. To load them from a file, copy `.env.example` to `backend/.env` and add `--env-file .env` to the `uvicorn` command.

### The SigLIP gatekeeper model

`siglip_vision.onnx` (about 370 MB) is too large for Git. Without it, development uses weaker non-store checks, and production refuses to assess. To build it:

```bash
pip install -r requirements-dev.txt
HF_HUB_OFFLINE=0 python scripts/export_onnx_models.py      # PowerShell: $env:HF_HUB_OFFLINE="0"; python scripts/export_onnx_models.py
```

### Frontend

```bash
cd frontend
npm ci
npm run dev
```

Open http://localhost:3000. It talks to `http://localhost:8000`; set `NEXT_PUBLIC_API_URL` to change that.

### First tenant and operator

Open **API Console**, press **Fill Local Dev Token** (the development-only admin token), then create a tenant, mint an API key and create operator accounts. Production has no default token.

## Tests

```bash
cd backend
pip install -r requirements-dev.txt
python -m playwright install chromium
(cd ../frontend && npm ci && npm run build)    # the browser test needs a build and a free port 8000
python -m pytest tests -v
```

```bash
cd frontend
npx tsc --noEmit && npm run lint && npm run build
```

## Measuring accuracy

Field staff record each shop at `/collect` (linked from the API Console): photos, location, consent, and verified monthly sales. About 30% of shops, fixed by their reference, are held out and never used for training.

```bash
cd backend
python scripts/accuracy_report.py --out report.md --summary ../docs/PILOT_SUMMARY.md
```

The report gives the average error and share within 25% by city, store size and category, compares the formula with XGBoost, and shows drift. No accuracy figure is produced below 50 held-out shops.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `ENVIRONMENT` | `development` | anything else, such as `staging` or `production`, requires secrets and the gatekeeper models |
| `DATABASE_URL` | local SQLite | PostgreSQL connection string |
| `KIRANAFLOW_ADMIN_TOKEN` | dev token outside production | platform admin |
| `KIRANAFLOW_MASTER_KEY` | | encrypts webhook secrets; signs operator sessions if no JWT secret |
| `KIRANAFLOW_JWT_SECRET` | | signs operator sessions |
| `OPERATOR_SESSION_MINUTES` | 60 | operator sign-in lifetime |
| `REQUIRE_MFA` | on outside local development | second factor needed to approve |
| `MONITOR_TOKEN` | | read-only access to `/ops/status` for alerts |
| `ASSESSMENT_RETENTION_DAYS` | 0 (keep) | scrub assessment details after this |
| `REVIEW_CONTACT_RETENTION_DAYS` | 90 | delete applicant contacts after a review is resolved |
| `CORS_ALLOWED_ORIGINS` | `http://localhost:3000` | comma-separated frontend addresses |
| `TRUSTED_PROXY_HOPS` | 0 | proxies in front of the API, for per-IP limits |
| `DEMO_RATE_LIMIT_PER_MINUTE` | 10 | public demo limit per IP |
| `LOGIN_MAX_ATTEMPTS` | 5 | failed sign-ins allowed before a pause |
| `PILOT_MODE` | 1 | nothing is auto-approved |
| `ASSESSMENT_QUEUE` | `inline` | `worker` sends jobs to `worker.py` |
| `MAX_CONCURRENT_ASSESSMENTS` | 2 | assessments run at once; use 1 on a single CPU |
| `ORT_NUM_THREADS` | the container's CPU limit | model threads, for hosts that do not expose the limit |
| `DPDP_MEDIA_TTL_SECONDS` | 3600 | uploaded files are deleted after this |
| `REQUIRE_DPDP_CONSENT` | 0 | require a consent flag |
| `STORAGE_BUCKET`, `STORAGE_ENDPOINT_URL`, `STORAGE_REGION`, `STORAGE_ACCESS_KEY_ID`, `STORAGE_SECRET_ACCESS_KEY` | local disk | S3-compatible storage |
| `MAX_IMAGE_MB`, `MAX_PDF_MB`, `MAX_VIDEO_MB`, `MAX_REQUEST_MB` | 10, 10, 50, 130 | upload limits |
| `SENTRY_DSN` | | error alerts |
| `NEXT_PUBLIC_MAP_TILE_URL` (frontend) | OpenStreetMap | use a paid tile provider for real traffic |

## Deployment

Backend on Render, frontend on Vercel.

1. Publish `siglip_vision.onnx` somewhere the Docker build can download it, such as a GitHub release, and note its SHA-256.
2. In Render, create a Blueprint from [render.yaml](render.yaml) (web service, worker and database; all paid plans). Fill in the model URL and checksum, the storage settings and `CORS_ALLOWED_ORIGINS`.
3. In Vercel, import the repository with root directory `frontend` and set `NEXT_PUBLIC_API_URL` to the full `https://` address of the API.

Loading the models used about 0.9 GB of memory in testing, so a 512 MB instance is too small.

## Team

- Akash Bhuyan ([@AB-1817](https://github.com/AB-1817)): ML engineering and backend
- Rushikesh Kedar ([@Rushi9234](https://github.com/Rushi9234)): frontend and system design
- Rahul Atkare ([@mystio1](https://github.com/mystio1)): geo intelligence and data

## License

[MIT](LICENSE)
