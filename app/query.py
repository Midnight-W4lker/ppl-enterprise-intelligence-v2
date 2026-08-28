"""Deterministic query analysis — works out which fiscal years a question is about, before any
retrieval happens.

Why this exists: with a single report, "what was profit after tax?" had exactly one possible
answer. With FY2022-FY2025 indexed, the same question has four, and the near-identical wording of
a revenue row across four annual reports means pure semantic similarity cannot separate them —
embeddings see "Sales revenue: 202,164,553" in the FY2022 report and "Sales revenue: 233,631,405"
in the FY2024 report as almost the same sentence. The year is the discriminating signal and it has
to be read out of the question explicitly.

Deliberately rule-based rather than an LLM call: it runs on every query, it must be fast, free and
reproducible, and "which years did the user name" is a parsing problem, not a reasoning one. An
LLM pre-pass here would add latency and cost to every request and introduce a second thing that
can hallucinate upstream of retrieval.
"""
import re

WORD_NUM={'one':1,'two':2,'three':3,'four':4,'five':5,'six':6,'seven':7,'eight':8,'nine':9,'ten':10}

# --- intent cues -------------------------------------------------------------------------------
COMPARE_RE=re.compile(r'\b(compare[ds]?|comparison|versus|vs\.?|against|trend|trends|trajectory|growth|decline|increase|decrease|change[ds]?|movement|year[- ]on[- ]year|yoy|y/y|cagr|over time|across (?:the )?years|each year|every year|year by year|historical|history|since|evolution|progress(?:ion)?)\b',re.I)
LATEST_RE=re.compile(r'\b(latest|most recent|current|this year|newest|last year)\b',re.I)
RELATIVE_RE=re.compile(r'\b(?:last|past|previous|recent|trailing)\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:fiscal |financial |full )?years?\b',re.I)
ALL_YEARS_RE=re.compile(r'\b(all (?:the )?years|all (?:the )?reports|every (?:report|year)|full history|entire period|whole period|across (?:all )?(?:the )?(?:reports|corpus))\b',re.I)

# --- year cues ---------------------------------------------------------------------------------
# Order matters — the most specific pattern has to win, because the same characters mean different
# things at different widths. "2022-2025" is a SPAN of four fiscal years; "2024-25" is a SINGLE
# fiscal year (PPL's own house style for the year ended 30 June 2025, as used in its reports and
# in the existing golden set: "FY 2024-25"). Getting this backwards silently retrieves the wrong
# report, which is exactly the failure this module exists to prevent.
SPAN_RE=re.compile(r'\b(?:fy\s*)?(20[0-4]\d)\s*(?:to|through|until|till|[-–—])\s*(?:fy\s*)?(20[0-4]\d)\b',re.I)
# "between 2022 and 2024" is inclusive of 2023; a bare "2022 and 2024" is not — that names two
# specific endpoints to compare. The word "between" is the whole difference, so it gets its own
# pattern rather than being folded into the generic span above.
BETWEEN_RE=re.compile(r'\bbetween\s+(?:fy\s*)?(20[0-4]\d)\s+and\s+(?:fy\s*)?(20[0-4]\d)\b',re.I)
SPLIT_FY_RE=re.compile(r'\b(?:fy|fiscal year|financial year)?\s*(20[0-4]\d)\s*[-–—/]\s*(\d{2})\b',re.I)
SHORT_FY_RE=re.compile(r'\bfy\s*[\'’]?(\d{2})\b',re.I)
PLAIN_YEAR_RE=re.compile(r'\b(?:fy|fiscal year|financial year|year ended|year ending|as at|as of)?\s*(20[0-4]\d)\b',re.I)

class QueryPlan:
 """What retrieval needs to know about a question, resolved once and passed down."""
 def __init__(self,query,years,multi_year,compare,wants_all,explicit,in_range,out_of_range,relative_n=None):
  self.query=query; self.years=years; self.multi_year=multi_year; self.compare=compare
  self.wants_all=wants_all; self.explicit=explicit; self.in_range=in_range
  self.out_of_range=out_of_range; self.relative_n=relative_n
 @property
 def year_filter(self):
  """Years usable as a retrieval filter — only those the corpus can actually serve. Requesting a
  year we don't hold must never narrow retrieval to nothing; it's reported to the user instead."""
  return self.in_range
 def as_dict(self):
  return {'years':self.years,'in_range':self.in_range,'out_of_range':self.out_of_range,
   'multi_year':self.multi_year,'comparison':self.compare,'wants_all_years':self.wants_all,
   'years_explicit':self.explicit,'relative_window':self.relative_n}

def _consume(text,pattern,fn,found):
 """Apply one year pattern and blank out what it matched, so a later, broader pattern can't
 re-read the same characters as a different kind of year reference."""
 out=[]
 def sub(m):
  fn(m,found); return ' '*len(m.group(0))
 return pattern.sub(sub,text)

def extract_years(q):
 """All fiscal years named in a question, using PPL's own conventions."""
 found=set(); t=q
 span=lambda m,f:f.update(range(min(int(m.group(1)),int(m.group(2))),max(int(m.group(1)),int(m.group(2)))+1))
 t=_consume(t,BETWEEN_RE,span,found)
 t=_consume(t,SPAN_RE,span,found)
 # "2024-25" / "FY2022-23" — a single year, labelled by the fiscal year it ENDS in.
 t=_consume(t,SPLIT_FY_RE,lambda m,f:f.add(int(m.group(1))+1 if int(m.group(2))==(int(m.group(1))+1)%100 else int(m.group(1))),found)
 t=_consume(t,SHORT_FY_RE,lambda m,f:f.add(2000+int(m.group(1))),found)
 t=_consume(t,PLAIN_YEAR_RE,lambda m,f:f.add(int(m.group(1))),found)
 return sorted(found)

def analyse(q,coverage):
 """Turn a raw question into a QueryPlan against what the corpus actually covers.

 `coverage` is app.corpus.coverage(...) — primary_years are the years each report is *about*,
 covered_years additionally includes prior-year comparative columns."""
 q=q or ''
 primary=sorted(coverage.get('primary_years') or [])
 covered=sorted(coverage.get('covered_years') or primary)
 years=extract_years(q); explicit=bool(years)
 compare=bool(COMPARE_RE.search(q)); wants_all=bool(ALL_YEARS_RE.search(q)); relative_n=None

 rel=RELATIVE_RE.search(q)
 if rel:
  raw=rel.group(1).lower(); n=int(raw) if raw.isdigit() else WORD_NUM.get(raw,0)
  if n>0:
   relative_n=n
   years=sorted(set(years)|set(primary[-n:]))
 if wants_all: years=sorted(set(years)|set(primary))
 # "latest"/"most recent" only pins a year when the question didn't already name one — otherwise
 # "the most recent figure for FY2023" would wrongly drag FY2025 into the filter alongside it.
 if not years and LATEST_RE.search(q) and primary: years=[primary[-1]]

 in_range=[y for y in years if y in covered]
 out_of_range=[y for y in years if y not in covered]
 # A comparison question with no year named at all ("compare revenue across years", "what's the
 # trend in profit") is implicitly about the whole corpus — otherwise it would retrieve whatever
 # single report happened to rank highest and answer a multi-year question from one year's data.
 if compare and not in_range and not out_of_range: in_range=list(primary); years=list(primary)
 multi_year=len(in_range)>1 or wants_all or (compare and len(in_range)>=1)
 return QueryPlan(q,years,multi_year,compare,wants_all,explicit,in_range,out_of_range,relative_n)
