# Data retention and location

**Draft. It needs legal review (DPDP Act, RBI digital lending directions) before real borrower data is used.**

| Data | Kept for | Setting |
|---|---|---|
| Uploaded photos, statements, bills, video | 1 hour, or erased on request | `DPDP_MEDIA_TTL_SECONDS` |
| Public demo results | 1 hour | `demo.py` |
| Review request contact and message | 90 days after resolution | `REVIEW_CONTACT_RETENTION_DAYS` |
| Assessment details (location, document analysis, lender's reference) | **not set: kept until a period is configured** | `ASSESSMENT_RETENTION_DAYS` |
| Decision, amount, reason codes, audit log | kept | |
| Accuracy study: verified sales and photos (faces blurred) | until consent is withdrawn | `DELETE /v1/field-records/{id}` |

Deleting a file from storage does not remove it from database backups made earlier.

## Open decisions

- **Assessment retention period.** The lender's record-keeping duties set the minimum; data-protection rules set the limit. Agree it, then set `ASSESSMENT_RETENTION_DAYS`.
- **Where data is stored.** Confirm with legal review which regions are allowed **before** creating the pilot database and storage bucket. The Render files do not set a region, so Render's default applies (outside India). Moving later means migrating data.
- **Sub-processors.** Render, Vercel, the storage provider, Sentry and OpenStreetMap (address search sends what the applicant types) all need to be listed in the privacy notice.
