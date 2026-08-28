# Scaling PPL Enterprise Intelligence to Company Level

*Roadmap — prepared for DCBA · 18 August 2026*

The current deployment proves the pattern on one document with no access control. Scaling it to
company level changes the *shape* of the problem, not just its size — three things that are
non-issues at demo scale (who's allowed to see what, where documents actually live, and what "the
data" even means once SAP is in scope) become the hard part. This document lays out how, in what
order, and what's genuinely a decision rather than a given.

> A rendered version with architecture diagrams is available as
> [`SCALING-ROADMAP.html`](SCALING-ROADMAP.html) — open it directly in a browser.

---

## 1. Identity comes before everything else

The deployed app currently runs with `--allow-unauthenticated` — a public URL, no login. That's
correct for a review demo and disqualifying for a company rollout. Since PPL's identity provider
is already **Microsoft Entra ID** (M365's directory), the right move is SSO against it rather than
standing up a separate account system: employees sign in with the same credentials they already
use for Outlook and Teams. Nothing else in this document is worth building until this is in place.

## 2. Documents at scale, and the permission problem that comes with it

Today, a single PDF is manually committed to the repo and baked into the container image at build
time. That doesn't scale past a handful of files. At company level:

- **Ingestion** pulls from SharePoint and OneDrive via the **Microsoft Graph API** — a connector
  that watches for new and changed documents, instead of a rebuild-the-image-per-document model.
- **The real risk: permissions.** SharePoint already enforces who can open what. A naive RAG
  system indexes everything into one shared pool and answers from it regardless of who's asking —
  which means it can cite a document a given employee couldn't otherwise open in SharePoint. This
  has to be enforced at retrieval time, not assumed away: every candidate piece of evidence is
  checked against the *asking user's* actual Graph permissions, and anything they couldn't already
  open is dropped before it ever reaches the model — not just hidden from the final answer.
  Skipping this is the most common way an enterprise RAG rollout turns into a security incident
  instead of a productivity win.
- This also forces a move off the current "one index file baked into the container" design to a
  real managed vector store with incremental updates and metadata filtering (department,
  sensitivity, date) — Vertex AI Vector Search if the deployment stays on GCP, Azure AI Search
  (which has a built-in SharePoint connector) if it moves to Azure — see §4.

## 3. SAP is a different kind of problem, not just another document source

SAP holds structured operational and financial data, not prose. Pointing the existing PDF pipeline
at it directly is the wrong shape of solution. Two real paths, and they can coexist:

- **Scheduled structured exports** — SAP BW / Datasphere produces a table snapshot, indexed the
  same way the PDF pipeline already indexes table rows today: same citation pattern (system,
  table, field), just a different source. Good for figures that don't need to be live.
- **Live tool-use** — the model is given a function it can call: a read-only SAP OData query,
  invoked when a question needs a current number rather than a batch-exported one. The result is
  cited by system, table, and field exactly like a table row is cited now — the "never invent a
  figure, always cite the exact field" discipline extends to SAP data instead of being a separate,
  less-trustworthy path for it.
- **Worth an explicit position, not a silent gap:** SAP ships its own AI layer (**Joule**, built on
  **SAP AI Core**) for querying SAP data natively. The credible division of labor is this tool
  owning unstructured documents (reports, policies, contracts, board materials) and SAP's own AI
  owning live SAP queries — not reinventing what SAP already provides.

## 4. The platform fork worth deciding explicitly

Everything above is written as "integrate SharePoint and SAP into the current GCP app via API."
The honest alternative is worth naming directly, since identity, documents, and the delivery
surface all already live in Microsoft's ecosystem:

| | **Stay on GCP, integrate via API** | **Rebuild natively on Azure** |
|---|---|---|
| Identity | Federate to Entra ID (extra hop) | Entra ID is native |
| Document search | SharePoint via Graph API + Vertex AI Vector Search | Azure AI Search — built-in SharePoint connector |
| Generation | Vertex AI Gemini (already proven in this deployment) | Azure OpenAI |
| What's preserved | The retrieval/reliability design already built and tested here | Nothing carries over as-is; same design rebuilt on a new stack |
| What's simpler | Nothing structurally — every integration point is a bridge | Fewer bridges — identity, documents, and compute are all one vendor |

This is a real decision, not a foregone conclusion. The case for staying on GCP is "don't discard
working, tested infrastructure"; the case for Azure is "stop building bridges to the ecosystem
your data and identity already live in." Both are defensible — it shouldn't be decided by default.

## 5. Meet people where they already work

A standalone URL is fine for a demo; for adoption, the surface should be where employees already
are — a **Microsoft Teams bot** (Bot Framework + Azure Bot Service calling the same backend) and/or
a **SharePoint web part** — not a separate destination people have to remember to visit.

## 6. Infrastructure, once it's not a free-trial budget

This is where offloading retrieval compute to a managed service (raised earlier, and true here as
well) stops being theoretical: at real company usage, GPU-backed or managed embedding/reranking
clearly earns its cost. Add warm capacity (`min-instances`) so real users don't pay the cold-start
penalty the demo currently accepts, proper autoscaling for concurrent departments, and — if useful
to PPL — per-department cost visibility.

## 7. Governance additions DCBA will likely want on record anyway

Audit logging (who asked what, what was cited, when), a data-retention policy, and a formal
intake/review process for adding new document sources — which is, in effect, DCBA's own review
function made recurring instead of one-time.

## Suggested phased rollout

1. **Identity + pilot** — Entra ID SSO, one department, the current single-document scope.
2. **SharePoint ingestion + permission-aware retrieval** — the connector, the managed vector
   store, and the ACL filter, proven correct before adding more documents than can be manually
   checked.
3. **SAP batch integration** — scheduled exports indexed as table evidence; no live tool-use yet.
4. **SAP live tool-use + Teams/SharePoint delivery** — the model gains the OData query tool; the
   product moves into the surfaces people already use daily.
5. **Infrastructure scale-up** — managed/accelerated retrieval compute, warm capacity, audit
   logging and retention formalized.

Each phase is a natural checkpoint for a DCBA review, not just an engineering milestone.

---

[Live app](https://ppl-enterprise-intelligence-40095824724.us-central1.run.app) ·
[Source](https://github.com/Midnight-W4lker/ppl-enterprise-intelligence) ·
[Architecture review](ARCHITECTURE.md)
