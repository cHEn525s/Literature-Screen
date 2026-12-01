"""Preparation and explicitly authorized, resumable content-only attachment review."""
import copy
import json
import threading
import uuid
import zipfile
from decimal import Decimal
from pathlib import Path

from .common import recorded_path, digest, now, read, sha, write
from .money import financial_view,cost_cny
from .supplementary_extract import VERSION, chunks, expand_archive, extract_local,validation_sections

SETTLED = {'results', 'mixed', 'non_result'}


class ReviewStopped(ValueError):
    def __init__(self, message, code='review_stopped'):
        super().__init__(message)
        self.code=code


def stop_reason(job):
    """Read older paused tasks without changing their saved evidence or ledger."""
    if job.get('stop_reason'):return job['stop_reason']
    error=job.get('error','')
    if 'budget limit' in error:return 'budget_limit'
    if 'request limit' in error or '请求上限已到' in error:return 'request_limit'
    if 'in-flight/unknown charge for this source_id' in error:return 'source_billing_hold'
    return 'review_stopped' if error else ''


def classify_unit(ws, unit, job, save_progress, transport_factory=None):
    """Validate evidence, charge one shared batch ledger, and cache every content chunk."""
    from .supplementary_content import messages, validate, QUOTE_VALIDATION_VERSION
    from .deepseek_client import DeepSeekClient, CallError
    from .screening_runner import load_config
    from .cost_control import micro_cost
    from .evidence_selector import token_upper_bound
    from .inference_versions import inference_binding
    from .state_store import StateStore
    if sha(unit['path']) != unit['sha256']:
        raise ValueError('文件已变化，请重新统计资料')
    folder = ws.project/'supplementary/prepared'
    content = extract_local(unit['path'], folder/'text')
    parts = chunks(content)
    job.update(current_part='0/'+str(len(parts)),current_part_completed=0,current_part_total=len(parts))
    save_progress()
    config = {**load_config(ws.project), 'max_tokens': 4096, 'max_attempts': 1}
    price = ws.price()
    decisions = []
    for number, part in enumerate(parts, 1):
        file = {'item_id': 'file_'+unit['sha256'], 'sha256': unit['sha256'], **part}
        prompt = messages(ws.rules(), [file])
        binding={'source_id': unit['source_id'], 'file': file, 'part': number,
                          'reader': VERSION,'quote_validation':QUOTE_VALIDATION_VERSION, 'rules': sha(ws.project/'config/screening_rules.yaml'),
                          'inference': inference_binding(ws.project, 'supplementary', config)}
        if job.get('retry_nonce'):binding['retry_nonce']=job['retry_nonce']
        version=digest(binding)
        cache = ws.project/'supplementary/content_cache'/(version+'.json')
        if cache.is_file():
            decision = read(cache)['result']; job['cache_hits'] += 1
        else:
            if job.get('budget_api_calls',job['api_calls']) >= job['max_requests']:
                raise ReviewStopped('本批请求上限已到；点击“继续剩余（新批≤5元）”启动下一批，已完成结果保留。','request_limit')
            reserved = micro_cost(token_upper_bound(prompt), config['max_tokens'], price)
            store, client, request_id = StateStore(ws.project/'data/state.sqlite3'), None, None
            try:
                if not job.get('run_id'):
                    job['run_id'] = store.create_run(digest({'type': 'existing-attachments', 'id': job['id']}),
                        job['budget_micro_usd'], job['max_requests'], max(1,job['total']), per_record=job['max_requests'])
                    save_progress()
                try:
                    request_id = store.reserve(job['run_id'], unit['source_id'], version, reserved,
                        allow_previous_unknown=job.get('billing_policy')=='allow_previous_unknown')
                except ValueError as error:
                    if 'in-flight/unknown charge for this source_id' in str(error):
                        from .billing_review import snapshot
                        billing=snapshot(ws)
                        if unit['source_id'] in billing['blocked_source_ids']:
                            raise ReviewStopped('旧请求费用未确认且已隔离；保留原费用预留，本篇未重新发送。','source_billing_hold') from None
                    if str(error)=='budget limit':
                        raise ReviewStopped('本批剩余额度不足以预留下一次请求；点击“继续剩余（新批≤5元）”，已完成结果保留。','budget_limit') from None
                    if str(error)=='request limit':
                        raise ReviewStopped('本批请求上限已到；点击“继续剩余（新批≤5元）”，已完成结果保留。','request_limit') from None
                    raise ReviewStopped('预算或费用账本暂不允许继续：'+str(error)) from None
                job['api_calls'] += 1
                job['budget_api_calls']=job.get('budget_api_calls',job['api_calls']-1)+1
                write(ws.project/'data/requests'/job['run_id']/(request_id+'.json'),
                      {'messages': prompt, 'config': config, 'source_id': unit['source_id'],
                       'purpose': 'existing_attachment_classification', 'billing_policy':job.get('billing_policy','strict'),
                       'retry_nonce':job.get('retry_nonce'),
                       'request_id': request_id, 'time': now()})
                save_progress()
                client = (transport_factory or DeepSeekClient)(getattr(ws,'credential_project',ws.project), config)
                reply = client.complete(prompt)
                write(ws.project/'data/responses'/job['run_id']/(request_id+'.json'), reply)
                usage = reply.get('usage')
                if not isinstance(usage,dict) or any(type(usage.get(k)) is not int or usage[k]<0 for k in ('prompt_tokens','completion_tokens')):
                    store.settle(request_id,'usage_unknown',error='missing_usage');request_id=None
                    raise ReviewStopped('API未返回完整用量信息，停止并保留费用待核')
                cost = micro_cost(usage['prompt_tokens'],usage['completion_tokens'],price)
                try:
                    decision = validate(reply,[file])[file['item_id']]
                    if decision.get('classification_validation_error') and recorded_path(unit['path']).suffix.lower()=='.pdf':
                        alternative=validation_sections(unit['path'],folder/'validation')
                        decision=validate(reply,[{**file,'validation_sections':alternative}])[file['item_id']]
                except Exception:
                    store.settle(request_id,'invalid_response',cost,usage);request_id=None
                    job['cost_micro_usd']+=cost
                    job['budget_cost_micro_usd']=job.get('budget_cost_micro_usd',job['cost_micro_usd']-cost)+cost
                    raise ReviewStopped('API响应或引用校验未通过，已停止；本次不自动重试') from None
                store.settle(request_id,'success',cost,usage);request_id=None
                job['cost_micro_usd'] += cost
                job['budget_cost_micro_usd']=job.get('budget_cost_micro_usd',job['cost_micro_usd']-cost)+cost
                write(cache, {'result': decision, 'version': version, 'source_id': unit['source_id'],
                              'file_sha256': unit['sha256'], 'reader': VERSION})
            except ReviewStopped:
                raise
            except Exception as error:
                if request_id:
                    unknown = not isinstance(error,CallError) or error.unknown
                    store.settle(request_id,'usage_unknown' if unknown else 'http_error',
                                 None if unknown else reserved,error='client_failure_usage_unknown' if unknown else 'http_error')
                raise ReviewStopped('API调用未完成，已停止并保留请求记录；请先核对费用状态') from None
            finally:
                if client:client.close()
                store.close()
        decisions.append(decision)
        job.update(current_part=f'{number}/{len(parts)}',current_part_completed=number);save_progress()
    kinds = {x['classification'] for x in decisions}
    if 'mixed' in kinds or ('results' in kinds and 'non_result' in kinds):kind='mixed'
    elif 'results' in kinds:kind='results'
    elif kinds=={'non_result'} and content['complete_text']:kind='non_result'
    else:kind='unclear'
    return {'classification':kind,'classification_origin':'automatic','classified_at':now(),
            'classification_sha256':unit['sha256'],'classification_reader_version':VERSION,
            'classification_rules_sha256':sha(ws.project/'config/screening_rules.yaml'),
            'classification_evidence':'\n\n'.join(x['classification_evidence'] for x in decisions)[:10000],
            'classification_quote_spans':[span for decision in decisions for span in decision.get('classification_quote_spans',[])],
            'classification_validation_version':QUOTE_VALIDATION_VERSION,
            'content_complete':content['complete_text'],'content_notes':content.get('notes',[]),
            'content_part_count':len(parts)}


class ExistingAttachmentReview:
    def __init__(self, manager):
        self.manager=manager;self.active={};self.pauses={};self.jobs={};self.lock=threading.RLock()
        self.inventory_cache={};self.hash_cache={}

    def folder(self,ws):return ws.project/'supplementary/content_review'

    def _hash(self,path):
        path=recorded_path(path).resolve();info=path.stat();key=(str(path),info.st_size,info.st_mtime_ns,info.st_ctime_ns)
        if key not in self.hash_cache:self.hash_cache[key]=sha(path)
        return self.hash_cache[key]

    def _inventory_signature(self,ws,plan):
        paths=[ws.project/'config/screening_rules.yaml']
        for folder in (ws.root/'register',ws.project/'supplementary/records'):
            paths.extend(folder.glob('*.json'))
        paths.extend(recorded_path(u['path']) for u in plan.get('units',[]))
        paths.extend(recorded_path(u['archive_parent']['path']) for u in plan.get('units',[]) if u.get('archive_parent'))
        values=[]
        for path in set(paths):
            try:
                info=path.stat();values.append((str(path),info.st_size,info.st_mtime_ns,info.st_ctime_ns))
            except FileNotFoundError:values.append((str(path),None))
        return digest({'paths':sorted(values),'records':[(sid,r.get('number'),r.get('title')) for sid,r in ws.records.items()]})

    def inventory(self,pid):
        ws=self.manager.registry.workspace(pid);cached=self.inventory_cache.get(pid)
        if cached and cached[0]==self._inventory_signature(ws,cached[1]):return cached[1]
        return self.prepare(pid,persist=False)

    def prepare(self,pid,*,persist=True):
        """Inventory only. No source lookup, model calls, or file-role judgments."""
        ws=self.manager.registry.workspace(pid)
        units=[];aliases=0;body_skipped=0;issues=[];base_unique=0;observed={}
        for sid,record in ws.records.items():
            with ws.lock:
                value=copy.deepcopy(self.manager._load(ws,sid))
                register_path=ws.root/'register'/(sid+'.json')
                # Inventory needs saved file roles, not another body-admission pass.
                register=copy.deepcopy(read(register_path) if register_path.is_file() else ws.register(sid))
            body_hashes={f.get('sha256') for f in register['files'] if f['role']=='body'}
            received=[]
            for item in value['items']:
                if self.manager._available(item):
                    received.append({'path':item['path'],'name':item.get('original_name') or item['name'],
                                     'item_id':item['item_id'],'item':item})
            received.extend({'path':f['path'],'name':f.get('original_name') or recorded_path(f['path']).name,'item':{}}
                            for f in register['files'] if f['role']!='body')
            groups={}
            for source in received:
                path=recorded_path(source['path'])
                if not path.is_file():continue
                file_hash=self._hash(path)
                if file_hash in body_hashes:body_skipped+=1;continue
                aliases+=1
                group=groups.setdefault(file_hash,{'source_id':sid,'number':record['number'],'sha256':file_hash,
                    'path':str(path.resolve()),'name':source['name'],'aliases':[],'item_ids':[],'items':[]})
                group['aliases'].append(source['name'])
                if source.get('item_id'):
                    group['item_ids'].append(source['item_id']);group['items'].append(source['item'])
                    observed.setdefault((sid,file_hash),[]).append(source['item'])
            base_unique+=len(groups)
            for group in groups.values():
                group['aliases']=list(dict.fromkeys(group['aliases']));group['item_ids']=list(dict.fromkeys(group['item_ids']))
                items=group.pop('items')
                manual=[i for i in items if i.get('classification_origin')=='manual' and i.get('sha256')==group['sha256']]
                known=manual or [i for i in items if i.get('classification') in SETTLED and
                    i.get('classification_sha256',group['sha256'])==group['sha256'] and
                    i.get('classification_rules_sha256',sha(ws.project/'config/screening_rules.yaml'))==sha(ws.project/'config/screening_rules.yaml')]
                if manual and len({i.get('classification') for i in manual})>1:
                    group.update(action='manual',reason='相同文件存在相互冲突的人工判断')
                elif known:
                    group.update(action='reuse',existing=known[0])
                else:group['action']='classify'
                group['id']=digest({'source_id':sid,'sha256':group['sha256']})[:24]
                if recorded_path(group['path']).suffix.lower()=='.zip' and group['action']=='classify':
                    try:
                        members=expand_archive(group['path'],ws.project/'supplementary/prepared/archives'/group['sha256'])
                        group['archive_members']=members
                        for member in members:
                            child={**group,**member,'name':member['member'],'aliases':[member['member']],'item_ids':[],
                                   'archive_parent':group,'id':digest({'source_id':sid,'parent':group['sha256'],'member':member['member']})[:24]}
                            units.append(child)
                        if not members:issues.append({'source_id':sid,'name':group['name'],'reason':'压缩包没有可读取文件'})
                    except (ValueError,OSError,zipfile.BadZipFile) as error:
                        group.update(action='manual',reason=str(error));units.append(group)
                else:units.append(group)
        # A package can contain a file already supplied separately. Count it once per article.
        unique={};expanded_entries=len(units)
        for unit in units:
            key=(unit['source_id'],unit['sha256'])
            if key in unique:
                target=unique[key];target['item_ids']=list(dict.fromkeys(target['item_ids']+unit['item_ids']))
                target['aliases']=list(dict.fromkeys(target['aliases']+unit['aliases']))
                if unit['action']=='reuse' and target['action']=='classify':target.update(action='reuse',existing=unit['existing'])
            else:unique[key]=unit
        units=list(unique.values())
        for unit in units:
            reviewed=[i for i in observed.get((unit['source_id'],unit['sha256']),[]) if
                i.get('classification') in SETTLED|{'unclear'} and i.get('classification_sha256',i.get('sha256'))==unit['sha256']]
            existing=unit.get('existing',{})
            unit['review_state']=('done' if unit['action']=='reuse' and existing.get('classification') in SETTLED else
                'confirmation' if reviewed or unit['action']=='manual' or existing.get('classification')=='unclear' else 'pending')
            if reviewed:unit['previous_result']={k:reviewed[0].get(k,'') for k in ('classification','classification_evidence')}
        plan={'id':uuid.uuid4().hex,'project_id':pid,'created_at':now(),'units':units,'issues':issues,
              'summary':{'articles':len({u['source_id'] for u in units}),'files':len(units),
                         'to_classify':sum(u['action']=='classify' for u in units),
                         'reused':sum(u['action']=='reuse' for u in units),'manual':sum(u['action']=='manual' for u in units),
                         'duplicate_entries':max(0,aliases-base_unique)+expanded_entries-len(unique),
                         'body_entries_skipped':body_skipped}}
        if persist:write(self.folder(ws)/'plan.json',plan,immutable=False)
        self.inventory_cache[pid]=(self._inventory_signature(ws,plan),plan)
        return plan

    def status(self,pid):
        ws=self.manager.registry.workspace(pid);path=self.folder(ws)/'job.json'
        job=financial_view(copy.deepcopy(self.jobs.get(pid) or (read(path) if path.is_file() else {'status':'idle'})))
        if job['status']=='running' and not self.active.get(pid):job['status']='interrupted'
        job['stop_reason']=stop_reason(job)
        job['budget_renewal_required']=job['status'] in ('paused','interrupted') and (
            job['stop_reason'] in ('budget_limit','request_limit') or bool(job.get('legacy_estimate_conversion')))
        if job['stop_reason']=='source_billing_hold':
            job['error']=f"编号 {job.get('current_number','未知')} 是旧版本的费用拦截记录。现在允许重新判读，旧费用记录与预留继续保留。"
        plan_path=self.folder(ws)/'plan.json'
        from .attachment_review_view import inventory_summary,task_view
        saved_plan=read(plan_path) if plan_path.is_file() else None
        return {'job':task_view(job,saved_plan,ws.records),'plan':saved_plan['summary'] if saved_plan else None,
                'overview':inventory_summary(self.inventory(pid))}

    def _save(self,pid,ws,job):
        job['updated_at']=now();self.jobs[pid]=copy.deepcopy(job)
        write(self.folder(ws)/'job.json',job,immutable=False)

    def start(self,pid,source_ids=None,authorize=False,budget_usd='5',max_requests=1000,transport_factory=None,*,renew_budget=False,file_sha256s=None,mode='pending'):
        if authorize is not True:raise ValueError('请通过“开始判读（API）”明确启动本批')
        budget=Decimal(str(budget_usd))
        if not budget.is_finite() or not 0<budget<=5:raise ValueError('本批API费用上限须大于0且不超过5元')
        if type(max_requests) is not int or not 1<=max_requests<=1000:raise ValueError('请求上限无效')
        if mode not in ('pending','confirmations','selected'):raise ValueError('附件判读范围无效')
        ws=self.manager.registry.workspace(pid)
        from .billing_review import snapshot
        if snapshot(ws)['running_count']:raise ValueError('费用账本中仍有进行中的请求，请等待原请求结束，不要重复启动。')
        if file_sha256s is not None and (not isinstance(file_sha256s,list) or not file_sha256s or len(file_sha256s)>1000 or
                any(not isinstance(h,str) or len(h)!=64 or any(c not in '0123456789abcdef' for c in h) for h in file_sha256s)):
            raise ValueError('文件范围无效')
        with self.manager.registry.execution_lock,self.lock:
            if any(self.active.values()) or self.manager.active.get(pid) or self.manager.classifying.get(pid) or ws.busy or getattr(ws,'queued',False) or self.manager.acquisition.active.get(pid):
                raise ValueError('已有任务运行中，请等待完成或暂停')
            if hasattr(ws,'peer_billing'):
                peers=ws.peer_billing()
                if peers['unacknowledged_count'] or peers['running_count']:raise ValueError('其他项目有未核清的API调用，请先处理费用记录')
            path=self.folder(ws)/'plan.json'
            plan=read(path) if path.is_file() else self.prepare(pid)
            if source_ids is not None and (not isinstance(source_ids,list) or not source_ids or any(s not in ws.records for s in source_ids)):
                raise ValueError('文献范围无效')
            previous=self.status(pid)['job']
            resume=(source_ids is None and file_sha256s is None and previous.get('scope_mode')==mode and previous.get('plan_id')==plan['id'] and previous.get('status') in ('paused','interrupted') and previous.get('completed',0)<previous.get('total',0))
            if resume:
                job=previous
                if job['budget_renewal_required']:
                    if renew_budget is not True:
                        raise ValueError('本批额度已用完，请点击“继续剩余（新批≤5元）”；这会启动新的预算批次，保留进度，不重跑已完成文件。')
                    write(self.folder(ws)/'history'/(uuid.uuid4().hex+'.json'),job)
                    job.setdefault('budget_history',[]).append({'run_id':job.pop('run_id',None),
                        'budget_micro_usd':job['budget_micro_usd'],'api_calls':job.get('budget_api_calls',job['api_calls']),
                        'cost_micro_usd':job.get('budget_cost_micro_usd',job['cost_micro_usd']),'ended_at':now()})
                    job.update(budget_micro_usd=int(budget*1000000),max_requests=max_requests,budget_api_calls=0,budget_cost_micro_usd=0)
                    job.pop('legacy_estimate_conversion',None)
                job.update(status='running',error='',stop_reason='',budget_renewal_required=False,resumed_at=now())
            else:
                old_plan=plan;plan=self.inventory(pid)
                units=[copy.deepcopy(u) for u in plan['units'] if (source_ids is None or u['source_id'] in source_ids) and (file_sha256s is None or u['sha256'] in file_sha256s)
                       and (mode=='selected' or u['review_state']==('pending' if mode=='pending' else 'confirmation'))]
                if not units:return {'status':'nothing_to_do','total':0,'resumed':False,'mode':mode}
                if file_sha256s is not None and set(file_sha256s)!={u['sha256'] for u in units}:raise ValueError('指定文件已移除或不在所选文献中，请重新统计')
                if previous.get('id'):
                    write(self.folder(ws)/'history'/(uuid.uuid4().hex+'.json'),{'job':previous,'plan':old_plan})
                # A scoped plan plus a fixed manifest survives later inventory refreshes.
                plan={**plan,'id':uuid.uuid4().hex,'units':units}
                write(path,plan,immutable=False)
                job={'id':uuid.uuid4().hex,'plan_id':plan['id'],'status':'running','started_at':now(),'total':len(units),'completed':0,
                     'kept':0,'excluded':0,'manual':0,'reused':0,'api_calls':0,'cache_hits':0,'cost_micro_usd':0,
                     'currency':'CNY','budget_micro_usd':int(budget*1000000),'max_requests':max_requests,'budget_api_calls':0,'budget_cost_micro_usd':0,
                     'unit_ids':[u['id'] for u in units],'results':[],'deferred':[],'scope_mode':mode,
                     'scope_files':[{'unit_id':u['id'],**{k:u[k] for k in ('source_id','number','name','sha256')},
                         'title':ws.records[u['source_id']].get('title','')} for u in units]}
                if mode=='confirmations':job['retry_nonce']=uuid.uuid4().hex
            # User-authorized attachment batches may retry old unknown-charge
            # sources; the ledger keeps their full reservations inside the cap.
            job.update(billing_policy='allow_previous_unknown',file_sha256s=file_sha256s if not resume else job.get('file_sha256s'))
            self.pauses[pid]=threading.Event();self.active[pid]=True;self._save(pid,ws,job)
            threading.Thread(target=self._run,args=(pid,job,plan,transport_factory),daemon=True).start()
            return {'status':'running','total':job['total'],'resumed':resume}

    def pause(self,pid):
        if pid in self.pauses:self.pauses[pid].set()
        return {'status':'pausing'}

    def revalidate_saved(self,pid,apply=False):
        """Recheck saved responses locally. This path never constructs an API client."""
        import sqlite3
        import shutil
        from .supplementary_content import validate,QUOTE_VALIDATION_VERSION
        ws=self.manager.registry.workspace(pid)
        if self.active.get(pid) or self.manager.active.get(pid) or self.manager.classifying.get(pid) or ws.busy:
            raise ValueError('有任务运行中，请先暂停后再离线重验')
        job=self.status(pid)['job']
        if not job.get('run_id') or not job.get('results'):raise ValueError('没有可重验的已保存响应')
        plan=read(self.folder(ws)/'plan.json');units={(u['source_id'],u['sha256']):u for u in plan['units']}
        db=sqlite3.connect((ws.project/'data/state.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)
        db.row_factory=sqlite3.Row
        try:
            run_ids=list(dict.fromkeys([r['run_id'] for r in job.get('budget_history',[]) if r.get('run_id')]+[job['run_id']]))
            requests=[dict(r) for r in db.execute('SELECT * FROM requests WHERE run_id IN ('+','.join('?' for _ in run_ids)+') ORDER BY created,id',run_ids)]
        finally:db.close()
        packets={};raw_keys={}
        for request in requests:
            rq=ws.project/'data/requests'/request['run_id']/(request['id']+'.json')
            rp=ws.project/'data/responses'/request['run_id']/(request['id']+'.json')
            if not rq.is_file():continue
            saved=read(rq);files=json.loads(saved['messages'][1]['content'])['files']
            for file in files:
                key=(request['source_id'],file['sha256']);chunk_key=digest(file)
                raw_keys.setdefault(key,set()).add(chunk_key)
            if not rp.is_file():continue
            reply=read(rp)
            try:decisions=validate(reply,files)
            except ValueError:continue
            for file in files:
                key=(request['source_id'],file['sha256']);unit=units.get(key)
                if not unit or not recorded_path(unit['path']).is_file() or sha(unit['path'])!=unit['sha256']:continue
                decision=decisions[file['item_id']]
                if decision.get('classification_validation_error') and recorded_path(unit['path']).suffix.lower()=='.pdf':
                    try:
                        extra=validation_sections(unit['path'],ws.project/'supplementary/prepared/validation')
                        decision=validate(reply,[{**file,'validation_sections':extra}])[file['item_id']]
                    except (ValueError,OSError):pass
                packets.setdefault(key,{})[digest(file)]={'file':file,'decision':decision,'response':str(rp),'config':saved['config']}
        report={'id':uuid.uuid4().hex,'created_at':now(),'validation_version':QUOTE_VALIDATION_VERSION,
                'api_calls_added':0,'applied':apply,'records':[]}
        destination=self.folder(ws)/'revalidations'/report['id']
        if apply:
            destination.mkdir(parents=True,exist_ok=True)
            shutil.copy2(self.folder(ws)/'job.json',destination/'job_before.json')
        for position,old in enumerate(job['results']):
            key=(old['source_id'],old['sha256']);unit=units.get(key);parts=list(packets.get(key,{}).values())
            entry={'number':old['number'],'source_id':old['source_id'],'name':old['name'],'before':old['classification']}
            if not unit or not parts or set(packets.get(key,{}))!=raw_keys.get(key,set()):
                entry.update(after=old['classification'],reason='当前文件或已保存分段响应不完整，未更改');report['records'].append(entry);continue
            kinds={p['decision']['classification'] for p in parts};complete=all(p['file']['complete_text'] for p in parts)
            kind='mixed' if 'mixed' in kinds or {'results','non_result'}.issubset(kinds) else 'results' if 'results' in kinds else 'non_result' if kinds=={'non_result'} and complete else 'unclear'
            result={'classification':kind,'classification_origin':'automatic','classified_at':now(),
                'classification_sha256':unit['sha256'],'classification_reader_version':VERSION,
                'classification_rules_sha256':sha(ws.project/'config/screening_rules.yaml'),
                'classification_evidence':'\n\n'.join(p['decision']['classification_evidence'] for p in parts)[:10000],
                'classification_quote_spans':[s for p in parts for s in p['decision'].get('classification_quote_spans',[])],
                'classification_validation_version':QUOTE_VALIDATION_VERSION,
                'classification_validation_error':'; '.join(dict.fromkeys(p['decision'].get('classification_validation_error','') for p in parts if p['decision']['classification']=='unclear')) if kind=='unclear' else '',
                'classification_response_paths':[p['response'] for p in parts],
                'content_complete':complete,'content_part_count':len(parts),'validation_replayed_at':now()}
            if apply:
                for directory,label in [(ws.root/'register','register'),(ws.project/'supplementary/records','inventory')]:
                    path=directory/(old['source_id']+'.json');backup=destination/(label+'_'+path.name)
                    if path.is_file() and not backup.exists():shutil.copy2(path,backup)
                result=self._apply(pid,{**unit,'action':'classify'},result)
                job['results'][position].update(classification=result['classification'],evidence=result.get('classification_evidence',''))
                from .inference_versions import inference_binding
                for number,part in enumerate(parts,1):
                    version=digest({'source_id':unit['source_id'],'file':part['file'],'part':number,'reader':VERSION,
                        'quote_validation':QUOTE_VALIDATION_VERSION,'rules':sha(ws.project/'config/screening_rules.yaml'),
                        'inference':inference_binding(ws.project,'supplementary',part['config'])})
                    cache=ws.project/'supplementary/content_cache'/(version+'.json')
                    if not cache.exists():write(cache,{'result':part['decision'],'version':version,'source_id':unit['source_id'],
                        'file_sha256':unit['sha256'],'reader':VERSION,'offline_replayed_response':part['response']})
            entry.update(after=result['classification'],reason=result.get('classification_validation_error',''),
                         matched_excerpts=len(result.get('classification_quote_spans',[])),evidence=result.get('classification_evidence',''))
            report['records'].append(entry)
        if apply:
            job.update(kept=sum(r['classification'] in ('results','mixed') for r in job['results']),
                       excluded=sum(r['classification']=='non_result' for r in job['results']),
                       manual=sum(r['classification']=='unclear' for r in job['results']),
                       cost_micro_usd=sum(cost_cny(r) or 0 for r in requests),revalidated_at=now(),validation_version=QUOTE_VALIDATION_VERSION)
            self._save(pid,ws,job)
        report['summary']={'rechecked':len(report['records']),'kept':sum(r['after'] in ('results','mixed') for r in report['records']),
                           'excluded':sum(r['after']=='non_result' for r in report['records']),'manual':sum(r['after']=='unclear' for r in report['records'])}
        if apply:write(destination/'report.json',report)
        return report

    def _apply(self,pid,unit,result):
        if unit['action']=='manual':return result
        ws=self.manager.registry.workspace(pid)
        with ws.lock:
            if sha(unit['path'])!=unit['sha256']:raise ValueError('文件在判读期间变化，结果未写入')
            value=self.manager._load(ws,unit['source_id'])
            if unit.get('archive_parent'):
                parent=unit['archive_parent']
                for member in parent['archive_members']:
                    member_id='si_'+digest({'source_id':unit['source_id'],'archive':parent['sha256'],'member':member['member']})[:20]
                    if not any(i['item_id']==member_id for i in value['items']):
                        value['items'].append({'item_id':member_id,'name':member['member'],'label':member['member'],
                            'original_name':member['member'],'path':member['path'],'sha256':member['sha256'],
                            'download_status':'obtained','classification':'pending','sources':['本机展开附件包'],
                            'source_page':'','file_url':'','download_error':'','content_hint':'',
                            'archive_parent_sha256':parent['sha256'],'obtained_via':'local_archive'})
                for item in value['items']:
                    if item['item_id'] in parent['item_ids']:item['archive_expanded']=True
            targets=[i for i in value['items'] if i['item_id'] in unit['item_ids'] and i.get('sha256')==unit['sha256']]
            if not targets and unit.get('archive_parent'):
                targets=[i for i in value['items'] if i.get('sha256')==unit['sha256'] and i.get('archive_parent_sha256')==unit['archive_parent']['sha256']]
            if unit['item_ids'] and len(targets)!=len(unit['item_ids']):raise ValueError('附件已替换或移除，未覆盖最新记录')
            if not targets:
                name=unit['name'] if not unit.get('archive_parent') else Path(unit['archive_parent']['name']).stem+'__'+unit['name'].replace('/','__')
                if any(i.get('name')==Path(name).name and i.get('sha256')!=unit['sha256'] for i in value['items']):
                    name=Path(name).stem+'_'+unit['sha256'][:8]+Path(name).suffix
                target=self.manager._merge(value,name,source='现有文件内容判读')
                target.update(path=unit['path'],sha256=unit['sha256'],download_status='obtained',original_name=unit['name'])
                targets=[target]
            manual=next((i for i in targets if i.get('classification_origin')=='manual'),None)
            if manual:
                result={k:v for k,v in manual.items() if k.startswith('classification') or k=='classified_at'}
            if unit['action']=='reuse' and all(i.get('classification')==result['classification'] for i in targets):
                return result
            for item in targets:
                if item.get('classification_origin')=='manual' and result.get('classification_origin')!='manual':continue
                item.update(result)
            if unit.get('archive_parent'):
                for item in value['items']:
                    if item['item_id'] in unit['archive_parent']['item_ids']:item.update(archive_expanded=True)
            register=ws.register(unit['source_id']);files=copy.deepcopy(register['files'])
            for file in files:
                if file.get('sha256')==unit['sha256'] and file['role']!='body':
                    file['role']='attachment' if result['classification'] in ('results','mixed') else 'candidate'
                if unit.get('archive_parent') and file.get('sha256')==unit['archive_parent']['sha256'] and file['role']!='body':file['role']='candidate'
            # Existing checkbox values and evidence are passed through unchanged.
            if files!=register['files']:ws.save_register(unit['source_id'],files,register['attachment_status'],register.get('notes',''),preserve_review_history=True)
            self.manager._sync_register(ws,value);self.manager._save(ws,value)
            return result

    def _run(self,pid,job,plan,transport_factory):
        ws=self.manager.registry.workspace(pid);by_id={u['id']:u for u in plan['units']}
        try:
            for unit_id in job['unit_ids'][job['completed']:]:
                if self.pauses[pid].is_set():job.update(status='paused',stop_reason='manual_pause');break
                unit=by_id[unit_id];job.update(current_source_id=unit['source_id'],current_number=unit['number'],current_file=unit['name'],
                    current_unit_id=unit_id,current_title=ws.records[unit['source_id']].get('title',''),current_part='',current_part_completed=0,current_part_total=0)
                self._save(pid,ws,job)
                try:
                    if unit['action']=='manual':result={'classification':'unclear','classification_origin':'automatic','classified_at':now(),'classification_evidence':unit['reason']}
                    elif unit['action']=='reuse':result={k:v for k,v in unit['existing'].items() if k.startswith('classification') or k=='classified_at'};job['reused']+=1
                    else:result=classify_unit(ws,unit,job,lambda:self._save(pid,ws,job),transport_factory)
                except ReviewStopped as error:
                    if error.code=='source_billing_hold':
                        # A previously acknowledged hold applies to this source only.
                        # It is neither a content decision nor a successful API call.
                        job.setdefault('deferred',[]).append({'unit_id':unit_id,'source_id':unit['source_id'],
                            'number':unit['number'],'name':unit['name'],'sha256':unit['sha256'],
                            'reason':str(error),'code':error.code,'deferred_at':now()})
                        job['completed']+=1;self._save(pid,ws,job);continue
                    job.update(status='paused',error=str(error),stop_reason=error.code);break
                except Exception as error:
                    result={'classification':'unclear','classification_origin':'automatic','classified_at':now(),
                            'classification_evidence':str(error)[:300] if isinstance(error,ValueError) else '本机读取未完成，需人工确认'}
                result=self._apply(pid,unit,result)
                job['kept' if result['classification'] in ('results','mixed') else 'excluded' if result['classification']=='non_result' else 'manual']+=1
                job['results'].append({'unit_id':unit_id,'source_id':unit['source_id'],'number':unit['number'],'name':unit['name'],'sha256':unit['sha256'],
                                       'classification':result['classification'],'evidence':result.get('classification_evidence','')})
                job['completed']+=1;self._save(pid,ws,job)
            else:job['status']='complete'
        except Exception as error:job.update(status='interrupted',error=str(error)[:300] if isinstance(error,ValueError) else '本轮中断，已完成结果保留')
        finally:
            job.update(current_source_id='',finished_at=now())
            try:self._save(pid,ws,job)
            finally:self.active[pid]=False
