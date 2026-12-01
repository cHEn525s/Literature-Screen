"""Replay saved responses into new sidecars; original results and fees are read-only."""
import copy
from pathlib import Path
from .common import read,write,sha,digest,now,safe_id


def policy_binding():
    folder=Path(__file__).parent
    return digest({name:sha(folder/name) for name in ('qualification.py','final_assessment.py')})


def resolve(workspace,raw):
    if raw.get('offline_reassessment'):return copy.deepcopy(raw)
    if not getattr(workspace,'scoped_project',False):return raw
    path=workspace.root/'offline_assessments'/safe_id(raw['source_id'])/'latest.json'
    if not path.exists():return raw
    saved=workspace.display_cache.load(path) if hasattr(workspace,'display_cache') else read(path)
    if saved.get('source_result_digest')!=digest(raw) or saved.get('policy')!=policy_binding():return raw
    if saved.get('result_digest')!=digest(saved.get('result')):raise ValueError('离线修正结果校验失败')
    value=copy.deepcopy(saved['result'])
    value['offline_reassessment']={k:saved[k] for k in ('revision','created_at','source_result_digest',
        'source_response_sha256','policy')}
    return value


def reprocess(workspace,source_ids,*,apply=False):
    from .triage import validate_triage
    from .triage_text_quality import guard_quality_decision
    from .triage_workspace import complete_for_assessment
    collections={};report=[]
    for sid in source_ids:
        safe_id(sid)
        path=workspace.root/'current'/(sid+'.json');raw=read(path)
        if raw.get('assessment_mode')!='final_api' or not raw.get('request_id'):continue
        response=workspace.project/'data/responses'/raw['run_id']/(raw['request_id']+'.json')
        request=workspace.project/'data/requests'/raw['run_id']/(raw['request_id']+'.json')
        cid=raw['collection_id']
        try:
            if cid not in collections:collections[cid]=workspace.collection(cid)
            item=next(i for i in collections[cid]['records'] if i['record']['source_id']==sid)
            body,cache,index=workspace.body_input(item)
            import json
            payload=json.loads(read(request)['messages'][1]['content'])
            actual=[{k:s[k] for k in ('snippet_id','source_scope')}|{'text':s['quote_normalized']} for s in index['snippets']]
            if actual!=payload['body_snippets']:raise ValueError('当前片段与原请求不一致，未重解释该响应')
            result=guard_quality_decision(validate_triage(read(response),index,workspace.rules(),
                                        complete_for_assessment(body)),index)
            # Keep identity, material bindings, original call IDs and publication time.
            combined={**raw,**result}
            combined['original_model_result']={k:raw.get(k) for k in ('reason','formal_eligibility','decision','pending','technical_status')}
            combined['response_binding']={'path':str(response),'sha256':sha(response)}
            revision=digest({'source':digest(raw),'response':sha(response),'policy':policy_binding()})
            sidecar={'revision':revision,'created_at':now(),'source_result_digest':digest(raw),
                'source_response_sha256':sha(response),'policy':policy_binding(),'result':combined,
                'result_digest':digest(combined)}
            row={'source_id':sid,'number':raw['number'],'title':raw['title'],
                'old_state':raw.get('formal_eligibility'),'new_state':result['formal_eligibility'],
                'screening_recommendation':result['screening_recommendation'],
                'external_pending':result['external_pending'],'errors':result['final_validation_errors'],
                'pending':result['pending'],'rule_evaluations':result['rule_evaluations'],'revision':revision}
            if apply:
                folder=workspace.root/'offline_assessments'/sid
                event=folder/(revision+'.json')
                if not event.exists():write(event,sidecar)
                write(folder/'latest.json',sidecar,immutable=False)
                # Register a new, current-policy cache without overwriting any old cache.
                version=workspace.version(body,cache)
                cached=workspace.root/'body_results'/sid/(version+'.json')
                if not cached.exists():write(cached,{'version':version,'result':{**result,
                    **{k:raw[k] for k in ('request_id','run_id','conservative_micro_usd') if k in raw}},
                    'sha256':digest({**result,**{k:raw[k] for k in ('request_id','run_id','conservative_micro_usd') if k in raw}})})
            report.append(row)
        except (ValueError,KeyError,FileNotFoundError) as error:
            report.append({'source_id':sid,'number':raw['number'],'error':str(error)})
    return report
