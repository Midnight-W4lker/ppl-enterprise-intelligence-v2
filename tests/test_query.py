"""Unit tests for query-year parsing — no models, no index, no network, runs in milliseconds.

This is the cheapest place to catch the highest-consequence multi-year bug: mis-reading which
fiscal year a question is about sends retrieval to the wrong annual report, and the answer that
comes back is confidently, citably wrong. Run with:  python -m tests.test_query
"""
from app.query import analyse, extract_years

COVERAGE = {'primary_years': [2022, 2023, 2024, 2025],
            'covered_years': [2021, 2022, 2023, 2024, 2025]}

YEAR_CASES = [
    ("What was profit after tax in FY2023?", [2023]),
    ("What was profit after tax in FY 2023?", [2023]),
    ("profit after tax in 2023", [2023]),
    # PPL's own house style for a fiscal year: labelled by the year it ENDS in.
    ("What was PPL's profit after tax as a percentage of net sales in FY 2024-25?", [2025]),
    ("revenue for FY 2022-23", [2023]),
    ("revenue for 2021-22", [2022]),
    # ...whereas a full four-digit pair is a span, not a single fiscal year.
    ("Compare revenue from 2022 to 2025", [2022, 2023, 2024, 2025]),
    ("Compare revenue between 2022 and 2024", [2022, 2023, 2024]),
    ("revenue 2022-2024", [2022, 2023, 2024]),
    ("FY22 vs FY25 dividend", [2022, 2025]),
    ("What are the principal risks?", []),
]

PLAN_CASES = [
    # (question, expected in_range, expected out_of_range, expected multi_year)
    ("What was profit after tax in FY2023?", [2023], [], False),
    ("Compare profit after tax across years", [2022, 2023, 2024, 2025], [], True),
    ("What is the trend in sales revenue?", [2022, 2023, 2024, 2025], [], True),
    ("Show revenue for the last three years", [2023, 2024, 2025], [], True),
    ("What was revenue in 2019?", [], [2019], False),
    ("Compare 2021 and 2025 revenue", [2021, 2025], [], True),
    ("What was the latest reported profit after tax?", [2025], [], False),
    ("What are the principal risks?", [], [], False),
    ("Revenue in every year reported", [2022, 2023, 2024, 2025], [], True),
]


def main():
    failures = 0
    for q, expected in YEAR_CASES:
        got = extract_years(q)
        ok = got == expected
        failures += not ok
        print(f"{'ok  ' if ok else 'FAIL'} extract_years({q!r}) -> {got}" + ('' if ok else f'  expected {expected}'))

    for q, in_range, out_range, multi in PLAN_CASES:
        p = analyse(q, COVERAGE)
        ok = p.in_range == in_range and p.out_of_range == out_range and p.multi_year == multi
        failures += not ok
        print(f"{'ok  ' if ok else 'FAIL'} analyse({q!r}) -> in={p.in_range} out={p.out_of_range} multi={p.multi_year}"
              + ('' if ok else f'  expected in={in_range} out={out_range} multi={multi}'))

    total = len(YEAR_CASES) + len(PLAN_CASES)
    print(f"\n{total - failures}/{total} passed")
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
