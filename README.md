# PPL Enterprise Intelligence

**🔗 Live url:** [ppl-enterprise-intelligence-40095824724.us-central1.run.app](https://ppl-enterprise-intelligence-40095824724.us-central1.run.app)

A chat assistant that answers questions about PPL's Annual Reports by reading the actual documents
and citing exactly where each answer came from — down to the page and table row — so any claim it
makes can be checked against the source in seconds.

**Corpus: four annual reports, FY2022–FY2025** (753 pages). PPL's financial year ends 30 June, so
"FY2025" means the year ended 30 June 2025.

You ask a question in plain English. It works out which fiscal years you're asking about, searches
the reports that can answer for those years, finds the relevant passages and statement rows, and
writes an answer using *only* what it found — with a citation on every factual statement. Click a
citation and the original page of the PDF opens next to the answer, so you can see the number,
sentence, or table row it's quoting with your own eyes.

Because every figure now exists in several reports at once — each annual report restates the prior
year as a comparative — every answer states both **which fiscal year a figure describes** and
**which report it was read from**, and flags when it's quoting a restated comparative rather than
that year's own report.

---

## Table of contents

1. [What problem this solves](#what-problem-this-solves)
2. [How it works, step by step](#how-it-works-step-by-step)
3. [Is it reliable? What's engineered in, and what isn't](#is-it-reliable-whats-engineered-in-and-what-isnt)
4. [Architecture at a glance](#architecture-at-a-glance)
5. [What's in this repo](#whats-in-this-repo)
6. [Running it / deploying it](#running-it--deploying-it)
7. [Status — what's actually been verified](#status--whats-actually-been-verified)

---

## What problem this solves

Annual reports are long (753 pages across the four indexed here), dense, and full of tables that
don't copy-paste cleanly. Finding one figure — say, "what was the current maturity of long-term
financing in FY2024?" — normally means scrolling through PDF pages, cross-checking a table caption,
and hoping you read the right column.

Across four reports it gets harder in a way that isn't just "more of the same". The same line item
appears in all four with near-identical wording, and each report prints two years side by side, so
"trade debts in FY2023" has four plausible-looking sources and only two correct ones (the FY2023
report's own column, and the FY2024 report's comparative). Getting the *year* right is now as much
of the problem as getting the *number* right — which is why the sections below spend as much time
on year attribution as on retrieval.

This tool does that lookup for you, but it's built to never let the convenience come at the cost of
trust: it isn't allowed to answer from general knowledge, isn't allowed to make up a citation, and
is explicitly instructed to say "I don't know" or "verify this visually" rather than guess. The
sections below explain exactly how that's enforced, not just claimed.

## How it works, step by step

There are two distinct phases: a one-time **indexing** step (done once, when the app is built or a
new report is added) and a **per-question** step (done every time someone asks something).

### Phase 1 — Turning the PDF into searchable knowledge (once, at build time)

```mermaid
flowchart TD
    A["4 PPL Annual Report PDFs<br/>FY2022-FY2025 (753 pages)"] --> B["Read every page"]
    B --> C{"What's on this page?"}
    C -->|"A financial statement<br/>(year columns detected)"| R["Rebuild rows from page geometry:<br/>label + note ref + a value<br/>per fiscal year column"]
    C -->|"A real table"| E["Extract row by row, pairing<br/>each number with its row label<br/>and its column's fiscal year"]
    C -->|"Paragraph text"| D["Split into ~180-word chunks"]
    C -->|"Image / photo /<br/>no extractable text"| F["Try OCR;<br/>if that fails, mark the<br/>page as 'not indexed'<br/>(never silently skip it)"]
    R --> G["Tag each piece with how<br/>confidently it was read:<br/>HIGH / MEDIUM / LOW / NONE"]
    D --> G
    E --> G
    F --> G
    G --> Y["Tag each piece with the report<br/>it came from AND the fiscal<br/>year(s) its figures describe"]
    Y --> H["Convert every piece into a<br/>numeric fingerprint (embedding)<br/>that captures its meaning"]
    H --> I["Store in two searchable indexes:<br/>one for meaning, one for keywords"]
```

In plain terms: the system reads each PDF exactly once, page by page. Ordinary paragraphs get
split into manageable chunks. Tables are the tricky part — a number by itself ("47,959,847") is
meaningless without knowing which row and column it came from, so the extractor works out the
row label, the column header, and the table's caption, and glues them together into one
self-describing fact ("Long term financing — June 30, 2025: 47,959,847"). Pages that are just a
photo or a design element (common in annual reports) get run through OCR as a fallback; if even
that fails, the page is explicitly logged as "not indexed" rather than silently disappearing —
so the system can later say "I don't have this page indexed" instead of wrongly implying a topic
isn't covered anywhere in the report.

**The financial statements get their own treatment, because generic table extraction can't read
them.** PPL typesets the balance sheet, P&L, cash flow statement and notes without ruled cells: the
row labels sit in one text block and the figures in another, with the year columns right-aligned
beside them. Off-the-shelf table detection returns only the numeric block — every figure present,
every row label missing, and several rows' figures merged into one cell. The honest thing to do
with that is refuse to quote it, which is what the previous version did, and it meant the most
asked-about numbers in the whole corpus were the ones the system wouldn't state. So those pages are
now rebuilt directly from the page geometry: lines sharing a horizontal band form a row, the
leftmost text is its label, and each figure is matched to the year column whose right edge it
aligns to. That turns the balance sheet from "verify this on page 120 yourself" into
`CURRENT ASSETS — Trade debts: FY2024: 577,957,975 | FY2023: 513,488,874 (note 11)`.

**And every piece of evidence is tagged with the fiscal years it actually speaks about**, taken
from the table's own column headers where they exist. That is what lets a question about FY2023
reach the FY2023 column of a table printed in the FY2024 report, and what lets the answer say which
of the two it used.

Critically, every single piece of extracted information is tagged with a **confidence level**
based on how cleanly it was read:

- **High** — clean paragraph text, or a table with an unambiguous row/column structure.
- **Medium** — the row label had to be inferred from its position on the page rather than read
  directly (common in tables with merged or borderless cells).
- **Low** — a table using a layout the extractor can't confidently parse into rows and columns at
  all (some annual-report "vertical/horizontal analysis" tables do this).
- **None** — an image-only page with no usable text.

This tag travels with the fact all the way to the final answer — it's what lets the system hedge
appropriately instead of asserting every number with equal confidence (more on this below).

Finally, every chunk of text is converted into a list of numbers (an "embedding") that captures
its *meaning*, not just its exact wording — this is what lets someone ask "how much debt does PPL
carry" and still find a passage that says "long-term financing" even though the words don't
match exactly. These embeddings are stored in a searchable index (FAISS), alongside a second,
more literal keyword index (BM25) for cases where an exact term match matters more than meaning.

### Phase 2 — Answering a question (every time, in real time)

```mermaid
flowchart TD
    Q["Your question"] --> YR["Work out which fiscal years<br/>it's about: 'FY 2024-25', 'last<br/>three years', 'compare 2022 to 2025'"]
    YR --> S1["Search by meaning<br/>(top 96 matches)"]
    YR --> S2["Search by keyword<br/>(top 96 matches)"]
    S1 --> M["Merge the two rankings"]
    S2 --> M
    M --> FL["Keep only evidence that covers<br/>the requested years — unless<br/>that leaves too little, in which<br/>case search everything"]
    FL --> RR["Re-rank by how well each piece<br/>actually answers this question"]
    RR --> T["Select the final evidence:<br/>a floor per requested year,<br/>a ceiling per report,<br/>duplicates across reports collapsed"]
    T --> P["Build a prompt: your question +<br/>the evidence + strict citation,<br/>year-attribution and hedging rules"]
    P --> LLM["Gemini (via Google Vertex AI)<br/>writes the answer using<br/>ONLY that evidence"]
    LLM --> AN["Answer, with an [E1], [E2]…<br/>citation on every claim, each<br/>naming its report and fiscal year"]
    AN --> UI["You click a citation →<br/>the exact source page opens<br/>next to the answer"]
```

When you ask a question, it's first read for **which fiscal years you mean** — "FY 2024-25" (PPL's
own house style for the year ended June 2025), "the last three years", "compare 2022 to 2025", or
nothing at all, in which case a comparison question is treated as covering the whole corpus. This
is plain parsing, not a second AI call: it runs on every question, so it has to be fast, free and
reproducible, and "which years did the user name" is a parsing problem rather than a reasoning one.

The question is then searched two different ways at once — once for *meaning* (which catches
paraphrased questions) and once for *keywords* (which catches exact terms and figures) — and the
results are merged. **The year filter is applied here, before the expensive step**, so the
re-ranking budget is spent inside the reports that can actually answer for those years. It's a
preference with a floor, never a hard gate: if filtering would leave too little to work with, the
system searches everything and says so, because "no evidence found" is a worse answer than a
slightly diluted one.

That shortlist is re-scored by a second, more precise model whose only job is "how well does this
specific passage answer this specific question". Then the final evidence set is chosen — and for a
multi-year corpus, relevance order alone is the wrong answer. The top of the list for "compare
revenue across years" is four paraphrases of the same row from whichever report ranked best, so
selection enforces **a floor of evidence per requested year and a ceiling per report**, and
collapses boilerplate that's reprinted verbatim across reports instead of letting one accounting
policy paragraph consume four evidence slots.

Those pieces — each carrying its confidence tag, report, fiscal year, section, page, table name,
units, and exact field — are handed to Google's Gemini model along with a strict set of
instructions: cite every factual claim, attribute every figure to both a year and a report, prefer
a year's own report over another report's restated comparative (and say which was used), never use
outside knowledge, check units before comparing across reports, show the arithmetic for any
calculation, and treat low-confidence evidence with explicit caution rather than stating it as
fact. Gemini's job is narrow by design — synthesize and cite, not "research" or "recall."

The answer comes back with inline citations like `[E1]`, `[E2]`. Each one is a live link: click
it and the document viewer jumps straight to that page of the actual PDF, so you can visually
confirm the number or sentence the answer is pointing to.

## Is it reliable? What's engineered in, and what isn't

**Short answer:** it's built with real guardrails against the most common failure mode of this
kind of tool (a confident-sounding answer that's actually wrong or made up), but it is not a
substitute for a human checking anything that matters — and it says so.

**What's genuinely engineered in, not just claimed:**

- **Grounded-only generation.** The prompt explicitly forbids the model from using outside
  knowledge or memory — it can only draw on the 10 evidence pieces it was handed for that
  specific question. If nothing relevant was retrieved, it says so instead of guessing.
- **A citation is required for every factual claim**, and citations point to a specific evidence
  ID, which in turn maps to an exact page number, table name, and row/field label — not just
  "somewhere in the report."
- **Confidence-aware hedging.** When any of the 10 evidence pieces behind an answer is
  medium/low/no-confidence, the model is explicitly instructed to say so and point the reader to
  the source page rather than state a number as fact. This is tested for directly — see below.
- **Click-to-verify by design.** Every citation is one click away from the actual rendered PDF
  page it's quoting, not a page number you have to go look up yourself.
- **Year attribution is explicit, not inferred.** Each evidence item states the report's own fiscal
  year and the years its figures describe, and when a figure is being read from a later report's
  comparative column the prompt says so outright rather than leaving the model to work it out —
  that inference is exactly the one it's most likely to get quietly wrong.
- **Out-of-corpus years are refused rather than approximated.** Asked about FY2019, retrieval will
  still happily return the most textually similar FY2022 rows, and an answer built from them reads
  perfectly plausibly. The corpus range is stated in the prompt and the question is flagged as out
  of range before the model sees the evidence. This is a tested case.
- **An index that doesn't match the PDFs on disk is reported, not hidden.** Each source file's
  content hash is compared against what was indexed, and the UI shows a warning if a report has
  been added or changed without a rebuild — otherwise the app would answer "the reports don't cover
  FY2026" while the FY2026 report sat in `data/raw/` unindexed.
- **A regression test suite** (`tests/golden_qa.json` + `tests/run_eval.py`) exists specifically
  to catch reliability regressions, including a **negative control** (checking the system doesn't
  falsely claim a topic is absent when it's actually in the report), a **hedging check**
  (checking the system refuses to state a precise figure from a table flagged low-confidence,
  and instead points to the page for manual confirmation), an **out-of-corpus year** control, and
  **cross-year retrieval checks** asserting that a four-year comparison actually cites several
  reports. `python -m tests.run_eval --retrieval-only` runs the retrieval assertions without calling
  Vertex AI, so the multi-year regressions can be checked continuously at no cost. Year parsing has
  its own unit tests (`python -m tests.test_query`), which need neither models nor an index.

**What this does *not* guarantee, honestly:**

- **The golden test set is currently small** (3 questions as of this writing; the test script's
  own documentation recommends expanding it to 30-50 covering more cases). Treat it as an early
  tripwire, not proof of broad reliability.
- **Citations prove the source exists — they don't prove the model read it perfectly.** A
  citation lets you verify a claim in seconds, which is the main safeguard, but the model can
  still misinterpret or miscalculate from correct evidence. Always spot-check anything you're
  going to act on.
- **Low/no-confidence pages are hedged, not fixed.** Complex multi-column analysis tables and
  image-only pages are flagged rather than silently guessed at — which is the safe behavior —
  but it also means some figures in the report genuinely require you to open the page image
  yourself.
- **The corpus is four annual reports and nothing else.** Anything before FY2021 (the earliest
  comparative column, in the FY2022 report) is outside it, as are quarterly reports, investor
  presentations and anything not published in these four PDFs.
- **Some pages remain genuinely hard to read.** The "vertical/horizontal analysis" spreads use a
  multi-column layout that still can't be parsed into reliable row/column pairs; those are flagged
  low-confidence and hedged rather than guessed at. Statement reconstruction covers the primary
  statements and notes well, but a row printed without its own label (a subtotal rule) is labelled
  by the section above it and marked medium confidence — correct in intent, worth spot-checking.
- **Cross-year arithmetic is the model's, not the pipeline's.** Growth rates and differences are
  computed by Gemini from retrieved figures and shown with their formula so they can be checked;
  they are not independently recomputed and verified by the system.
- **Document content is sent to Google's Vertex AI (Gemini) API** to generate each answer — the
  retrieval/search step runs entirely locally, but the final synthesis step is an external,
  managed API call. Relevant if any indexed document is sensitive.

For a deeper technical justification of these choices — why each model was picked over its
alternatives, how the cloud deployment was tuned in response to real incidents, and an explicit
assessment of what's optimal now versus what would need to change at production scale — see
[ARCHITECTURE.md](ARCHITECTURE.md), or open [Report.html](Report.html) directly in a
browser for a single-page version with diagrams and charts, built for showing to a review board.
For how this would scale to company level given PPL's Microsoft 365 and SAP investment, see
[SCALING-ROADMAP.md](SCALING-ROADMAP.md) / [SCALING-ROADMAP.html](SCALING-ROADMAP.html).

## Architecture at a glance

- **Hosting:** Google Cloud Run (serverless containers, scales to zero when idle).
- **Search:** runs entirely inside the container — `bge-m3` for meaning-based search and
  `bge-reranker-v2-m3` for precision re-ranking, both open-weight models running on CPU.
- **Answer generation:** Google Vertex AI, Gemini model (`gemini-2.5-flash` by default).
- **Frontend:** a single self-contained page (chat panel + PDF page viewer side by side).
- **No database** — the search index is a set of files built once at container-build time and
  baked into the deployed image; nothing is written at request time.

Full technical rationale for these choices (Cloud Run vs. a VM, Vertex AI vs. self-hosting, the
free-trial cost model) is in [README-GCP.md](README-GCP.md).

## What's in this repo

| Path | What it is |
|---|---|
| `app/main.py` | The web server (FastAPI) — routes for chat, health check, document viewer |
| `app/rag.py` | Retrieval, evidence selection, and the grounded-answer prompt |
| `app/query.py` | Reads fiscal years and comparison intent out of the question |
| `app/corpus.py` | Document registry: which reports exist, what years each covers |
| `app/extract.py` | PDF → evidence records (statements, tables, narrative, OCR) |
| `app/ingest.py` | Orchestrates extraction + embedding into the index, incrementally |
| `app/download_models.py` | Fetches the embedding/reranker models at build time |
| `app/core/` | Low-level search index implementations (keyword search, vector search) |
| `app/static/` | The frontend (single HTML/JS page) |
| `app/config.py` | All tunable settings, with defaults and explanations inline |
| `data/raw/` | Source PDFs actually indexed, plus `manifest.json` (the year/type registry) |
| `data/index/` | Built search index (generated, not hand-edited); `cache/` holds per-document extractions |
| `tests/` | Regression test set + runner + query-parsing unit tests (see "Is it reliable?" above) |
| `Dockerfile`, `cloudbuild.yaml` | How the app is built into a deployable container |
| `README-GCP.md` | Deployment guide, cost/billing notes, operational checklist |

## Running it / deploying it

See [README-GCP.md](README-GCP.md) for the full deployment guide (Google Cloud setup, build,
deploy, and a pre-flight checklist). In short: it's containerized (`Dockerfile`), builds the
search index and downloads models at build time, and deploys as a single Cloud Run service with
no external database or persistent storage required.

## Status — what's actually been verified

As of this writing, the app is deployed and has been verified end-to-end against live traffic:
health check, a real multi-evidence question with citations, and two genuinely concurrent
requests, all confirmed working. Along the way, three real issues were found and fixed rather
than assumed away:

- An out-of-memory crash under the original memory allocation (fixed by increasing it).
- Concurrent requests timing out because CPU-bound search was contending on too few cores (fixed
  by giving each request its own instance and more CPU).
- Answers occasionally cutting off mid-sentence, traced to the Gemini model's internal "thinking"
  step silently consuming the same token budget as the visible answer (fixed by disabling it for
  this task, which doesn't need open-ended reasoning to cite pre-retrieved evidence).

This is a working, tested deployment — not a proof of concept that's never been run against real
traffic — but it's also a small-scale one: light usage, one source document, and a young test
suite. Treat it accordingly.
