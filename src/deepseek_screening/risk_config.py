"""Validated runtime configuration shared by policy, CLI and review scheduling."""
import math
from pathlib import Path
from .common import PROJECT,digest

def validate_risk_config(c):
    from .evidence_validator import RULE_IDS
    keys={'version','queue_priority','high_risk_rules','always_review','pilot_review_fraction',
        'other_exclusion_sample_fraction','seed','formal_eligibility','external_review_rules',
        'external_hold_rules','external_uncertainty_policy'}
    if not isinstance(c,dict) or set(c)!=keys:raise ValueError('risk_config fields invalid')
    if c['version']!='1.1':raise ValueError('risk_config version invalid')
    q=c['queue_priority']
    if not isinstance(q,list) or len(q)!=5 or set(q)!=set('ABCDT') or q[0]!='T':
        raise ValueError('queue priority requires each queue once and technical blockers first')
    for field,allowed in [('high_risk_rules',set(RULE_IDS)),('always_review',{
        'report_relationship','supportive_care_boundary','version','attachment_evidence','conflict','coverage_gap'})]:
        v=c[field]
        if not isinstance(v,list) or any(not isinstance(x,str) or x not in allowed for x in v) or len(v)!=len(set(v)):
            raise ValueError('risk_config invalid list: '+field)
    if type(c['pilot_review_fraction']) not in (int,float) or c['pilot_review_fraction']!=1:
        raise ValueError('all pilot records must be reviewed')
    rate=c['other_exclusion_sample_fraction']
    if type(rate) not in (int,float) or not math.isfinite(rate) or not 0<=rate<=1:
        raise ValueError('risk_config sample rate invalid')
    if type(c['seed']) is not int:raise ValueError('risk_config seed must be integer')
    if c['formal_eligibility']!='not_assessed' or c['external_uncertainty_policy']!='hold_for_review':
        raise ValueError('formal eligibility and conservative external-review gate cannot be bypassed')
    if c['external_review_rules']!=['X04','X05','X08'] or c['external_hold_rules']!=['X04','X05']:
        raise ValueError('external-review scope change requires a separately designed policy version')
    return c

def load_risk_config(project=None):
    import yaml
    path=Path(project or PROJECT)/'config/risk_rules.yaml'
    return validate_risk_config(yaml.safe_load(path.read_text('utf-8')))

def config_id(c):return digest(validate_risk_config(c))
