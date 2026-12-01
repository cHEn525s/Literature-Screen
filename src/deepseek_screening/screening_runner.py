import json
import random
import time
import uuid
from pathlib import Path
from .common import recorded_path, read,write,sha,digest,now,config_bundle
from .body_manifest import validate_manifest
from .pdf_extractor import extract
from .evidence_selector import select,messages,token_upper_bound
from .cost_control import validate_config,micro_cost
from .evidence_validator import validate_model
from .decision_policy import decide
from .deepseek_client import CallError
from .report_generator import save_report
from .state_store import StateStore
from .response_validation import strict_json,inspect_response,repair_hint
from .risk_config import load_risk_config
from .semantic_guard import load_rules
from .pdf_identity import config as identity_config

def load_config(project):
    import yaml
    return yaml.safe_load((Path(project)/'config/api_config.example.yaml').read_text('utf-8'))

def dry_run(project,manifest,limits):
    project=Path(project); config=load_config(project); price=read(project/'config/price_snapshot.json')
    validate_config(config,price); validate_manifest(manifest,identity_config(project))
    load_risk_config(project);load_rules(project)
    if len(manifest['records'])>limits['max_records']: raise ValueError('record limit in dry-run')
    if not 1<=limits['max_records']<=15 or not 1<=limits['max_requests']<=45 or not 0<limits['budget_usd']<=5:
        raise ValueError('small-sample limits only; full library requires new implementation/authorization')
    bundle=config_bundle(project); plans=[]; total=0; requests=0
    for r in manifest['records']:
        body=r['selected_body']
        cache=extract(recorded_path(body['path']),body['sha256'],project/'data/extraction_cache')
        if cache['page_count']!=r['confirmation']['page_count']: raise ValueError('confirmed page count mismatch')
        selection=select(cache,config['max_input_bytes_per_chunk'])
        if selection['required_requests']>config['max_requests_per_record']:
            raise ValueError('chunk/summary requests exceed approved per-record limit: '+r['source_id'])
        bounds=[token_upper_bound(messages(project,c,'whole' if len(selection['chunks'])==1 else 'chunk'))
                for c in selection['chunks']]
        if len(bounds)>1: bounds.append(900000)  # explicit conservative summary input ceiling
        if any(n+config['max_tokens']>1000000 for n in bounds): raise ValueError('context token bound exceeded')
        # Up to 3 total calls, including retries and one repair. Reserve worst of planned call sizes.
        bound=max(bounds)+4096
        per_call=micro_cost(bound,config['max_tokens'],price)
        record_cost=per_call*config['max_requests_per_record']; total+=record_cost
        requests+=config['max_requests_per_record']
        version=digest({'body_binding':r,'extractor':cache['extractor'],'selection':selection['selection_sha256'],
                        'bundle':bundle})
        plans.append({'source_id':r['source_id'],'version':version,'file_sha256':body['sha256'],
            'page_count':cache['page_count'],'coverage':selection['coverage'],
            'selection_sha256':selection['selection_sha256'],'required_requests':selection['required_requests'],
            'max_requests':config['max_requests_per_record'],'input_token_upper_per_request':bound,
            'max_output_tokens_per_request':config['max_tokens'], 'reservation_per_request_micro_usd':per_call,
            'worst_case_micro_usd':record_cost})
    if requests>limits['max_requests']: raise ValueError('total reserved request limits exceed authorized count')
    if total>int(limits['budget_usd']*1000000): raise ValueError('worst-case estimate exceeds budget')
    result={'manifest_sha256':digest(manifest),'config_fingerprints':bundle,'config':config,'price':price,
            'currency':'CNY','limits':limits,'records':plans,'max_actual_requests':requests,'worst_case_micro_usd':total,
            'transmission_scope':'rule whitelist, schema, prompt and selected article text; no original DOCX, A/B/C judgments, secrets or logs',
            'medical_accuracy':'not_accepted','network_calls':0}
    result['plan_sha256']=digest(result)
    return result

def approval_check(approval,plan,diagnostic=False):
    if approval.get('approved') is not True or not approval.get('approved_by') or not approval.get('approved_at'):
        raise ValueError('explicit approved manifest required; proposal is not authorization')
    if approval.get('plan_sha256')!=plan['plan_sha256']:
        raise ValueError('approval fingerprint differs from current manifest/config/source')
    if approval.get('third_party_transmission_authorized') is not True:
        raise ValueError('third-party data transmission authorization required')
    if diagnostic and not approval.get('model_list_authorized',False):
        raise ValueError('model-list diagnostic separately requires explicit authorization')

def execute(project,manifest,plan,transport,approval,run_id=None,retry_failed=False,sleep=time.sleep):
    project=Path(project)
    # Recompute immediately before transmitting; user edits or file changes revoke approval.
    current=dry_run(project,manifest,plan['limits'])
    approval_check(approval,current)
    if current['plan_sha256']!=plan['plan_sha256']: raise ValueError('stale dry-run')
    store=StateStore(project/'data/state.sqlite3'); config=plan['config']; price=plan['price']
    fingerprint=digest({'plan':plan['plan_sha256'],'approval':approval})
    try:
        if run_id:
            row=store.db.execute('SELECT * FROM runs WHERE id=?',(run_id,)).fetchone()
            if not row or row['fingerprint']!=fingerprint: raise ValueError('resume configuration differs')
            store.recover(run_id)
            if any(x['status'] in ('usage_unknown','interrupted_unknown') for x in store.usage(run_id)['items']):
                raise ValueError('unknown charges require external review; no automatic resend')
            if row['status']=='halted_cost_overrun': raise ValueError('cost overrun requires external review')
            store.db.execute("UPDATE runs SET status='active' WHERE id=?",(run_id,))
        else:
            # Same approval cannot silently create another budget window.
            row=store.db.execute('SELECT * FROM runs WHERE fingerprint=?',(fingerprint,)).fetchone()
            if row: raise ValueError('approval already used; resume existing run '+row['id'])
            run_id=store.create_run(fingerprint,int(plan['limits']['budget_usd']*1000000),
                plan['limits']['max_requests'],plan['limits']['max_records'],config['max_requests_per_record'])
        write(project/'data/requests'/run_id/'run_manifest.json',
              {'run_id':run_id,'plan':plan,'approval':approval,'created_at':now()}) if not (
              project/'data/requests'/run_id/'run_manifest.json').exists() else None
        schema=read(project/'config/model_schema.json'); results=[]
        risk_config=load_risk_config(project);rules_config=load_rules(project)
        for record, rp in zip(manifest['records'],plan['records']):
            sid=record['source_id']; version=rp['version']
            done=store.result(sid,version)
            if done: results.append({'source_id':sid,'status':'cached','path':done['path']}); continue
            orphan=project/'data/screening_results'/sid/(version+'.json')
            if orphan.exists():
                # Crash between immutable file write and SQLite commit: reconcile, never call again.
                prior=read(orphan)
                prior_cache=extract(recorded_path(record['selected_body']['path']),record['selected_body']['sha256'],project/'data/extraction_cache')
                if prior.get('source_id')!=sid or prior.get('version_sha256')!=version or prior.get('body')!=record['selected_body'] or \
                   prior.get('technical_status')!='validated_structure_and_quotes' or not \
                   validate_model(prior['model_original'],schema,prior_cache)['valid']:
                    raise ValueError('orphan result invalid; review before any further call')
                tids=prior['request_trace']['request_ids']
                if not tids: raise ValueError('orphan request trace missing')
                rows=[store.db.execute('SELECT * FROM requests WHERE id=?',(q,)).fetchone() for q in tids]
                if any(not q or q['status'] not in ('success','http_error','invalid_response') or q['source_id']!=sid for q in rows):
                    raise ValueError('orphan result has unresolved request charges')
                from .report_generator import markdown
                md=project/'data/readable_reports'/sid/(version+'.md');md.parent.mkdir(parents=True,exist_ok=True)
                if not md.exists():
                    with md.open('x',encoding='utf-8') as f:f.write(markdown(prior))
                store.save_result(sid,version,orphan,sha(orphan))
                results.append({'source_id':sid,'status':'cached','path':str(orphan)}); continue
            previous=store.db.execute('SELECT status FROM requests WHERE run_id=? AND source_id=?',(run_id,sid)).fetchall()
            if previous and not retry_failed: raise ValueError('failed/incomplete record requires explicit --retry-failed')
            cache=extract(recorded_path(record['selected_body']['path']),record['selected_body']['sha256'],project/'data/extraction_cache')
            selection=select(cache,config['max_input_bytes_per_chunk'])
            partials=[]; final=None; validation=None; trace=[]; terminal=None; schema_repairs=0

            def inspect(reply,segments,phase):
                obj,val,diagnostic=inspect_response(reply,schema,cache,segments,config['max_tokens'])
                if val.get('document_quality'):
                    val['document_quality']['complete_body_confirmed']=record['confirmation'].get('complete') is True
                diagnostic.update(request_id=trace[-1],phase=phase)
                write(project/'data/validation_logs'/run_id/(trace[-1]+'.json'),diagnostic)
                if not val['valid']:
                    store.db.execute("UPDATE requests SET status='invalid_response',error=? WHERE id=? AND status='success'",
                        (diagnostic['category'],trace[-1]))
                if diagnostic['category']=='validator_internal_error':raise CallError('validator_internal_error')
                return obj,val,diagnostic

            def call(msgs):
                bound=token_upper_bound(msgs)
                if bound>rp['input_token_upper_per_request'] or bound+config['max_tokens']>1000000:
                    raise ValueError('actual request exceeds approved token upper bound')
                for attempt in range(config['max_attempts']):
                    qid=store.reserve(run_id,sid,version,rp['reservation_per_request_micro_usd'])
                    trace.append(qid)
                    write(project/'data/requests'/run_id/(qid+'.json'),{'request_id':qid,'messages':msgs,
                        'model':config['model'],'thinking':config['thinking'],'reasoning_effort':config['reasoning_effort'],
                        'max_tokens':config['max_tokens'],'input_token_upper':bound,'time':now()})
                    try: response=transport.complete(msgs)
                    except CallError as e:
                        status='usage_unknown' if e.unknown else 'http_error'
                        # HTTP failure billed conservatively at full reservation, never free retries.
                        store.settle(qid,status,None if e.unknown else rp['reservation_per_request_micro_usd'],error=e.code)
                        if not e.retryable or e.unknown or attempt+1>=config['max_attempts']: raise
                        sleep(max(e.retry_after,min(2**attempt+random.random(),30)))
                        continue
                    except BaseException:
                        store.settle(qid,'interrupted_unknown',error='interrupted_or_unclassified_transport')
                        raise
                    write(project/'data/responses'/run_id/(qid+'.json'),response)
                    usage=response.get('usage')
                    if not usage or not all(isinstance(usage.get(k),int) and usage[k]>=0 for k in ('prompt_tokens','completion_tokens')):
                        store.settle(qid,'usage_unknown',error='missing_or_invalid_usage')
                        raise CallError('response_usage_unknown',unknown=True)
                    cost=micro_cost(usage['prompt_tokens'],usage['completion_tokens'],price)
                    status='success' if response.get('finish_reason')=='stop' and response.get('content') else 'invalid_response'
                    store.settle(qid,status,cost,usage)
                    if cost>rp['reservation_per_request_micro_usd']: raise CallError('cost_exceeds_reservation')
                    return response
                raise CallError('attempt_limit')

            try:
                chunk_reports=[]
                for chunk in selection['chunks']:
                    phase='whole' if len(selection['chunks'])==1 else 'chunk'
                    msgs=messages(project,chunk,phase)
                    while True:
                        response=call(msgs)
                        obj,val,diagnostic=inspect(response,{x['segment_id'] for x in chunk},phase)
                        if val['valid']: break
                        if schema_repairs>=config['max_schema_repairs']:
                            validation=val
                            raise CallError('response_validation_failed:'+diagnostic['category'])
                        schema_repairs+=1
                        # Bounded fresh repair, no old invalid reply or untrusted error echoed.
                        msgs=messages(project,chunk,phase)+[{'role':'user','content':
                            repair_hint(diagnostic)}]
                    chunk_reports.append(obj)
                    partials=chunk_reports
                    final=obj; validation=val
                if len(chunk_reports)>1:
                    # Independent article aggregation. Only previously validated quotes are source evidence.
                    ev_segments=[]
                    from .evidence_quality import source_sections
                    sections=source_sections(cache)
                    for p in cache['pages']:
                        contexts=[e['context'] for obj in chunk_reports for e in obj['evidence'] if e['segment_id']==p['segment_id']]
                        if contexts:
                            section=sections[p['segment_id']]
                            ev_segments.append({'pdf_page':p['pdf_page'],'segment_id':p['segment_id'],
                                'text':'\n\n'.join(dict.fromkeys(contexts)),
                                'source_section_context':{k:section[k] for k in ['initial_section','initial_anchor','marks']}})
                    response=call(messages(project,ev_segments,'summary',chunk_reports))
                    final,validation,diagnostic=inspect(response,{s['segment_id'] for s in ev_segments},'summary')
                    if not validation['valid']:raise CallError('response_validation_failed:'+diagnostic['category'])
                    allowed={(e['segment_id'],e['quote']) for o in chunk_reports for e in o['evidence']}
                    if any((e['segment_id'],e['quote']) not in allowed for e in final['evidence']):
                        validation['valid']=False; validation['errors'].append('summary_introduced_new_quote')
                        store.db.execute("UPDATE requests SET status='invalid_response',error='summary_introduced_new_quote' WHERE id=?",(trace[-1],))
                        write(project/'data/validation_logs'/run_id/(trace[-1]+'_summary_guard.json'),
                            {'request_id':trace[-1],'category':'summary_introduced_new_quote','valid':False})
                    from .common import normalize
                    supplied=[e for o in chunk_reports for e in o['evidence']]
                    if any(not any(e['segment_id']==prior['segment_id'] and
                                   normalize(e['context']) in normalize(prior['context'])
                                   for prior in supplied) for e in final['evidence']):
                        validation['valid']=False;validation['errors'].append('summary_context_not_supplied')
                        store.db.execute("UPDATE requests SET status='invalid_response',error='summary_context_not_supplied' WHERE id=?",(trace[-1],))
                        write(project/'data/validation_logs'/run_id/(trace[-1]+'_summary_context_guard.json'),
                            {'request_id':trace[-1],'category':'summary_context_not_supplied','valid':False})
                    if not validation['valid']: raise CallError('summary_evidence_invalid')
                partials=chunk_reports
                if final and final.get('schema_version')=='3.0' and len(chunk_reports)>1 and validation and validation['valid']:
                    # A summary sees snippets, not whole pages. Reconstruct document
                    # checks from validated chunk payloads, never from summary claims.
                    from .evidence_quality import check_quality
                    document_model={'evidence':[e for o in chunk_reports for e in o['evidence']],
                        'document_checks':{'checked_segments':selection['coverage'],
                            'language_pages':[r for o in chunk_reports for r in o['document_checks']['language_pages']],
                            'unresolved':[x for o in chunk_reports for x in o['document_checks']['unresolved']]}}
                    # IDs may repeat across chunks: namespace only the temporary
                    # quality projection, preserving original partials byte-for-byte.
                    document_model['evidence']=[];document_model['document_checks']['language_pages']=[]
                    for i,o in enumerate(chunk_reports):
                        for e in o['evidence']:document_model['evidence'].append(dict(e,evidence_id=f'chunk{i}_'+e['evidence_id']))
                        for row in o['document_checks']['language_pages']:
                            document_model['document_checks']['language_pages'].append(dict(row,evidence_ids=[f'chunk{i}_'+eid for eid in row['evidence_ids']]))
                    _,doc,errors=check_quality(document_model,cache,{e['evidence_id'] for e in document_model['evidence']})
                    doc['complete_body_confirmed']=record['confirmation'].get('complete') is True
                    doc['provenance']='validated_chunk_document_checks_not_summary_inference'
                    validation['document_quality']=doc
                    if errors:validation['valid']=False;validation['errors'].extend(errors);raise CallError('summary_evidence_invalid')
            except KeyboardInterrupt:
                store.db.execute("UPDATE runs SET status='interrupted' WHERE id=?",(run_id,))
                return {'run_id':run_id,'status':'interrupted','results':results,'usage':store.usage(run_id)}
            except (CallError,ValueError) as e:
                terminal=e.code if isinstance(e,CallError) else 'local_limit_or_validation_failure'
            content_error=terminal in ('invalid_json_schema_or_evidence','summary_evidence_invalid','summary_empty_or_truncated') or bool(terminal and terminal.startswith('response_validation_failed:'))
            if content_error:
                validation=dict(validation or {},valid=False,errors=(validation or {}).get('errors',[])+[terminal])
            report={'report_schema_version':'2.0','source_id':sid,'basic_info':{k:record[k] for k in ['title','doi','pmid']},
                'body':record['selected_body'],'body_confirmation':record['confirmation'],
                'version_sha256':version,'report_instance':uuid.uuid4().hex,'created_at':now(),
                'config_fingerprints':plan['config_fingerprints'],'extractor':cache['extractor'],
                'coverage':{k:selection[k] for k in ['coverage','coverage_mode','references_excluded','selection_sha256']},
                'model_original':final,'partial_reports':partials,'validation':validation or {'valid':False,'errors':[terminal]},
                'policy_recommendation':decide(final,validation or {'valid':False},'failed' if terminal and not content_error else 'ok',risk_config,rules_config),
                'technical_status':terminal or 'validated_structure_and_quotes',
                'request_trace':{'run_id':run_id,'request_ids':trace,'price_snapshot':price},
                'review':{'codex_source_review':None,'human_reference':None,'disagreements':[],'final_status':'pending'},
                'medical_accuracy':'not_accepted'}
            if terminal:
                # Failure attempts get immutable per-run reports; never mark successful or cache them.
                write(project/'data/screening_results'/sid/(version+'_'+report['report_instance']+'_failed.json'),report)
                results.append({'source_id':sid,'status':'failed','error':terminal})
                break
            path=save_report(project,report); store.save_result(sid,version,path,sha(path))
            results.append({'source_id':sid,'status':'success','path':str(path)})
        status='complete' if len(results)==len(manifest['records']) and all(x['status'] in ('success','cached') for x in results) else 'needs_review'
        store.db.execute("UPDATE runs SET status=? WHERE id=? AND status!='halted_cost_overrun'",(status,run_id))
        return {'run_id':run_id,'status':status,'results':results,'usage':store.usage(run_id)}
    finally: store.close()
