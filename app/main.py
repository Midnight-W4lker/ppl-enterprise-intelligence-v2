import json,fitz,threading
from fastapi import FastAPI,HTTPException
from fastapi.responses import FileResponse,Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel,Field
from .config import *
from .corpus import registry,coverage
from .rag import RAG
app=FastAPI(title='PPL Enterprise Intelligence (GCP)',version='8.0.0-multiyear');app.mount('/static',StaticFiles(directory=ROOT/'app'/'static'),name='static')
_rag=None;_rag_lock=threading.Lock()
_docs=None;_docs_lock=threading.Lock()
class ChatRequest(BaseModel): query:str=Field(min_length=1,max_length=10000)

def rag():
 # Same double-checked-locking fix used for the Render build: prevents concurrent requests from
 # each constructing their own full model set. Kept lazy (not an eager startup hook) so the
 # container reports itself ready quickly — Cloud Run's own startup probe has its own timeout,
 # same class of risk as Render's health check if this blocks too long.
 global _rag
 if _rag is not None:return _rag
 with _rag_lock:
  if _rag is None:_rag=RAG()
 return _rag

def docs():
 """The document registry, with page counts, resolved once per process.

 Cached because it hashes every source PDF (87MB for the FY2022 report) to detect an index that no
 longer matches the files on disk — cheap once at startup, wasteful on every request."""
 global _docs
 if _docs is not None:return _docs
 with _docs_lock:
  if _docs is None:
   d=registry()
   for x in d:
    try:
     with fitz.open(RAW_DIR/x['source_file']) as f:x['pages']=len(f)
    except Exception:x['pages']=None
   _docs=d
 return _docs

def index_meta():
 p=INDEX_DIR/'meta.json'
 return json.loads(p.read_text(encoding='utf8')) if p.exists() else {}

def staleness():
 """Which source PDFs are missing from the index, and which were re-issued since it was built.

 With one document, "is the index built" was the only question worth asking. With a growing corpus
 the realistic failure is a report being dropped into data/raw/ without a rebuild — the app then
 answers "PPL's reports do not cover FY2026" while the FY2026 report sits on disk. Content hashes
 make that visible instead of invisible."""
 m=index_meta(); indexed={d['source_file']:d.get('content_hash') for d in m.get('documents',[])}
 present={d['source_file']:d['content_hash'] for d in docs()}
 missing=[f for f in present if f not in indexed]
 changed=[f for f in present if f in indexed and indexed[f]!=present[f]]
 removed=[f for f in indexed if f not in present]
 return {'missing_from_index':missing,'changed_since_index':changed,'indexed_but_absent':removed,
  'stale':bool(missing or changed or removed)}

@app.get('/')
def home():return FileResponse(ROOT/'app'/'static'/'index.html')

@app.get('/api/health')
def health():
 i=(INDEX_DIR/'records.json').exists() and (INDEX_DIR/'semantic.faiss').exists()
 st=staleness() if i else {'stale':True,'missing_from_index':[d['source_file'] for d in docs()]}
 m=index_meta()
 return {'ok':i and not st['stale'],'index':i,'index_stale':st['stale'],'index_status':st,
  'vertex_project_configured':bool(VERTEX_PROJECT_ID),'vertex_model':VERTEX_MODEL,
  'documents':len(docs()),'coverage':m.get('coverage') or coverage(docs())}

@app.get('/api/system')
def system():
 try:r=rag().status()
 except Exception as e:r={'error':str(e)}
 m=index_meta()
 return {'application':'PPL Enterprise Intelligence','version':'8.0.0-multiyear',
  'mode':'GCP Cloud Run + Vertex AI','retrieval':r,'index':m,'index_status':staleness(),
  'coverage':m.get('coverage') or coverage(docs()),
  'documents':[{'name':d['source_file'],'title':d['title'],'pages':d['pages'],
   'fiscal_year':d['fiscal_year'],'reporting_period':d['reporting_period'],
   'covers_years':d['covers_years']} for d in docs()]}

@app.get('/api/documents')
def documents():
 return {'documents':[{'name':d['source_file'],'title':d['title'],'pages':d['pages'],
  'fiscal_year':d['fiscal_year'],'reporting_period':d['reporting_period'],
  'covers_years':d['covers_years']} for d in docs()],
  'coverage':coverage(docs())}

@app.get('/api/pdf/page/{page}')
def pdf_page(page:int,document:str|None=None):
 known={d['source_file'] for d in docs()}
 if document is None:
  # Default to the most recent report rather than whatever sorts first alphabetically.
  document=docs()[0]['source_file'] if docs() else None
 if document not in known:raise HTTPException(404,'Document not found')
 p=RAW_DIR/document
 if page<1:raise HTTPException(404,'PDF/page not found')
 try:p.resolve().relative_to(RAW_DIR.resolve())
 except ValueError:raise HTTPException(404,'Document not found')
 if not p.exists():raise HTTPException(404,'Document not found')
 try:
  with fitz.open(p) as d:
   if page>len(d):raise HTTPException(404,'Page outside document')
   return Response(d[page-1].get_pixmap(matrix=fitz.Matrix(2.3,2.3),alpha=False).tobytes('png'),media_type='image/png')
 except HTTPException:raise
 except Exception as e:raise HTTPException(500,str(e))

@app.post('/api/chat')
def chat(req:ChatRequest):
 try:return rag().answer(req.query)
 except Exception as e:raise HTTPException(500,f'{type(e).__name__}: {e}')
