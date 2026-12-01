import json
from pathlib import Path
from .common import digest

def select(cache, max_bytes=180000):
    if cache['blocked']: raise ValueError('extraction_blocked; inspect rendered pages/OCR externally')
    from .evidence_quality import source_sections
    sections=source_sections(cache)
    chunks=[]; current=[]; size=0
    for page in cache['pages']:
        segment={k:page[k] for k in ['pdf_page','segment_id','text']}
        context=sections[page['segment_id']]
        if context['initial_anchor'] or context['marks']:
            segment['source_section_context']={k:context[k] for k in ['initial_section','initial_anchor','marks']}
        n=len(json.dumps(segment,ensure_ascii=False).encode())
        if n>max_bytes: raise ValueError('single_page_exceeds_limit')
        if current and size+n>max_bytes:
            chunks.append(current); current=[]; size=0
        current.append(segment); size+=n
    if current: chunks.append(current)
    return {'chunks':chunks,'coverage':[p['segment_id'] for p in cache['pages']],
            'coverage_mode':'all_physical_pages_including_references','references_excluded':[],
            'selection_sha256':digest(chunks),'required_requests':len(chunks)+(1 if len(chunks)>1 else 0)}

def messages(project, segments, phase='whole', summaries=None):
    import yaml
    project=Path(project)
    rules=yaml.safe_load((project/'config/screening_rules.yaml').read_text('utf-8'))
    schema=json.loads((project/'config/model_schema.json').read_text('utf-8'))
    system=(project/'prompts/screening_prompt.md').read_text('utf-8')
    user={'phase':phase,'rules':rules,'schema':schema,'article_segments':segments,
          'partial_reports':summaries or []}
    return [{'role':'system','content':system},{'role':'user','content':json.dumps(user,ensure_ascii=False)}]

def token_upper_bound(msgs):
    # Legacy detailed-audit budget retains its existing wire-size reservation.
    return len(json.dumps(msgs,ensure_ascii=False).encode('utf-8'))+2048


def model_content_upper_bound(msgs):
    # Bound the model-visible content, not a second JSON encoding of that JSON.
    # One token per UTF-8 byte remains conservative; reserve framing separately.
    return sum(len(m['content'].encode('utf-8')) + len(m.get('role','').encode('utf-8'))
               for m in msgs)+2048
