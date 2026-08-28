"""Golden-set eval runner.

Usage:
    python -m tests.run_eval                  # full run, calls Vertex AI for each question
    python -m tests.run_eval --retrieval-only # retrieval checks only: no Vertex calls, no cost

For each question in golden_qa.json this calls the pipeline and checks what can be checked
mechanically: which documents and fiscal years the evidence came from, which pages were cited,
and whether required phrases appear in the answer.

--retrieval-only is the mode to run often. Most multi-document regressions — a question about
FY2023 answered from the FY2025 report, a four-year comparison that only reaches one report, an
out-of-corpus year that silently retrieves a neighbouring one — are visible in the evidence set
alone, so they can be caught without paying for or waiting on generation. The generation-dependent
checks (hedging language, the out-of-range disclaimer) still need a full run.

This does NOT replace human review — it's a fast tripwire, not a guarantee. Expand golden_qa.json
with more real questions (aim for 30-50) covering: plain narrative facts, clean statement-row
lookups in each report, known low-confidence pages (should hedge, not assert), negative controls,
and cross-year comparisons.
"""
import json,sys
from pathlib import Path
from app.rag import RAG
from app.query import analyse


def check(item, res, retrieval_only):
    """Returns (list_of_failures, list_of_notes)."""
    fails = []
    srcs = res.get('sources', [])
    pages = sorted({s['page'] for s in srcs})
    docs = sorted({s['source_file'] for s in srcs})
    years = sorted({y for s in srcs for y in (s.get('period_coverage') or [])})
    plan = res.get('query_plan', {})

    if item.get('expected_page') and item['expected_page'] not in pages:
        fails.append(f"expected page {item['expected_page']} not among cited pages {pages}")
    if item.get('expected_document') and item['expected_document'] not in docs:
        fails.append(f"expected document {item['expected_document']} not among cited {docs}")
    if item.get('expected_min_distinct_documents'):
        n = item['expected_min_distinct_documents']
        if len(docs) < n:
            fails.append(f"expected evidence from >={n} documents, got {len(docs)}: {docs}")
    if item.get('expected_years'):
        missing = [y for y in item['expected_years'] if y not in years]
        if missing:
            fails.append(f"evidence covers no figures for {missing} (covered: {years})")
    if item.get('expected_out_of_range'):
        got = plan.get('out_of_range') or []
        if sorted(got) != sorted(item['expected_out_of_range']):
            fails.append(f"expected out-of-range years {item['expected_out_of_range']}, plan said {got}")
    if not retrieval_only:
        for phrase in item.get('expected_answer_contains', []):
            if phrase.lower() not in (res.get('answer') or '').lower():
                fails.append(f"expected phrase {phrase!r} not found in answer")
    return fails


def main(argv=None):
    argv = list(argv if argv is not None else sys.argv[1:])
    retrieval_only = '--retrieval-only' in argv

    qa = json.loads((Path(__file__).parent / 'golden_qa.json').read_text(encoding='utf8'))
    rag = RAG()
    print(f"Corpus: {rag.coverage}")
    print(f"Mode: {'retrieval only (no Vertex calls)' if retrieval_only else 'full (Vertex AI generation)'}\n")

    passed = 0
    for i, item in enumerate(qa, 1):
        q = item['question']
        if retrieval_only:
            plan = analyse(q, rag.coverage)
            ev, info = rag.retrieve(q, plan)
            res = {'answer': '', 'query_plan': plan.as_dict(), 'retrieval_info': info,
                   'sources': [{'page': r.get('page'), 'source_file': r.get('source_file'),
                                'period_coverage': r.get('period_coverage') or [],
                                'confidence': r.get('layout_confidence', 'high'),
                                'field': r.get('row_label') or r.get('field') or '',
                                'quote': (r.get('body') or '')[:110]} for r in ev]}
        else:
            res = rag.answer(q)

        srcs = res['sources']
        plan = res.get('query_plan', {})
        print(f"=== Q{i}: {q}")
        print(f"    plan: years={plan.get('in_range')} out_of_range={plan.get('out_of_range')} "
              f"multi_year={plan.get('multi_year')}")
        if not retrieval_only:
            print(f"    answer: {res['answer'][:300]}")
        by_doc = {}
        for s in srcs:
            by_doc.setdefault(s['source_file'], []).append(s['page'])
        print(f"    evidence: " + '; '.join(f"{k} p{sorted(set(v))}" for k, v in sorted(by_doc.items())))
        print(f"    confidence levels: {sorted({s.get('confidence','high') for s in srcs})}")

        fails = check(item, res, retrieval_only)
        for f in fails:
            print(f"    [CHECK] {f}")
        if item.get('notes'):
            print(f"    note: {item['notes'][:160]}")
        passed += not fails
        print()

    print(f"{passed}/{len(qa)} auto-checks passed (manual review still required)")
    return 0 if passed == len(qa) else 1


if __name__ == '__main__':
    raise SystemExit(main())
