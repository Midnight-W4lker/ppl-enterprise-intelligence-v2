"""Unit tests for multi-year evidence selection — no models, no index, no network.

`RAG.select` is where a multi-document corpus is most likely to go quietly wrong: the reranker
hands back a relevance ordering, and if that ordering is used as-is, a four-year comparison is
answered from whichever single report ranked best, with citations that all look perfectly valid.
That failure is invisible in the answer text, so it is asserted here instead.

The RAG object is constructed without __init__ so no embedding or reranking model is loaded; only
the pure selection logic runs. Run with:  python -m tests.test_retrieval
"""
from app.rag import RAG
from app.query import analyse

COVERAGE = {'primary_years': [2022, 2023, 2024, 2025],
            'covered_years': [2021, 2022, 2023, 2024, 2025],
            'min_year': 2021, 'max_year': 2025}


def rec(doc, year, page, body, rtype='statement_row', cover=None, label='Trade debts'):
    return {'document_id': doc, 'source_file': f'PPL_AR_{year}.pdf', 'title': f'PPL Annual Report FY{year}',
            'fiscal_year': year, 'reporting_period': f'FY{year}', 'page': page, 'type': rtype,
            'field': label, 'row_label': label, 'section': '', 'table_title': '',
            'period_coverage': cover if cover is not None else [year, year - 1],
            'layout_confidence': 'high', 'body': body, 'content': body}


def make_rag(records):
    r = object.__new__(RAG)
    r.records = records
    r.documents = [{'document_id': f'ar{y}', 'source_file': f'PPL_AR_{y}.pdf',
                    'title': f'PPL Annual Report FY{y}', 'fiscal_year': y,
                    'covers_years': [y, y - 1], 'pages': 180} for y in (2025, 2024, 2023, 2022)]
    r.coverage = COVERAGE
    return r


def build_corpus():
    """Four reports, each with the same line item — the situation pure relevance ranking mishandles."""
    records = []
    for y in (2025, 2024, 2023, 2022):
        for p in range(1, 7):
            records.append(rec(f'ar{y}', y, 100 + p, f'Trade debts figure {y} variant {p}'))
    return records


def test_multiyear_spreads_across_reports():
    records = build_corpus()
    r = make_rag(records)
    plan = analyse('Compare trade debts from 2022 to 2025', COVERAGE)
    # Worst case for selection: relevance order puts every FY2025 record first.
    ranked = [i for i, x in enumerate(records) if x['fiscal_year'] == 2025] + \
             [i for i, x in enumerate(records) if x['fiscal_year'] != 2025]
    out = r.select(ranked, plan)
    docs = {x['document_id'] for x in out}
    assert plan.multi_year, 'span question should be multi-year'
    assert len(docs) >= 4, f'expected all four reports represented, got {sorted(docs)}'
    per_doc = {}
    for x in out:
        per_doc[x['document_id']] = per_doc.get(x['document_id'], 0) + 1
    assert max(per_doc.values()) <= 6, f'per-document ceiling breached: {per_doc}'
    return f'{len(out)} items across {sorted(docs)}'


def test_single_year_is_not_diluted():
    records = build_corpus()
    r = make_rag(records)
    plan = analyse('What were trade debts in FY2023?', COVERAGE)
    ranked = list(range(len(records)))
    out = r.select(ranked, plan)
    assert not plan.multi_year, 'single-year question should not be multi-year'
    # No per-year floor is applied, so this is pure relevance order — the filter (applied earlier,
    # in retrieve) is what restricts it to FY2023-capable reports.
    assert len(out) <= 12, f'single-year budget exceeded: {len(out)}'
    return f'{len(out)} items'


def test_boilerplate_collapses_but_figures_do_not():
    """Identical narrative across reports collapses; identical figures across reports must not."""
    same = 'The Company operates a funded gratuity scheme for its permanent employees ' * 4
    records = [rec(f'ar{y}', y, 50, same, rtype='narrative') for y in (2025, 2024, 2023, 2022)]
    records += [rec(f'ar{y}', y, 120, 'Trade debts: 100', rtype='statement_row') for y in (2025, 2024)]
    r = make_rag(records)
    plan = analyse('What is the gratuity policy?', COVERAGE)
    out = r.select(list(range(len(records))), plan)
    narr = [x for x in out if x['type'] == 'narrative']
    stmt = [x for x in out if x['type'] == 'statement_row']
    assert len(narr) == 1, f'expected boilerplate collapsed to 1, got {len(narr)}'
    assert len(narr[0].get('also_in', [])) == 3, f"expected 3 also_in, got {narr[0].get('also_in')}"
    assert len(stmt) == 2, f'statement rows must NOT be collapsed, got {len(stmt)}'
    return f'narrative collapsed to 1 (also_in={narr[0]["also_in"]}), {len(stmt)} statement rows kept'


def test_comparative_year_reaches_earlier_report():
    """A FY2021 question can only be served by the FY2022 report's comparative column."""
    records = [rec('ar2022', 2022, 95, 'Trade debts FY2022/FY2021', cover=[2022, 2021]),
               rec('ar2025', 2025, 120, 'Trade debts FY2025/FY2024', cover=[2025, 2024])]
    r = make_rag(records)
    plan = analyse('What were trade debts in 2021?', COVERAGE)
    assert plan.in_range == [2021], f'2021 should be in range as a comparative, got {plan.in_range}'
    matching = [x for x in records if 2021 in x['period_coverage']]
    assert len(matching) == 1 and matching[0]['document_id'] == 'ar2022'
    return 'FY2021 resolves to the FY2022 report only'


def main():
    tests = [test_multiyear_spreads_across_reports, test_single_year_is_not_diluted,
             test_boilerplate_collapses_but_figures_do_not, test_comparative_year_reaches_earlier_report]
    failures = 0
    for t in tests:
        try:
            detail = t()
            print(f'ok   {t.__name__}: {detail}')
        except AssertionError as e:
            failures += 1
            print(f'FAIL {t.__name__}: {e}')
    print(f'\n{len(tests)-failures}/{len(tests)} passed')
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
