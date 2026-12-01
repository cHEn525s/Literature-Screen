"""Graded text admission for triage; raw extraction and physical pages stay intact."""
import copy
import json
from .triage import prompt, snippets

POLICY={'version':'mixed_text_pages_v1','minimum_page_characters':150,
        'minimum_readable_fraction':0.5,'minimum_readable_characters':1000,
        'image_content_read':False,
        'prompt_notice':'以下页文字稀少，图像内容未被读取。仅按可提取文字初筛，不得把图片信息缺失当作排除依据；图表内容留人工复核。'}

ANOMALY_POLICY={'version':'local_text_anomalies_v1',
    'maximum_minor_anomalies_per_page':20,'maximum_minor_anomaly_fraction':0.005,
    'minimum_page_characters':150,'minimum_readable_fraction':0.5,
    'minimum_readable_characters':1000,'image_content_read':False,
    'original_text_modified':False,'severe_page_action':'omit_text_with_physical_page_notice',
    'prompt_notice':'部分页提取文字有异常符号，或异常较多的页未提供文字。'
        '只依据实际提供且可辨认的文字初筛；异常符号、数字、分组、否定词不得自行补写或猜测。'
        '不能因未提供、缺字或未读图像推断排除；这些位置留人工对照PDF核验。'}


def anomaly_count(text):
    return sum(c=='\ufffd' or (ord(c)<32 and c not in '\n\t\r') for c in text)


def _admit_local_anomalies(cache):
    pages=cache['pages'];details=[];minor=[];excluded=[]
    for page in pages:
        text=page['text'];count=anomaly_count(text)
        if 'garbled' in page.get('quality_flags',[]) and not count:
            return cache  # Unknown diagnostic: do not silently clear its finding.
        if not count:continue
        fraction=count/max(1,len(text))
        is_minor=(count<=ANOMALY_POLICY['maximum_minor_anomalies_per_page'] and
                  fraction<=ANOMALY_POLICY['maximum_minor_anomaly_fraction'])
        (minor if is_minor else excluded).append(page['pdf_page'])
        details.append({'pdf_page':page['pdf_page'],'anomaly_count':count,
                        'characters':len(text),'anomaly_fraction':round(fraction,6),
                        'action':'retain_with_warning' if is_minor else 'omit_text'})
    if not details:return cache
    sparse=[p['pdf_page'] for p in pages if len(p['text'].strip())<150]
    readable=[p for p in pages if p['pdf_page'] not in excluded and p['pdf_page'] not in sparse]
    characters=sum(len(p['text'].strip())-anomaly_count(p['text']) for p in readable)
    if (len(readable)/len(pages)<ANOMALY_POLICY['minimum_readable_fraction'] or
            characters<ANOMALY_POLICY['minimum_readable_characters']):
        return cache
    value=copy.deepcopy(cache);value['blocked']=False
    value['extractor']={**value['extractor'],'triage_text_policy':copy.deepcopy(ANOMALY_POLICY)}
    value['text_coverage']={'sparse_pages':sparse,'page_count':len(pages),
        'readable_pages':len(readable),'readable_characters':characters,'image_content_read':False,
        'minor_anomaly_pages':minor,'excluded_text_pages':excluded,'anomaly_details':details,
        'requires_manual_exclusion_review':bool(excluded),'original_text_modified':False}
    return value


def admit_mixed_text(cache):
    if not cache.get('blocked') or not cache.get('pages'):return cache
    pages=cache['pages']
    if any('garbled' in p.get('quality_flags',[]) for p in pages):
        return _admit_local_anomalies(cache)
    sparse=[p['pdf_page'] for p in pages if len(p['text'].strip())<POLICY['minimum_page_characters']]
    readable=[p for p in pages if p['pdf_page'] not in sparse]
    characters=sum(len(p['text'].strip()) for p in readable)
    if (not sparse or len(readable)/len(pages)<POLICY['minimum_readable_fraction'] or
            characters<POLICY['minimum_readable_characters']):return cache
    value=copy.deepcopy(cache);value['blocked']=False
    value['extractor']={**value['extractor'],'triage_text_policy':copy.deepcopy(POLICY)}
    value['text_coverage']={'sparse_pages':sparse,'page_count':len(pages),
        'readable_pages':len(readable),'readable_characters':characters,'image_content_read':False}
    return value


def triage_snippets(cache, overlap=160):
    # Build reference boundaries on the original pages before excluding bad pages.
    index=snippets(cache, overlap=overlap)
    coverage=cache.get('text_coverage')
    if coverage:
        excluded=set(coverage.get('excluded_text_pages',[]))
        index['snippets']=[s for s in index['snippets'] if not any(
            location['pdf_page'] in excluded for location in s['locations'])]
        index['text_coverage']=copy.deepcopy(coverage)
    return index


def coverage_warning(index):
    coverage=index.get('text_coverage')
    if not coverage:return ''
    notes=[]
    if coverage.get('sparse_pages'):
        notes.append('PDF第'+ '、'.join(map(str,coverage['sparse_pages']))+'页为少文字/图表候选页，图片内容未读取；按可提取文字初筛，图表须人工复核。')
    if coverage.get('minor_anomaly_pages'):
        notes.append('PDF第'+'、'.join(map(str,coverage['minor_anomaly_pages']))+
            '页有少量异常字符，原提取文字保留；异常符号及相关数字、组别含义须人工核对。')
    if coverage.get('excluded_text_pages'):
        notes.append('PDF第'+'、'.join(map(str,coverage['excluded_text_pages']))+
            '页提取文字异常较多，本次未发送这些页的文字；按其余文字初筛，这些页须人工核对。')
    return ' '.join(notes)


def guard_quality_decision(result,index):
    """Never support exclusion with missing pages or a damaged cited symbol."""
    coverage=index.get('text_coverage') or {}
    if not coverage.get('anomaly_details') or result.get('decision')!='exclusion_candidate':return result
    damaged_evidence=any(e.get('effect')=='excludes' and anomaly_count(e.get('quote_original',''))
                         for e in result.get('evidence',[]))
    if not coverage.get('excluded_text_pages') and not damaged_evidence:return result
    value=copy.deepcopy(result);value['decision']='retain'
    if value.get('assessment_mode') == 'final_api':
        value['formal_eligibility'] = 'pending'
    value['pending']=list(dict.fromkeys([*value.get('pending',[]),
        '本轮部分页文字未发送或排除证据含异常字符，排除建议须人工对照完整PDF复核，先保留待核。']))
    return value


def triage_messages(rules,index):
    from .final_assessment import extend_messages
    messages=extend_messages(prompt(rules,index), index)
    if index.get('text_coverage'):
        coverage=index['text_coverage']
        notice=ANOMALY_POLICY['prompt_notice'] if coverage.get('anomaly_details') else POLICY['prompt_notice']
        messages[0]['content']+=notice+coverage_warning(index)
        payload=json.loads(messages[1]['content']);payload['text_coverage']=index['text_coverage']
        messages[1]['content']=json.dumps(payload,ensure_ascii=False,separators=(',', ':'))
    return messages
