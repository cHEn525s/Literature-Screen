"""Local PDF identity/type evidence. References and filenames never establish article identity."""
import re,unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import unquote
from .common import sha,now,normalize,PROJECT

def config(project=None):
    import yaml
    c=yaml.safe_load((Path(project or PROJECT)/'config/body_matching.yaml').read_text('utf-8'))
    fields={'version','frontmatter_max_chars','strong_title_score','review_title_score',
        'minimum_text_chars_per_page','max_pdf_pages','max_pdf_bytes','auto_ready_requires_printed_page_range',
        'auto_ready_requires_full_text_sections','never_use_filename_as_identity','ocr'}
    if not isinstance(c,dict) or set(c)!=fields:raise ValueError('body matching config fields invalid')
    if c['version']!='1.0' or c['never_use_filename_as_identity'] is not True or c['ocr'] is not False:
        raise ValueError('unsupported body matching configuration')
    if any(type(c[k]) not in (int,float) for k in ['review_title_score','strong_title_score']) or not .5<=c['review_title_score']<c['strong_title_score']<=1 or c['strong_title_score']<.9:
        raise ValueError('title thresholds invalid')
    for k,upper in [('frontmatter_max_chars',20000),('minimum_text_chars_per_page',10000),('max_pdf_pages',2000),('max_pdf_bytes',524288000)]:
        if type(c[k]) is not int or not 1<=c[k]<=upper:raise ValueError('body matching positive limit invalid: '+k)
    if c['auto_ready_requires_printed_page_range'] is not True or c['auto_ready_requires_full_text_sections'] is not True:
        raise ValueError('automatic body admission safety gates cannot be disabled')
    return c

def normalize_doi(value):
    value=unquote(str(value or '')).strip().casefold()
    value=re.sub(r'^(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)','',value)
    value=value.rstrip('.,;:]>')
    while value.endswith(')') and value.count(')')>value.count('('):value=value[:-1]
    return value

def title_text(value):
    value=unicodedata.normalize('NFKC',str(value or '')).casefold()
    # PubMed prints isotope mass in parentheses, while publishers use superscript.
    # A radiolabel may also be enclosed in brackets before the compound name.
    value=re.sub(r'\[\s*(?:\(\s*(\d{2,3})\s*\)|(\d{2,3}))\s*([a-z]{1,2})\s*\](?=[a-z])',
                 lambda m: (m[1] or m[2])+m[3],value)
    value=re.sub(r'[\(\[]\s*(\d{2,3})\s*[\)\]]\s*(?=[a-z])',r'\1',value)
    return ' '.join(re.findall(r'[^\W_]+',value,flags=re.UNICODE))

def title_score(title,front):
    return normalized_title_score(title_text(title), title_text(front))

def normalized_title_score(a, b):
    if not a or not b:return 0.
    if len(a.split())<4:return 1. if a==b else 0.
    if a in b:return 1.
    aa=a.split();bb=b.split()
    if len(set(aa)&set(bb))/len(set(aa))<.60:return 0.
    best=0.;width=len(aa)
    for start in [i for i,t in enumerate(bb) if t==aa[0]]:
        for n in {width,max(4,int(width*.85)),int(width*1.15)+1}:
            best=max(best,SequenceMatcher(None,aa,bb[start:start+n],autojunk=False).ratio())
    return round(best,4)

def _stop_at(text,pattern):
    m=re.search(pattern,text,flags=re.I|re.M)
    return text[:m.start()] if m else text

def _dois(text):
    # Preserve source offsets. Permit slash wraps and the printed Elsevier PII
    # form Sdddd-dddd(yy)ddddd-X wrapping after its first hyphen. Never join prose.
    pattern=(r'10\.\d{4,9}/(?:[ \t]*\r?\n[ \t]*)?'
             r'(?:S\d{4}-[ \t]*\r?\n[ \t]*\d{4}\(\d{2}\)\d{5}-[A-Z0-9]'
             r'|[^\s<>"\u201c\u201d]+)')
    return [(normalize_doi(re.sub(r'\s+','',m.group())),m.start())
            for m in re.finditer(pattern,text,re.I)]

def _pagination(texts):
    first=texts[0] if texts else ''
    ranges=[]
    for m in re.finditer(r'\b\d{1,3}\s*:\s*(\d{2,6})\s*[-\u2013\u2014]\s*(\d{1,6})',first):
        start=int(m[1]);end=int(m[2]);digits=len(m[2])
        if digits<len(m[1]):
            end=(start//(10**digits))*(10**digits)+end
            if end<start:end+=10**digits
        if 1<=end-start+1<=600:ranges.append((start,end))
    ranges=list(dict.fromkeys(ranges));checks=[]
    for start,end in ranges:
        per_page=[]
        for n,text in enumerate(texts):
            lines=[x.strip() for x in text.splitlines() if x.strip()];edges=lines[:12]+lines[-14:]
            expected=start+n
            found=any(re.fullmatch(str(expected),x) or re.match(r'^'+str(expected)+r'(?=[A-Z]{2})',x) or
                re.match(r'^'+str(expected)+r'\s+(?:Journal\b|www\.|[A-Z][A-Z \-]{3,})',x) or
                re.match(r'^'+str(expected)+r'\s+(?:www\.|[A-Z][^\n]{0,60}(?:et al|J |Journal))',x) or
                (re.search(r'\b(?:www\.|Journal|J Clin|Lancet)',x,re.I) and re.search(r'\b'+str(expected)+r'$',x)) for x in edges)
            per_page.append(bool(found))
        checks.append({'start':start,'end':end,'expected_count':end-start+1,
            'actual_count':len(texts),'physical_page_markers_match':per_page,
            'verified':end-start+1==len(texts) and all(per_page)})
    return {'candidate_ranges':checks,'verified':len(checks)==1 and checks[0]['verified'],
        'count_mismatch':bool(checks and not any(x['expected_count']==len(texts) for x in checks))}


FONT_ENCODING_MARKER = re.compile(r'/H\d{4,}')
BAD_CHARACTER = re.compile(r'[\ufffd\x00-\x08\x0b\x0c\x0e-\x1f]')


def text_quality(texts, minimum_chars):
    """Collect one short diagnostic sample per issue and physical page."""
    evidence = []
    flags = []
    for code in ('low_text_or_scanned_page', 'garbled_text', 'font_encoding_artifacts_review'):
        for page, text in enumerate(texts, 1):
            pos = 0
            if code == 'low_text_or_scanned_page':
                affected = len(text.strip()) < minimum_chars
            elif code == 'garbled_text':
                match = BAD_CHARACTER.search(text)
                affected = '\ufffd' in text or sum(1 for _ in BAD_CHARACTER.finditer(text)) > 5
                pos = match.start() if match else 0
            else:
                match = FONT_ENCODING_MARKER.search(text)
                affected = match is not None
                pos = match.start() if match else 0
            if affected:
                sample = text[max(0, pos - 60):pos + 120].strip()
                evidence.append({'issue': code, 'pdf_page': page, 'text': BAD_CHARACTER.sub('\ufffd', sample)})
        if (not texts and code == 'low_text_or_scanned_page') or any(e['issue'] == code for e in evidence):
            flags.append(code)
    return flags, evidence


def analyze_texts(texts,metadata=None,cfg=None):
    c=cfg or config();first=texts[0] if texts else ''
    pre_refs=_stop_at(first,r'^\s*(?:references|bibliography)\s*$')
    front=_stop_at(pre_refs,r'^\s*(?:(?:abstract|summary|introduction)\b|(?:purpose|background|patients and methods)\s*:)')[:c['frontmatter_max_chars']]
    if not front.strip():front=pre_refs[:1200]
    own=[];other=[]
    for doi,pos in _dois(pre_refs):
        # Article-header DOI, or explicitly labeled DOI in a first-page footer.
        line=pre_refs[:pos].split('\n')[-1] if pos<=len(pre_refs) else ''
        at_footer=pos>=len(pre_refs)*.72 and bool(re.search(r'(?:doi\s*:|doi\.org/)\s*$',line,re.I))
        in_front=any(d==doi for d,_ in _dois(front))
        entry={'value':doi,'pdf_page':1,'location':'frontmatter' if in_front else 'first_page_labeled_footer',
               'basis':'printed_article_identifier'}
        if in_front or at_footer:own.append(entry)
        else:other.append(doi)
    all_dois={d for t in texts for d,_ in _dois(t)}
    own_ids=sorted({x['value'] for x in own})
    own_pmids=sorted(set(re.findall(r'\bPMID\s*:\s*(\d{4,10})',front,re.I)))
    top=first[:1800];whole='\n'.join(texts)
    sections={name:bool(re.search(pattern,whole,re.I|re.M)) for name,pattern in {
        'methods':r'^\s*(?:patients and methods|materials and methods|methods)\s*$',
        'results':r'^\s*results\s*$', 'discussion':r'^\s*discussion\s*$',
        'references':r'^\s*references\s*$'}.items()}
    quality,evidence=text_quality(texts,c['minimum_text_chars_per_page'])
    dtype='unclassified';type_evidence=[]
    error=re.search(r'^\s*(?:403 forbidden|access denied|page not found|article not found|please enable javascript|captcha)\b',top[:700],re.I|re.M)
    supplement=re.search(r'^\s*(?:supplementary (?:material|materials|appendix|information|data)|supplemental (?:material|appendix|data)|supporting information|online supplement|appendix)\b',top,re.I|re.M)
    protocol=re.search(r'(?:^\s*(?:protocol|study protocol|clinical trial protocol|trial protocol)\b|:\s*(?:a\s+)?study protocol\b)',front,re.I|re.M)
    if error:dtype='error_or_access_page';type_evidence.append(error.group().strip())
    elif supplement:dtype='supplement_or_appendix';type_evidence.append(supplement.group().strip())
    elif protocol:dtype='protocol';type_evidence.append(protocol.group().strip())
    elif all(sections.values()) and len(texts)>=2:dtype='full_text_candidate'
    elif len(texts)<=2 and re.search(r'\b(?:conference abstract|meeting abstract|poster presentation)\b',top,re.I):dtype='abstract_or_poster'
    elif len(texts)==1 and not all(sections.values()):dtype='abstract_or_short_document'
    pagination=_pagination(texts)
    version='publisher_formatted_candidate' if own_ids or pagination['candidate_ranges'] else 'unconfirmed'
    if re.search(r'\b(?:uncorrected proof|corrected proof|journal pre-proof|accepted manuscript|author manuscript|preprint)\b',top,re.I):
        version='proof_manuscript_or_preprint_review'
    return {'frontmatter_text':front,'own_dois':own_ids,'own_doi_evidence':own,'own_pmids':own_pmids,
        'non_identity_dois':sorted(all_dois-set(own_ids)),'metadata_title':str((metadata or {}).get('title') or '')[:1500],
        'document_type':dtype,'type_evidence':type_evidence,'sections':sections,'version':version,
        'quality_flags':quality,'quality_evidence':evidence,'pagination':pagination,'page_count':len(texts),
        'years_in_frontmatter':sorted(set(re.findall(r'\b(?:19|20)\d{2}\b',front))),
        'publication_year_candidates':sorted(set(re.findall(r'\b((?:19|20)\d{2})\s*[;:]',pre_refs))),
        'filename_used_as_identity':False,'language_assessment':'not_determined_by_this_module'}

def _pdfium_texts(path, max_pages, *, first_page=False):
    import pypdfium2 as pdfium
    from .pdf_runtime import PDFIUM_LOCK
    with PDFIUM_LOCK:
        doc=pdfium.PdfDocument(str(path))
        try:
            if len(doc)>max_pages:raise ValueError('pdf_page_limit')
            texts=[]
            for number in range(min(len(doc), 1) if first_page else len(doc)):
                page=doc[number]
                try:
                    text=page.get_textpage()
                    try:texts.append(text.get_text_range())
                    finally:text.close()
                finally:page.close()
            return texts
        finally:doc.close()


def first_page_identity(path, cfg):
    try:
        texts = _pdfium_texts(path, cfg["max_pdf_pages"], first_page=True)
    except Exception:
        return None
    return analyze_texts(texts, cfg=cfg)


def inspect_pdf(path,cfg=None):
    import pypdf
    c=cfg or config();p=Path(path).resolve();before=sha(p)
    facts={'path':str(p),'file_sha256':before,'inspector_version':'1.4','inspected_at':now()}
    if p.stat().st_size>c['max_pdf_bytes']:return facts|{'technical_error':'pdf_too_large'}
    with p.open('rb') as f:magic=f.read(1024)
    if b'%PDF-' not in magic:return facts|{'technical_error':'not_pdf_bytes'}
    try:
        reader=pypdf.PdfReader(p,strict=False)
        if reader.is_encrypted:
            # Some publisher PDFs set encryption/permission flags but open with no
            # user password. Treat those like other readable PDFs; never guess a password.
            try:
                readable_without_password = bool(reader.decrypt(''))
            except Exception:
                readable_without_password = False
            if not readable_without_password:
                return facts|{'technical_error':'encrypted_pdf'}
            facts['encryption_status'] = 'readable_without_password'
        if len(reader.pages)>c['max_pdf_pages']:return facts|{'technical_error':'pdf_page_limit'}
        texts=[pg.extract_text(extraction_mode='plain') or '' for pg in reader.pages]
        title=getattr(reader.metadata,'title',None) if reader.metadata else None
        facts.update(analyze_texts(texts,{'title':title},c))
        # Some PDFs store the bottom columns before the title. Recover the header
        # in visual order only when the ordinary pre-abstract header is too short.
        # Keep the same section boundary and never search references or metadata.
        if texts and len(facts['frontmatter_text'].strip()) < 100:
            try:
                layout = reader.pages[0].extract_text(extraction_mode='layout') or ''
                recovered = analyze_texts([layout], {'title':title}, c)
                if len(recovered['frontmatter_text'].strip()) >= 40:
                    facts['frontmatter_text'] = recovered['frontmatter_text']
                    facts['frontmatter_origin'] = 'first_page_visual_layout'
                    for key in ('own_dois', 'own_pmids'):
                        facts[key] = sorted(set(facts[key]) | set(recovered[key]))
                    facts['own_doi_evidence'] += [e for e in recovered['own_doi_evidence']
                                                if e not in facts['own_doi_evidence']]
            except Exception:
                pass  # A failed secondary extraction never bypasses the identity gate.
    except Exception:
        # PDFium is already used by the local preview. Some publisher font objects
        # cannot be decoded by pypdf; read the same bytes without changing the PDF.
        try:
            texts=_pdfium_texts(p,c['max_pdf_pages'])
            facts.update(analyze_texts(texts,{},c))
            facts['text_extractor']='pdfium_fallback'
        except Exception as exc:
            if isinstance(exc, ValueError) and str(exc) == 'pdf_page_limit':
                return facts|{'technical_error':'pdf_page_limit'}
            return facts|{'technical_error':'pdf_parse_or_extract_failed'}
    if sha(p)!=before:raise ValueError('PDF changed during identity extraction')
    return facts
