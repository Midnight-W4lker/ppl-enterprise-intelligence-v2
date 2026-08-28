import os
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; DATA=ROOT/'data'; RAW_DIR=DATA/'raw'; INDEX_DIR=DATA/'index'; MODEL_DIR=ROOT/'models'
# Per-document extraction+embedding cache. Ingest is now incremental: each PDF is keyed by its own
# content hash, so re-running after an app-code change costs nothing, and adding FY2026 next year
# re-processes exactly one report instead of the whole corpus. See app/ingest.py.
CACHE_DIR=INDEX_DIR/'cache'

# --- Cloud Run gives real CPU/RAM (up to 32GB/8vCPU), unlike Render's 512MB free tier — so unlike
# the Render build, there is no need to downgrade to smaller models. Same embedding/reranking
# quality as the local CUDA build, just running on CPU instead of GPU (slower per-request, but
# accurate).
DEVICE=os.getenv('DEVICE','cpu')
EMBED_MODEL=os.getenv('EMBED_MODEL',str(MODEL_DIR/'bge-m3'))
EMBED_MODEL_HF=os.getenv('EMBED_MODEL_HF','BAAI/bge-m3')  # used only by download_models.py

RERANKER_MODEL=os.getenv('RERANKER_MODEL',str(MODEL_DIR/'bge-reranker-v2-m3'))
RERANKER_MODEL_HF=os.getenv('RERANKER_MODEL_HF','BAAI/bge-reranker-v2-m3')
RERANKER_DEVICE=os.getenv('RERANKER_DEVICE','cpu')

# --- Generation via Vertex AI (Gemini), per your decision to prioritize scale/speed over fully
# self-hosted generation. NOTE: this means document content is sent to Google's managed Gemini
# API for each answer — same category of external exposure as Groq was, just a different vendor.
# Billed against your $300 free-trial credit (confirmed covered, unlike the separate/excluded
# Google AI Studio "Gemini Developer API" endpoint — this uses the Vertex AI endpoint instead).
VERTEX_PROJECT_ID=os.getenv('VERTEX_PROJECT_ID','')  # required — your GCP project ID
VERTEX_LOCATION=os.getenv('VERTEX_LOCATION','us-central1')
# Gemini's model lineup moves fast — as of this build, gemini-2.5-flash is a safe, current, fast/
# cheap default, but Google was already documenting gemini-3.5-flash in some places by mid-2026.
# Check current model availability at your Vertex AI / Gemini Enterprise Agent Platform console
# before assuming this default is still the latest — set VERTEX_MODEL explicitly to override.
VERTEX_MODEL=os.getenv('VERTEX_MODEL','gemini-2.5-flash')
# Gemini's hard output ceiling per call — 1500 was cutting detailed, citation-heavy answers off
# mid-sentence (confirmed via a live truncated response, not just theory). Raised again for the
# multi-year corpus: a four-year comparison legitimately needs more room than a single-year lookup,
# since it restates a figure per year plus the arithmetic between them.
MAX_OUTPUT_TOKENS=int(os.getenv('MAX_OUTPUT_TOKENS','6144'))

# --- Fiscal calendar. PPL's financial year ends 30 June, so "FY2025" is the year ended 30 June
# 2025 and every annual report carries the prior year as a comparative column. Both facts drive
# year disambiguation in app/query.py and app/corpus.py; they are config, not constants, because
# the same pipeline pointed at a December-year-end company would otherwise mislabel every period.
FISCAL_YEAR_END_MONTH=int(os.getenv('FISCAL_YEAR_END_MONTH','6'))
FISCAL_YEAR_END_DAY=int(os.getenv('FISCAL_YEAR_END_DAY','30'))

# --- Retrieval depth. These were tuned against a single 205-page report; the corpus is now four
# reports (~750 pages, ~3.7k evidence units), so a fixed top-k covers proportionally less of it.
# Both candidate pools are widened accordingly. The reranker is the expensive stage (a CPU
# cross-encoder pass over every candidate), so RERANK_CANDIDATES is the real latency dial — raising
# it improves recall and costs roughly linear time.
RERANK_CANDIDATES=int(os.getenv('RERANK_CANDIDATES','72'))
TOP_K_SEM=int(os.getenv('TOP_K_SEM','96')); TOP_K_BM25=int(os.getenv('TOP_K_BM25','96'))
TOP_K_FINAL=int(os.getenv('TOP_K_FINAL','12'))
# A multi-year question needs evidence from several reports at once. Answering "compare profit
# across FY2022-FY2025" from 12 slots that the reranker filled with four near-identical FY2025 rows
# is the characteristic multi-document failure, so comparisons get a larger budget plus the
# per-year floor and per-document ceiling below.
TOP_K_FINAL_MULTIYEAR=int(os.getenv('TOP_K_FINAL_MULTIYEAR','20'))
MIN_EVIDENCE_PER_YEAR=int(os.getenv('MIN_EVIDENCE_PER_YEAR','2'))
MAX_EVIDENCE_PER_DOCUMENT=int(os.getenv('MAX_EVIDENCE_PER_DOCUMENT','6'))
# If a year filter leaves fewer than this many candidates, it is dropped and the query is retried
# unfiltered. Filtering to the right report is a large precision win; filtering to nothing is a
# wrong "no evidence found", so the filter is always a preference with a floor, never a hard gate.
MIN_FILTERED_CANDIDATES=int(os.getenv('MIN_FILTERED_CANDIDATES','24'))
RRF_K=int(os.getenv('RRF_K','60'))
MAX_CONTEXT_CHARS=int(os.getenv('MAX_CONTEXT_CHARS','60000'))

# --- Extraction. PyMuPDF's table finder reports a "table" for any region its layout analysis can
# fence off, which on a designed annual-report page (contents spread, values page, infographic)
# means ordinary prose gets returned as a 1x2 table of enormous cells. Left unchecked that text was
# both flagged "do not quote" and withheld from narrative indexing. A detected table must now look
# like a table — see app/extract.py:looks_like_table.
TABLE_MIN_ROWS=int(os.getenv('TABLE_MIN_ROWS','2'))
TABLE_MIN_COLS=int(os.getenv('TABLE_MIN_COLS','2'))
TABLE_MAX_MEDIAN_CELL_CHARS=int(os.getenv('TABLE_MAX_MEDIAN_CELL_CHARS','60'))
TABLE_MIN_NUMERIC_FRACTION=float(os.getenv('TABLE_MIN_NUMERIC_FRACTION','0.25'))
# Table detection is the dominant cost of ingest and its per-page cost is unpredictable: profiling
# the FY2025 report found pages ranging from milliseconds to ~6 seconds each, with no usable
# predictor (drawing count, which looked like the obvious culprit, does not correlate — a
# 3,302-path page took 3.1s while a 181-path page took 6.9s). Rather than guess a per-page
# predictor, ingest spends at most TABLE_DOC_TIME_BUDGET seconds per document on layout-accurate
# detection and then degrades the remaining pages to the cheap text strategy, so a document that
# behaves pathologically slows down its own table fidelity instead of hanging the whole build.
#
# This is a SAFETY VALVE, not a routine limiter, and the distinction matters: because the fallback
# is chosen on elapsed wall-clock, a budget low enough to fire during a normal run makes extraction
# non-deterministic — the same PDF yields a different index on a faster or busier machine, which
# breaks both the content-hashed cache and the golden tests. An initial value of 420s did exactly
# that, firing on every document and quietly degrading most pages. It is set high enough that a
# healthy document never reaches it; when it does fire, the affected pages are recorded in the index
# metadata and printed by ingest, so a corpus losing table fidelity is visible rather than silent.
TABLE_DOC_TIME_BUDGET=float(os.getenv('TABLE_DOC_TIME_BUDGET','2400'))
TABLE_PAGE_TIME_BUDGET=float(os.getenv('TABLE_PAGE_TIME_BUDGET','8'))
CHUNK_WORDS=int(os.getenv('CHUNK_WORDS','180')); CHUNK_OVERLAP=int(os.getenv('CHUNK_OVERLAP','30'))
# OCR fallback for image-only pages. Requires the tesseract binary (installed in the Dockerfile);
# where it is absent the page is still recorded as explicitly un-indexed rather than dropped.
ENABLE_OCR=os.getenv('ENABLE_OCR','1') not in ('0','false','False')
EMBED_BATCH_SIZE=int(os.getenv('EMBED_BATCH_SIZE','16'))

os.environ.setdefault('HF_HUB_OFFLINE','1'); os.environ.setdefault('TRANSFORMERS_OFFLINE','1'); os.environ.setdefault('HF_DATASETS_OFFLINE','1'); os.environ.setdefault('TOKENIZERS_PARALLELISM','false')
