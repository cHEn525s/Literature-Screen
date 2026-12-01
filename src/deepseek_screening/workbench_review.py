"""Read-only rule/evidence projection and source-bound human screening reviews.

Reviews never mutate model results, eligibility criteria, source files or billing.
"""
import copy
import json
import uuid
from pathlib import Path
from .common import recorded_path, read, write, sha, digest, now, safe_id

REVIEW_VERSION = 'human-triage-review-1'
RULE_ORDER = [f'I{i:02d}' for i in range(1, 6)] + [f'X{i:02d}' for i in range(1, 12)]
DISPOSITIONS = {'retain': '初筛保留，继续评估', 'needs_check': '保留待核，需补件或核证',
                'second_review': '保留待核，交第二人复核', 'exclude': '人工建议排除'}
AGREEMENTS = {'agree': '认同系统去向', 'disagree': '不认同，调整去向或理由', 'uncertain': '仍不确定'}
VIEW_FIELDS = {'rule_overview', 'human_review', 'assessment_fingerprint', 'review_revision',
               'stale_materials', 'stale_rules', 'effective_disposition', 'effective_disposition_label', 'final_decision',
               'review_context_fingerprint'}


def fingerprint(result):
    # Re-displaying/replaying the SAME assessment must not invalidate a review.
    ignored = VIEW_FIELDS | {'updated_at', 'origin', 'collection_id'}
    return digest({k: v for k, v in result.items() if k not in ignored})


def catalog(workspace):
    rules = {r['rule_id']: r for r in workspace.rules()['rules']}
    if set(rules) != set(RULE_ORDER):
        raise ValueError('规则清单不完整，请先核对原规则配置')
    return {'rules_sha256': sha(workspace.project/'config/screening_rules.yaml'),
            'notice': 'I表示纳入要求，X表示排除条件；这些是规则编号，不是引文本身的编号。'
                      '已有可定位证据不等于满足规则；未提供证据不等于不符合或命中排除。',
            'rules': [{'rule_id': rid, 'label': rules[rid]['label'], 'type': rules[rid]['type'],
                       'criterion': rules[rid]['target_clause'], 'verbatim': rules[rid]['verbatim'],
                       'source_paragraph': rules[rid].get('source_paragraph'),
                       'external_or_cross_record': bool(rules[rid].get('external_or_cross_record'))}
                      for rid in RULE_ORDER]}


def bound_evidence(result):
    found = []
    for i, e in enumerate(result.get('evidence') or []):
        if not isinstance(e, dict) or e.get('source_verified') is not True or \
                not e.get('quote_original') or not e.get('locations'):
            continue
        ids = [e['rule_id']] if isinstance(e.get('rule_id'), str) else e.get('rule_ids', [])
        ids = [x for x in ids if isinstance(x, str) and x in RULE_ORDER] if isinstance(ids, list) else []
        found.append({'evidence_key': e.get('evidence_id') or e.get('snippet_id') or f'bound-{i+1}',
                      'evidence_index': i, 'rule_ids': ids, 'locations': e['locations'],
                      'quote_original': e['quote_original'], 'effect': e.get('effect')})
    return found


def legacy_rule_claims(workspace, result):
    """Only read the immutable raw response already bound to this result.

    Historical model opinions are labeled as opinions even if the old audit passed.
    No SDK or live request is used to manufacture missing rule statuses.
    """
    source = result.get('response_source') or {}
    if result.get('rules_sha256') != sha(workspace.project/'config/screening_rules.yaml'):
        return {}
    try:
        p = recorded_path(source['path']).resolve()
        if not p.is_relative_to((workspace.project/'data/responses').resolve()) or sha(p) != source['sha256']:
            return {}
        obj = json.loads(read(p).get('content') or '')
        claims = {}
        for r in obj.get('rules', []):
            if isinstance(r, dict) and isinstance(r.get('rule_id'), str) and r['rule_id'] in RULE_ORDER:
                if r['rule_id'] in claims:
                    return {}  # No ambiguous duplicate claim wins silently.
                claims[r['rule_id']] = {'status': r.get('status') if r.get('status') in
                    ('met', 'not_met', 'unclear', 'not_applicable') else 'unclear',
                    'explanation': str(r.get('explanation', ''))[:4000],
                    'evidence_ids': [x for x in r.get('evidence_ids', []) if isinstance(x, str)]}
        return claims
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def project_result(workspace, raw):
    from .offline_reassessment import resolve
    from .external_checks import apply
    raw=apply(workspace,resolve(workspace,raw))
    result = {k: copy.deepcopy(v) for k, v in raw.items() if k not in VIEW_FIELDS}
    sid = safe_id(result['source_id'])
    from .material_versions import stale
    result['stale_materials'] = stale(workspace,result,workspace.register(sid))
    result['stale_rules'] = result.get('rules_sha256') != sha(workspace.project/'config/screening_rules.yaml')
    result['assessment_fingerprint'] = fingerprint(result)
    result['review_context_fingerprint'] = digest({
        'assessment': result['assessment_fingerprint'], 'materials': workspace.register(sid),
        'rules': sha(workspace.project/'config/screening_rules.yaml')})
    rp = workspace.root/'reviews'/f'{sid}.json'
    review = {k: v for k, v in read(rp).items() if k != 'reviewer'} if rp.exists() else None
    result['review_revision'] = review['review_id'] if review else None
    if review:
        review = copy.deepcopy(review)
        from .material_versions import review_stale
        if review.get('review_context_fingerprint'):
            review['stale'] = (review['review_context_fingerprint'] != result['review_context_fingerprint'] or
                               result['stale_rules'])
        else:
            review['stale'] = (review['assessment_fingerprint'] != result['assessment_fingerprint'] or
                               result['stale_materials'] or result['stale_rules'] or review_stale(workspace,review,workspace.register(sid)))
    result['human_review'] = review
    active = review if review and not review['stale'] else None
    result['effective_disposition'] = active['disposition'] if active else None
    result['effective_disposition_label'] = DISPOSITIONS[active['disposition']] if active else '尚无适用于当前结果的人工审核'
    evidence = bound_evidence(result); claims = legacy_rule_claims(workspace, result)
    fresh={c['rule_id']:c for c in result.get('rule_checks',[]) if isinstance(c,dict) and isinstance(c.get('rule_id'),str)}
    evaluated={c['rule_id']:c for c in result.get('rule_evaluations',[])}
    overview = []
    for rule in catalog(workspace)['rules']:
        rid = rule['rule_id']; ev = [e for e in evidence if rid in e['rule_ids']]
        claim = claims.get(rid); known_ids = {e['evidence_key'] for e in ev}
        unbound = [x for x in (claim or {}).get('evidence_ids', []) if x not in known_ids]
        state = 'evidence_available' if ev else 'uncertain'
        text = f'已有可定位证据 {len(ev)} 条' if ev else '未提供该项可定位证据，待核'
        if unbound:
            text += f'；另有 {len(unbound)} 条历史引用待核'
        opinion = '未逐项判定；需人工核实'
        if claim:
            if claim['status'] == 'met':
                opinion = '历史模型：符合纳入项' if rule['type'] == 'inclusion' else '历史模型：命中排除项'
            elif claim['status'] == 'not_met':
                opinion = '历史模型：不符合纳入项' if rule['type'] == 'inclusion' else '历史模型：未命中排除项'
            else:
                opinion = '历史模型：不确定或待外查'
            opinion += '（仅参考）'
        if not ev or unbound or (claim and claim['status'] in ('unclear', 'not_applicable')):
            state = 'uncertain'
        status='unclear';label='待核';color='unresolved';external_review=None
        model=fresh.get(rid)
        evaluation=evaluated.get(rid)
        if model:
            status=(evaluation or model).get('status','unclear')
            explanation=(evaluation or model).get('explanation','')
            valid=evaluation.get('validated') if evaluation else bool(ev) and set(model.get('snippet_ids',[]))<=known_ids
            if not valid:status='unclear'
            opinion={'met':'符合纳入要求' if rule['type']=='inclusion' else '命中排除条件',
                     'not_met':'不符合纳入要求' if rule['type']=='inclusion' else '未命中排除条件',
                     'unclear':'不确定 / 待核','not_applicable':'不适用'}.get(status,'不确定 / 待核')
            if evaluation and evaluation.get('external_review'):
                external_review=evaluation['external_review'];opinion+='（外部核查已登记）'
                text='外部核查来源：'+external_review['reference']
            elif rule['external_or_cross_record']:
                opinion+='（外部核查待完成）'
            state='evidence_available' if valid and status not in ('unclear','not_applicable') else 'uncertain'
        else:
            explanation=(claim or {}).get('explanation','')
            if claim and ev and not unbound:status=claim['status']
        if status in ('met','not_met'):
            adverse=(rule['type']=='inclusion' and status=='not_met') or (rule['type']=='exclusion' and status=='met')
            color='adverse' if adverse else 'inclusion_met' if rule['type']=='inclusion' else 'exclusion_clear'
            label=('不符合' if rule['type']=='inclusion' else '命中排除') if adverse else ('符合' if rule['type']=='inclusion' else '未命中')
        elif rule['external_or_cross_record'] and model:label='待外核'
        overview.append({**rule, 'evidence_state': state, 'evidence_summary': text,
                         'evidence': ev, 'unbound_evidence_ids': unbound, 'model_opinion': opinion,
                         'model_explanation': explanation,'rule_status':status,'status_label':label,
                         'status_color':color,'external_review':external_review,
                         'validation_errors':(evaluation or {}).get('validation_errors',[]),
                         'human_status': active.get('rule_assessments', {}).get(rid, 'unreviewed') if active else 'unreviewed'})
    result['rule_overview'] = overview
    from .final_decisions import present as final_present
    final_value = final_present(workspace, result)
    if final_value is not None:
        result['final_decision'] = final_value
    return result


def save_review(workspace, data):
    with workspace.lock:
        if workspace.busy or getattr(workspace, 'queued', False):
            raise ValueError('本批运行中，请结束后再保存审核')
        sid = safe_id(str(data.get('source_id', '')))
        if sid not in workspace.records:
            raise ValueError('来源记录号不存在')
        p = workspace.root/'current'/f'{sid}.json'
        if not p.exists():
            raise ValueError('本条尚无可审核的当前结果')
        raw = read(p); current = project_result(workspace, raw)
        current_context = data.get('review_context_fingerprint')
        if current_context is not None and current_context != current['review_context_fingerprint']:
            raise ValueError('当前资料已变化，请刷新本篇后再保存人工审核')
        if current['stale_rules'] or (current['stale_materials'] and not current_context):
            raise ValueError('资料或规则已变化，请更新当前结果后再审核')
        if data.get('assessment_fingerprint') != current['assessment_fingerprint']:
            raise ValueError('系统结果已更新，请刷新并重新审核')
        if data.get('review_revision') != current['review_revision']:
            raise ValueError('审核记录已被更新，请刷新后再保存')
        agreement = data.get('agreement'); disposition = data.get('disposition')
        if agreement not in AGREEMENTS or disposition not in DISPOSITIONS:
            raise ValueError('请选择是否认同系统，以及人工初筛去向')
        reason = data.get('reason', ''); reference = data.get('source_reference', '')
        if not isinstance(reason, str) or not isinstance(reference, str) or max(len(reason), len(reference)) > 10000:
            raise ValueError('审核文字过长或格式无效')
        if agreement == 'uncertain' and disposition not in ('needs_check', 'second_review'):
            raise ValueError('仍不确定时，请选择保留待核或交第二人复核')
        if agreement == 'agree' and ((disposition == 'exclude') != (raw.get('decision') == 'exclusion_candidate')):
            raise ValueError('人工去向与系统去向不同，请选择“不认同”')
        selected = data.get('selected_rule_ids', [])
        if not isinstance(selected, list) or any(not isinstance(s, str) or s not in RULE_ORDER for s in selected):
            raise ValueError('涉及规则编号无效，请使用I01至I05、X01至X11')
        selected = [s for s in RULE_ORDER if s in selected]
        statuses = data.get('rule_assessments', {})
        if not isinstance(statuses, dict) or any(k not in RULE_ORDER or v not in
                ('met', 'not_met', 'unclear', 'unreviewed') for k, v in statuses.items()):
            raise ValueError('逐项人工状态无效')
        evidence = [e for e in bound_evidence(raw) if set(e['rule_ids']) & set(selected)]
        if disposition == 'exclude' and not selected:
            raise ValueError('建议排除时，请至少选择一项涉及规则')
        event = {'review_version': REVIEW_VERSION, 'review_id': uuid.uuid4().hex, 'source_id': sid,
                 'assessment_fingerprint': current['assessment_fingerprint'],
                 'rules_sha256': raw['rules_sha256'], 'materials_sha256': raw['materials_sha256'],
                 'previous_review_id': current['review_revision'], 'reviewed_at': now(),
                 'agreement': agreement, 'agreement_label': AGREEMENTS[agreement],
                 'disposition': disposition, 'disposition_label': DISPOSITIONS[disposition],
                 'reason': reason.strip(), 'source_reference': reference.strip(),
                 'selected_rule_ids': selected, 'rule_assessments': statuses,
                 'evidence_snapshot': evidence, 'system_decision': raw['decision'],
                 'exclusion_evidence_pending': disposition == 'exclude' and not evidence and not reference.strip(),
                 'system_result_sha256': sha(p), 'formal_eligibility': 'not_decided'}
        if current_context:
            event.update(review_context_fingerprint=current_context,
                         reviewed_current_materials_sha256=digest(workspace.register(sid)),
                         system_materials_stale_at_review=current['stale_materials'])
        if raw.get('material_binding_version')=='body-1':
            from .material_versions import review_binding
            scope=data.get('material_scope','body')
            if scope not in ('body','all_materials'):raise ValueError('人工审核资料范围无效')
            event['material_scope']=scope
            event['review_material_binding']=review_binding(workspace,sid,workspace.register(sid))
        write(workspace.root/'review_events'/sid/(event['review_id']+'.json'), event)
        write(workspace.root/'reviews'/f'{sid}.json', event, immutable=False)
        return project_result(workspace, raw)
