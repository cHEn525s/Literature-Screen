"""Evaluate the existing criteria; distinguish screening from external verification."""
import copy
import re


def external_note(text,external_ids):
    return any(re.search(r'(?<![A-Za-z0-9])'+re.escape(rid)+r'(?![A-Za-z0-9])',text) for rid in external_ids)


def evaluate(result,obj,index,rules,body_complete):
    result=copy.deepcopy(result)
    final=index['final_assessment']
    rulemap={r['rule_id']:r for r in rules['rules']}
    known={s['snippet_id']:s for s in index['snippets']}
    checks=obj.get('rule_checks')
    errors=[];evaluations=[]
    if not isinstance(checks,list) or any(not isinstance(c,dict) for c in checks):checks=[]
    by_rule={c.get('rule_id'):c for c in checks if isinstance(c.get('rule_id'),str)}
    if len(checks)!=len(rulemap) or set(by_rule)!=set(rulemap):errors.append('最终规则清单缺失、重复或含未知编号。')
    for rid,rule in rulemap.items():
        check=by_rule.get(rid,{})
        status=check.get('status','unclear');ids=check.get('snippet_ids',[])
        problems=[];accepted=[]
        if not check:problems.append('缺少规则核查')
        if status not in rule.get('allowed_statuses',['met','not_met','unclear']):problems.append('状态无效')
        if status=='not_applicable' and not rule.get('not_applicable_allowed'):problems.append('不允许不适用状态')
        if not isinstance(ids,list) or any(not isinstance(i,str) for i in ids):
            problems.append('证据编号格式无效');ids=[]
        if len(ids)!=len(set(ids)):problems.append('证据编号重复')
        explanation=check.get('explanation','')
        if not isinstance(explanation,str) or not explanation.strip():problems.append('缺少逐条判断解释')
        adverse=(rule['type']=='inclusion' and status=='not_met') or (rule['type']=='exclusion' and status=='met')
        effect='excludes' if adverse else 'supports'
        if status!='unclear':
            if any(e.get('effect')!=effect for e in result.get('evidence',[]) if e.get('rule_id')==rid):
                problems.append('证据方向与逐项判断冲突')
            for sid in ids:
                snippet=known.get(sid)
                if not snippet:
                    problems.append('证据编号不在实际发送片段中：'+sid);continue
                rows=[e for e in result.get('evidence',[]) if e.get('rule_id')==rid and e.get('snippet_id')==sid]
                if any(e.get('effect')!=effect for e in rows):
                    problems.append('证据方向与逐项判断冲突：'+sid);continue
                # rule_checks already explicitly cites this exact input span. It is
                # valid evidence even when the redundant evidence array omitted it.
                if not rows:
                    if not snippet.get('quote_original') or not snippet.get('locations'):
                        problems.append('规则引用缺少原文位置：'+sid);continue
                    result.setdefault('evidence',[]).append(dict(snippet,rule_id=rid,effect=effect,
                        explanation=explanation,source_verified=True,evidence_origin='saved_rule_check',
                        semantic_review='human_review_required'))
                scope=snippet.get('source_scope')
                if scope in ('article_text','supplement_text'):
                    accepted.append(sid)
                elif rid in ('X04','X05') and scope=='references_or_mixed':
                    # Reference metadata is useful for report relationships, alongside
                    # current-report text; it never proves a clinical result alone.
                    accepted.append(sid)
            if not accepted:problems.append('缺少可核验的本项证据')
            if accepted and all(known[s].get('source_scope')=='references_or_mixed' for s in accepted):
                problems.append('报告关系仅有参考文献，缺少当前报告依据')
        elif index.get('compact_checks'):
            for sid in dict.fromkeys(ids):
                snippet = known.get(sid)
                if not snippet or not snippet.get('quote_original') or not snippet.get('locations'):
                    problems.append('待核引用无法定位：'+sid)
                    continue
                result['evidence'].append(dict(snippet, rule_id=rid, effect='context',
                    explanation=explanation, source_verified=True, evidence_origin='saved_rule_check',
                    semantic_review='human_review_required'))
        valid=not problems
        evaluations.append({'rule_id':rid,'type':rule['type'],'status':status,'validated':valid,
            'snippet_ids':list(dict.fromkeys(ids)),'accepted_snippet_ids':accepted,
            'explanation':explanation,'validation_errors':problems,
            'external_required':bool(rule.get('external_or_cross_record')),
            'external_verified':False,'status_source':'model'})
        errors.extend(rid+'：'+message+'。' for message in problems)
    if not body_complete:errors.append('正文身份或完整性尚待核对。')
    if (index.get('text_coverage') or {}).get('excluded_text_pages'):
        errors.append('部分正文页文字未发送，最终资格须核对完整正文。')
    external_ids={rid for rid,r in rulemap.items() if r.get('external_or_cross_record')}
    notes=[p for p in obj.get('pending',[]) if isinstance(p,str)] if isinstance(obj.get('pending'),list) else []
    errors.extend(p for p in result.get('pending',[]) if p not in notes and p not in errors)
    if obj.get('eligibility') not in ('include','exclude','pending'):errors.append('最终资格状态无效。')
    result.update(assessment_mode='final_api',assessment_contract='final-assessment-3',
        attachments_read=bool(final['attachments_read']),attachments_read_sha256=final['attachments_read'],
        material_notices=list(final.get('unread',[])),rule_checks=checks,rule_evaluations=evaluations,
        final_validation_errors=errors,qualification_body_complete=body_complete,
        qualification_notes=[n for n in notes if not external_note(n,external_ids)],
        model_pending=notes,model_eligibility=obj.get('eligibility'),model_reason=obj.get('reason',''))
    return decide(result)


def decide(result):
    """A concrete external receipt can close a criterion; unknown stays unknown."""
    result=copy.deepcopy(result)
    rows=result.get('rule_evaluations',[])
    errors=result.get('final_validation_errors',[])
    external=[r for r in rows if r['external_required'] and not r.get('external_verified')]
    unresolved=[r for r in rows if not r['external_required'] and
                (not r['validated'] or r['status'] in ('unclear','not_applicable'))]
    adverse=[r for r in rows if r['validated'] and
             (not r['external_required'] or r.get('external_verified')) and
             ((r['type']=='inclusion' and r['status']=='not_met') or
              (r['type']=='exclusion' and r['status']=='met'))]
    suspected_external_exclusion=any(r['validated'] and r['status']=='met' for r in external)
    quality_blocked=result.get('qualification_quality_blocked',False)
    local_good=(bool(rows) and not errors and not unresolved and not adverse and not quality_blocked and
                not suspected_external_exclusion and result.get('qualification_body_complete'))
    result['external_pending']=[r['rule_id'] for r in external]
    result['formal_eligibility']='pending'
    if adverse and not errors and not quality_blocked and result.get('technical_status')=='source_bound_triage':
        result['screening_recommendation']='exclude'
        result['screening_label']='命中排除依据'
        result['formal_eligibility']='exclude'
        result['decision']='exclusion_candidate'
    elif local_good and result.get('technical_status')=='source_bound_triage':
        result['screening_recommendation']='include_candidate'
        result['screening_label']='符合已核对的纳入要求'
        result['decision']='retain'
        if not external and not result.get('qualification_notes') and not result.get('material_notices'):
            result['formal_eligibility']='include'
    else:
        result['screening_recommendation']='pending'
        result['screening_label']='正文或证据仍待核对'
        result['decision']='retain'
    result['pending']=list(dict.fromkeys([*result.get('qualification_notes',[]),*errors,
        *([result['qualification_quality_notice']] if quality_blocked and result.get('qualification_quality_notice') else []),
        *(r['rule_id']+'：'+r['explanation'] for r in unresolved)]))
    result['external_notices']=[{'rule_id':r['rule_id'],'status':r['status'],
        'explanation':r['explanation'],'verified':False} for r in external]
    return result
