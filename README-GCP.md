# PPL Enterprise Intelligence — GCP Cloud Run + Vertex AI

Full-size local models (`bge-m3`, `bge-reranker-v2-m3`) on CPU, generation via Vertex AI (Gemini),
hosted on Cloud Run. This is the architecture you chose after weighing it against self-hosted
Ollama: faster and more scalable, at the cost of document content being sent to Google's managed
Gemini API per query — same category of external exposure as Groq was, different vendor, billed
against your $300 free-trial credit (confirmed covered via the Vertex AI endpoint, not the
separate/excluded Google AI Studio "Gemini Developer API").

## Why Cloud Run instead of a VM

Once generation moved to a managed API, there's no longer a reason to run a persistent VM —
nothing needs to stay resident except the embedding/reranker models, which get loaded once per
container instance and reused. Cloud Run auto-scales instances under load, has its own separate
Always Free monthly tier (on top of the $300 credit), and supports up to 32GB RAM / 8 vCPU per
instance — comfortably enough for the full-size models, unlike Render's 512MB ceiling.

## One-time setup

```bash
gcloud config set project YOUR_PROJECT_ID
gcloud services enable run.googleapis.com cloudbuild.googleapis.com aiplatform.googleapis.com

# Grant the Cloud Run service account permission to call Vertex AI. Find your project number:
gcloud projects describe YOUR_PROJECT_ID --format='value(projectNumber)'

gcloud projects add-iam-policy-binding YOUR_PROJECT_ID \
  --member="serviceAccount:PROJECT_NUMBER-compute@developer.gserviceaccount.com" \
  --role="roles/aiplatform.user"
```

No API key needed for Vertex — Cloud Run's attached service account handles authentication
automatically via Application Default Credentials. `VERTEX_PROJECT_ID`/`VERTEX_LOCATION` in the
deploy command below just tell the app which project/region to address.

## Deploy

```bash
gcloud run deploy ppl-enterprise-intelligence \
  --source . \
  --region us-central1 \
  --memory 4Gi \
  --cpu 2 \
  --timeout 300 \
  --set-env-vars VERTEX_PROJECT_ID=YOUR_PROJECT_ID,VERTEX_LOCATION=us-central1,VERTEX_MODEL=gemini-2.5-flash \
  --allow-unauthenticated
```

`--memory 4Gi --cpu 2` is a starting point, not a guarantee — `bge-m3` + `bge-reranker-v2-m3` in
fp32 plus PyTorch/FastAPI overhead is a real amount of RAM. Watch the build/deploy logs and the
revision's memory graph after first traffic (see checklist below); raise to `--memory 8Gi` if you
see it running close to the ceiling.

**If the build times out or fails during `RUN python -m app.ingest`** (full-size models + four
annual reports totalling ~750 pages is a heavier build than Render's ever was), use the included
`cloudbuild.yaml` for a bigger build machine and a longer timeout instead:

```bash
gcloud builds submit --config cloudbuild.yaml
gcloud run deploy ppl-enterprise-intelligence \
  --image gcr.io/YOUR_PROJECT_ID/ppl-enterprise-intelligence \
  --region us-central1 --memory 4Gi --cpu 2 --timeout 300 \
  --set-env-vars VERTEX_PROJECT_ID=YOUR_PROJECT_ID,VERTEX_LOCATION=us-central1,VERTEX_MODEL=gemini-2.5-flash \
  --allow-unauthenticated
```

## Adding another annual report

The corpus is FY2022–FY2025. Adding FY2026 next year is four steps, and none of them touch code:

```bash
# 1. Drop the PDF in, named consistently.
cp PPL_AR_2026.pdf data/raw/

# 2. Register it. Filename detection would get this right, but the manifest is authoritative
#    because the year attached to a document decides which report a question is answered from.
#    Add to data/raw/manifest.json:
#      "PPL_AR_2026.pdf": {"fiscal_year": 2026, "document_type": "annual_report",
#                          "reporting_period": "FY2026", "comparative_years": [2025],
#                          "title": "PPL Annual Report FY2026"}

# 3. Rebuild the index. Incremental — only the new report is extracted and embedded; the four
#    existing ones are served from data/index/cache/ untouched.
python -m app.ingest

# 4. Sanity-check retrieval before deploying. No Vertex calls, no cost.
python -m tests.test_query && python -m tests.test_retrieval
python -m tests.run_eval --retrieval-only
```

Then redeploy as above. Two things worth knowing:

- **`/api/health` reports index staleness.** If a PDF is present in `data/raw/` but absent from the
  index — or was changed after the index was built — `index_stale` is true, the failing files are
  listed in `index_status`, and the UI shows a warning banner. This is the realistic failure mode
  once reports are added regularly: without it, the app answers "the reports don't cover FY2026"
  while the FY2026 report sits on disk, and nothing anywhere says why.
- **Ship `data/index/cache/` with the source** (it is no longer excluded in `.gcloudignore`) so
  Cloud Build reuses local extractions instead of redoing them. Each entry is keyed by the PDF's
  content hash, the schema version and a fingerprint of `app/extract.py`, so a stale entry cannot be
  picked up silently — change any of the three and it re-extracts. Delete the folder to force a
  full rebuild.

## Pre-flight validation checklist

Learned the hard way from the Render deploys — check these **in order**, don't skip to "does the
chat work":

1. **Watch the build log live.** `gcloud run deploy --source .` streams Cloud Build output to your
   terminal. Confirm you see one `cache hit`/`built` line **per report**, then
   `Extracted N evidence units from 4 document(s)` and `Index written to /app/data/index` before the
   build reports success — if it stalls or the process gets killed silently partway through, that's
   the OOM/timeout failure mode, and `cloudbuild.yaml` is the fix. The `Coverage:` line printed at
   the end is the fastest confirmation that every year you expect is actually in the index.
2. **Hit `/api/health` first**, before trying chat. It's instant (no model loading) and tells you
   immediately whether the index built (`"index": true`), whether it matches the PDFs on disk
   (`"index_stale": false`), how many documents are indexed, what year range they cover, and whether
   Vertex is configured (`"vertex_project_configured": true`) — a fast way to isolate "index
   problem" from "Vertex problem" from "app didn't start at all." **`ok` is now false if the index
   is stale**, even when it loaded fine, because an index that doesn't match the corpus produces
   confidently wrong answers rather than obvious errors.
3. **Ask one deliberately cross-year question** (`"Compare profit after taxation from FY2022 to
   FY2025"`) and check the evidence list cites **more than one report**. A multi-year answer built
   entirely from one report is the characteristic multi-document regression, and it is invisible in
   the prose — the citations are the only place it shows.
4. **Send one `/api/chat` request and expect it to be slow the first time.** Models load lazily on
   first request (same fix as the Render build — an eager startup hook risks Cloud Run's own
   startup probe timing out). A multi-second delay on the very first query is normal, not a bug;
   subsequent queries on the same instance should be much faster.
5. **Check the revision's memory graph in Cloud Console** (Cloud Run → your service → Metrics)
   after a few requests. If it's consistently near your `--memory` limit, bump it — don't wait for
   an OOM to tell you. The index itself grew with the corpus but is still small (~3.7k evidence
   units); the models remain the dominant memory cost, so `8Gi` continues to be the right figure.
6. **Confirm the IAM binding actually took effect** if `/api/chat` returns a Vertex-related error —
   the most common cause is the service account not having `roles/aiplatform.user` yet, or a typo
   in `VERTEX_PROJECT_ID`.

## Cost / credit monitoring

Cloud Run compute is billed against the $300 credit like any other covered product (not in the
documented exclusion list — only GPUs, Cloud Marketplace, quota increases, and Google AI Studio's
separate Gemini Developer API are excluded). Vertex AI/Gemini calls are also covered. Set a budget
alert so you're not surprised near the 90-day mark:

```bash
gcloud billing budgets create --billing-account=YOUR_BILLING_ACCOUNT_ID \
  --display-name="PPL demo budget" --budget-amount=250USD
```

## What I could not test

I have no GCP account access from this environment — everything above is syntax-checked and
logic-validated locally (same extraction pipeline already proven against the real 205-page
document), but not run end-to-end against live Cloud Run or Vertex AI. Treat the checklist above as
the way to catch problems in your own logs quickly, rather than assuming a clean first deploy.
