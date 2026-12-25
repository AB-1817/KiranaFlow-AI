# Runbook

Alerts come from `backend/scripts/check_alerts.py` (run every 10 minutes by `.github/workflows/monitor.yml`), from Sentry for unhandled errors, and from Render for instance memory and restarts.

## Turn alerts on

1. Set `MONITOR_TOKEN` on the API service to a long random value.
2. Add the repository secrets `MONITOR_URL`, `MONITOR_TOKEN` and `ALERT_WEBHOOK_URL`.
3. Run the *Monitor* workflow by hand with **Send a test alert** ticked and confirm it reaches a person.
4. In Sentry, add an alert for new issues. In Render, turn on failed-deploy and service notifications for both services.

GitHub can delay scheduled runs. Add an outside uptime check on `/health/ready` if minutes matter.

## [uptime] Service not ready

1. Open `/health/ready`; `missing` names what failed (database, a model, face blurring, storage).
2. Check the Render logs and the latest deploy. If a deploy caused it, roll back.
3. A missing model usually means `SIGLIP_MODEL_URL` or its checksum is wrong. The service refuses to assess without it, by design.

## [errors] Requests failing

1. Open Sentry, or search the logs for ` 500 `. Each line carries a request id (`X-Request-ID`).
2. If it started with a deploy, roll back. Otherwise check database and storage status.

## [queue] Jobs waiting or failed

1. Confirm `kiranaflow-worker` is running; read its logs.
2. Jobs left `running` by a dead worker are requeued after `JOB_STALE_SECONDS`.
3. `GET /v1/jobs` lists failed jobs and their last error. Ask the lender to resubmit once the cause is fixed.

## [memory] High memory

1. Restart the service.
2. If it returns, lower `MAX_CONCURRENT_ASSESSMENTS` to 1 or move to a larger instance.

## Releasing

Staging (`render.staging.yaml`) deploys automatically when CI passes on `main`. Production (`render.yaml`) does not deploy by itself: after checking staging, press **Manual Deploy** on each production service, web first.

## Rolling back

1. Note the current database revision (`alembic current`) and the target commit's newest file in `backend/alembic/versions`.
2. If the release added a migration, run `alembic downgrade <target revision>` **in the running service, before** deploying the old code: the old code does not have the newer migration files. Downgrading drops the added columns and tables with their data, so back up first.
3. In Render, choose **Rollback** to the previous deploy, for web and worker.
4. Check `/health/ready` and run one assessment.

CI runs the upgrade, downgrade and upgrade cycle on PostgreSQL. It was also run once on a restored copy of a local Docker database (2026-12-25). Rolling back a Render deploy has not been tried. **Rehearse a full rollback on staging before the pilot.**

## Backup and restore

Render keeps backups on paid database plans. Check that they can be restored:

```bash
SOURCE_DATABASE_URL=<production> RESTORE_DATABASE_URL=<staging> python backend/scripts/backup_restore_check.py
```

It overwrites staging, which then holds real borrower data: delete it afterwards. Record the date and timings here.

| Date | Dump | Restore | By |
|---|---|---|---|
| 2026-12-25, local Docker PostgreSQL 17, a few test rows | under 1s | 1s | local test |
| on Render staging: not yet rehearsed | | | |

Uploaded files are not backed up; they are deleted on a timer by design.

## Site visits

- Each officer needs their own login, with a second factor. A shared login makes the record of who visited worthless.
- Officers use the Site Visit page with the same shop reference as the application.
- A visit with rejected photos does not count. Visit again.
- Each month, send a second person to a random sample of approved shops.

## Accounts and secrets

| Task | How |
|---|---|
| Reset a password or lost phone | `POST /v1/auth/users/{id}/password-reset` with `{"reset_mfa": true}` for a lost phone. Confirm who is asking, then hand over the one-time token (valid 1 hour). |
| Rotate an API key | `POST /v1/keys/{id}/rotate`; the old key keeps working for `overlap_hours` (default 24). |
| Rotate the master key | Set the new `KIRANAFLOW_MASTER_KEY` and the old one as `KIRANAFLOW_MASTER_KEY_PREVIOUS` on web and worker, run `python scripts/rotate_master_key.py`, then remove the previous value. |
| Rotate the session secret | Same pattern with `KIRANAFLOW_JWT_SECRET` and `KIRANAFLOW_JWT_SECRET_PREVIOUS`; drop the old one after an hour. |
| A key or token leaked | Revoke or rotate with no overlap, do not set the `_PREVIOUS` value, and read `/v1/audit-logs` for its use. |
