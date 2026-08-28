"""Document registry — the single source of truth for *what is in the corpus*.

With one document, "which report is this evidence from" was never a question worth asking, so the
answer lived implicitly in `meta()` inside ingest.py. With four annual reports (FY2022-FY2025) it
becomes the central question, because almost every fact in the corpus now exists in several
near-identical forms across several reports, and telling them apart is the whole job:

  * PPL's fiscal year ends 30 June, so "FY2024" means the year ended 30 June 2024.
  * Every annual report restates the PRIOR year as a comparative column, so the FY2024 revenue
    figure appears in BOTH the FY2024 report (primary) and the FY2025 report (comparative).
  * The "six years at a glance"/highlights tables reach back further still, so a single row in the
    FY2025 report can legitimately carry FY2020 figures.

Retrieval and citation both depend on those three facts being explicit rather than inferred at
query time, so they are resolved once, here, and travel with every evidence record.
"""
import hashlib,json,re
from pathlib import Path
from .config import RAW_DIR,FISCAL_YEAR_END_MONTH,FISCAL_YEAR_END_DAY

YEAR_RE=re.compile(r'\b(19[89]\d|20[0-4]\d)\b')

def years_in(text):
 """Every plausible 4-digit year in a string, as ints. Deliberately bounded to 1980-2049 so page
 numbers, figures in thousands ('47,959' -> no match) and note references don't masquerade as
 years. Used for both table column headers and narrative bodies."""
 return sorted({int(y) for y in YEAR_RE.findall(text or '')})

def fy_label(y): return f'FY{y}' if y else None

def file_fingerprint(path):
 """Content hash of a PDF, used to key the per-document ingest cache. Reads in blocks so an 87MB
 report doesn't get pulled into memory just to be hashed."""
 h=hashlib.sha1()
 with open(path,'rb') as f:
  for block in iter(lambda:f.read(1<<20),b''): h.update(block)
 return h.hexdigest()[:16]

def doc_key(stem):
 """Short, stable, human-readable document id ('PPL_AR_2025' -> 'ar2025'). Deliberately readable
 rather than a hash: it prefixes every evidence id ('ar2025:p90:t1:r4'), so a malformed citation
 or a mis-attributed figure is diagnosable by eye, in a log line, from the model's own output."""
 s=re.sub(r'[^a-z0-9]+','',stem.lower().replace('ppl','',1))
 return s or hashlib.sha1(stem.encode()).hexdigest()[:8]

def load_manifest(raw_dir=None):
 p=Path(raw_dir or RAW_DIR)/'manifest.json'
 if not p.exists(): return {}
 try:
  m=json.loads(p.read_text(encoding='utf8'))
  return {k:v for k,v in m.items() if not k.startswith('_')}
 except Exception: return {}

def describe(path,manifest=None,pages=None):
 """Resolve one PDF into its registry entry. Filename-derived defaults, manifest overrides win —
 regex on filenames is fine for a handful of consistently-named reports and a liability past that,
 so data/raw/manifest.json is authoritative wherever it speaks."""
 manifest=manifest or {}
 ov=manifest.get(path.name,{}); stem=path.stem; lo=stem.lower()
 ym=YEAR_RE.search(lo); qm=re.search(r'q([1-4])',lo)
 fy=ov.get('fiscal_year') or (int(ym.group(1)) if ym else None)
 q=ov.get('reporting_period') or (f'Q{qm.group(1)}' if qm else None)
 # Split on non-alphanumerics before matching type tokens: 'ppl_ar_2022' has no word boundary
 # around 'ar' (underscore is a word character), so a \bar\b test silently mis-typed every report
 # in this corpus as a generic 'report'.
 toks=set(re.split(r'[^a-z0-9]+',lo))
 typ=ov.get('document_type') or ('annual_report' if ('annual' in toks or 'ar' in toks) else
   ('quarterly_report' if q else ('financial_statement' if 'financial' in toks else
   ('investor_presentation' if ('presentation' in toks or 'investor' in toks) else 'report'))))
 period=q or fy_label(fy)
 # An annual report always restates the immediately preceding year as a comparative column. That
 # is a guaranteed floor, not a ceiling — highlights/six-year-summary tables reach further back,
 # and those are picked up per-record from the actual column headers during extraction.
 comparative=ov.get('comparative_years') or ([fy-1] if fy and typ=='annual_report' else [])
 covers=sorted({y for y in ([fy]+list(comparative)) if y},reverse=True)
 title=ov.get('title') or (f"PPL Annual Report {period}" if typ=='annual_report' and period else stem.replace('_',' '))
 return {
  'document_id':doc_key(stem),'source_file':path.name,'document_name':stem,'title':title,
  'document_type':typ,'fiscal_year':fy,'reporting_period':period,
  'fiscal_year_end':(f'{fy}-{FISCAL_YEAR_END_MONTH:02d}-{FISCAL_YEAR_END_DAY:02d}' if fy else None),
  'comparative_years':comparative,'covers_years':covers,'pages':pages,
  'content_hash':file_fingerprint(path)}

def registry(raw_dir=None):
 """Every PDF under data/raw/, newest fiscal year first. Sort order matters downstream: it is what
 makes the most recent report the default in the viewer and the tie-break winner when the same
 fact is available from several reports."""
 raw=Path(raw_dir or RAW_DIR); manifest=load_manifest(raw)
 docs=[describe(p,manifest) for p in sorted(raw.rglob('*.pdf'))]
 return sorted(docs,key=lambda d:(-(d['fiscal_year'] or 0),d['source_file']))

def coverage(docs):
 """What the corpus can and cannot be asked about — handed verbatim to the model so that an
 out-of-range year ('what was revenue in 2019?') is answered with the actual boundary rather than
 with whatever the nearest-looking evidence happens to be."""
 primary=sorted({d['fiscal_year'] for d in docs if d['fiscal_year']})
 comparative=sorted({y for d in docs for y in d['covers_years']})
 return {'documents':len(docs),'primary_years':primary,'covered_years':comparative,
  'min_year':min(comparative) if comparative else None,'max_year':max(comparative) if comparative else None}
