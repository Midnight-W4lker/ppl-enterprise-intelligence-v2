# PPL Enterprise Intelligence: Architecture & Model Selection

*Technical review — prepared for DCBA · 18 August 2026*

A record of what was built, which models were chosen and why, how the Google Cloud deployment was
provisioned and tuned, and an honest assessment of where those choices are optimal versus where
they'd need to change at production scale.

> A rendered, presentation-friendly version of this document is available as
> [`ARCHITECTURE-REVIEW.html`](ARCHITECTURE-REVIEW.html) — open it directly in a browser. For a
> single consolidated page that also covers the pipeline and reliability design (with diagrams and
> charts), see [`Report.html`](Report.html).

| | |
|---|---|
| **System** | PPL Enterprise Intelligence v7.0 |
| **Host** | Google Cloud Run + Vertex AI |
| **Retrieval models** | 2, local, CPU |
| **Generation model** | Gemini 2.5 Flash |
| **Compute** | 8 vCPU / 8 GB per instance |
| **Billing basis** | $300 GCP trial credit |

---

## Which models, and why

Three models do three distinct jobs. Two run locally inside the container and never send document
text anywhere; the third — generation — is the only step where retrieved passages leave the
environment, and only the handful actually cited in an answer, not the source document itself.

| Role | Chosen | Why this one | Alternatives weighed |
|---|---|---|---|
| **Retrieval** — finds candidate passages by meaning | `BAAI/bge-m3` (~568M params) | Open-weight, multilingual, full-size accuracy at no per-query cost — runs once per query inside the container. Cloud Run's memory ceiling (up to 32 GB) made the full-size version free to use; an earlier attempt on a 512 MB host had forced a smaller, lower-quality model. | Quantized/smaller embedding model (faster, measurably less accurate); a hosted embedding API (adds per-query cost and a second external data path). |
| **Re-ranking** — precision pass on the shortlist | `BAAI/bge-reranker-v2-m3` | A cross-encoder scores each candidate passage directly against the actual question, catching ranking errors pure similarity search misses — meaningfully more accurate on ambiguous or multi-part questions. | Skip re-ranking and use raw similarity order — cheaper, but a real accuracy regression on anything but the simplest lookups. |
| **Generation** — writes the cited answer | Gemini 2.5 Flash, via Vertex AI | Managed and fast, and bills against the GCP free-trial credit — unlike the separate Google AI Studio "Gemini Developer API," which is explicitly excluded from that credit. No GPU or model-hosting to operate. | Self-hosted Ollama (an earlier iteration of this project) — needs a GPU for acceptable speed, and GPUs are excluded from the trial credit entirely. Groq — comparable speed, also used previously, but not billed under GCP. Gemini's larger Pro tier — higher cost/latency not justified for a citation-formatting task rather than open-ended reasoning. |

**One model-configuration decision worth flagging:** Gemini 2.5's internal "thinking" step draws
from the *same* output-token budget as the visible answer. Tested live against Vertex AI on the
actual production prompt: thinking alone consumed **3,057 of 4,096** available tokens, which is
what was silently truncating longer answers mid-sentence. It's now disabled for this task — citing
pre-retrieved evidence doesn't need open-ended reasoning — which fixed the truncation and cut
total tokens per query from 6,534 to 2,989 on an identical prompt.

## How the infrastructure was managed

Provisioned once, then tuned in response to three real production incidents — each diagnosed from
Cloud Run's own logs before any fix was applied, not guessed at.

1. **Provisioning.** New GCP project, billing linked to the existing trial account, a $250 budget
   alert set. Only three APIs enabled — Cloud Run, Cloud Build, Vertex AI — under least-privilege
   IAM. The service authenticates to Vertex AI via its own Cloud Run service account (Application
   Default Credentials); no static API key was ever created or stored.

2. **First deploy.** Container built on an 8-vCPU Cloud Build machine (baking in ~6.5 GB of model
   weights and extracting a 205-page PDF exceeds the default build machine), deployed to Cloud Run
   at 4 vCPU / 4 GB as a documented starting point, not a final answer.

3. **🔴 Incident — out of memory.** First real chat request crashed the instance:
   `memory limit of 4096 MiB exceeded with 4120 MiB used`, read directly from Cloud Run's logs.
   **🟢 Fix — memory raised to 8 GB.** Both retrieval models fit comfortably; re-verified with a
   live query before moving on.

4. **🔴 Incident — concurrent requests timing out.** Two simultaneous requests landed on one
   instance and both failed at Cloud Run's 300-second limit. Log analysis traced it to CPU-bound
   model inference contending for only 2 vCPUs — a single request alone was already taking
   minutes. **🟢 Fix — concurrency capped, CPU raised.** Per-instance concurrency set to 1 (Cloud
   Run now spins up a separate instance per simultaneous request, matching the app's own
   single-worker design) and CPU raised to 8. Verified with two genuinely concurrent requests —
   both succeeded in under 2 minutes, versus both timing out before.

5. **🟢 Build pipeline restructured.** The Dockerfile was re-layered so an application-code change
   no longer invalidates the model-download and PDF-ingestion layers, with Docker layer-cache
   reuse added across builds. Rebuild time for a code-only change dropped from **~35–41 minutes to
   3m14s**, confirmed on the next real change shipped.

## Expanding to FY2022–FY2025: what the corpus change actually broke

Adding three more annual reports looks like a scale problem and is mostly not one. The corpus is
~3.7k evidence units — small enough that the in-container FAISS index and BM25 remain the right
choices with no change. What four reports break is **precision**, and separately, they exposed two
extraction defects that were invisible while only one document was indexed.

### 1. The same fact now exists four times, and the index couldn't tell the copies apart

Four annual reports state the same line items in near-identical wording, and each prints two years
side by side. Nothing in the indexed text distinguished them: a table row was indexed as
`Table on page 45 — Trade debts: June 30, 2024: 577,957,975`, with no mention of which report it
came from. Semantic search sees the FY2022 and FY2024 versions of that row as nearly the same
sentence, so "trade debts in FY2023" returned whichever year's copy happened to rank highest.

Three changes address it, in order of how much they matter:

| Change | What it fixes |
|---|---|
| **Document/period/section prefix on every indexed string** | Gives the embedding and BM25 something to separate years *by*. This is one line of code and the single largest retrieval improvement of the set. |
| **Per-record `period_coverage`, read from table column headers** | Lets a FY2023 question reach the FY2023 *column* of a table printed in the FY2024 report — the comparative case, which is half of all correct answers for any non-latest year. |
| **Year filter before the reranker, plus per-year floor / per-report ceiling in selection** | Spends the expensive cross-encoder pass inside the reports that can answer, and stops a four-year comparison being answered from twelve rows of one report. |

Query-year parsing is deliberately rule-based rather than an LLM pre-pass: it runs on every request,
so it must be fast, free and reproducible, and "which years did the user name" is parsing, not
reasoning. It carries its own unit tests, including PPL's house style where **`FY 2024-25` means the
single year ended 30 June 2025** while `2022-2025` means a four-year span — reading that backwards
silently routes the question to the wrong report.

### 2. The financial statements were the one thing the system refused to quote

Profiling every detected table across the corpus turned up the significant defect. PPL typesets its
statements and notes without ruled cells — row labels in one text block, right-aligned year columns
in another. PyMuPDF returns only the numeric block: on the FY2024 consolidated statement of
financial position, a `10 rows x 2 cols` table containing
`'137,879,752\n123,731\n64,054,255…'` — every figure present, every row label absent, several rows
merged into one cell. Alignment being unrecoverable, that page correctly fell to the
"do not state a specific figure from this evidence" path. The consequence was that **the balance
sheet, P&L and cash flow statement — the most asked-about content in the corpus — were exactly the
pages the system would not answer from.**

These pages are now rebuilt from text geometry instead: lines sharing a horizontal band form a row,
the leftmost non-numeric run is its label, and each figure is assigned to the year column whose
**right edge** it aligns to (these columns are right-aligned, so right edges are stable while left
edges move with the width of the number). Section banners like `NON-CURRENT ASSETS` are carried down
onto the rows beneath them, note references are captured, and labels that wrap onto the figure line
are rejoined. The FY2024 balance sheet now yields
`CURRENT ASSETS — Trade debts: FY2024: 577,957,975 | FY2023: 513,488,874 (note 11)`, at high
confidence, verified line by line against the rendered page.

### 3. A "low confidence" fallback that was firing on ordinary prose

The same profiling showed the low-confidence table path misfiring on **123 of 176 pages of the
FY2022 report**. PyMuPDF reports a table for any region its layout analysis can fence off, so on
designed pages — the contents spread, "core values", the "at a glance" infographic — a whole page of
prose came back as a 1x2 table with cells of 700–3,800 characters. That text was then stamped
"do NOT state a specific figure from this evidence as fact", *and* excluded from narrative indexing
(because it sat inside a "table" region), *and* left the page looking empty enough to be recorded as
an un-indexed image page. One misfire, three different kinds of damage.

A detected table now has to look like one — at least 2x2, median cell length ≤60 characters, ≥25%
numeric cells. Thresholds were chosen from the profiled distribution rather than guessed: genuine
statement tables cluster at short, mostly-numeric cells, the spurious regions at 0% numeric content
and median cell lengths in the hundreds. The two populations are far enough apart that the rule does
not need fine tuning. Regions that fail are released back into normal high-confidence narrative.

Combined effect, measured before and after on the two reports that bracket the corpus:

| | FY2022 before | FY2022 after | FY2024 before | FY2024 after |
|---|---|---|---|---|
| Evidence units | 499 | **1,516** | 1,253 | **2,572** |
| High-confidence share | 64% | **92%** | 75% | **87%** |
| Exact statement rows | 0 | **663** | 0 | **1,536** |
| Unquotable table blobs | 133 | **1** | 166 | **28** |
| Pages reported un-indexed | 38 | **3** | 6 | 36 |

The FY2022 report gains the most, which is the expected shape: it is the most graphics-heavy of the
four and was therefore the one the spurious-table misfire damaged worst. Its "un-indexed page" count
falling from 38 to 3 is the same defect seen from the other side — those pages were never image-only,
their text had been swallowed by a region wrongly classified as a table.

The FY2024 count moving the other way (6 → 36) is the honest signal working rather than a
regression. A page is now recorded as un-indexed only when it produced no records of any kind, so
pages previously mislabelled as low-confidence tables are correctly identified as genuine photo
spreads and design dividers, and a page rebuilt into statement rows is never also reported as
unreadable.

### 4. Build time, and why ingest is now incremental

Extraction is dominated by PyMuPDF's table detection — measured at ~2.5–7s per page on dense
statement pages, and it is the whole cost; the geometry reconstruction added on top of it is
negligible (0.2s across 45 pages). Two guards keep that bounded as the corpus grows:

- **A per-document time budget for layout-accurate table detection**, after which remaining pages
  degrade to the cheap text strategy and are recorded as degraded in the index metadata. A slow
  document should cost table fidelity on its own worst pages, not fail the deployment.
- **A per-document extraction+embedding cache**, keyed on the PDF's content hash, the schema
  version, and a fingerprint of `extract.py`. Adding FY2026 next year re-processes one report;
  re-running after an application change re-processes none. Including the source fingerprint in the
  key is what makes the cache safe to ship into the build — a cached extraction cannot survive a
  change to the code that produced it.

One earlier measurement is worth correcting for the record: an initial run showed the FY2025 report
taking **99 minutes** against ~2.5 minutes for each of the others, which looked like a pathological
page. Per-page profiling with each page in its own process found no page slower than **6.8s**, and
no correlation with vector-graphics density (a 3,302-path page took 3.1s; a 181-path page took
6.9s). The 99 minutes was memory pressure from holding four documents' records live in one process,
not a slow page — which is why ingest now processes and releases one document at a time.

## Was it the optimal choice?

> **The one constraint that shaped every decision below:** the $300 GCP trial credit explicitly
> excludes GPUs, Cloud Marketplace, quota increases, and the separate Google AI Studio Gemini
> endpoint. That rules out GPU-accelerated inference entirely — every choice below optimizes
> within a CPU-only, serverless envelope, not in the abstract.

**Sound, given that constraint:**

- **Cloud Run over a VM or Kubernetes** — scales to zero between review sessions, no idle compute
  cost, no cluster to operate for a single-service app.
- **Full-size retrieval models, not quantized ones** — Cloud Run's memory ceiling made the
  accuracy upgrade free; a smaller host would have forced a real quality tradeoff.
- **Gemini Flash over a bigger model or self-hosted GPU inference** — matches the free-credit
  billing category and needs no GPU/model-hosting operations.
- **Every resource increase was incident-driven, not pre-emptive** — memory, CPU, concurrency and
  token budget were each raised in response to an observed, logged failure. Spend tracks verified
  need, not guesswork.

**Would change at production scale:**

- **Cold-start latency (~2 minutes)** is fine for a demo audience, not a production user base — a
  GPU-backed endpoint would cut this to seconds once GPUs are billable.
- **Concurrency capped at 1** means N simultaneous users cost N cold-started instances — needs
  warm capacity (min-instances) or a redesign at real organizational traffic.
- **Four source documents indexed, baked into the image.** At ~3.7k evidence units the
  in-container FAISS/BM25 index is still comfortably the right choice, and the incremental ingest
  cache keeps build time flat as years are added. What does not survive further growth is the
  *shape*: every new document still requires a rebuild and redeploy. A library-scale corpus needs a
  managed vector store with incremental updates and metadata filtering, which is also the point at
  which per-user permission filtering becomes implementable — see [SCALING-ROADMAP.md](SCALING-ROADMAP.md).
- **Retrieved passages leave the environment** for the generation step, sent to Vertex AI's
  managed endpoint — fine for a public annual report, worth a deliberate sign-off before any
  non-public document is indexed.
- **The regression test suite is 10 questions** — expanded from 3 to cover the multi-year cases
  (per-year lookups in different reports, a four-report comparison, an out-of-corpus year, boilerplate
  deduplication), and now runnable without Vertex calls via `--retrieval-only`. Still short of the
  30–50 the repo's own test-runner scopes before this should be relied on for real decisions.

**Verdict.** Given the brief — prove out an internal document-intelligence tool with **no cost
risk** inside a trial budget — this is a well-justified, evidence-tuned architecture, not a
shortcut. The items above are exactly what to revisit before a production or multi-document
commitment, not flaws in what's been built so far.

---

*Every incident and fix above is drawn from actual Cloud Run / Vertex AI logs captured during
deployment, not projected.*
[Live app](https://ppl-enterprise-intelligence-40095824724.us-central1.run.app) ·
[Source](https://github.com/Midnight-W4lker/ppl-enterprise-intelligence)
