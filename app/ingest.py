"""Build the search index from every PDF in data/raw/.

Restructured for a multi-document corpus. The single-document version extracted and embedded
everything in one pass on every run, which was tolerable for one report and is not for four: the
work is now cached per document, keyed by that document's content hash, the schema version and the
embedding model. Consequences that matter in practice:

  * Adding the FY2026 report next year re-processes one report, not the whole corpus.
  * Re-running after an app-code change is free — nothing about extraction has changed, so every
    document is a cache hit.
  * Each document is extracted, embedded and released before the next one starts. The FY2025
    report previously took 99 minutes when it ran fourth in a single process, against ~4 minutes
    on its own; per-page profiling found no page slower than 6.8 seconds, so that was accumulated
    memory pressure across four documents' worth of records held live at once, not a slow page.

Usage:
    python -m app.ingest                # incremental — reuses cached documents
    python -m app.ingest --rebuild      # ignore the cache and re-extract everything
    python -m app.ingest --only 2025    # limit to documents whose filename matches
"""
import hashlib,json,pickle,sys,time
from pathlib import Path
import fitz
import numpy as np
from sentence_transformers import SentenceTransformer
from .config import *
from .corpus import registry,coverage
from .core.bm25 import build_bm25
from .core.vector_store import VectorStore
from .extract import extract_pdf

SCHEMA_VERSION=8

def pipeline_fingerprint():
 """Identifies the extraction pipeline that produced a cache entry.

 The cache is keyed on this as well as on the document's content hash, so editing extract.py
 invalidates it automatically. Without that, a cached extraction would survive a change to the
 code that produced it — which is the one way a build-time cache can quietly ship stale output,
 and it is worse here than a slow rebuild because the staleness would be invisible in the result."""
 src=(Path(__file__).parent/'extract.py').read_bytes()
 return hashlib.sha1(src+str(SCHEMA_VERSION).encode()+str(EMBED_MODEL).encode()
  +f'{CHUNK_WORDS}:{CHUNK_OVERLAP}:{ENABLE_OCR}'.encode()).hexdigest()[:10]

PIPELINE=pipeline_fingerprint()

def cache_path(doc):
 return CACHE_DIR/f"{doc['document_id']}.{doc['content_hash']}.v{SCHEMA_VERSION}.{PIPELINE}.pkl"

def embed(model,texts):
 if not texts: return np.zeros((0,1024),dtype='float32')
 return model.encode(texts,normalize_embeddings=True,batch_size=EMBED_BATCH_SIZE,
  show_progress_bar=True,convert_to_numpy=True).astype('float32')

def build_document(doc,path,model,rebuild=False):
 """Extract + embed one PDF, using the cache when the file and pipeline are both unchanged."""
 cp=cache_path(doc)
 if cp.exists() and not rebuild:
  try:
   with open(cp,'rb') as f: blob=pickle.load(f)
   print(f"  cache hit  {doc['source_file']}: {len(blob['records'])} records")
   return blob['records'],blob['vectors'],blob.get('degraded',[])
  except Exception as e:
   print(f"  cache unreadable for {doc['source_file']} ({e}) — re-extracting")
 t0=time.time()
 records,degraded=extract_pdf(path,doc)
 t1=time.time()
 vectors=embed(model,[r['content'] for r in records])
 CACHE_DIR.mkdir(parents=True,exist_ok=True)
 with open(cp,'wb') as f: pickle.dump({'records':records,'vectors':vectors,'degraded':degraded},f,protocol=4)
 print(f"  built      {doc['source_file']}: {len(records)} records "
       f"(extract {t1-t0:.0f}s, embed {time.time()-t1:.0f}s)")
 return records,vectors,degraded

def prune_cache(keep):
 """Drop cache entries for documents/schema versions no longer in play, so replacing a PDF doesn't
 leave its superseded extraction on disk (and in the deployed image) indefinitely."""
 if not CACHE_DIR.exists(): return
 for p in CACHE_DIR.glob('*.pkl'):
  if p.name not in keep:
   try: p.unlink(); print(f'  pruned stale cache entry {p.name}')
   except OSError: pass

def main(argv=None):
 argv=list(argv if argv is not None else sys.argv[1:])
 rebuild='--rebuild' in argv
 only=None
 if '--only' in argv: only=argv[argv.index('--only')+1].lower()

 docs=registry()
 if not docs: raise FileNotFoundError(f'No PDFs in {RAW_DIR}')
 if only: docs=[d for d in docs if only in d['source_file'].lower()]
 if not docs: raise SystemExit(f'--only {only!r} matched no documents')

 # Page counts come from the extractor's own view of each file rather than being trusted from the
 # manifest, since they are shown to users and used to bound the page viewer.
 print(f'Corpus: {len(docs)} document(s)')
 for d in docs: print(f"  {d['source_file']:22s} {d['title']:34s} covers {d['covers_years']}")

 model=SentenceTransformer(EMBED_MODEL,device=DEVICE,local_files_only=True)
 records=[]; vecs=[]; degraded={}
 for d in docs:
  path=RAW_DIR/d['source_file']
  recs,v,deg=build_document(d,path,model,rebuild=rebuild)
  # The document's real page count, not the highest page that happened to yield a record — this
  # figure is shown to users, bounds the page viewer, and is quoted to the model in the corpus
  # description, so a report ending in photo spreads must not appear shorter than it is.
  try:
   with fitz.open(path) as f: d['pages']=len(f)
  except Exception: d['pages']=max([r['page'] for r in recs],default=0)
  records+=recs; vecs.append(v)
  if deg: degraded[d['source_file']]=deg
 x=np.vstack([v for v in vecs if len(v)]) if any(len(v) for v in vecs) else np.zeros((0,1024),dtype='float32')
 if len(x)!=len(records): raise RuntimeError(f'vector/record mismatch: {len(x)} vs {len(records)}')

 by_conf={}
 for r in records: by_conf[r['layout_confidence']]=by_conf.get(r['layout_confidence'],0)+1
 by_type={}
 for r in records: by_type[r['type']]=by_type.get(r['type'],0)+1
 print(f'\nExtracted {len(records)} evidence units from {len(docs)} document(s)')
 print(f'  by type:       {by_type}')
 print(f'  by confidence: {by_conf}  (low/none are hedged at answer time, not discarded)')
 if degraded:
  print(f'  table detection degraded on: '
        +', '.join(f'{k} ({len(v)} pages)' for k,v in degraded.items()))

 INDEX_DIR.mkdir(parents=True,exist_ok=True)
 VectorStore.build(x,INDEX_DIR)
 with open(INDEX_DIR/'bm25.pkl','wb') as f: pickle.dump(build_bm25(records),f)
 # Compact, not pretty-printed: this file is loaded on every cold start, and indent=2 inflated it
 # roughly threefold for no benefit to anything that reads it.
 (INDEX_DIR/'records.json').write_text(json.dumps(records,ensure_ascii=False),encoding='utf8')
 (INDEX_DIR/'documents.json').write_text(json.dumps(docs,ensure_ascii=False,indent=2),encoding='utf8')
 (INDEX_DIR/'meta.json').write_text(json.dumps({
  'schema_version':SCHEMA_VERSION,'record_count':len(records),'embedding_model':str(EMBED_MODEL),
  'embedding_dimension':int(x.shape[1]) if len(x) else 0,
  'documents':[{k:d[k] for k in ('document_id','source_file','title','fiscal_year','reporting_period','covers_years','pages','content_hash')} for d in docs],
  'coverage':coverage(docs),'records_by_type':by_type,'records_by_confidence':by_conf,
  'degraded_pages':{k:[list(p) for p in v] for k,v in degraded.items()},
 },indent=2),encoding='utf8')
 prune_cache({cache_path(d).name for d in docs})
 print(f'\nIndex written to {INDEX_DIR}')
 print(f'Coverage: {coverage(docs)}')

if __name__=='__main__': main()
