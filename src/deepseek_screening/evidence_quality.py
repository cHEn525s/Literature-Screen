"""Source-bound quality assistance. These checks are not a semantic truth oracle."""
import re
from .common import normalize, digest

HEADINGS = {
    'abstract': r'(?:abstract|summary)',
    'introduction': r'(?:introduction|background)',
    'methods': r'(?:patients and methods|materials and methods|methods|statistical (?:analysis|considerations))',
    'results': r'results', 'discussion': r'(?:discussion|conclusions?)',
    'references': r'(?:references|bibliography)',
    'acknowledgments': r'(?:acknowledg(?:e)?ments|appendix)',
}
ENGLISH = set('the and of to in was were with for patients study treatment from by as a an is on at we had this that or not between results groups survival trial randomized randomised placebo reported assigned received'.split())
FOREIGN = set('les des une pour dans avec sont nous cette et le la der die das und mit eine nicht los las una para del con por'.split())


def source_sections(cache):
    """Offsets are in normalized source text, never raw PDF coordinates."""
    result = {}; active = 'unclear'; anchor = None; abstract_page = None
    for page in cache['pages']:
        text = page['text']; norm = normalize(text); marks = []
        offset = 0
        for line in text.splitlines(keepends=True):
            value = line.strip()
            for kind, pattern in HEADINGS.items():
                if re.fullmatch(pattern, value, re.I):
                    if active=='references' and kind!='references':break
                    start = len(normalize(text[:offset]))
                    if start and start < len(norm): start += 1
                    # Structured abstract subheadings on the same page stay abstract.
                    if active == 'abstract' and abstract_page == page['pdf_page'] and kind in ('methods','results','discussion'):
                        break
                    active = kind
                    if kind == 'abstract': abstract_page = page['pdf_page']
                    anchor = {'pdf_page': page['pdf_page'], 'quote': value}
                    marks.append({'start': start, 'section': active, 'anchor': anchor})
                    break
            offset += len(line)
        # Carry the section that preceded this page, not its last heading.
        result[page['segment_id']] = {'text': norm, 'marks': marks}
    active = 'unclear'; anchor = None
    for page in cache['pages']:
        entry = result[page['segment_id']]
        entry['initial_section'] = active; entry['initial_anchor'] = anchor
        if entry['marks']:
            active = entry['marks'][-1]['section']; anchor = entry['marks'][-1]['anchor']
    return result


def locate_section(entry, quote):
    q = normalize(quote); text = entry['text']; starts = []
    pos = text.find(q)
    while pos >= 0:
        starts.append(pos); pos = text.find(q, pos + 1)
    if len(starts) != 1:
        return {'section': 'unclear', 'anchor': None, 'unique': False}
    start = starts[0]; end = start + len(q)
    section = entry['initial_section']; anchor = entry['initial_anchor']
    for mark in entry['marks']:
        if mark['start'] <= start:
            section = mark['section']; anchor = mark['anchor']
        elif mark['start'] < end:
            return {'section': 'mixed', 'anchor': None, 'unique': True}
    return {'section': section, 'anchor': anchor, 'unique': True,
            'normalized_start': start, 'normalized_end': end}


def page_language(text):
    words = re.findall(r"[a-zA-Z]+", text.casefold())
    chars = [c for c in text if c.isalpha()]
    if len(words) < 25 or not chars: return 'unclear'
    latin = sum(c.isascii() for c in chars) / len(chars)
    english = sum(w in ENGLISH for w in words)
    foreign = sum(w in FOREIGN for w in words)
    if latin < .80 or foreign > english: return 'non_english_or_mixed'
    if english / len(words) >= .09 and len(set(words) & ENGLISH) >= 5:
        return 'english_candidate'
    return 'unclear'


def check_quality(model, cache, valid_ids, allowed_segments=None):
    sections = source_sections(cache); pages = {p['segment_id']:p for p in cache['pages']}
    ev = {e['evidence_id']: e for e in model['evidence']}
    quality = {}
    for eid, e in ev.items():
        located = locate_section(sections[e['segment_id']], e['quote']) if e['segment_id'] in sections else {'section':'unclear','anchor':None,'unique':False}
        claim = e.get('section_basis') or {}
        anchor = claim.get('heading_quote','')
        anchor_page = claim.get('heading_page')
        source_anchor = located.get('anchor')
        verified = (eid in valid_ids and located['unique'] and located['section'] not in ('unclear','mixed')
                    and claim.get('kind') == located['section'] and bool(source_anchor)
                    and anchor_page == source_anchor['pdf_page'] and normalize(anchor) == normalize(source_anchor['quote']))
        quality[eid] = {'section_verified': verified, 'source_section':located['section'],
            'source_anchor':source_anchor, 'declared_section':claim.get('kind','unclear'),
            'assessment_scope':e.get('assessment_scope','unclear'),
            'support_dimensions':e.get('support_dimensions',[]),
            'numeric_or_font_review':bool(re.search(r'/H\d{4,}|\ufffd',e['quote'])),
            'review_pdf_page':e['pdf_page'],
            'locator':{k:located[k] for k in ('normalized_start','normalized_end') if k in located},
            'limits':'Source heading binding assists review; it does not verify meaning.'}
    allowed = set(pages) if allowed_segments is None else set(allowed_segments)
    checks = model.get('document_checks') or {}; declared = checks.get('checked_segments',[])
    errors = []
    if set(declared) != allowed or len(declared) != len(set(declared)):
        errors.append('document_check_input_coverage')
    language_rows = checks.get('language_pages',[])
    checked = [r['segment_id'] for r in language_rows]
    if set(checked) != allowed or len(checked) != len(set(checked)):
        errors.append('language_page_coverage')
    language = []; ev_byid = ev
    for row in language_rows:
        sid = row['segment_id']; page = pages.get(sid)
        refs = row['evidence_ids']
        bound = bool(refs) and all(eid in valid_ids and ev_byid[eid]['segment_id'] == sid for eid in refs)
        body_supported=bound and any(quality.get(eid,{}).get('section_verified') and
            quality[eid]['source_section'] not in ('abstract','references','unclear') for eid in refs)
        local = page_language(page['text']) if page else 'unclear'
        # References may share a page with narrative: do not exempt the whole page.
        entry = sections.get(sid,{})
        marks=entry.get('marks',[])
        entire_references = (all(m['section']=='references' for m in marks) and
            (entry.get('initial_section') == 'references' or bool(marks and marks[0]['start']<160)))
        exempt = row['language']=='non_narrative' and entire_references
        supported = row['language']=='english' and local=='english_candidate' and body_supported
        language.append({'segment_id':sid,'local_assistance':local,'model_language':row['language'],
                         'evidence_bound':bound,'body_language_evidence':body_supported,'supported':supported or exempt,'reference_only':exempt})
    coverage_ok = not errors and allowed == set(pages)
    supported = coverage_ok and bool(language) and all(r['supported'] for r in language)
    doc = {'checked_segments':sorted(allowed), 'all_physical_pages_checked':coverage_ok,
           'language':'english_supported' if supported else 'needs_review', 'language_pages':language,
           'complete_body_confirmed':False, 'cache_sha256':digest(cache),
           'unresolved':checks.get('unresolved',[]),
           'source_quality_issues':[{'pdf_page':p['pdf_page'],'segment_id':p['segment_id'],
               'issue':'font_encoding_artifacts_review','action':'view original physical page; do not silently correct numeric values'}
               for p in cache['pages'] if p['segment_id'] in allowed and re.search(r'/H\d{4,}|\ufffd',p['text'])],
           'limits':'Automatic assistance plus model evidence; uncertain/conflicting pages need source review. Not medical validation.'}
    if doc['unresolved']: doc['language']='needs_review'
    return quality, doc, errors


def evidence_sufficiency(rule, model, validation):
    """Require specific validated citations for each declared support dimension."""
    ev={e['evidence_id']:e for e in model['evidence']}; q=validation.get('evidence_quality',{})
    rid=rule['rule_id']; needed=set(rule.get('evidence_basis',[])); found=set()
    for eid in rule['evidence_ids']:
        e=ev.get(eid,{}); item=q.get(eid,{})
        if eid not in validation.get('valid_evidence_ids',[]) or not item.get('section_verified') or item.get('numeric_or_font_review'):continue
        if e.get('assessment_scope')!='current_report':continue
        section=item['source_section']
        dims=set(e.get('support_dimensions',[]))
        # Title/abstract cannot establish these body-level dimensions.
        if section in ('abstract','references'):continue
        if section!='methods':dims.discard('methods_randomization')
        if section!='results':dims.discard('actual_randomized_results')
        quote=normalize(e.get('quote',''))
        # Narrow negative checks, never positive eligibility from keywords.
        recruitment_only=bool(re.fullmatch(r'(?:results\s+)?(?:we\s+)?(?:recruited|enrolled|randomi[sz]ed|assigned)\s+\d+\s+(?:patients|participants)[^.]*\.?',quote))
        if recruitment_only:
            dims.discard('actual_randomized_results')
            if rid=='X02' and rule['status']=='not_met':dims.discard('article_content')
        if re.search(r'\bphase\s+(?:i{1,3}|iv|[1-4])\b',quote) and not re.search(r'\b(?:aim\w*|purpose|objective\w*|evaluat\w*|determin\w*|compar\w*|test\w*)\b',quote):
            dims.discard('study_objectives')
        if rid in ('X04','X05') and re.fullmatch(r'.*(?:cut.?off|locked|lock).*(?:\d{4}).*',quote) and not re.search(r'\b(?:report|previous|update|republication|duplicate)\w*\b',quote):
            dims.discard('report_relationship')
        found.update(dims)
    if rid in ('I05','X11') and 'full_text_language' in needed:
        doc=validation.get('document_quality',{})
        if doc.get('language')=='english_supported' and doc.get('complete_body_confirmed'):
            found.add('full_text_language')
        else:found.discard('full_text_language')
        # A non-English conclusion needs actual non-English body evidence; English
        # assistance is never used to prove the opposite polarity.
        if (rid=='I05' and rule['status']=='not_met') or (rid=='X11' and rule['status']=='met'):
            found.discard('full_text_language')
            docrows=doc.get('language_pages',[])
            if any(r['model_language']=='non_english' and r['local_assistance']=='non_english_or_mixed' and r['evidence_bound'] for r in docrows):
                found.add('full_text_language')
    if rid=='I05' and rule['status']=='not_met':
        # A true English quotation cannot prove that the body is non-English.
        rows=validation.get('document_quality',{}).get('language_pages',[])
        if not any(r['model_language']=='non_english' and r['local_assistance']=='non_english_or_mixed' and r['evidence_bound'] for r in rows):
            return False
    return needed <= found
