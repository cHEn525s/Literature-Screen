"""Conservative checks on declared evidence scope/basis; not a semantic truth oracle."""
from pathlib import Path
from .common import PROJECT,normalize

def load_rules(project=None):
    import yaml
    c=yaml.safe_load((Path(project or PROJECT)/'config/screening_rules.yaml').read_text('utf-8'))
    from .evidence_validator import RULE_IDS
    ids=[r['rule_id'] for r in c['rules']]
    if len(ids)!=len(set(ids)) or set(ids)!=set(RULE_IDS):raise ValueError('rule definitions coverage')
    for r in c['rules']:
        if r['type']!=('inclusion' if r['rule_id'].startswith('I') else 'exclusion'):
            raise ValueError('rule polarity mismatch')
        if r.get('target_clause','') not in r['verbatim'] or not r.get('target_clause') or not r.get('operational_definition'):
            raise ValueError('operational target missing or not from authoritative paragraph')
        if not isinstance(r.get('support_requirements'),dict):raise ValueError('support requirements missing')
    return c

def assess(model,rules_config=None,validation=None):
    definitions=rules_config or load_rules()
    specs={r['rule_id']:r for r in definitions['rules']}
    effective={r['rule_id']:r['status'] for r in model['rules']};flags=[]
    def flag(code,rid):
        flags.append({'code':code,'rule_id':rid});effective[rid]='unclear'
    legacy=model.get('schema_version') not in ('2.0','3.0') or not model.get('report_context')
    context=model.get('report_context') or {};role=context.get('current_report_type','unclear')
    evid={e['evidence_id']:e for e in model.get('evidence',[])}
    for rule in model['rules']:
        rid=rule['rule_id'];status=rule['status']
        if status not in ('met','not_met'):continue
        if legacy:
            flag('legacy_scope_contract_missing',rid);continue
        if rule.get('assessment_scope')!='current_report':flag('current_report_scope_not_established',rid)
        required=set(specs[rid]['support_requirements'].get(status,[]))
        if not required<=set(rule.get('evidence_basis',[])):flag('insufficient_declared_evidence_basis',rid)
        if model.get('schema_version')=='3.0':
            from .evidence_quality import evidence_sufficiency
            if not evidence_sufficiency(rule,model,validation or {}):flag('source_bound_support_insufficient',rid)
            if context.get('current_analysis_design')=='retrospective_secondary' and (
                rid in ('I02','I04') and status=='met' or rid=='X06' and status=='not_met'):
                flag('current_retrospective_analysis_requires_source_review',rid)
        quotes=[normalize(evid[eid]['quote']) for eid in rule['evidence_ids'] if eid in evid]
        # Limited negative sufficiency check; never infer article eligibility from keywords.
        if quotes and all(q in {'original research','original article','research article'} for q in quotes):
            if (rid=='I04' and status=='met') or (rid=='X10' and status=='not_met'):
                flag('publication_label_alone_not_sufficient',rid)
        if rid=='I04' and status=='met' and role!='primary_randomized_results':
            flag('original_report_role_not_established',rid)
        if rid=='I02' and status=='met' and role in ('secondary_analysis','protocol','nonrandomized_results','review_or_commentary','approval_or_promotion'):
            flag('parent_trial_design_does_not_establish_current_report',rid)
        if rid=='X06' and status=='not_met' and role=='secondary_analysis':
            flag('current_analysis_design_needs_review',rid)
        if rid=='X03' and ((status=='met' and role=='primary_randomized_results') or
                           (status=='not_met' and role=='secondary_analysis')):
            flag('report_role_analysis_conflict',rid)
    unique={(f['code'],f['rule_id']):f for f in flags}
    return {'version':'2.0','legacy_contract_missing':legacy,
        'current_quality_contract_verified':model.get('schema_version')=='3.0' and validation is not None,
        'compatibility':'historical_v2_semantics_only' if model.get('schema_version')=='2.0' else 'current' if not legacy else 'legacy',
        'flags':list(unique.values()),
        'effective_rule_statuses':effective,'affected_rules':sorted({f['rule_id'] for f in flags}),
        'limits':'Checks declared scope/basis consistency only; independent source review remains required.'}
