FROM python:3.11-slim

WORKDIR /app

# Tesseract is the OCR fallback for image-only pages. It is a real dependency, not an optional
# nicety: annual reports put genuine content (financial highlights, operational summaries) on
# designed graphic pages, and without the binary present app/extract.py can only record those pages
# as "not indexed". Installed before the Python layers because it changes far less often than they do.
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Layered deliberately so an app-logic-only change (main.py, rag.py, static/) doesn't invalidate
# the model-download or ingest layers below — those are the expensive steps (~6GB of weights +
# full-document extraction), and with --cache-from in cloudbuild.yaml, a rebuild that only touches
# application code can reuse them from the previous image instead of redoing both from scratch.

# Fetch the full-size embedding/reranker models at BUILD time (Cloud Build has real resources,
# unlike Render's constrained free-tier build machine) so they're baked into the image and load
# with local_files_only=True at request time. Only the files download_models.py actually needs —
# copying the whole tree here would defeat the point of this layering.
COPY app/__init__.py app/config.py app/download_models.py app/
RUN python -m app.download_models

# Build the FAISS/BM25 index from the PDFs committed under data/raw/ — also at build time, so the
# deployed image is self-contained. Cloud Run has no persistent disk between revisions, same
# reasoning as the Render build: bake it in rather than rely on runtime storage.
#
# data/index/cache is copied in when present. Ingest is incremental and keyed on each PDF's content
# hash plus a fingerprint of extract.py, so a cache built locally is reused here and only genuinely
# new or changed documents are re-extracted — which is what keeps the build time flat as reports
# accumulate rather than growing with every year added. Absent, the build simply does the work.
COPY app/core app/core
COPY app/corpus.py app/extract.py app/query.py app/ingest.py app/
COPY data/ data/
RUN python -m app.ingest

# Everything else (main.py, rag.py, static/, tests/) — application logic that changes far more
# often than the models or the source documents, now isolated to its own fast-to-rebuild layer.
COPY . .

# Cloud Run injects $PORT (default 8080) — shell form so it's expanded at container start, not
# treated literally. Single worker: model state is per-process: multiple workers would each load
# their own full copy of both models, which is wasteful even with Cloud Run's generous memory.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080} --workers 1"]
