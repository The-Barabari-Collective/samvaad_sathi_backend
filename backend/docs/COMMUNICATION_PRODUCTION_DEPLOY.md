# English Communication Module — Production & Staging Deployment Notes

## Release Order

Deploy in this order so students never hit unpublished endpoints or unconfigured storage:

1. **Database migration & backend API:** Apply Alembic migration `c9d8e7f6a5b4` (verify a single Alembic head) and deploy the backend API.
2. **Restart arq workers:** Restart `samvaad-worker` (and `samvaad-worker-slow` if enabled) so workers register `evaluate_communication_attempt_task`.
3. **Verify S3 CORS rule (B2):** Confirm the target environment's S3 bucket has the CORS configuration below, then test one end-to-end recording upload from the student frontend on staging.
4. **Admin / Staff app:** Deploy the Sampark / admin frontend.
5. **Author & publish units:** Create/publish Unit 1+ from the staff portal.
6. **Student app last:** Deploy the student frontend.

> **Do not run the database downgrade (`alembic downgrade`) on rollback.**
> If you need to roll back, revert the frontends and backend code while keeping the `communication_*` tables in place; downgrading deletes all student recordings metadata, transcripts, scores, and progress for this feature.

---

## S3 Bucket CORS Rule (Required for Browser Uploads)

The student frontend uploads audio recordings directly to S3 via a presigned `POST` policy (`uploadAudioToPresignedUrl` in `samvaad-saathi-frontend/src/lib/communication.ts`) enforcing `content-length-range` (max 25 MB) and `Content-Type` (`audio/webm`, `audio/wav`, `audio/mp4`, `audio/mpeg`, or `audio/ogg`).

Without a matching CORS rule on `AWS_S3_BUCKET_NAME`, browsers fail the preflight `OPTIONS` request or the direct upload before it reaches the backend, leaving nothing in API or worker logs.

### 1. Inspect the current bucket CORS policy

```bash
aws s3api get-bucket-cors --bucket "$AWS_S3_BUCKET_NAME"
```

### 2. Required CORS configuration (`s3-communication-cors.json`)

Ensure the bucket's CORS rules include `POST`, `PUT`, and `HEAD`, allow `Content-Type`, expose `ETag`, and list all active student frontend origins for that environment (matching the student origins in `backend/src/config/settings/base.py`). Confirm which domains students actively use in each environment and include all of them:

- Production:
  - `https://samvaad-sathi.barabaricollective.org` (default student app domain)
  - `https://www.samvaad-sathi.barabaricollective.org`
  - `https://samvaad-saathi.barabaricollective.org`
  - `https://main.d36hlrn367i0rr.amplifyapp.com`
  - `https://master.d30wpikvvj1kc2.amplifyapp.com`
  - `https://samvaad-saathi-frontend.vercel.app`
- Staging:
  - `https://staging.d1ylkz4mxcclag.amplifyapp.com` (active student staging app)
  - `https://samvaad-saathi-staging.barabaricollective.org`
  - `https://staging.dt9pv8g2dv65q.amplifyapp.com`
  - `https://staging.d36hlrn367i0rr.amplifyapp.com`

```json
{
  "CORSRules": [
    {
      "AllowedHeaders": [
        "Content-Type",
        "Content-Length",
        "x-amz-*"
      ],
      "AllowedMethods": [
        "POST",
        "PUT",
        "HEAD"
      ],
      "AllowedOrigins": [
        "https://samvaad-sathi.barabaricollective.org",
        "https://www.samvaad-sathi.barabaricollective.org",
        "https://samvaad-saathi.barabaricollective.org",
        "https://main.d36hlrn367i0rr.amplifyapp.com",
        "https://master.d30wpikvvj1kc2.amplifyapp.com",
        "https://samvaad-saathi-frontend.vercel.app",
        "https://samvaad-saathi-staging.barabaricollective.org",
        "https://staging.dt9pv8g2dv65q.amplifyapp.com",
        "https://staging.d36hlrn367i0rr.amplifyapp.com",
        "https://staging.d1ylkz4mxcclag.amplifyapp.com"
      ],
      "ExposeHeaders": [
        "ETag"
      ],
      "MaxAgeSeconds": 3600
    }
  ]
}
```

> For local development against a dev bucket, also include `http://localhost:3001` / `http://localhost:3000` in that dev bucket only. Keep any existing `GET` rules on the bucket intact when merging.

Apply the updated CORS configuration:

```bash
aws s3api put-bucket-cors \
  --bucket "$AWS_S3_BUCKET_NAME" \
  --cors-configuration file://s3-communication-cors.json
```

### 3. Staging Verification (Smoke Test)

1. Open each active staging student frontend origin in a browser with DevTools Network tab open.
2. Record and submit a short audio response on a published communication unit from each origin.
3. Confirm:
   - `POST /api/v2/communication/units/{slug}/attempts` returns `201` with `uploadUrl`.
   - Browser `OPTIONS` preflight + `POST` to S3 return `204` (or `200`, with `Access-Control-Allow-Origin` matching the staging frontend origin).
   - `POST /api/v2/communication/attempts/{attempt_id}/submit` returns `200` and transitions through `submitted` -> `processing` -> `scored`.

---

## Audio Recording Retention — S3 Lifecycle Rule

Transcripts, word timestamps, scores, and feedback are stored in PostgreSQL (`communication_assessment_attempt`), while raw audio files are stored in S3 under `Samvaad-Saathi/communication/`. Because the frontend only uploads audio during submission and the worker only reads it during scoring, old audio files in S3 can be expired automatically in AWS without any backend or frontend code changes.

1. Choose the retention period (for example, `30`, `60`, or `90` days).
2. In **AWS S3 → `<bucket>` → Management → Lifecycle rules**, create/merge a rule for prefix `Samvaad-Saathi/communication/`:
   - **Expire current versions of objects** after `<RETENTION_DAYS>` days.
   - **Abort incomplete multipart uploads** after `7` days.
   - **Delete expired object delete markers** (if bucket versioning is enabled).

Example lifecycle rule JSON (`Prefix`: `Samvaad-Saathi/communication/`, `Expiration.Days`: replace `30` with your chosen retention days):

```json
{
  "Rules": [
    {
      "ID": "expire-communication-audio-recordings",
      "Status": "Enabled",
      "Filter": {
        "Prefix": "Samvaad-Saathi/communication/"
      },
      "Expiration": {
        "Days": 30
      },
      "AbortIncompleteMultipartUpload": {
        "DaysAfterInitiation": 7
      }
    }
  ]
}
```
