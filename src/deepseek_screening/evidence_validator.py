from .common import normalize

RULE_IDS=[f'I{i:02}' for i in range(1,6)]+[f'X{i:02}' for i in range(1,12)]

def validate_model(obj, schema, cache, allowed_segments=None):
    import jsonschema
    jsonschema.Draft202012Validator(schema).validate(obj)
    errors=[]
    ids=[r['rule_id'] for r in obj['rules']]
    if len(ids)!=len(set(ids)) or set(ids)!=set(RULE_IDS): errors.append('rule_coverage')
    ev_ids=[e['evidence_id'] for e in obj['evidence']]
    if len(ev_ids)!=len(set(ev_ids)): errors.append('duplicate_evidence_id')
    pages={p['segment_id']:p for p in cache['pages']}
    valid=set(); bound=[]
    for e in obj['evidence']:
        p=pages.get(e['segment_id'])
        checks={'segment_known':p is not None,'page_matches':bool(p and p['pdf_page']==e['pdf_page']),
            'segment_in_input':allowed_segments is None or e['segment_id'] in allowed_segments,
            'quote_long_enough':len(normalize(e['quote']))>=12,
            'quote_in_page':bool(p and normalize(e['quote']) in normalize(p['text'])),
            'quote_in_context':normalize(e['quote']) in normalize(e['context']),
            'context_in_page':bool(p and normalize(e['context']) in normalize(p['text']))}
        ok=all(checks.values())
        if not ok: errors.append('invalid_quote_or_locator:'+e['evidence_id'])
        for key,value in checks.items():
            if not value:errors.append(key+':'+e['evidence_id'])
        if ok: valid.add(e['evidence_id'])
        bound.append(dict(e,file_sha256=cache['file_sha256'],quote_verified=ok,
                          normalization='casefold_and_whitespace_only_v1'))
    for r in obj['rules']:
        refs=set(r['evidence_ids'])
        if not refs <= valid: errors.append('unverified_rule_evidence:'+r['rule_id'])
        if any(r['rule_id'] not in e['rule_ids'] for e in obj['evidence'] if e['evidence_id'] in refs):
            errors.append('rule_evidence_link_mismatch:'+r['rule_id'])
        if r['status'] in ('met','not_met') and not refs: errors.append('unsupported_rule:'+r['rule_id'])
        if r['status']=='not_applicable': errors.append('not_applicable_not_permitted:'+r['rule_id'])
        if r['rule_id']=='X08' and r['status'] != 'unclear':
            errors.append('external_retraction_check_required')
    for clue in obj['attachment_clues']+obj['study_links']:
        if not set(clue['evidence_ids'])<=valid: errors.append('unverified_clue_evidence')
        if obj.get('schema_version')=='3.0':
            source_quotes=[e['quote'] for e in obj['evidence'] if e['evidence_id'] in clue['evidence_ids']]
            if not any(normalize(clue['raw_value']) in normalize(q) for q in source_quotes):
                errors.append('clue_raw_value_not_in_source')
    report_refs=set((obj.get('report_context') or {}).get('evidence_ids',[]))
    if not report_refs<=valid:errors.append('unverified_report_context_evidence')
    if (obj.get('report_context') or {}).get('current_report_type','unclear')!='unclear' and not report_refs:
        errors.append('unsupported_report_context')
    language_refs={eid for row in (obj.get('document_checks') or {}).get('language_pages',[]) for eid in row['evidence_ids']}
    if not language_refs<=valid:errors.append('unverified_language_evidence')
    for row in (obj.get('document_checks') or {}).get('language_pages',[]):
        if any(e['segment_id']!=row['segment_id'] for e in obj['evidence'] if e['evidence_id'] in row['evidence_ids']):
            errors.append('language_evidence_wrong_page')
    clue_refs={eid for clue in obj['attachment_clues']+obj['study_links'] for eid in clue['evidence_ids']}|report_refs|language_refs
    for e in obj['evidence']:
        if not e['rule_ids'] and e['evidence_id'] not in clue_refs:
            errors.append('unassigned_evidence:'+e['evidence_id'])
    result={'valid':not errors,'errors':errors,'bound_evidence':bound,'valid_evidence_ids':sorted(valid),
            'contract_version':obj.get('schema_version','legacy')}
    if obj.get('schema_version')=='3.0':
        from .evidence_quality import check_quality
        quality,document,extra=check_quality(obj,cache,valid,allowed_segments)
        allowed=set(pages) if allowed_segments is None else set(allowed_segments)
        if set(obj['relationship_check']['checked_segments'])!=allowed:extra.append('relationship_check_input_coverage')
        result.update(evidence_quality=quality,document_quality=document)
        errors.extend(extra);result['valid']=not errors
    return result
