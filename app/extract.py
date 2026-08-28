"""PDF -> evidence records. Split out of ingest.py, which is now the orchestrator.

What changed for the multi-year corpus, and why — each of these was measured against the four
reports, not assumed:

1. A detected "table" now has to look like a table. PyMuPDF returns a table object for any region
   its layout analysis can fence off, and on designed annual-report pages (contents spread, "core
   values", "at a glance" infographics) that means a whole page of prose comes back as a 1x2 table
   whose cells are 700-3800 characters of text. The old code treated any such table with multi-line
   cells as a low-confidence financial table: it stamped the text "do NOT state a specific figure
   from this evidence as fact", AND excluded that text from narrative indexing, AND left the page
   looking empty enough to be reported as an un-indexed image page. On the FY2022 report that
   misfired on 123 of 176 pages. Validation (`looks_like_table`) now rejects those regions, and
   their text flows into normal high-confidence narrative instead.

2. Section headings are recovered from font size. None of the four PDFs carries a PDF outline
   (`get_toc()` returns 0 entries for all of them), so section context — which is what tells
   "Directors' Report" apart from "Notes to the Financial Statements" when both discuss the same
   figure — is derived from typography instead.

3. Running headers/footers are dropped. Every page carries boilerplate ("Annual Report 2022 09",
   "BETTER TOMORROW"), which otherwise appears in every chunk of every page and dilutes both the
   embedding and the BM25 term statistics.

4. Every record carries the fiscal years it actually speaks about (`period_coverage`), read from
   the table's own column headers where possible. This is the field that lets a question about
   FY2023 reach the FY2023 column of a table printed in the FY2024 report.

5. Every record's indexed text is prefixed with its document, period, section and page. Four
   reports state the same line items in near-identical wording; without the period in the indexed
   string, nothing in the embedding or the keyword index distinguishes FY2022 revenue from FY2024
   revenue, and retrieval degenerates to "any year, whichever ranked highest".
"""
import re,statistics,time
import fitz
from .config import (CHUNK_WORDS,CHUNK_OVERLAP,ENABLE_OCR,TABLE_MIN_ROWS,TABLE_MIN_COLS,
 TABLE_MAX_MEDIAN_CELL_CHARS,TABLE_MIN_NUMERIC_FRACTION,TABLE_PAGE_TIME_BUDGET,TABLE_DOC_TIME_BUDGET)
from .corpus import years_in

def clean(x): return re.sub(r'\s+',' ',x or '').strip()

def plausible_years(text,fiscal_year,back=8):
 """Years mentioned in narrative text, bounded to a sensible reporting horizon.

 Prose pages are full of four-digit numbers that are not periods — page-number runs on a contents
 spread, licence and lease references, block identifiers. Anything older than a report's realistic
 comparative horizon is far more likely to be one of those than a period the page is reporting on,
 and letting it through widens the year filter with entries that cannot help it."""
 ys=years_in(text)
 if not fiscal_year: return ys
 return [y for y in ys if fiscal_year-back<=y<=fiscal_year+1]

NUMERIC_RE=re.compile(r'^[\d,()\.\-–—%\s]+$')
def is_numeric(s):
 s=(s or '').strip()
 return s=='' or bool(NUMERIC_RE.match(s))

UNIT_RE=re.compile(r'\(?\b(rupees|rs\.?)\s*(in\s*)?(thousand|thousands|million|millions|billion|billions|\'?000)\b\)?|\bUS\$?\s*(in\s*)?(thousand|million|billion)s?\b|\bin\s*(thousand|million|billion)s?\b',re.I)
PCT_RE=re.compile(r'\bpercentage|\bpercent\b|%')

def page_lines(page):
 """All text lines on a page as dicts carrying position and typography, in the order PyMuPDF's
 layout engine emits them. Font size and weight are kept because they are the only remaining signal
 for section headings once we know none of these PDFs has an outline."""
 d=page.get_text('dict'); out=[]
 for block in d.get('blocks',[]):
  for line in block.get('lines',[]) or []:
   spans=line.get('spans',[]) or []
   text=''.join(sp.get('text','') for sp in spans).strip()
   if not text: continue
   size=max((sp.get('size',0) for sp in spans),default=0)
   bold=any('bold' in (sp.get('font','') or '').lower() or (sp.get('flags',0)&(1<<4)) for sp in spans)
   out.append({'bbox':line['bbox'],'text':text,'size':round(size,1),'bold':bold})
 return out

def x_overlaps(a,b): return not (a[2]<b[0] or a[0]>b[2])
def inside(inner,outer,pad=6):
 """Is `inner` substantially within `outer`? Used to suppress generic table detections that overlap
 a region already rebuilt exactly by the statement reconstructor."""
 return (inner[0]>=outer[0]-pad and inner[2]<=outer[2]+pad
  and inner[1]>=outer[1]-pad and inner[3]<=outer[3]+pad)

# ---------------------------------------------------------------------------------------------
# document-level typography + boilerplate
# ---------------------------------------------------------------------------------------------
def body_size(all_lines):
 """The document's dominant body-text size, weighted by how much text is set in it — the baseline
 a heading has to stand above."""
 weight={}
 for ln in all_lines: weight[ln['size']]=weight.get(ln['size'],0)+len(ln['text'])
 return max(weight,key=weight.get) if weight else 10.0

def running_boilerplate(pages_lines,min_share=0.25):
 """Text that repeats in the top/bottom margin of a quarter or more of the pages — the running
 header/footer. Digits are masked first so 'Annual Report 2022 09' and 'Annual Report 2022 11'
 collapse to the same template rather than looking like 143 distinct lines."""
 counts={}; n=len(pages_lines) or 1
 for lines,h in pages_lines:
  for ln in lines:
   y0,y1=ln['bbox'][1],ln['bbox'][3]
   if y1<=h*0.08 or y0>=h*0.92:
    key=re.sub(r'\d+','#',ln['text']).strip().lower()
    if len(key)>3: counts.setdefault(key,set()).add(id(lines))
 return {k for k,v in counts.items() if len(v)>=max(3,int(n*min_share))}

def is_boilerplate(text,boiler):
 return re.sub(r'\d+','#',text).strip().lower() in boiler

def looks_like_words(t):
 """Is this line actual prose, or extraction noise?

 The older reports contain rotated artwork labels and stray marks that PyMuPDF renders as
 large-font 'text' — 'ffy~ ~~', 'umN: AR20221020226.Jdp 35', 'i zo'. Set large, they out-rank the
 real title and become the page's section, which then prefixes every chunk on that page and is
 shown as citation context. Requiring mostly-alphabetic content and at least two real words is
 enough to drop them without touching genuine headings."""
 t=(t or '').strip()
 if len(t)<4: return False
 alpha=sum(1 for c in t if c.isalpha() or c.isspace())
 words=[w for w in re.split(r'\s+',t) if len(re.sub(r'[^A-Za-z]','',w))>=2]
 return alpha/len(t)>=0.72 and len(words)>=2

def is_heading(ln,base):
 t=ln['text'].strip()
 if len(t)<3 or len(t.split())>12 or is_numeric(t): return False
 if t.endswith(('.',',',';')): return False
 big=ln['size']>=base*1.22
 # Bold body text is common in these reports (lead paragraphs, emphasised sentences), so bold alone
 # is not enough — it has to be set noticeably larger than the body as well.
 boldish=ln['bold'] and ln['size']>=base*1.18
 caps=t.isupper() and len(t.split())<=8 and ln['size']>=base*0.95
 return bool(big or boldish or caps)

def page_heading(lines,base):
 """This page's section title.

 Takes the largest heading on the page rather than the first, and joins the consecutive lines set
 at that same size — annual-report statement titles are typeset across two or three lines
 ('CONSOLIDATED STATEMENT OF' / 'FINANCIAL POSITION'), and keeping only the first line yields a
 section called 'CONSOLIDATED', which is useless as citation context and worse than useless as
 retrieval signal."""
 heads=[ln for ln in lines if is_heading(ln,base) and looks_like_words(ln['text'])]
 if not heads: return None
 top=max(ln['size'] for ln in heads)
 group=[ln for ln in heads if ln['size']>=top-0.2]
 group.sort(key=lambda l:(l['bbox'][1],l['bbox'][0]))
 parts=[]; anchor=group[0]
 for i,ln in enumerate(group):
  if i and ln['bbox'][1]-group[i-1]['bbox'][3]>group[i-1]['size']*1.2: break
  # Only continue a title downwards, never sideways. A page can carry two statements side by side,
  # and their titles sit at the same size on the same bands: joined in reading order they produce
  # either one title repeated ('NOTES TO AND FORMING PART OF THE NOTES TO AND FORMING PART OF
  # THE ... STATEMENTS ... STATEMENTS') or two different ones welded together ('CONSOLIDATED
  # STATEMENT OF FINANCIAL POSITION PROFIT OR LOSS'). Requiring each line to sit under the first
  # one keeps a multi-line title intact while ignoring its neighbour across the spread.
  if i and not x_overlaps(ln['bbox'],anchor['bbox']): continue
  t=clean(ln['text'])
  if t and t.lower() not in ' '.join(parts).lower(): parts.append(t)
 head=clean(' '.join(parts))
 return head[:90].rsplit(' ',1)[0] if len(head)>90 else head

# ---------------------------------------------------------------------------------------------
# table validation
# ---------------------------------------------------------------------------------------------
def table_profile(rows):
 cells=[c for r in rows for c in (r or []) if c is not None]
 nonempty=[c for c in cells if c.strip()]
 if not nonempty: return None
 lens=[len(c) for c in nonempty]
 return {'rows':len(rows),'cols':max((len(r) for r in rows),default=0),
  'median_len':statistics.median(lens),'max_len':max(lens),
  'numeric_fraction':sum(1 for c in nonempty if is_numeric(c))/len(nonempty),
  'compressed_cells':sum(1 for c in nonempty if c.count('\n')>=2)}

def looks_like_table(prof):
 """Does this region behave like a financial table, or is it prose the layout engine boxed?

 Thresholds come from profiling every detected table in the FY2022 and FY2024 reports: genuine
 statement/note tables are mostly numeric with short cells, while the spurious regions run to
 median cell lengths of 700-3800 characters at 0% numeric content. The gap between the two
 populations is wide, so these do not need to be finely tuned to separate them."""
 if not prof: return False
 return (prof['rows']>=TABLE_MIN_ROWS and prof['cols']>=TABLE_MIN_COLS
  and prof['median_len']<=TABLE_MAX_MEDIAN_CELL_CHARS
  and prof['numeric_fraction']>=TABLE_MIN_NUMERIC_FRACTION)

class TableDetector:
 """Finds table regions, under a per-document time budget.

 The default `lines` strategy is the layout-accurate one, but its per-page cost is unpredictable
 and unbounded, and ingest runs inside a Cloud Build step with a hard timeout — a document that
 happens to be slow must not be able to fail the whole deployment. So the budget is spent
 greedily: pages get the accurate strategy until the document's allowance runs out, after which
 the remainder fall back to the cheap text strategy.

 The budget cannot interrupt a call already in progress, so worst case is one over-budget page
 plus the allowance, not an unbounded hang — and every page that ran degraded is reported, so a
 corpus that is quietly losing table fidelity shows up in the index metadata instead of looking
 like clean output."""
 def __init__(self,budget): self.budget=budget; self.spent=0.0
 def detect(self,page):
  """Returns (tables, degraded_reason)."""
  if self.spent>=self.budget:
   try: return page.find_tables(strategy='text').tables,'budget_exhausted_text_strategy'
   except Exception: return [],'table_detection_failed'
  t0=time.time()
  try:
   tables=page.find_tables().tables
   el=time.time()-t0; self.spent+=el
   return tables,('slow_page' if el>TABLE_PAGE_TIME_BUDGET else None)
  except Exception:
   self.spent+=time.time()-t0
  try: return page.find_tables(strategy='text').tables,'fallback_text_strategy'
  except Exception: return [],'table_detection_failed'

def extract_rows(t):
 try: rows=t.extract()
 except Exception: return None
 return rows or None

def retry_text_strategy(page,bbox,cache):
 """Re-run detection over just this region with the text-based strategy. Recovers real tables whose
 cells the default strategy merged into multi-line blobs — measured to turn a 1-row-of-blobs result
 into a properly aligned grid on the pages where it applies.

 The result is cached per page: a page can carry a dozen candidate regions, and re-running a
 full-page detection once per region made ingest several times slower for identical output."""
 if 'tables' not in cache:
  try: cache['tables']=page.find_tables(strategy='text').tables
  except Exception: cache['tables']=[]
 try:
  for t in cache['tables']:
   if x_overlaps(t.bbox,bbox) and not (t.bbox[3]<bbox[1] or t.bbox[1]>bbox[3]):
    rows=extract_rows(t)
    if rows: return t,rows
 except Exception: pass
 return None,None

# ---------------------------------------------------------------------------------------------
# captions, labels, units, column years
# ---------------------------------------------------------------------------------------------
def find_caption(lines,table_bbox,max_gap=28):
 """Text line directly above the table (same x-range, small y-gap) that isn't itself numeric —
 usually the table caption or a unit annotation like 'Rupees in thousand'."""
 tx0,ty0,tx1,ty1=table_bbox; best=None; best_dist=1e9
 for ln in lines:
  bx0,by0,bx1,by1=ln['bbox']
  if by1<=ty0+1 and (ty0-by1)<max_gap and x_overlaps(ln['bbox'],table_bbox) and not is_numeric(ln['text']):
   if (ty0-by1)<best_dist: best_dist=ty0-by1; best=ln['text']
 return best

def find_units(lines,table_bbox,caption,max_gap=90):
 """The unit annotation governing a table ('Rupees in thousand', 'Rs in million').

 This matters more across four reports than it did within one: comparing a FY2022 figure printed
 in millions against a FY2025 figure printed in thousands is a 1000x error that reads as perfectly
 plausible, so the unit travels with the evidence and the model is told to reconcile it."""
 if caption and UNIT_RE.search(caption): return clean(UNIT_RE.search(caption).group(0))
 ty0=table_bbox[1]
 for ln in lines:
  if ln['bbox'][3]<=ty0+1 and (ty0-ln['bbox'][3])<max_gap and UNIT_RE.search(ln['text']):
   return clean(UNIT_RE.search(ln['text']).group(0))
 return ''

def find_units_near(lines,y,x0,x1,span=30):
 """Unit annotation belonging to a reconstructed statement.

 These pages print '(Rupees in thousand)' immediately BELOW the year headers, between them and the
 first row — not above the block like a caption — so the caption-style search above the region
 misses it entirely. Getting this right matters specifically for cross-year comparison, where the
 unit is what stops a thousands figure being compared against a millions one."""
 best=None; bestd=1e9
 for ln in lines:
  cy=(ln['bbox'][1]+ln['bbox'][3])/2
  if abs(cy-y)>span or not x_overlaps(ln['bbox'],(x0,0,x1,0)): continue
  m=UNIT_RE.search(ln['text'])
  if m and abs(cy-y)<bestd: bestd=abs(cy-y); best=clean(m.group(0))
 return best or ''

def column_years(heads,caption,lines,table_bbox):
 """Fiscal year per column, read from the header row where the report prints one.

 PPL's statements head their columns '2025'/'2024' or 'June 30, 2025'. Recovering that mapping is
 what makes "revenue in FY2024" resolvable from a table printed in the FY2025 report instead of
 silently returning the FY2025 column."""
 out=[years_in(h) for h in heads]
 if any(out): return [ys[0] if ys else None for ys in out]
 # Header row carried no years (merged/blank header cells are common) — fall back to the caption
 # and the lines immediately above, which is where the year strip usually sits in these layouts.
 near=[caption or '']+[ln['text'] for ln in lines
  if ln['bbox'][3]<=table_bbox[1]+1 and (table_bbox[1]-ln['bbox'][3])<60 and x_overlaps(ln['bbox'],table_bbox)]
 ys=sorted({y for s in near for y in years_in(s)},reverse=True)
 return ys if ys else []

# ---------------------------------------------------------------------------------------------
# financial-statement reconstruction
# ---------------------------------------------------------------------------------------------
# This is the highest-value extraction path in the pipeline, because it is the one that covers the
# statements themselves — the balance sheet, the P&L, the cash flow statement and the notes.
#
# PPL typesets those pages as a label column, a note-reference column, and two right-aligned year
# columns, with NO ruled cells. PyMuPDF's table finder consequently returns only the numeric block,
# with the row labels missing entirely (they sit in a separate text region to its left) and several
# rows' figures merged into single newline-joined cells. Profiled on the FY2024 report, the
# consolidated statement of financial position came back as `rows=10 cols=2` holding
# '137,879,752\n123,731\n64,054,255...' — every figure present, every label gone, alignment
# unrecoverable. The honest fallback for that shape is the low-confidence "do not quote" record,
# which means the most-asked-about numbers in the corpus were the ones the system refused to state.
#
# Rebuilding the rows from text geometry recovers them exactly: lines that share a horizontal band
# form a row, the leftmost non-numeric run is its label, and each figure belongs to the year column
# whose right edge it is aligned to (these columns are right-aligned, so matching right edges is
# far more reliable than matching left edges or midpoints).
PERIOD_HEAD_RE=re.compile(r'^(?:for the )?(?:year|period|quarter)?\s*(?:ended|ending)?\s*,?\s*(?:as at\s*)?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*\d{0,2},?\s*(20[0-4]\d)$|^(20[0-4]\d)$|^(?:fy)\s*(20[0-4]\d)$',re.I)
VALUE_RE=re.compile(r'^\(?-?[\d,]+(?:\.\d+)?\)?$|^-$|^–$')
# Column furniture that sits in the label region but names a column rather than a row — it would
# otherwise be swept into the first row's label ("Note Revenue from contracts with customers").
COLUMN_FURNITURE_RE=re.compile(r'^(notes?|\(?rupees?\s+in\s+\w+\)?|\(?rs\.?\s*in\s*\w+\)?|%|percent(age)?)$',re.I)

def is_value(t):
 t=(t or '').strip()
 return bool(VALUE_RE.match(t))

def period_header_year(text):
 m=PERIOD_HEAD_RE.match((text or '').strip().rstrip(':'))
 if not m: return None
 return int(next(g for g in m.groups() if g))

def band(lines,tol=3.5):
 """Group lines into horizontal rows by vertical centre."""
 rows=[]
 for ln in sorted(lines,key=lambda l:((l['bbox'][1]+l['bbox'][3])/2,l['bbox'][0])):
  c=(ln['bbox'][1]+ln['bbox'][3])/2
  if rows and abs(c-rows[-1][0])<=tol: rows[-1][1].append(ln)
  else: rows.append([c,[ln]])
 return [sorted(r[1],key=lambda l:l['bbox'][0]) for r in rows]

def column_sets(lines):
 """Locate each statement's year-column header band.

 A page can carry two statements side by side (the FY2024 report prints profit-or-loss and
 comprehensive-income on one spread), so this returns one entry per independent column group,
 ordered left to right, along with the x boundary that separates each group's labels from the
 previous group's figures."""
 sets=[]
 for row in band(lines):
  heads=[(ln,period_header_year(ln['text'])) for ln in row]
  heads=[(ln,y) for ln,y in heads if y]
  if len(heads)<2: continue
  # Split this band into groups whose columns sit adjacent to each other; a large horizontal gap
  # means these belong to two different statements printed side by side.
  groups=[[heads[0]]]
  for prev,cur in zip(heads,heads[1:]):
   gap=cur[0]['bbox'][0]-prev[0]['bbox'][2]
   if gap>=120: groups.append([])
   groups[-1].append(cur)
  for g in groups:
   if len(g)>=2:
    sets.append({'y':max(ln['bbox'][3] for ln,_ in g),'cols':[{'x0':ln['bbox'][0],'x1':ln['bbox'][2],'year':y,'text':ln['text']} for ln,y in g]})
 return sorted(sets,key=lambda s:(s['cols'][0]['x0'],s['y']))

def assign_column(ln,cols,tol=18):
 """Match a figure to its year column by right edge — these columns are right-aligned, so the
 right edge is stable while the left edge moves with the width of the number."""
 best=None; bestd=tol
 for i,c in enumerate(cols):
  d=abs(ln['bbox'][2]-c['x1'])
  if d<bestd: bestd=d; best=i
 return best

def _spans(s): return min(c['x0'] for c in s['cols']),max(c['x1'] for c in s['cols'])

def reconstruct_statement(lines,base):
 """Rebuild label -> (year, value) rows from page geometry. Returns a list of virtual tables."""
 sets=column_sets(lines)
 if not sets: return []
 page_bottom=max(ln['bbox'][3] for ln in lines)
 # Each column set owns the vertical strip between its own header and the next header printed
 # below it in the same horizontal position. Resolve those extents first, because whether two sets
 # sit SIDE BY SIDE (a two-up spread, where the right-hand set's labels must not be searched for
 # in the left-hand set's figures) or are STACKED (successive note tables down one column, which
 # share the same label region) is a question about their vertical overlap, not their order.
 for s in sets:
  x0,x1=_spans(s)
  below=[t['y'] for t in sets if t['y']>s['y']+4 and not (_spans(t)[1]<x0-10 or _spans(t)[0]>x1+10)]
  s['y_end']=min(below) if below else page_bottom
 for s in sets:
  x0,_=_spans(s)
  beside=[_spans(p)[1] for p in sets if p is not s and _spans(p)[1]<=x0
   and not (p['y_end']<=s['y'] or p['y']>=s['y_end'])]
  s['left']=max(beside) if beside else 0
 out=[]
 for s in sets:
  cols=s['cols']; first_x0=min(c['x0'] for c in cols)
  left_bound=s['left']; y_end=s['y_end']
  rows=[]; subsection=''; pending=[]
  for row in band([ln for ln in lines if s['y']-2<(ln['bbox'][1]+ln['bbox'][3])/2<y_end]):
   labels=[ln for ln in row if ln['bbox'][0]>=left_bound-1 and ln['bbox'][2]<=first_x0-6
    and not is_value(ln['text']) and not COLUMN_FURNITURE_RE.match(ln['text'].strip())]
   # A note reference is a number ('11', '7.2'); a bare dash is a nil value, not a reference.
   notes=[ln for ln in row if ln['bbox'][2]<=first_x0-1 and is_value(ln['text'])
    and len(ln['text'])<=4 and any(ch.isdigit() for ch in ln['text'])]
   values={}
   for ln in row:
    if ln['bbox'][2]<first_x0-6 or not is_value(ln['text']): continue
    ci=assign_column(ln,cols)
    if ci is not None: values[ci]=ln['text'].strip()
   label=clean(' '.join(ln['text'] for ln in labels))
   if label and not values:
    # A label with no figures on its line is either a section banner ('NON-CURRENT ASSETS'), which
    # qualifies every row beneath it — turning an ambiguous 'Total' into 'CURRENT LIABILITIES —
    # subtotal' — or the first line of a label that wraps onto the line carrying the figures, as
    # long note descriptions routinely do. Short and shouty means banner; anything else is held
    # over and prefixed to the row it belongs to.
    if len(label.split())<=8 and (label.isupper() or any(ln['bold'] for ln in labels)):
     subsection=label; pending=[]
    else:
     pending=(pending+[label])[-2:]
    continue
   if not values: continue
   if pending: label=clean(' '.join(pending+([label] if label else []))); pending=[]
   conf='high' if label else 'medium'
   if not label:
    # Figures with no label of their own are the subtotal rule under a section.
    label=f'{subsection} — subtotal' if subsection else 'Unlabelled row (verify on source page image)'
   rows.append({'label':label,'subsection':subsection,'note_ref':(notes[0]['text'].strip() if notes else ''),
    'values':{cols[i]['year']:v for i,v in values.items()},'confidence':conf})
  if len(rows)>=3:
   out.append({'cols':cols,'rows':rows,'y0':s['y'],'bbox':(left_bound,s['y']-14,_spans(s)[1]+6,y_end)})
 return out

def backfill_label(lines,table_bbox,row_bbox,y_tol=18):
 """When a table row's own cells are all numeric (label lives in a separate text block to the
 left, common in borderless financial-analysis layouts), find the nearest non-numeric line at the
 same vertical position outside the table's x-range and use it as the row label."""
 if not row_bbox: return None
 tx0=table_bbox[0]; ry0,ry1=row_bbox[1],row_bbox[3]; ycenter=(ry0+ry1)/2
 # Only trust short, label-like lines (e.g. "Trade debts") — long lines are almost always
 # wrapped narrative prose that happens to sit at the same height, not a real row label.
 candidates=[ln for ln in lines if ln['bbox'][2]<=tx0+2 and not is_numeric(ln['text'])
  and len(ln['text'].split())<=8 and not ln['text'].rstrip().endswith(('.',',',';'))]
 if not candidates: return None
 best=min(candidates,key=lambda c:abs((c['bbox'][1]+c['bbox'][3])/2-ycenter))
 dist=abs((best['bbox'][1]+best['bbox'][3])/2-ycenter)
 return best['text'] if dist<=y_tol else None

def chunk_words(text,size=None,overlap=None):
 size=size or CHUNK_WORDS; overlap=overlap if overlap is not None else CHUNK_OVERLAP
 words=text.split()
 if len(words)<=size: return [text] if words else []
 chunks=[]; i=0
 while i<len(words):
  chunks.append(' '.join(words[i:i+size]))
  if i+size>=len(words): break
  i+=max(1,size-overlap)
 return chunks

_OCR_STATE={'checked':False,'ok':False}
def ocr_available():
 if not _OCR_STATE['checked']:
  _OCR_STATE['checked']=True
  try:
   import pytesseract
   pytesseract.get_tesseract_version(); _OCR_STATE['ok']=True
  except Exception: _OCR_STATE['ok']=False
 return _OCR_STATE['ok']

def try_ocr(page):
 if not (ENABLE_OCR and ocr_available()): return None
 try:
  import pytesseract,io
  from PIL import Image
  pix=page.get_pixmap(matrix=fitz.Matrix(2.2,2.2))
  return pytesseract.image_to_string(Image.open(io.BytesIO(pix.tobytes('png'))))
 except Exception:
  return None

# ---------------------------------------------------------------------------------------------
# record assembly
# ---------------------------------------------------------------------------------------------
def indexed_text(doc,rec_type,section,page,units,body):
 """The string that actually gets embedded and keyword-indexed.

 The prefix is the multi-document fix in one line: four annual reports phrase the same line items
 identically, so without the report and period in the indexed string there is nothing for either
 the embedding or BM25 to separate them by, and a question about FY2023 is answered from whichever
 year's near-duplicate row happened to score highest."""
 bits=[f"{doc['title']}",f"{doc.get('reporting_period') or ''}",section or '',f"page {page}"]
 if units: bits.append(units)
 return clean(' · '.join(b for b in bits if b)+' — '+body)

def record(doc,rid,page,rec_type,body,*,section='',table_title='',field='',row_label='',
  headers=None,values=None,confidence='high',units='',years=None,note=''):
 body=clean(body)
 cover=sorted({y for y in (years or []) if y} | ({doc['fiscal_year']} if doc.get('fiscal_year') else set()),reverse=True)
 return {'document_id':doc['document_id'],'source_file':doc['source_file'],'document_name':doc['document_name'],
  'title':doc['title'],'document_type':doc['document_type'],'fiscal_year':doc['fiscal_year'],
  'reporting_period':doc['reporting_period'],'id':f"{doc['document_id']}:{rid}",'page':page,'pdf_page':page,
  'type':rec_type,'section':clean(section),'table_title':table_title,'field':field,'row_label':row_label,
  'headers':headers or [],'values':values or [],'layout_confidence':confidence,'units':units,
  'period_coverage':cover,'note':note,'body':body,
  'content':indexed_text(doc,rec_type,section,page,units,body)}

def extract_pdf(path,doc):
 """Extract one PDF into evidence records. `doc` is its app.corpus registry entry."""
 out=[]; degraded=[]; detector=TableDetector(TABLE_DOC_TIME_BUDGET)
 with fitz.open(path) as pdf:
  pages=[(page_lines(p),p.rect.height) for p in pdf]
  all_lines=[ln for lines,_ in pages for ln in lines]
  base=body_size(all_lines); boiler=running_boilerplate(pages)
  section=''
  for pno,page in enumerate(pdf,1):
   lines=[ln for ln in pages[pno-1][0] if not is_boilerplate(ln['text'],boiler)]
   page_start=len(out)

   # ---------- financial statements, rebuilt from geometry ----------
   # Runs first and wins: where a page has real year columns, this produces exact
   # label -> year -> value rows, which is strictly better than anything the generic table path can
   # do with the same page (it recovers the row labels, which are not inside the table region at
   # all). Regions it claims are withheld from both the generic table path and narrative chunking
   # so the same figures are not indexed twice under different confidence levels.
   statements=reconstruct_statement(lines,base)
   stmt_boxes=[st['bbox'] for st in statements]
   for si,st in enumerate(statements,1):
    caption=find_caption(lines,st['bbox']) or ''
    units=find_units_near(lines,st['y0'],st['bbox'][0],st['bbox'][2]) or find_units(lines,st['bbox'],caption)
    styears=[c['year'] for c in st['cols'] if c['year']]
    title=f'Statement/note table on page {pno}'+(f' ({caption})' if caption else '')
    for ri,r in enumerate(st['rows'],1):
     full=r['label'] if (not r['subsection'] or r['subsection'] in r['label']) else f"{r['subsection']} — {r['label']}"
     pairs=' | '.join(f'FY{y}: {v}' for y,v in sorted(r['values'].items(),reverse=True))
     body=f"{title} — {full}: {pairs}"+(f" (note {r['note_ref']})" if r['note_ref'] else '')
     out.append(record(doc,f'p{pno}:s{si}:r{ri}',pno,'statement_row',body,section=section,
      table_title=title,field=full,row_label=r['label'],
      headers=[f'FY{y}' for y in styears],values=[r['values'].get(y,'') for y in styears],
      confidence=r['confidence'],units=units,years=sorted(r['values'].keys(),reverse=True) or styears,
      note=('' if r['confidence']=='high' else 'Row had no printed label of its own; it is the subtotal line beneath the stated section — confirm against the source page image.')))

   # Generic table detection is the single most expensive operation in ingest, and the pages where
   # it costs the most are the dense statement and note pages — which are exactly the pages the
   # reconstructor has just rebuilt exactly. Anything it found inside those regions is discarded a
   # few lines below anyway, so when reconstruction has claimed most of a page there is nothing left
   # for the generic path to contribute and the detection is pure cost.
   claimed=sum(1 for ln in lines if any(inside(ln['bbox'],sb) for sb in stmt_boxes))
   if stmt_boxes and lines and claimed/len(lines)>=0.6:
    tables,reason=[],None
   else:
    tables,reason=detector.detect(page)
   if reason: degraded.append((pno,reason))

   # ---------- decide which detected regions are genuinely tables ----------
   real=[]; text_cache={}
   for t in tables:
    if any(inside(t.bbox,sb) for sb in stmt_boxes): continue  # already rebuilt, exactly, above
    rows=extract_rows(t)
    prof=table_profile(rows) if rows else None
    if prof and prof['compressed_cells'] and not looks_like_table(prof) and prof['numeric_fraction']>=0.15:
     # Multi-line cells can mean either a prose region the layout engine boxed, or a real table
     # whose columns were merged. Retry with the text strategy before judging it — but only where
     # there are enough figures for a table to be plausible. Retrying the wholly non-numeric blobs
     # (a contents spread, a values page) means a second full-page detection that cannot change the
     # verdict, and those are the majority of this case in the older reports.
     t2,rows2=retry_text_strategy(page,t.bbox,text_cache)
     prof2=table_profile(rows2) if rows2 else None
     if prof2 and looks_like_table(prof2): t,rows,prof=t2,rows2,prof2
    if rows and looks_like_table(prof): real.append((t,rows,prof))
   table_bboxes=[t.bbox for t,_,_ in real]

   # ---------- narrative text (everything not inside a VALIDATED table region) ----------
   narrative_lines=[ln for ln in lines if not any(
    ln['bbox'][1]>=tb[1]-2 and ln['bbox'][3]<=tb[3]+2 and x_overlaps(ln['bbox'],tb)
    for tb in table_bboxes+stmt_boxes)]
   page_text=clean(' '.join(ln['text'] for ln in narrative_lines))
   section=page_heading(narrative_lines,base) or section
   has_real_text=len(page_text.split())>=8

   if has_real_text:
    for ci,chunk in enumerate(chunk_words(page_text)):
     out.append(record(doc,f'p{pno}:n{ci}',pno,'narrative',chunk,section=section,
      years=plausible_years(chunk,doc.get('fiscal_year'))))
   elif len(out)>page_start:
    # The page's text was consumed by a statement or table region that WAS indexed. Saying nothing
    # here is correct; emitting the "not indexed" record would assert the opposite of what happened
    # — and that record exists precisely so the system can be trusted when it says a page is
    # unreadable, which it cannot be if it also says that about pages it read fine.
    pass
   else:
    imgs=page.get_images()
    if len(page_text.strip())<5 and not imgs:
     pass  # genuinely blank page — nothing to index, nothing to falsely claim is "missing"
    else:
     ocr_text=try_ocr(page) if imgs else None
     if ocr_text and len(ocr_text.split())>=8:
      for ci,chunk in enumerate(chunk_words(clean(ocr_text))):
       out.append(record(doc,f'p{pno}:ocr{ci}',pno,'narrative_ocr',chunk,section=section,
        confidence='medium',years=years_in(chunk),
        note='Read by OCR from a page image; wording and figures may contain recognition errors.'))
     else:
      out.append(record(doc,f'p{pno}:img',pno,'unindexed_image_page',
       f"Page {pno} of {doc['title']} is an image/graphic page with little or no extractable text "
       f"(e.g. a photo, divider, or design element). Its content is not indexed for text search; do "
       f"not assume it is blank or that it confirms the absence of information.",
       section=section,confidence='none'))

   # ---------- tables ----------
   for ti,(t,rows,prof) in enumerate(real,1):
    heads_row=[clean(x) for x in rows[0]]
    caption=find_caption(lines,t.bbox)
    units=find_units(lines,t.bbox,caption)
    title=f'Table on page {pno}'+(f' ({caption})' if caption else '')
    colyears=column_years(heads_row,caption,lines,t.bbox)
    tyears=[y for y in colyears if y]

    if prof['compressed_cells']:
     # Survived validation but still has merged multi-line cells: row/column alignment cannot be
     # trusted, so the values are preserved verbatim and explicitly marked unquotable rather than
     # being paired with row labels that may not belong to them.
     raw=' || '.join(clean(c) for row in rows for c in row if c)
     out.append(record(doc,f'p{pno}:t{ti}:lowconf',pno,'table_low_confidence',
      f"{title} — LAYOUT WARNING: this table uses a multi-column numeric layout (common in "
      f"vertical/horizontal analysis pages) that could not be reliably parsed into row/column pairs "
      f"by automated extraction. Raw extracted values, order not guaranteed to match row labels: "
      f"{raw}. Do NOT state a specific figure from this evidence as fact. Instead tell the user "
      f"which page to check (page {pno}) and that the exact value should be visually confirmed there.",
      section=section,table_title=title,headers=heads_row,confidence='low',units=units,years=tyears))
     continue

    for ri,row in enumerate(rows[1:],1):
     vals=[clean(x) for x in row]
     non_numeric=[v for v in vals if v and not is_numeric(v)]
     labeltxt=non_numeric[0] if non_numeric else None
     conf='high'
     if not labeltxt:
      row_bbox=t.rows[ri].bbox if ri<len(t.rows) else None
      labeltxt=backfill_label(lines,t.bbox,row_bbox)
      conf='medium' if labeltxt else 'low'
      labeltxt=labeltxt or 'Table row (label not confidently identified — verify on source page image)'
     pairs=[]
     for i,v in enumerate(vals):
      if not v: continue
      head=heads_row[i] if i<len(heads_row) and heads_row[i] else f'Column {i+1}'
      yr=colyears[i] if i<len(colyears) and colyears[i] else None
      pairs.append(f"{head}{f' [FY{yr}]' if yr else ''}: {v}")
     body=f'{title} — {labeltxt}: '+' | '.join(pairs)
     if caption: body=f'[{caption}] '+body
     note=''
     if conf!='high':
      note='Row label inferred from page position, not guaranteed accurate — verify against the source page image before quoting a figure.'
      body+=f' (NOTE: {note})'
     rowyears=sorted({y for y in (tyears+years_in(labeltxt))},reverse=True)
     out.append(record(doc,f'p{pno}:t{ti}:r{ri}',pno,'table_row',body,section=section,table_title=title,
      field=labeltxt,row_label=labeltxt,headers=heads_row,values=vals,confidence=conf,units=units,
      years=rowyears,note=note))
 return out,degraded
