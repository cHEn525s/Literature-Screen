import math
import random
from .common import digest
from .risk_config import load_risk_config,validate_risk_config,config_id

def queues(reports, seed=None, rate=None, pilot=True,risk_config=None):
    config=validate_risk_config(risk_config) if risk_config is not None else load_risk_config()
    seed=config['seed'] if seed is None else seed
    rate=config['other_exclusion_sample_fraction'] if rate is None else rate
    if not 0<=rate<=1: raise ValueError('invalid sample rate')
    if type(seed) is not int:raise ValueError('invalid sample seed')
    ids=[r['source_id'] for r in reports]
    if len(ids)!=len(set(ids)): raise ValueError('multiple versions: select one per source_id')
    groups={k:[] for k in 'ABCDT'}
    for r in reports: groups[r['policy_recommendation']['queue']].append(r['source_id'])
    for g in groups.values(): g.sort()
    population=groups['D']; rng=random.Random(seed)
    selected=population if pilot else sorted(rng.sample(population,math.ceil(rate*len(population))))
    c_groups={}
    for r in reports:
        if r['policy_recommendation']['queue']=='C':
            key=r['policy_recommendation'].get('uncertainty_kind','legacy_unspecified')
            c_groups.setdefault(key,[]).append(r['source_id'])
    for g in c_groups.values():g.sort()
    review_order=sum([selected if k=='D' else groups[k] for k in config['queue_priority']],[])
    return {'queues':groups,'C_subgroups':c_groups,'review_order':review_order,
        'queue_priority':config['queue_priority'],'risk_config_sha256':config_id(config),
        'pilot_all_review':pilot,'sample':{'population':population,
        'population_sha256':digest(population),'seed':seed,'algorithm':'python_random_sample_sorted_v1',
        'rate':rate,'selected':selected,'review_scope':'critical source evidence; all pilot records',
        'results':[]},'mandatory_review':sorted(set(sum([groups[k] for k in 'ABCT'],[])+selected))}
