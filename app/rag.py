"""Retrieval and grounded answer synthesis.

The single-document pipeline was: hybrid search, reciprocal-rank fusion, cross-encoder rerank, take
the top 10, hand them to Gemini. That is still the spine. What a four-report corpus adds is that
relevance alone no longer determines a correct evidence set, because the corpus now contains four
near-identical answers to most questions and only one of them is the one that was asked for:

  * A year filter runs before the expensive rerank, so the candidate budget is spent inside the
    reports that can actually answer the question (a preference with a floor, never a hard gate —
    see `retrieve`).
  * Evidence selection enforces a per-year floor and a per-document ceiling, so "compare profit
    across FY2022-FY2025" cannot come back as twelve FY2025 rows, which is what pure relevance
    ranking produces when four documents phrase the same line item identically.
  * Boilerplate that repeats verbatim across reports collapses to one evidence item instead of
    consuming four slots with the same sentence.
  * Every evidence block states which report it came from and whether the figure is that report's
    own year or a restated comparative, and the prompt requires the answer to carry that through.
"""
import hashlib,json,pickle,re
from collections import defaultdict
import numpy as np
from sentence_transformers import SentenceTransformer,CrossEncoder
from .config import *
from .core.bm25 import tokenize
from .core.vector_store import VectorStore
from .corpus import coverage,fy_label
from .query import analyse

def label(r):
 return r.get('row_label') or r.get('field') or r.get('section') or ('Table' if r.get('type','').startswith('table') else 'Report page')

def quote(r):
 s=re.sub(r'\s+',' ',r.get('body') or r.get('content') or '').strip()
 return s if len(s)<=700 else s[:700].rsplit(' ',1)[0]+'…'

def norm_key(r):
 """Normalised text of a record, for detecting the same passage reprinted in another report."""
 return hashlib.sha1(re.sub(r'[^a-z0-9]+','',(r.get('body') or '').lower()).encode()).hexdigest()

def vertex_generate(prompt,temperature=0.05,max_tokens=MAX_OUTPUT_TOKENS):
 if not VERTEX_PROJECT_ID: raise RuntimeError('VERTEX_PROJECT_ID is not set')
 from google import genai
 from google.genai.types import HttpOptions,GenerateContentConfig,ThinkingConfig
 client=genai.Client(vertexai=True,project=VERTEX_PROJECT_ID,location=VERTEX_LOCATION,http_options=HttpOptions(api_version='v1'))
 # thinking tokens draw from the same max_output_tokens budget as the visible answer and scale with
 # perceived complexity — confirmed live against Vertex AI that a citation-heavy multi-evidence
 # prompt like this one can burn 3000+ tokens on thinking alone, starving the actual answer and
 # truncating it mid-sentence. Disabled: the prompt already spells out citation/hedging/formula
 # rules explicitly, so extended reasoning isn't earning its cost here, and this also roughly halves
 # tokens (and therefore cost/latency) per query.
 resp=client.models.generate_content(model=VERTEX_MODEL,contents=prompt,config=GenerateContentConfig(temperature=temperature,max_output_tokens=max_tokens,thinking_config=ThinkingConfig(thinking_budget=0)))
 return resp.text

class RAG:
 def __init__(self):
  rp=INDEX_DIR/'records.json'; mp=INDEX_DIR/'meta.json'
  if not rp.exists() or not mp.exists(): raise RuntimeError('Index missing. Run: python -m app.download_models && python -m app.ingest')
  self.records=json.loads(rp.read_text(encoding='utf8')); m=json.loads(mp.read_text(encoding='utf8'))
  if int(m.get('schema_version',0))<8: raise RuntimeError('v8 index required (multi-document). Run: python -m app.ingest')
  self.meta=m; self.documents=m.get('documents',[])
  self.by_doc={d['document_id']:d for d in self.documents}
  self.coverage=m.get('coverage') or coverage(self.documents)
  self.vectors=VectorStore(INDEX_DIR)
  with open(INDEX_DIR/'bm25.pkl','rb') as f:self.bm25=pickle.load(f)
  self.embedder=SentenceTransformer(EMBED_MODEL,device=DEVICE,local_files_only=True)
  self.reranker=CrossEncoder(RERANKER_MODEL,device=RERANKER_DEVICE,local_files_only=True)

 def rrf(self,lists):
  s=defaultdict(float)
  for a in lists:
   for rank,i in enumerate(a): s[i]+=1/(RRF_K+rank+1)
  return [i for i,_ in sorted(s.items(),key=lambda z:z[1],reverse=True)]

 def _years_of(self,r): return set(r.get('period_coverage') or ([r['fiscal_year']] if r.get('fiscal_year') else []))

 def retrieve(self,q,plan):
  v=self.embedder.encode([q],normalize_embeddings=True,convert_to_numpy=True).astype('float32')
  sem=self.vectors.search(v,TOP_K_SEM)
  bm=np.argsort(self.bm25.get_scores(tokenize(q)))[::-1][:TOP_K_BM25].tolist()
  merged=self.rrf([sem,bm])
  if not merged: return [],{'filtered':False,'candidates':0}
  # Year filtering happens here, before the reranker, for two reasons: it is the stage where the
  # candidate budget is decided, and the cross-encoder is the expensive part — there is no value in
  # spending it scoring the FY2022 revenue row against a question that named FY2024. It is applied
  # only when it leaves enough to rank; a filter that empties the pool would turn "we hold this
  # figure" into "no evidence found", which is a worse failure than a slightly diluted candidate set.
  info={'filtered':False,'requested_years':plan.year_filter,'candidates':len(merged)}
  if plan.year_filter:
   want=set(plan.year_filter)
   keep=[i for i in merged if self._years_of(self.records[i]) & want]
   if len(keep)>=MIN_FILTERED_CANDIDATES:
    merged=keep; info['filtered']=True
   else:
    info['filter_relaxed']=True; info['filtered_candidates']=len(keep)
  merged=merged[:RERANK_CANDIDATES]
  scores=self.reranker.predict([(q,self.records[i]['content']) for i in merged],show_progress_bar=False)
  ranked=[i for _,i in sorted(zip(scores,merged),key=lambda z:float(z[0]),reverse=True)]
  return self.select(ranked,plan),info

 def select(self,ranked,plan):
  """Turn a relevance ordering into the evidence set actually shown to the model.

  Pure relevance order is the wrong answer for a multi-year corpus: the top of the list for
  "compare revenue across years" is four paraphrases of the same row from whichever report ranked
  best. So a floor of evidence per requested year is filled first, then the remaining slots go to
  the best remaining candidates under a per-document ceiling."""
  budget=TOP_K_FINAL_MULTIYEAR if plan.multi_year else TOP_K_FINAL
  out=[]; seen=set(); dup={}; per_doc=defaultdict(int)

  def consider(i,enforce_cap=True):
   # A shallow copy, because this annotates the record ('also_in') and self.records is process-wide
   # state shared by every request. Annotating in place would let one query's notes accumulate onto
   # the next query's evidence — a slow leak that only shows up after the service has been up a while.
   r=dict(self.records[i])
   k=(r.get('document_id'),r.get('page'),r.get('type'),r.get('field'),r.get('row_label',''))
   if k in seen: return False
   if enforce_cap and per_doc[r.get('document_id')]>=MAX_EVIDENCE_PER_DOCUMENT: return False
   # Boilerplate — accounting policies, mission statements — is reprinted almost verbatim in every
   # annual report. Without this, a policy question spends four evidence slots on four copies of
   # one paragraph. Only whole narrative passages collapse; table and statement rows never do,
   # because two reports stating the same figure is corroboration, not redundancy.
   if r.get('type') in ('narrative','narrative_ocr') and len((r.get('body') or '').split())>=25:
    nk=norm_key(r)
    if nk in dup:
     dup[nk]['also_in'].append(r.get('reporting_period') or r.get('source_file')); return False
    r['also_in']=[]; dup[nk]=r
   seen.add(k); per_doc[r.get('document_id')]+=1; out.append(r); return True

  if plan.multi_year and plan.year_filter:
   for y in plan.year_filter:
    got=0
    for i in ranked:
     if got>=MIN_EVIDENCE_PER_YEAR or len(out)>=budget: break
     if y in self._years_of(self.records[i]) and consider(i,enforce_cap=False): got+=1
  for i in ranked:
   if len(out)>=budget: break
   consider(i)
  return out

 def corpus_line(self):
  parts=[f"{d.get('title') or d['source_file']} [{d['source_file']}, {d.get('pages') or '?'} pages, "
   f"primary {fy_label(d.get('fiscal_year'))}"
   +(f", also carries {', '.join(fy_label(y) for y in d.get('covers_years',[]) if y!=d.get('fiscal_year'))} comparatives" if len(d.get('covers_years') or [])>1 else '')+"]"
   for d in sorted(self.documents,key=lambda d:-(d.get('fiscal_year') or 0))]
  return '; '.join(parts)

 def status(self):
  return {'embedding_device':DEVICE,'embedding_model':str(EMBED_MODEL),'reranker_device':RERANKER_DEVICE,'reranker_model':str(RERANKER_MODEL),
   'generation_backend':'vertex_ai','vertex_project':VERTEX_PROJECT_ID,'vertex_location':VERTEX_LOCATION,'vertex_model':VERTEX_MODEL,
   'index_size':self.vectors.size,'vector_dimension':self.vectors.dimension,
   'documents':len(self.documents),'coverage':self.coverage}

 def build_prompt(self,q,ev,plan,blocks):
  cov=self.coverage
  span=f"{fy_label(cov.get('min_year'))}-{fy_label(cov.get('max_year'))}" if cov.get('min_year') else 'unknown'
  any_hedged=any(r.get('layout_confidence','high') in ('low','none','medium') for r in ev)
  hedge_rule=(" Some evidence is tagged with an Extraction confidence level. For LOW/NONE confidence evidence: never "
    "assert a specific figure as fact — explicitly tell the user the exact value could not be reliably extracted and point "
    "them to the cited page to confirm visually. For MEDIUM confidence evidence: state the figure but note it was "
    "positionally inferred and should be spot-checked. Only treat HIGH confidence evidence as safe to quote outright." if any_hedged else '')
  # The out-of-range case is stated up front rather than left to the model to notice, because the
  # failure it prevents is the plausible one: asked for FY2019, retrieval still returns the most
  # similar FY2022 rows, and an answer built from them reads as if it answered the question.
  range_rule=''
  if plan.out_of_range:
   range_rule=(f"\n\nIMPORTANT: the question refers to {', '.join(fy_label(y) for y in plan.out_of_range)}, which is "
    f"OUTSIDE the indexed corpus ({span}). State this plainly and do not substitute figures from another year. "
    f"Answer only for years that are in range, if any.")
  multi_rule=(" This is a multi-year question: report each year separately with its own citation, name the report each "
    "figure came from, show the arithmetic for any change or growth you compute, and confirm the figures share the same "
    "unit before comparing them. If a year the user asked about is missing from the evidence, say so rather than "
    "silently answering for the years you do have." if plan.multi_year else '')
  return f'''You are PPL Enterprise Intelligence, a private document-grounded assistant answering questions about Pakistan Petroleum Limited's annual reports.

CORPUS (the only thing you may use): {self.corpus_line()}
Indexed fiscal years: {span}. PPL's financial year ends 30 June, so FY2025 means the year ended 30 June 2025.

RULES
- Use ONLY the supplied evidence. Never use web knowledge or memory. If the evidence is insufficient, say so.
- Never invent figures, pages, tables, fields, causes or citations. Every material factual statement must cite [E1], [E2], etc.
- Every figure must be attributed to BOTH a fiscal year and the report it was read from. Each annual report restates the prior year as a comparative, so the same figure legitimately appears in two reports — if you use a comparative column, say which report you read it in and that it is a restated comparative.
- Where a figure for the same year is available from that year's own report, prefer it over another report's comparative column, and note any discrepancy between the two rather than silently picking one.
- Check the "Units" line before comparing figures across reports; do not compare a thousands figure with a millions figure without converting, and show the conversion.
- Distinguish reported facts from inference, and show formulas for any calculation.{multi_rule}{hedge_rule}{range_rule}

QUESTION:
{q}

EVIDENCE:
'''+'\n\n'.join(blocks)

 def answer(self,q):
  plan=analyse(q,self.coverage)
  ev,info=self.retrieve(q,plan)
  if not ev:
   return {'answer':'The local knowledge base did not retrieve sufficient evidence to answer this question.',
    'sources':[],'mode':'retrieval-only','retrieval':self.status(),'query_plan':plan.as_dict()}
  blocks=[]; used=0
  for j,r in enumerate(ev,1):
   conf=r.get('layout_confidence','high')
   conf_tag=(" — do not state exact figures from this evidence as fact; recommend the user verify on the source page image." if conf in ('low','none')
     else " — figures inferred from page layout, state with light caveat." if conf=='medium' else '')
   years=r.get('period_coverage') or []
   # Spelling out the comparative relationship per evidence item removes the model's need to work
   # out, from a fiscal year and a set of column years, whether a figure is the report's own or a
   # restatement — the exact inference it is most likely to get quietly wrong.
   asked=[y for y in (plan.year_filter or []) if y in years]
   rel=''
   if asked and r.get('fiscal_year') and any(y!=r['fiscal_year'] for y in asked):
    rel=(f"\nNOTE: for {', '.join(fy_label(y) for y in asked if y!=r['fiscal_year'])} this is a RESTATED COMPARATIVE "
         f"printed in the {fy_label(r['fiscal_year'])} report, not that year's own report.")
   also=r.get('also_in') or []
   if also: rel+=f"\nAlso appears verbatim in: {', '.join(sorted(set(also)))}."
   b=(f"[E{j}]\nDocument: {r.get('title') or r.get('source_file')} ({r.get('source_file')})"
    f"\nReport fiscal year: {fy_label(r.get('fiscal_year'))}"
    f"\nFigures on this evidence relate to: {', '.join(fy_label(y) for y in years) or 'unspecified'}"
    f"\nSection: {r.get('section') or '—'}\nPage: {r.get('page')}\nEvidence type: {r.get('type')}"
    f"\nTable: {r.get('table_title','') or '—'}\nExact field: {label(r)}"
    f"\nUnits: {r.get('units') or 'not stated on page'}"
    f"\nExtraction confidence: {conf.upper()}{conf_tag}{rel}"
    f"\nEvidence: {r.get('body') or r.get('content','')}")
   if used+len(b)>MAX_CONTEXT_CHARS: break
   blocks.append(b); used+=len(b)
  prompt=self.build_prompt(q,ev,plan,blocks)
  try:
   text=vertex_generate(prompt); text=re.sub(r'<think>.*?</think>','',text or '',flags=re.S).strip(); mode='llm'
  except Exception as e:
   text='Vertex AI could not generate synthesis. Retrieved evidence remains available below.'; mode='retrieval-only'; err=str(e)
  src=[{'evidence_id':f'E{j}','document_id':r.get('document_id'),'source_file':r.get('source_file'),
   'document_name':r.get('document_name'),'title':r.get('title'),'document_type':r.get('document_type'),
   'fiscal_year':r.get('fiscal_year'),'reporting_period':r.get('reporting_period'),
   'period_coverage':r.get('period_coverage') or [],'page':int(r.get('page',1)),
   'pdf_page':int(r.get('pdf_page',r.get('page',1))),'type':r.get('type'),'section':r.get('section',''),
   'table':r.get('table_title',''),'field':label(r),'row_label':r.get('row_label',''),'units':r.get('units',''),
   'confidence':r.get('layout_confidence','high'),'id':r.get('id',''),'quote':quote(r)} for j,r in enumerate(ev,1)]
  out={'answer':text,'sources':src[:len(blocks)],'mode':mode,'retrieval':self.status(),
   'query_plan':plan.as_dict(),'retrieval_info':info}
  if 'err' in locals(): out['vertex_error']=err
  return out
