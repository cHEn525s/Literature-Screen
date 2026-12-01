"""Replay saved attachment responses against original files, with no API client."""
import copy
import json
import re
import sqlite3
import uuid
from pathlib import Path

from .common import recorded_path, digest,now,read,sha,write
from .supplementary_content import validate,QUOTE_VALIDATION_VERSION
from .supplementary_extract import extract_local,validation_sections,VERSION


def _section_part(section):
    match=re.match(r'^(.*) chars (\d+)-(\d+)$',section['location'])
    return (match[1],int(match[2]),int(match[3])) if match else (section['location'],0,len(section['text']))


def source_binding(file,content):
    expected={s['location']:s['text'] for s in content['sections']}
    for section in file['sections']:
        name,start,end=_section_part(section)
        if name not in expected or expected[name][start:end]!=section['text']:return False
    return True


def all_sections_covered(files,content):
    for source in content['sections']:
        intervals=sorted((start,end) for file in files for s in file['sections']
                         for name,start,end in [_section_part(s)] if name==source['location'])
        cursor=0
        for start,end in intervals:
            if start>cursor:return False
            cursor=max(cursor,end)
        if cursor<len(source['text']):return False
    return True


def _packets(ws,targets):
    result={key:{} for key in targets};db=sqlite3.connect((ws.project/'data/state.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)
    db.row_factory=sqlite3.Row
    try:
        rows=[dict(r) for r in db.execute("SELECT id,run_id,source_id,status,created FROM requests WHERE status IN ('success','invalid_response') ORDER BY created,id")]
    finally:db.close()
    for request in rows:
        if request['source_id'] not in {key[0] for key in targets}:continue
        rq=ws.project/'data/requests'/request['run_id']/(request['id']+'.json')
        rp=ws.project/'data/responses'/request['run_id']/(request['id']+'.json')
        if not rq.is_file():continue
        try:
            saved=read(rq);files=json.loads(saved['messages'][1]['content'])['files']
            reply=read(rp) if rp.is_file() else {};decisions=json.loads(reply.get('content','{}')).get('items',[])
        except (ValueError,KeyError,IndexError):continue
        for file in files:
            key=(request['source_id'],file.get('sha256'))
            if key not in targets:continue
            packet={'file':file,'row':next((r for r in decisions if r.get('item_id')==file['item_id']),None),
                    'finish_reason':reply.get('finish_reason'),'request_path':str(rq),'response_path':str(rp),'created':request['created']}
            result[key].setdefault(request['run_id'],{})[digest(file['sections'])]=packet
    return result


def replay_unit(ws,unit,runs):
    base={'classification':'unclear','classification_origin':'automatic','classified_at':now(),
        'classification_sha256':unit['sha256'],'classification_reader_version':VERSION,
        'classification_rules_sha256':sha(ws.project/'config/screening_rules.yaml'),
        'classification_validation_version':QUOTE_VALIDATION_VERSION,'classification_validation_method':'saved_response_local_replay'}
    if not runs:
        return {**base,'classification_evidence':'没有可重放的已保存API响应；原本机读取未完成，保留待确认。',
                'classification_validation_error':'缺少已保存响应，未调用API','classification_response_paths':[]}
    if sha(unit['path'])!=unit['sha256']:raise ValueError('原文件哈希变化，未写入判读结果')
    content=extract_local(unit['path'],ws.project/'supplementary/prepared/text')
    # Use the most recent saved attempt, keeping all its sections. A missing
    # response is never silently replaced by an older favorable decision.
    packets=list(max(runs.values(),key=lambda run:max(p['created'] for p in run.values())).values())
    if not all(source_binding(p['file'],content) for p in packets):
        return {**base,'classification_evidence':'已保存输入与当前文件提取内容不一致，保留待确认。',
                'classification_validation_error':'保存输入的来源绑定不匹配'}
    decisions=[];missing=False
    for packet in packets:
        if not packet['row']:missing=True;continue
        file={**packet['file'],'complete_text':content['complete_text']}
        reply={'finish_reason':packet['finish_reason'],'content':json.dumps({'items':[packet['row']]},ensure_ascii=False)}
        try:
            decision=validate(reply,[file])[file['item_id']]
            if decision['classification_validation_error'] and recorded_path(unit['path']).suffix.lower()=='.pdf':
                extra=validation_sections(unit['path'],ws.project/'supplementary/prepared/validation')
                decision=validate(reply,[{**file,'validation_sections':extra}])[file['item_id']]
            decisions.append(decision)
        except ValueError:missing=True
    kinds={d['classification'] for d in decisions}
    covered=all_sections_covered([p['file'] for p in packets],content)
    kind=('mixed' if 'mixed' in kinds or {'results','non_result'}<=kinds else 'results' if 'results' in kinds else
          'non_result' if kinds=={'non_result'} and covered and not missing and content['complete_text'] else 'unclear')
    errors=list(dict.fromkeys(d['classification_validation_error'] for d in decisions if d['classification_validation_error']))
    if missing:errors.append('部分保存响应缺失或无效')
    if not covered:errors.append('保存的分段输入未覆盖全文件')
    if kind=='unclear' and not content['complete_text']:errors.append('实质图像、图表或页面仍未完成覆盖核验')
    if kind=='unclear' and not errors:errors.append('原模型响应本身未能确定内容类别，不能仅凭覆盖标志变化改判')
    result={**base,'classification':kind,'classification_validation_error':'；'.join(errors) if kind=='unclear' else '',
        'classification_model_labels':[d['classification_model_label'] for d in decisions],
        'classification_evidence':(('离线复核待确认：'+'；'.join(errors)+'\n') if kind=='unclear' else '离线复核：已按原文件重新定位保存响应中的证据。\n')+
            '\n\n'.join(d['classification_evidence'] for d in decisions)[:14000],
        'classification_quote_spans':[s for d in decisions for s in d['classification_quote_spans']],
        'classification_response_paths':[p['response_path'] for p in packets if p['row']],
        'classification_request_paths':[p['request_path'] for p in packets],
        'content_complete':content['complete_text'],'content_coverage':content.get('coverage',{}),
        'content_notes':content.get('notes',[]),'content_part_count':len(packets)}
    certificate=ws.project/'supplementary/prepared/visual_verifications'/(unit['sha256']+'.json')
    if kind=='unclear' and certificate.is_file() and any(d['classification_model_label'] in ('results','mixed') for d in decisions):
        proof=read(certificate)
        valid=(proof.get('source_id')==unit['source_id'] and proof.get('file_sha256')==unit['sha256'] and
            proof.get('reviewer')=='Codex' and proof.get('classification') in ('results','mixed') and
            bool(proof.get('evidence')) and recorded_path(proof.get('image_path','')).is_file())
        if valid and sha(proof['image_path'])==proof.get('image_sha256'):
            result.update(classification=proof['classification'],classification_validation_error='',
                classification_validation_method='codex_local_visual_verification',
                classification_visual_evidence=proof,classification_original_quote_error='；'.join(errors),
                classification_text_quote_status='original_quote_not_fully_verified',classification_quote_spans=[],
                classification_evidence='本机原文件图像复核（Codex）：'+proof['reference']+'。'+proof['evidence']+
                    ' 原API响应中的引文仍未完整匹配；本次保留仅依据已查看的实际结果图表，原响应保持不变。')
    return result


def revalidate_confirmations(service,pid,apply=False):
    ws=service.manager.registry.workspace(pid)
    with service.lock:
        if (any(service.active.values()) or service.manager.active.get(pid) or service.manager.classifying.get(pid)
                or ws.busy or getattr(ws,'queued',False) or service.manager.acquisition.active.get(pid)):
            raise ValueError('有任务运行中，请结束后再离线重验')
        service.active[pid]=True
    try:
        plan=service.inventory(pid);units=[copy.deepcopy(u) for u in plan['units'] if u['review_state']=='confirmation']
        targets={(u['source_id'],u['sha256']) for u in units};packets=_packets(ws,targets)
        previous=service.status(pid)['job'];identifier=uuid.uuid4().hex
        destination=service.folder(ws)/'revalidations'/identifier
        job={'id':identifier,'plan_id':'offline_'+identifier,'execution':'offline','scope_mode':'offline_revalidation',
            'status':'running','started_at':now(),'total':len(units),'completed':0,'kept':0,'excluded':0,'manual':0,
            'api_calls':0,'cost_micro_usd':0,'budget_micro_usd':0,'unit_ids':[u['id'] for u in units],'results':[],'deferred':[],
            'scope_files':[{'unit_id':u['id'],**{k:u[k] for k in ('source_id','number','name','sha256')}} for u in units]}
        if apply:
            write(destination/'previous_task.json',previous)
            previous_plan=service.folder(ws)/'plan.json'
            if previous.get('id'):write(service.folder(ws)/'history'/(identifier+'.json'),{'job':previous,'plan':read(previous_plan) if previous_plan.is_file() else None})
        report={'id':identifier,'api_calls_added':0,'applied':apply,'created_at':now(),'records':[]}
        for unit in units:
            job.update(current_source_id=unit['source_id'],current_number=unit['number'],current_file=unit['name'],
                       current_title=ws.records[unit['source_id']].get('title',''),current_unit_id=unit['id'])
            if apply:service._save(pid,ws,job)
            try:result=replay_unit(ws,unit,packets[(unit['source_id'],unit['sha256'])])
            except (ValueError,OSError) as error:
                result={'classification':'unclear','classification_origin':'automatic','classified_at':now(),
                    'classification_evidence':'离线读取或来源校验未完成：'+str(error)[:250],
                    'classification_validation_error':'原文件或已保存响应尚不能完整核验'}
            if apply:
                for folder,label in [(ws.root/'register','register'),(ws.project/'supplementary/records','inventory')]:
                    path=folder/(unit['source_id']+'.json');backup=destination/(label+'_'+path.name)
                    if path.is_file() and not backup.is_file():write(backup,read(path))
                result=service._apply(pid,{**unit,'action':'classify'},result)
            kind=result['classification'];job['kept' if kind in ('results','mixed') else 'excluded' if kind=='non_result' else 'manual']+=1
            entry={**{k:unit[k] for k in ('source_id','number','name','sha256')},'unit_id':unit['id'],
                'classification':kind,'evidence':result.get('classification_evidence',''),'reason':result.get('classification_validation_error','')}
            job['results'].append(entry);job['completed']+=1;report['records'].append(entry)
            if apply:service._save(pid,ws,job)
        job.update(status='complete',current_source_id='',finished_at=now())
        report['summary']={k:job[k] for k in ('total','completed','kept','excluded','manual','api_calls','cost_micro_usd')}
        if apply:service._save(pid,ws,job);write(destination/'report.json',report)
        return report
    except Exception as error:
        if apply and 'job' in locals():
            job.update(status='interrupted',current_source_id='',error=str(error)[:300] if isinstance(error,(ValueError,OSError)) else '离线核验中断，已完成部分保留',finished_at=now())
            service._save(pid,ws,job)
        raise
    finally:service.active[pid]=False
