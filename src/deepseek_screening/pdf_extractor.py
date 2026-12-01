import hashlib
import importlib.metadata
import re
import unicodedata
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from .common import sha, digest, read, write, now, normalize

def extractor_config():
    return {'engine':'pypdf','version':importlib.metadata.version('pypdf'), 'method':'PageObject.extract_text',
            'parameters':{'extraction_mode':'plain'}, 'encoding':'utf-8','ocr':False}

def recovery_config():
    return {**extractor_config(), 'quality_recovery': {
        'engine':'pypdfium2', 'version':importlib.metadata.version('pypdfium2'),
        'method':'PdfTextPage.get_text_range', 'policy':'garbled_pages_only_v1',
        'minimum_similarity':0.95, 'preserve_digit_counts':True}}

def locate_c_cache(root, file_sha):
    # C uses a different JSON serialization for directory names; compare actual config objects.
    matches=[p.parent for p in (Path(root)/file_sha).glob('*/extraction.json')
             if read(p).get('config')==extractor_config()]
    if len(matches)!=1: raise ValueError('C compatible cache missing or ambiguous')
    return matches[0]

def validate_cache(cache, expected_sha=None):
    if expected_sha and cache['file_sha256'] != expected_sha:
        raise ValueError('cache source binding')
    if cache['extractor'] != extractor_config() and cache['extractor'] != recovery_config():
        raise ValueError('cache extractor fingerprint')
    if [p['pdf_page'] for p in cache['pages']] != list(range(1, cache['page_count']+1)):
        raise ValueError('cache coverage')
    for p in cache['pages']:
        if hashlib.sha256(p['text'].encode()).hexdigest() != p['text_sha256']:
            raise ValueError('corrupt page cache')
        if p['segment_id'] != f"p{p['pdf_page']:04d}":
            raise ValueError('cache segment mapping')
    return cache

def _read_recovery_pages(path, pages, expected_count):
    import pypdfium2 as pdfium
    from .pdf_runtime import PDFIUM_LOCK
    result = {}
    with PDFIUM_LOCK:
        doc = pdfium.PdfDocument(str(path))
        try:
            if len(doc) != expected_count:
                raise ValueError('recovery page count mismatch')
            for i in pages:
                page = doc[i]
                try:
                    tp = page.get_textpage()
                    try:
                        result[i] = tp.get_text_range()
                    finally:
                        tp.close()
                finally:
                    page.close()
        finally:
            doc.close()
    return result

def _recover_garbled_pages(path, expected_sha, original, cache_root):
    bad = [i for i,p in enumerate(original['pages']) if 'garbled' in p['quality_flags']]
    if not bad:
        return original
    dest = Path(cache_root)/expected_sha/digest(recovery_config())/'pages.json'
    if dest.exists():
        return validate_cache(read(dest), expected_sha)
    texts = [p['text'] for p in original['pages']]
    checks = []
    try:
        alternatives = _read_recovery_pages(path,bad,len(texts))
    except Exception:
        return original
    for i in bad:
        candidate = alternatives[i]
        normal = lambda t: re.sub(r'\s+', '', unicodedata.normalize('NFKC',t))
        score = SequenceMatcher(None,normal(texts[i]),normal(candidate),autojunk=False).ratio()
        digits_equal = Counter(re.findall(r'\d',texts[i])) == Counter(re.findall(r'\d',candidate))
        if score < .95 or not digits_equal:
            return original
        checks.append({'pdf_page':i+1, 'similarity':round(score,6),
                       'digits_preserved':True, 'original_text_sha256':original['pages'][i]['text_sha256']})
        texts[i] = candidate
    recovered = make_cache(expected_sha,texts,{'type':'quality_recovery',
        'original_extractor':original['extractor'], 'original_origin':original['origin'],
        'recovered_pages':checks, 'note':'Alternate extraction; symbols and tables still require visual review.'})
    if recovered['blocked']:
        return original
    recovered['extractor'] = recovery_config()
    if sha(path) != expected_sha:
        raise ValueError('source hash changed during recovery')
    write(dest,recovered)
    return recovered

def make_cache(file_sha, texts, origin):
    pages=[]
    for n, text in enumerate(texts, 1):
        flags=['layout_tables_or_columns_require_visual_review']
        if len(text.strip()) < 150: flags.append('low_text')
        if '\ufffd' in text or sum(ord(c)<32 and c not in '\n\t\r' for c in text)>5: flags.append('garbled')
        pages.append({'pdf_page':n,'printed_page':None,'segment_id':f'p{n:04d}','text':text,
                      'text_sha256':hashlib.sha256(text.encode()).hexdigest(),'quality_flags':flags})
    return {'created_at':now(),'file_sha256':file_sha,'extractor':extractor_config(),'origin':origin,
            'page_count':len(pages),'pages':pages,'blocked':not pages or any(
                'low_text' in p['quality_flags'] or 'garbled' in p['quality_flags'] for p in pages)}

def extract(path, expected_sha, cache_root, c_cache=None):
    if sha(path) != expected_sha: raise ValueError('source hash changed')
    dest=Path(cache_root)/expected_sha/digest(extractor_config())/'pages.json'
    if dest.exists():
        cache = validate_cache(read(dest), expected_sha)
        if cache['blocked']:
            return _recover_garbled_pages(path,expected_sha,cache,cache_root)
        return cache
    import pypdf
    reader=pypdf.PdfReader(path,strict=False)
    texts=[p.extract_text(extraction_mode='plain') or '' for p in reader.pages]
    cache=make_cache(expected_sha,texts,{'type':'fresh'})
    if c_cache:
        # Compare every old page with a fresh extraction; never trust C judgments.
        meta=read(Path(c_cache)/'extraction.json')
        if meta['source_sha256']!=expected_sha or meta['config']!=extractor_config() or meta['page_count']!=len(texts):
            raise ValueError('C cache incompatible')
        for n,p in enumerate(meta['pages']):
            pp=Path(c_cache)/p['file']
            if pp.resolve().parent != Path(c_cache).resolve() or p['pdf_page']!=n+1 or sha(pp)!=p['sha256'] or pp.read_text('utf-8')!=texts[n]:
                raise ValueError('C cache corrupt or inconsistent')
        cache['origin']={'type':'C_verified_against_fresh_extraction','receipt':str(Path(c_cache)/'extraction.json'),
                         'receipt_sha256':sha(Path(c_cache)/'extraction.json')}
    write(dest,cache)
    return _recover_garbled_pages(path,expected_sha,cache,cache_root) if cache['blocked'] else cache

def render_page(path, page, output):
    import pypdfium2 as pdfium
    doc=pdfium.PdfDocument(str(path))
    try:
        if not 1 <= page <= len(doc): raise ValueError('page outside PDF')
        pg=doc[page-1]
        try:
            bitmap=pg.render(scale=1.25)
            bitmap.to_pil().save(output)
            bitmap.close()
        finally: pg.close()
    finally: doc.close()
