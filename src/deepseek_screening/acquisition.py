"""Persisted acquisition queue. Download completion never establishes eligibility."""
import copy
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor,as_completed
from pathlib import Path

from .common import recorded_path, read,write,now,digest
from .common import sha
from .intake_service import IntakeService,MAX_PDF,has_received_pdf,body_completion_state,body_download_status
from .download_adapters import ScanSciSession,ZoteroBridge,scansci_launch,resolve_title,saved_scansci_result
from .intake_manifest import doi_key
from .zotero_local import local_zotero_files


def saved_download_result(attempt):
    path = Path(attempt.get('downloaded_file') or '')
    if path.is_file() and sha(path) == attempt.get('file_sha256'):
        return {'status': 'obtained', 'path': str(path), 'source': attempt.get('source', attempt['channel']),
                **{key: attempt[key] for key in ('source_url', 'source_status', 'download_receipt', 'transport_status',
                    'error_type', 'message', 'supplementary_files', 'additional_files') if key in attempt}}
    return None


def record_download_result(attempt, result):
    attempt.update(status=result['status'], message=result.get('message', ''),
                   error_type=result.get('error_type', ''), finished_at=now(),
                   transport_status=result.get('transport_status', 'complete_response'))
    for key in ('supplementary_files', 'additional_files', 'source_status', 'download_receipt'):
        if result.get(key):
            attempt[key] = result[key]


class AcquisitionManager:
    def __init__(self,registry,adapter_factories=None,metadata_resolver=resolve_title,zotero_inventory=None):
        self.registry=registry
        self.factories=adapter_factories or {}
        self.metadata_resolver=metadata_resolver
        self.zotero_inventory=zotero_inventory or (local_zotero_files if not adapter_factories else None)
        self.lock=threading.RLock();self.active={};self.pauses={}

    def credentials(self):
        p=self.registry.runtime/'data/acquisition/bridge_credentials.json'
        return read(p) if p.exists() else {}

    def pair(self,token):
        if not isinstance(token,str) or len(token)!=64 or any(c not in '0123456789abcdef' for c in token):
            raise ValueError('桥接配对令牌格式无效')
        bridge=ZoteroBridge(token)
        bridge.request('/verify',{})
        write(self.registry.runtime/'data/acquisition/bridge_credentials.json',{'token':token},immutable=False)
        return {'paired':True}

    def environment(self):
        try:
            launch=scansci_launch();scansci=bool(Path(launch['command']).is_file())
        except (ValueError,OSError):scansci=False
        paired=bool(self.credentials().get('token'))
        try:bridge=ZoteroBridge(self.credentials().get('token',''),timeout=1).request('/health')
        except (ValueError,OSError):bridge={}
        return {'scansci_configured':scansci,'zotero_paired':paired,
                'zotero_available':bool(bridge.get('installed')),
                'zotero_bulk_supported':bool(bridge.get('bulk_import')),
                'zotero_native_file_queue':bool(bridge.get('native_file_queue')),
                'zotero_identifier_metadata':bool(bridge.get('identifier_metadata')),
                'zotero_incremental_results':bool(bridge.get('incremental_results')),
                'zotero_bridge_version':bridge.get('version',''),
                'strategy':'已有资料 → Zotero批量查找可用文件 → Zotero插件补缺 → ScanSci开放及机构渠道 → 人工补件'}

    def state_path(self,pid):return self.registry.path(pid)/'acquisition/state.json'

    def status(self,pid, *, include_intake=False):
        path=self.state_path(pid)
        value=read(path) if path.exists() else {'status':'idle','tasks':[]}
        if value.get('status')=='running':
            with self.lock:
                active=self.active.get(pid,False)
                pausing=active and self.pauses.get(pid) is not None and self.pauses[pid].is_set()
            value=copy.deepcopy(value)
            if not active:value['status']='interrupted'
            elif pausing:value['status']='pausing'
        intake = IntakeService(self.registry.workspace(pid)).records() if include_intake or value.get('tasks') else None
        if value.get('tasks'):
            value=copy.deepcopy(value)
            current={r['source_id']:r['ready'] for r in intake['records']}
            for task in value['tasks']:
                if all(current.get(s,False) for s in task['source_ids']):task['status']='ready'
        return {'state': value, 'intake': intake} if include_intake else value

    def start(self,pid,channels=None,retry=False):
        channels=['zotero','scansci'] if channels is None else channels
        if not isinstance(channels,list) or not channels or any(c not in ('zotero','scansci') for c in channels) or len(set(channels))!=len(channels):
            raise ValueError('请选择Zotero和/或ScanSci下载渠道')
        # Explicit order is stable, independent of adapter-internal racing defaults.
        channels=[c for c in ('zotero','scansci') if c in channels]
        if 'zotero' in channels and 'zotero' not in self.factories:
            environment=self.environment()
            if not environment['zotero_paired']:
                raise ValueError('请先在Zotero工具菜单连接文献资料入库工作台')
            if environment['zotero_available'] and (not environment['zotero_identifier_metadata'] or
                not environment['zotero_incremental_results'] or not environment['zotero_native_file_queue']):
                raise ValueError('请先安装 Zotero 自动同步桥接 0.4.0 并保持 Zotero 运行')
        ws=self.registry.workspace(pid)
        if not getattr(ws,'scoped_project',False):raise ValueError('请在独立项目中运行下载')
        with self.registry.execution_lock,self.lock:
            if any(self.active.values()):raise ValueError('已有资料获取任务运行中，请等待或暂停')
            supplementary=getattr(self.registry,'supplementary',None)
            if supplementary and supplementary.active.get(pid):raise ValueError('本项目正在核查补充材料，请等待或暂停')
            if ws.busy or getattr(ws,'queued',False):raise ValueError('本项目正在初筛，请稍后获取')
            self.registry.refresh_queue(pid)
            groups=read(ws.project/'acquisition/queue.json')['tasks']
            previous_state=read(self.state_path(pid)) if self.state_path(pid).exists() else {}
            old={t['task_id']:t for t in previous_state.get('tasks',[])}
            tasks=[]
            for g in groups:
                task={**g,'attempts':copy.deepcopy(old.get(g['task_id'],{}).get('attempts',[]))}
                previous=old.get(g['task_id'],{})
                task['run_origin_status']=previous.get('status',g.get('status','pending'))
                if not retry and previous.get('status') in ('manual_download','waiting_user','material_review'):
                    task['status']=previous['status']
                tasks.append(task)
            value={'project_id':pid,'status':'running','channels':channels,'started_at':now(),'tasks':tasks,
                   'zotero_batches':copy.deepcopy(previous_state.get('zotero_batches',[])) if not retry else []}
            if retry or (previous_state.get('retry_missing_only') and previous_state.get('status') in ('running','paused','interrupted')):
                # One inventory pass selects this run; completed records never enter its worker loop.
                received={s:has_received_pdf(ws.register(s)['files']) for s in ws.records}
                targets=[];missing_identifier=0;skipped=0
                for task in tasks:
                    if all(received[s] for s in task['source_ids']):
                        task['status']='ready' if old.get(task['task_id'],{}).get('status')=='ready' else 'material_review'
                        skipped+=1
                    elif not task.get('doi'):
                        task['status']='identifier_review';missing_identifier+=1
                    else:
                        targets.append(task['task_id'])
                value.update(run_task_ids=targets,retry_missing_only=True,
                    run_summary={'target_tasks':len(targets),'skipped_received':skipped,
                                 'missing_identifier':missing_identifier})
            if not retry:
                completion=body_completion_state(ws)
                closed={sid for sid in completion.get('records',{}) if sid in ws.records and
                        body_download_status(ws.records[sid],ws.register(sid)['files'],completion)=='unobtainable'}
                if closed:
                    eligible=set(value.get('run_task_ids',[t['task_id'] for t in tasks]))
                    for task in tasks:
                        if all(s in closed or has_received_pdf(ws.register(s)['files']) for s in task['source_ids']):
                            if any(s in closed for s in task['source_ids']):
                                eligible.discard(task['task_id']);task['status']='unobtainable'
                    value['run_task_ids']=[t['task_id'] for t in tasks if t['task_id'] in eligible]
            write(self.state_path(pid),value,immutable=False)
            self.pauses[pid]=threading.Event();self.active[pid]=True
            thread=threading.Thread(target=self._run,args=(pid,value,retry),daemon=True)
            thread.start()
            return {'status':'running','tasks':len(self._run_tasks(value)),
                    'missing_identifier':value.get('run_summary',{}).get('missing_identifier',0)}

    def complete_manual_download(self,pid):
        ws=self.registry.workspace(pid)
        with self.registry.execution_lock,self.lock,ws.lock:
            supplementary=getattr(self.registry,'supplementary',None)
            if (self.active.get(pid) or ws.busy or getattr(ws,'queued',False) or
                (supplementary and (supplementary.active.get(pid) or supplementary.classifying.get(pid)))):
                raise ValueError('请先暂停本项目正在运行的任务，再确认人工下载完成')
            return IntakeService(ws).complete_manual_download()

    def _run_tasks(self,value):
        selected=value.get('run_task_ids')
        if selected is None:return value['tasks']
        selected=set(selected)
        return [t for t in value['tasks'] if t['task_id'] in selected]

    def pause(self,pid):
        with self.lock:
            active=self.active.get(pid,False)
            if active:self.pauses[pid].set()
        return {'pause_requested':active,'message':('已停止派发后续任务，等待当前请求结束并保存结果'
                if active else '当前没有正在运行的获取任务')}

    def _adapter(self,name):
        if name in self.factories:return self.factories[name]()
        return ScanSciSession() if name=='scansci' else ZoteroBridge(self.credentials().get('token',''))

    def _save(self,pid,value):
        path=self.state_path(pid)
        previous=read(path) if path.exists() else {}
        known={t['task_id']:digest(t) for t in previous.get('tasks',[])}
        changed=[copy.deepcopy(t) for t in value.get('tasks',[]) if known.get(t['task_id'])!=digest(t)]
        value['updated_at']=now()
        write(self.registry.path(pid)/'acquisition/events'/(uuid.uuid4().hex+'.json'),
              {'project_id':pid,'time':value['updated_at'],'status':value['status'],'changed_tasks':changed})
        write(path,value,immutable=False)

    def _recover_late_zotero(self,pid,task,ws,adapters):
        for attempt in task['attempts']:
            if (attempt['channel']!='zotero' or attempt.get('downloaded_file') or
                attempt.get('status') not in ('running','waiting_user')):continue
            try:
                if 'zotero' not in adapters:adapters['zotero']=self._adapter('zotero')
                recover=getattr(adapters['zotero'],'recover_completed',None)
                if not recover:continue
                result=recover(attempt['attempt_id'])
                if result['status']!='obtained':continue
                path=recorded_path(result['path'])
                if path.stat().st_size>MAX_PDF:continue
                blob=path.read_bytes()
                for target in task['source_ids']:
                    IntakeService(ws).receive(path.name,blob,target,'Zotero late attachment',result.get('source_url',''))
                attempt.update(status='late_attachment_received',downloaded_file=str(path),
                    file_sha256=sha(path),source=result.get('source','Zotero'),
                    source_url=result.get('source_url',''),finished_at=now(),message='晚到附件已回收，保留原正文及候选版本')
                task['status']='material_review'
            except Exception:
                # A pending/offline old job never blocks already usable materials.
                continue

    def _zotero_metadata(self,pid,tasks,ws,books):
        updates={};changed=[]
        for doi,metadata in books.items():
            task=tasks.get(doi)
            if not task or not metadata or task.get('bibliography_digest')==digest(metadata):continue
            for sid in task['source_ids']:
                missing={k:v for k,v in metadata.items() if k in ('title','year','authors','journal')
                         and isinstance(v,str) and v and len(v)<=2000 and not ws.records[sid].get(k)}
                if missing:updates[sid]=missing
            changed.append((task,metadata))
        if updates:self.registry.update_records(pid,updates,internal=True,source='zotero_bibliography')
        for task,metadata in changed:
            write(ws.project/'acquisition/metadata'/(task['task_id']+'.json'),
                  {'doi':task['doi'],'fields':metadata,'source':'Zotero bibliography','retrieved_at':now()},immutable=False)
            task['bibliography_digest']=digest(metadata)

    def _receive_zotero_results(self,pid,value,ws,results,job_id):
        """Copy completed files during a batch, before dispatching any fallback."""
        tasks={t['doi']:t for t in self._run_tasks(value) if t.get('doi')}
        books={}
        for doi,result in results.items():
            task=tasks.get(doi)
            if not task:continue
            metadata=result.get('metadata')
            if (result.get('status')=='obtained' and not metadata
                and not ws.records[task['source_ids'][0]].get('title')):
                try:metadata=self.metadata_resolver(doi)
                except Exception:pass
            books[doi]=metadata
        self._zotero_metadata(pid,tasks,ws,books)
        for doi,result in results.items():
            task=tasks.get(doi)
            if not task:continue
            if result.get('status')!='obtained':continue
            attempt=next((a for a in task['attempts'] if a.get('batch_job_id')==job_id),None)
            if attempt is None:
                attempt={'attempt_id':uuid.uuid4().hex,'batch_job_id':job_id,'channel':'zotero',
                         'status':'running','started_at':now()}
                task['attempts'].append(attempt)
            try:
                path=recorded_path(result['path'])
                if path.stat().st_size>MAX_PDF:raise ValueError('PDF超过40MB')
                file_hash=sha(path)
                if all(any(f['sha256']==file_hash for f in ws.register(s)['files']) for s in task['source_ids']):
                    attempt.update(status='obtained_needs_review',downloaded_file=str(path),file_sha256=file_hash,
                                   message='PDF已在库，已跳过重复接收',finished_at=now())
                    task['status']='material_review'
                    self._save(pid,value)
                    continue
                attempt.update(downloaded_file=str(path),file_sha256=file_hash,status='registration_pending',
                               source=result.get('source','Zotero'),source_url=result.get('source_url',''),
                               item_key=result.get('item_key'),additional_files=result.get('additional_files',[]))
                self._save(pid,value)
                blob=path.read_bytes()
                for sid in task['source_ids']:
                    IntakeService(ws).receive(path.name,blob,sid,attempt['source'],attempt['source_url'])
                if all(has_received_pdf(ws.register(s)['files']) for s in task['source_ids']):
                    attempt.update(status='obtained_needs_review',message='Zotero PDF已自动同步入库',finished_at=now())
                    task.update(status='material_review',processed_at=now())
                else:
                    attempt.update(status='failed',message='取得的文件未通过PDF格式检查',finished_at=now())
            except Exception:
                attempt.update(status='registration_pending' if attempt.get('downloaded_file') else 'failed',
                               message='文件已取得，待继续登记' if attempt.get('downloaded_file') else 'Zotero附件当前无法读取',finished_at=now())
            self._save(pid,value)

    def _recover_cached_files(self,pid,value,task,ws):
        for attempt in task['attempts']:
            if attempt.get('status') not in ('registration_pending','running') or not attempt.get('downloaded_file'):continue
            try:
                path=Path(attempt['downloaded_file'])
                if not path.is_file() or sha(path)!=attempt.get('file_sha256'):continue
                if path.stat().st_size>MAX_PDF:continue
                for sid in task['source_ids']:
                    IntakeService(ws).receive(path.name,path.read_bytes(),sid,
                        attempt.get('source','已保存的下载结果'),attempt.get('source_url',''))
                if all(has_received_pdf(ws.register(s)['files']) for s in task['source_ids']):
                    attempt.update(status='obtained_needs_review',message='已保存PDF已恢复登记',finished_at=now())
                    task['status']='material_review'
            except Exception:
                attempt.update(status='registration_pending',message='已保存文件仍待登记')
            self._save(pid,value)

    def _sync_local_zotero(self,pid,value,ws,stage='before_download'):
        if not self.zotero_inventory:return
        run_tasks=self._run_tasks(value)
        if not run_tasks:return
        value['phase']='zotero_local_sync';self._save(pid,value)
        try:inventory=self.zotero_inventory([t['doi'] for t in run_tasks if t.get('doi')])
        except (OSError,ValueError) as exc:
            value['zotero_local_sync']={'available':False,'stage':stage,'total_files':0,
                'received':0,'existing':0,'failed':0,'error_type':type(exc).__name__}
            self._save(pid,value);return
        summary={'available':inventory['available'],'total_files':len(inventory['files']),
                 'stage':stage,'received':0,'existing':0,'failed':0,'files_not_found':len(inventory.get('errors',[]))}
        value['zotero_local_sync']=summary;self._save(pid,value)
        tasks={t['doi']:t for t in run_tasks if t.get('doi')}
        self._zotero_metadata(pid,tasks,ws,{e['doi']:e.get('metadata') for e in inventory['files']})
        service=IntakeService(ws);report=[]
        for entry in inventory['files']:
            if self.pauses[pid].is_set():break
            task=tasks.get(entry['doi'])
            if not task:continue
            attempt={'attempt_id':uuid.uuid4().hex,'channel':'zotero','source':'Zotero 本机已有PDF同步',
                     'item_key':entry['item_key'],'attachment_key':entry['attachment_key'],'started_at':now()}
            try:
                path=recorded_path(entry['path'])
                if path.stat().st_size>MAX_PDF:raise ValueError('PDF超过40MB')
                file_hash=sha(path)
                if all(any(f['sha256']==file_hash for f in ws.register(s)['files']) for s in task['source_ids']):
                    summary['existing']+=1;continue
                task['attempts'].append(attempt)
                attempt.update(downloaded_file=str(path),file_sha256=file_hash,status='registration_pending')
                self._save(pid,value)
                receipts=[];blob=path.read_bytes()
                for target in task['source_ids']:
                    received=service.receive(path.name,blob,target,attempt['source'],entry.get('source_url',''))
                    receipts.extend(received.get('results',[]))
                attempt.update(status='obtained_needs_review',finished_at=now(),
                               message='Zotero已有PDF已同步，按内容核验入库')
                summary['received']+=1
                report.append({**entry,'sha256':file_hash,'receipts':receipts})
            except Exception as exc:
                summary['failed']+=1
                attempt.update(status='registration_pending' if attempt.get('downloaded_file') else 'failed',
                               finished_at=now(),message='Zotero已有文件同步失败，见同步回执')
                report.append({**entry,'error':type(exc).__name__})
            self._save(pid,value)
        current={r['source_id']:r for r in service.records(list(dict.fromkeys(s for t in run_tasks for s in t['source_ids'])))['records']}
        for task in run_tasks:
            if all(current[s]['ready'] for s in task['source_ids']):task['status']='ready'
            elif all(has_received_pdf(current[s]['files']) for s in task['source_ids']):
                task['status']='material_review'
            if task['status'] in ('ready','material_review'):task['processed_at']=now()
        write(ws.project/'acquisition/zotero_sync'/(uuid.uuid4().hex+'.json'),
              {'time':now(),'summary':summary,'files':report,'inventory_errors':inventory.get('errors',[])})
        self._save(pid,value)

    def _scan_parallel(self,pid,value,ws,tasks):
        """Download four distinct DOIs at a time; register receipts on this thread."""
        value['phase']='scansci_fallback'
        categories={};task_categories={}
        for task in tasks:
            has_pdf=any(ws.register(s)['files'] for s in task['source_ids'])
            category=('match' if has_pdf else 'manual' if task.get('run_origin_status') in
                      ('manual_download','waiting_user') else 'pending')
            task_categories[task['task_id']]=category
            group=categories.setdefault(category,{'done':0,'total':0,'success':0,'failed':0})
            group['total']+=1
        value['scansci_progress']={'done':0,'total':len(tasks),'workers':4,
                                  'success':0,'failed':0,'categories':categories}
        self._save(pid,value)
        local=threading.local();sessions=[];sessions_lock=threading.Lock()

        def download(record,output,attempt):
            if self.pauses[pid].is_set():return {'status':'paused'}
            saved = saved_download_result(attempt) or saved_scansci_result(output, record['doi'])
            if saved:
                return saved
            adapter=getattr(local,'adapter',None)
            if adapter is None:
                adapter=self._adapter('scansci');local.adapter=adapter
                with sessions_lock:sessions.append(adapter)
            return adapter.download(record,output)

        try:
            with ThreadPoolExecutor(max_workers=4,thread_name_prefix='scansci-intake') as pool:
                for start in range(0,len(tasks),4):
                    if self.pauses[pid].is_set():break
                    group=tasks[start:start+4];futures={};prepared=[]
                    for task in group:
                        sid=task['source_ids'][0]
                        prior=next((a for a in reversed(task['attempts']) if a['channel']=='scansci' and
                                    a.get('status') in ('running','registration_pending')),None)
                        attempt=prior or {'attempt_id':uuid.uuid4().hex,'channel':'scansci',
                                          'status':'running','started_at':now()}
                        if prior is None:task['attempts'].append(attempt)
                        attempt['status']='running';task['status']='running'
                        output=ws.project/'acquisition/downloads'/task['task_id']/attempt['attempt_id']
                        record={**ws.records[sid],'doi':task['doi']}
                        prepared.append((task,attempt,record,output))
                    self._save(pid,value)
                    for task,attempt,record,output in prepared:
                        futures[pool.submit(download, record, output, attempt)] = (task, attempt, output)
                    for future in as_completed(futures):
                        task, attempt, output = futures[future]
                        success=False
                        try:
                            result=future.result()
                            if result['status']=='paused':
                                task['status']='paused';attempt['status']='paused'
                            else:
                                record_download_result(attempt, result)
                                if result['status']=='obtained':
                                    path=recorded_path(result['path'])
                                    if path.stat().st_size>MAX_PDF:raise ValueError('下载PDF超过40MB')
                                    attempt.update(downloaded_file=str(path),file_sha256=sha(path),
                                        source=result.get('source','scansci'),source_url=result.get('source_url',''))
                                    self._save(pid,value)
                                    blob=path.read_bytes();receipts=[]
                                    for target in task['source_ids']:
                                        receipts.append(IntakeService(ws).receive(path.name,blob,target,
                                            result.get('source','scansci'),result.get('source_url','')))
                                    success=bool(receipts) and all(r.get('results') for r in receipts)
                                    attempt['file_sha256']=receipts[0].get('sha256')
                                    ready={r['source_id']:r['ready'] for r in IntakeService(ws).records(task['source_ids'])['records']}
                                    task['status']='ready' if all(ready.get(s,False) for s in task['source_ids']) else 'material_review'
                                    if task['status']!='ready':attempt['status']='obtained_needs_review'
                                else:
                                    prior_candidate=any(a.get('status') in ('obtained','obtained_needs_review','late_attachment_received')
                                                        for a in task['attempts'])
                                    task['status']=('material_review' if prior_candidate else
                                        'waiting_user' if result['status']=='waiting_user' else 'manual_download')
                        except TimeoutError:
                            success=False
                            attempt.update(status='waiting_user',message='请求超时，请检查渠道状态后重试',finished_at=now())
                            task['status']='waiting_user'
                        except Exception:
                            success=False
                            attempt.update(status='registration_pending' if attempt.get('downloaded_file') else 'failed',
                                message='文件已取得，待继续登记' if attempt.get('downloaded_file') else
                                        '本渠道未取得可核验PDF，请检查配置或手动补件',finished_at=now())
                            task['status']='registration_pending' if attempt.get('downloaded_file') else 'manual_download'
                        receipt = output/'scansci_receipt.json'
                        if receipt.is_file():
                            attempt['download_receipt'] = str(receipt)
                        if task['status']!='paused':task['processed_at']=now()
                        if task['status']!='paused':
                            progress=value['scansci_progress'];group=progress['categories'][task_categories[task['task_id']]]
                            outcome='success' if success else 'failed'
                            progress['done']+=1;progress[outcome]+=1
                            group['done']+=1;group[outcome]+=1
                        self._save(pid,value)
        finally:
            for adapter in sessions:
                close=getattr(adapter,'close',None)
                if close:
                    try:close()
                    except Exception:pass

    def _run(self,pid,value,retry):
        ws=self.registry.workspace(pid);adapters={};unavailable={}
        try:
            run_tasks=self._run_tasks(value)
            for task in run_tasks:
                self._recover_cached_files(pid,value,task,ws)
            self._sync_local_zotero(pid,value,ws)
            if self.pauses[pid].is_set():value['status']='paused';return
            missing=any(not all(has_received_pdf(ws.register(s)['files']) for s in t['source_ids'])
                        and t.get('doi') for t in run_tasks)
            if missing and 'zotero' in value['channels'] and 'zotero' not in self.factories:
                value['phase']='zotero_starting';self._save(pid,value)
                adapters['zotero']=self._adapter('zotero')
                health=adapters['zotero'].ensure_running(self.pauses[pid])
                if self.pauses[pid].is_set():value['status']='paused';return
                if not all(health.get(k) for k in ('identifier_metadata','incremental_results','native_file_queue')):
                    raise ValueError('请安装Zotero自动同步桥接0.4.0，再点击续跑')
            bulk_results={};bulk_used=False
            if 'zotero' in value['channels']:
                records=IntakeService(ws).records(list(dict.fromkeys(s for t in run_tasks for s in t['source_ids'])))['records']
                ready={r['source_id']:r['ready'] or has_received_pdf(r['files']) for r in records}
                reusable=set()
                needed_dois={t['doi'] for t in run_tasks}
                for old_record in self.registry.legacy.records.values():
                    doi=doi_key(old_record.get('doi'))
                    if doi and doi in needed_dois and len([f for f in self.registry.legacy.register(old_record['source_id'])['files']
                                    if f['role']=='body'])==1:
                        reusable.add(doi)
                previous_batch_version=any(b.get('workflow_version')==4 for b in value['zotero_batches'])
                eligible=[t for t in run_tasks if t.get('doi') and t['doi'] not in reusable and
                          not all(ready.get(s,False) for s in t['source_ids']) and
                          (retry or not previous_batch_version or
                           t['status'] not in ('manual_download','waiting_user','material_review'))]
                if eligible:
                    if 'zotero' not in adapters:adapters['zotero']=self._adapter('zotero')
                    bulk_used=hasattr(adapters['zotero'],'download_batch')
                    if bulk_used:
                        value['phase']='zotero_batch'
                        known={doi for batch in value['zotero_batches'] if batch.get('workflow_version')==4
                               for doi in batch['dois']}
                        new=[t for t in eligible if t['doi'] not in known]
                        for start in range(0,len(new),500):
                            group=new[start:start+500]
                            value['zotero_batches'].append({'job_id':uuid.uuid4().hex,'workflow_version':4,
                                'dois':[t['doi'] for t in group],
                                'records':[{'doi':t['doi'],'title':ws.records[t['source_ids'][0]].get('title','')}
                                           for t in group], 'status':'pending'})
                        self._save(pid,value)
                        needed={t['doi'] for t in eligible}
                        for batch in value['zotero_batches']:
                            if batch.get('workflow_version')!=4:continue
                            if self.pauses[pid].is_set():break
                            if not needed.intersection(batch['dois']):continue
                            batch['status']='running';self._save(pid,value)
                            def progress(update):
                                incremental=update.get('results',{})
                                self._receive_zotero_results(pid,value,ws,incremental,batch['job_id'])
                                value['batch_progress']={k:v for k,v in update.items() if k!='results'}
                                self._save(pid,value)
                            response=adapters['zotero'].download_batch(batch['records'],self.registry.info(pid),
                                batch['job_id'],self.pauses[pid],progress)
                            batch['status']=response['status'];batch['message']=response.get('message','')
                            self._receive_zotero_results(pid,value,ws,response.get('results',{}),batch['job_id'])
                            self._save(pid,value)
                            if response['status']!='complete':
                                value['status']='paused' if self.pauses[pid].is_set() else 'interrupted'
                                value['error']=response.get('message','Zotero批量任务未完成，请稍后续跑')
                                return
                            bulk_results.update(response['results'])
                        if self.pauses[pid].is_set():
                            value['status']='paused';return
            if bulk_used:
                obtained=sum(r.get('status')=='obtained' for r in bulk_results.values())
                value['zotero_summary']={'submitted':len(bulk_results),'obtained':obtained,
                                         'missing':len(bulk_results)-obtained}
                # Include files that a user/plugin added while the batch was running.
                self._sync_local_zotero(pid,value,ws,stage='after_zotero')
            value['phase']='zotero_results'
            value['queue_progress']={'done':0,'total':len(run_tasks)}
            value.pop('batch_progress',None)
            self._save(pid,value)
            scan_candidates=[]
            for position,task in enumerate(run_tasks):
                value['queue_progress']['done']=position
                if self.pauses[pid].is_set():break
                self._recover_cached_files(pid,value,task,ws)
                if not value.get('retry_missing_only') or 'zotero' in value['channels']:
                    self._recover_late_zotero(pid,task,ws,adapters)
                records=IntakeService(ws).records(task['source_ids'])['records']
                byid={r['source_id']:r for r in records}
                if all(byid[s]['ready'] for s in task['source_ids']):
                    task['status']='ready';self._save(pid,value);continue
                if all(has_received_pdf(byid[s]['files']) for s in task['source_ids']):
                    task['status']='material_review';task['processed_at']=now();self._save(pid,value);continue
                if not task.get('doi'):
                    task['status']='identifier_review';task['processed_at']=now();self._save(pid,value);continue
                if (not retry and task['status'] in ('manual_download','waiting_user','material_review')
                    and bulk_results.get(task['doi'],{}).get('status')!='obtained'):continue
                sid=task['source_ids'][0]
                # Reuse the user's already registered library before any network request.
                existing=[r for r in self.registry.legacy.records.values() if doi_key(r.get('doi'))==task['doi']]
                for source_record in existing:
                    source_register=self.registry.legacy.register(source_record['source_id'])
                    bodies=[f for f in source_register['files'] if f['role']=='body']
                    if len(bodies)!=1:continue
                    for target in task['source_ids']:
                        if not ws.records[target].get('title'):
                            self.registry.update_record(pid,target,{'title':source_record['title']},internal=True)
                        IntakeService(ws).reuse_confirmed(target,source_record,bodies[0],
                            self.registry.legacy.root/'register'/(source_record['source_id']+'.json'))
                    fresh={r['source_id']:r['ready'] for r in IntakeService(ws).records(task['source_ids'])['records']}
                    if all(fresh[s] for s in task['source_ids']):
                        task['status']='ready';task['reused_existing_library']=True;self._save(pid,value);break
                if task['status']=='ready':continue
                if not ws.records[sid].get('title'):
                    try:
                        metadata=self.metadata_resolver(task['doi'])
                        for target in task['source_ids']:
                            if not ws.records[target].get('title'):
                                self.registry.update_record(pid,target,{'title':metadata['title']},internal=True)
                        write(ws.project/'acquisition/metadata'/(task['task_id']+'.json'),
                              {'doi':task['doi'],'title':metadata['title'],'source':metadata.get('source','configured_metadata'),
                               'retrieved_at':now()},immutable=False)
                    except Exception:
                        task['metadata_status']='pending'
                task['status']='running';self._save(pid,value)
                found=False;waiting=False;obtained=False;usable=False
                for channel in [c for c in value['channels'] if c=='zotero']:
                    if self.pauses[pid].is_set():break
                    # Each persisted attempt is an idempotency key for the bridge.
                    prior=next((a for a in reversed(task['attempts']) if a['channel']==channel and
                                (a.get('status') in ('running','registration_pending') or
                                 (channel=='zotero' and a.get('status')=='waiting_user'))),None)
                    attempt=prior or {'attempt_id':uuid.uuid4().hex,'channel':channel,'status':'running','started_at':now()}
                    if prior is None:task['attempts'].append(attempt)
                    self._save(pid,value)
                    try:
                        output=ws.project/'acquisition/downloads'/task['task_id']/attempt['attempt_id']
                        record={**ws.records[sid],'doi':task['doi']}
                        result = saved_download_result(attempt)
                        if result is None and channel == 'scansci':
                            result = saved_scansci_result(output, record['doi'])
                        if result is None:
                            if channel in unavailable:raise ValueError(unavailable[channel])
                            if channel not in adapters:
                                try:adapters[channel]=self._adapter(channel)
                                except Exception:
                                    unavailable[channel]='下载环境不可用，请检查配置';raise ValueError(unavailable[channel])
                            adapter=adapters[channel]
                            result=(bulk_results.get(task['doi'],{'status':'failed','message':'Zotero批量导入未取得PDF'})
                                    if channel=='zotero' and bulk_used else
                                    adapter.download(record,output,self.registry.info(pid),attempt['attempt_id'])
                                    if channel=='zotero' else adapter.download(record,output))
                        record_download_result(attempt, result)
                        if result['status']=='obtained':
                            path=recorded_path(result['path'])
                            if path.stat().st_size>MAX_PDF:raise ValueError('下载PDF超过40MB')
                            attempt.update(downloaded_file=str(path),file_sha256=sha(path),
                                           source=result.get('source',channel),source_url=result.get('source_url',''))
                            self._save(pid,value)
                            blob=path.read_bytes();receipts=[]
                            for target in task['source_ids']:
                                receipts.append(IntakeService(ws).receive(path.name,blob,target,
                                                result.get('source',channel),result.get('source_url','')))
                            attempt['file_sha256']=receipts[0].get('sha256')
                            attempt['source']=result.get('source',channel)
                            states={r['source_id']:r['ready'] for r in IntakeService(ws).records(task['source_ids'])['records']}
                            obtained=True;found=all(states[s] for s in task['source_ids'])
                            task['status']='ready' if found else 'material_review'
                            if not found:attempt['status']='obtained_needs_review'
                            # PDF identity and version are handled in later manual review.
                            usable=all(has_received_pdf(ws.register(s)['files']) for s in task['source_ids'])
                            if found or usable:break
                        waiting=waiting or result['status']=='waiting_user'
                    except TimeoutError:
                        attempt.update(status='waiting_user',message='请求超时，请检查渠道状态后重试',finished_at=now());waiting=True
                        if channel in adapters:
                            close=getattr(adapters[channel],'close',None)
                            if close:close()
                            adapters.pop(channel,None)
                    except Exception:
                        attempt.update(status='registration_pending' if attempt.get('downloaded_file') else 'failed',
                                       message='文件已取得，待继续登记' if attempt.get('downloaded_file') else '本渠道未取得可核验PDF，请检查配置或手动补件',finished_at=now())
                    self._save(pid,value)
                pending_registration=any(a['status']=='registration_pending' for a in task['attempts'])
                fallback=('scansci' in value['channels'] and not found and not usable
                          and not pending_registration and not self.pauses[pid].is_set())
                if not found:task['status']=('pending' if fallback else 'material_review' if obtained
                    else 'registration_pending' if any(a['status']=='registration_pending' for a in task['attempts'])
                    else 'waiting_user' if waiting else 'paused' if self.pauses[pid].is_set() else 'manual_download')
                if fallback:scan_candidates.append(task)
                elif task['status']!='paused':task['processed_at']=now()
                self._save(pid,value)
            if not self.pauses[pid].is_set():value['queue_progress']['done']=len(run_tasks)
            if scan_candidates and not self.pauses[pid].is_set():
                self._scan_parallel(pid,value,ws,scan_candidates)
            value['status']='paused' if self.pauses[pid].is_set() else 'complete'
        except Exception as exc:
            value['status']='interrupted';value['error_type']=type(exc).__name__
            value['error']=str(exc) if isinstance(exc,ValueError) else '获取任务已中断，已完成资料保留，可重新开始续跑'
        finally:
            for adapter in adapters.values():
                close=getattr(adapter,'close',None)
                if close:
                    try:close()
                    except Exception:pass
            try:self._save(pid,value)
            finally:
                with self.lock:self.active[pid]=False
