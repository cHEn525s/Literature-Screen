from .evidence_validator import RULE_IDS
from .risk_config import load_risk_config,validate_risk_config,config_id
from .semantic_guard import assess

def decide(model, validation, technical_status='ok',risk_config=None,rules_config=None):
    config=validate_risk_config(risk_config) if risk_config is not None else load_risk_config()
    tasks=[{'type':'retraction_check','status':'pending','scope':'PDF only; no current external database checked'},
           {'type':'first_report_relationship','status':'pending','scope':'current article; independent cross-record check required'},
           {'type':'original_source_review','status':'pending','scope':'all pilot records'}]
    if technical_status!='ok':
        return {'recommendation':'unable_to_screen','queue':'T','risks':['technical_blocker'],
                'exclusion_reasons':[],'primary_reason':None,'mandatory_tasks':tasks,
                'risk_config_sha256':config_id(config),'uncertainty_kind':'technical'}
    if not validation['valid']:
        return {'recommendation':'uncertain','queue':'C','risks':['invalid_evidence_or_schema'],
                'exclusion_reasons':[],'primary_reason':None,'mandatory_tasks':tasks,
                'risk_config_sha256':config_id(config),'uncertainty_kind':'invalid_evidence'}
    semantic=assess(model,rules_config,validation)
    effective=semantic['effective_rule_statuses']
    reasons=[k for k in RULE_IDS if (k.startswith('I') and effective[k]=='not_met') or
                                  (k.startswith('X') and effective[k]=='met')]
    risks=[]
    if any(k in config['high_risk_rules'] for k in reasons): risks.append('high_risk_rule')
    if semantic['flags']:risks.append('semantic_review_required')
    if model['conflicts']: risks.append('content_conflict')
    external=[k for k in config['external_review_rules'] if effective[k]=='unclear']
    content=[k for k in RULE_IDS if effective[k]=='unclear' and k not in config['external_review_rules']]
    unresolved=[k for k in RULE_IDS if effective[k]=='unclear' and (k in content or k in config['external_hold_rules'])]
    if model['conflicts']: rec='uncertain'
    elif reasons: rec='potential_exclude'
    elif unresolved: rec='uncertain'
    else: rec='potential_include'
    if model['recommendation']!=rec: risks.append('model_policy_disagreement')
    if model['attachment_clues']: risks.append('attachment_content_review')
    if rec=='potential_exclude' and model['recommendation']=='potential_include':
        rec='uncertain'; risks.append('possible_false_exclusion')
    uncertainty=('content_and_external' if content and external else 'content' if content else
                 'external_checks_only' if external else 'none')
    if rec=='uncertain' and model['conflicts']:uncertainty='content_conflict'
    active={'report_relationship':bool(external or set(reasons)&{'X03','X04','X05'}),
        'supportive_care_boundary':effective['X09'] in ('met','unclear'),
        'version':False,'attachment_evidence':bool(model['attachment_clues']),
        'conflict':bool(model['conflicts'] or semantic['flags']),'coverage_gap':bool(content)}
    required_review=[tag for tag in config['always_review'] if active[tag]]
    queue=('C' if rec=='uncertain' else 'A' if rec=='potential_include' else 'B' if risks else 'D')
    for task in tasks:
        task['required_for_exclusion']=(task['type']=='original_source_review' or
            task['type']=='retraction_check' and 'X08' in reasons or
            task['type']=='first_report_relationship' and bool(set(reasons)&{'X04','X05'}))
        if queue=='B' and not task['required_for_exclusion']:
            task['status']='deferred_pending_exclusion_review'
    return {'recommendation':rec,'queue':queue,'risks':risks,'exclusion_reasons':reasons,
            'primary_reason':reasons[0] if reasons else None,'mandatory_tasks':tasks,
            'formal_eligibility':'not_assessed','attachment_completeness':'not_assessed',
            'unresolved_rules':unresolved,'content_unclear_rules':content,'external_pending_rules':external,
            'uncertainty_kind':uncertainty,'semantic_review':semantic,'required_review_categories':required_review,
            'risk_config_sha256':config_id(config),'external_uncertainty_policy':config['external_uncertainty_policy']}
