"""Bounded adapters for configured ScanSci stdio MCP and the local Zotero bridge."""
import json
import os
import queue
import subprocess
import threading
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

from .common import recorded_path, now, read, sha, write


def public_url(value):
    try:
        parts=urlsplit(str(value or ''))
        if parts.scheme not in ('http','https'):return ''
        query=[(k,v) for k,v in parse_qsl(parts.query) if not any(s in k.lower() for s in
                ('token','key','signature','credential','password','auth','policy'))]
        return urlunsplit((parts.scheme,parts.hostname or '',parts.path,urlencode(query),''))
    except ValueError:return ''


def saved_scansci_result(output, doi):
    receipt = output/'scansci_receipt.json'
    try:
        saved = read(receipt)
        result = saved['result']
        if saved['request']['identifier'] != doi or result['status'] != 'obtained':
            return None
        path = recorded_path(result['path']).resolve()
        if not path.is_relative_to(output.resolve()) or sha(path) != saved['file_sha256']:
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return {**result, 'download_receipt': str(receipt)}


def scansci_launch():
    path=Path.home()/'.codex/config.toml'
    if path.exists():
        cfg=tomllib.loads(path.read_text('utf-8'))
        for name,item in cfg.get('mcp_servers',{}).items():
            if 'scansci' in name.lower() and item.get('command'):
                return {'command':item['command'],'args':item.get('args',['run']),'env':item.get('env',{})}
    raise ValueError('未找到已配置的ScanSci MCP启动命令，请先在Codex中配置ScanSci')


class ScanSciSession:
    """Reuse the user's configured environment without installing dependencies."""
    def __init__(self,launch=None,timeout=180):
        launch=launch or scansci_launch()
        self.launch=launch
        command=launch['command'];args=launch.get('args',[])
        adjacent_python=Path(command).parent/'python.exe'
        if Path(command).name.lower()=='scansci-pdf.exe' and args==['run'] and adjacent_python.is_file():
            # Start the same installed MCP server directly. The CLI's optional
            # dependency/browser checks can stall before it accepts initialize.
            command=str(adjacent_python)
            args=['-c',"from scansci_pdf.server import mcp_app; mcp_app.run(transport='stdio')"]
        env=dict(os.environ)
        # The workbench's PYTHONPATH points at its pinned .vendor packages.
        # A separate MCP installation must resolve its own dependency versions.
        for key in ('PYTHONPATH','PYTHONHOME','DEEPSEEK_API_KEY'):env.pop(key,None)
        env.update({str(k):str(v) for k,v in launch.get('env',{}).items()})
        env.update(PYTHONIOENCODING='utf-8',UV_OFFLINE='1')
        self.process=subprocess.Popen([command,*args],stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,encoding='utf-8',bufsize=1,env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
        self.messages=queue.Queue();self.counter=0;self.timeout=timeout
        messages=self.messages;process=self.process
        def reader():
            for line in process.stdout:
                try:messages.put(json.loads(line))
                except (ValueError,TypeError):pass
            messages.put(None)
        threading.Thread(target=reader,daemon=True).start()
        try:
            self.call('initialize',{'protocolVersion':'2024-11-05','capabilities':{},
                      'clientInfo':{'name':'literature-intake','version':'0.7.0'}},timeout=30)
            self._send({'jsonrpc':'2.0','method':'notifications/initialized'})
        except Exception:
            self.close();raise

    def _send(self,value):
        self.process.stdin.write(json.dumps(value,ensure_ascii=True)+'\n');self.process.stdin.flush()

    def call(self,method,params,timeout=None,completion_probe=None):
        self.counter+=1;identifier=self.counter
        self._send({'jsonrpc':'2.0','id':identifier,'method':method,'params':params})
        deadline=time.monotonic()+(timeout or self.timeout)
        while time.monotonic()<deadline:
            if completion_probe:
                recovered=completion_probe()
                if recovered:
                    self._send({'jsonrpc':'2.0','method':'notifications/cancelled','params':{'requestId':identifier,'reason':'PDF output recovered and independently verified'}})
                    self.close()
                    return {'__intake_partial_output':recovered}
            try:message=self.messages.get(timeout=min(.5,max(.01,deadline-time.monotonic())))
            except queue.Empty:continue
            if message is None:raise ValueError('ScanSci进程提前结束，请检查下载环境')
            if message.get('id')!=identifier:continue
            if 'error' in message:raise ValueError('ScanSci返回工具错误，请查看配置或重试')
            return message.get('result',{})
        self.close()
        raise TimeoutError('ScanSci请求超过本次等待时限')

    def tool(self,name,args,completion_probe=None):
        result=self.call('tools/call',{'name':name,'arguments':args},completion_probe=completion_probe)
        if '__intake_partial_output' in result:return result['__intake_partial_output']
        structured=result.get('structuredContent',{})
        value=structured.get('result')
        if value is None:
            value='\n'.join(c.get('text','') for c in result.get('content',[]) if c.get('type')=='text')
        if isinstance(value,str):
            try:value=json.loads(value)
            except ValueError:raise ValueError('ScanSci结果无法解析') from None
        if not isinstance(value,dict):raise ValueError('ScanSci结果格式无效')
        return value

    def download(self,record,output):
        if self.process.poll() is not None:self.__init__(self.launch,self.timeout)
        output=Path(output);output.mkdir(parents=True,exist_ok=True)
        from .pdf_identity import inspect_pdf,title_score
        from .intake_manifest import doi_key
        request = {'identifier': record['doi'], 'output_dir': str(output),
                   'strategy': 'legal_only', 'scihub_enabled': False, 'download_si': True,
                   'markdown': False, 'bibtex': False, 'use_tor': False, 'use_vpnsci': False}

        def record_result(result):
            receipt = output/'scansci_receipt.json'
            write(receipt, {'request': request, 'result': result,
                            'file_sha256': sha(result['path']) if result.get('path') else None,
                            'completed_at': now()}, immutable=False)
            return {**result, 'download_receipt': str(receipt)}

        observed={};first_valid=[None]
        def recover_output():
            candidates=[]
            for path in output.glob('*.pdf'):
                try:
                    if not path.resolve().is_relative_to(output.resolve()):continue
                    stat=path.stat()
                except OSError:continue
                if stat.st_size>40*1024*1024:continue
                stamp=(stat.st_size,stat.st_mtime_ns)
                previous=observed.get(str(path))
                if not previous or previous[0]!=stamp:
                    observed[str(path)]=(stamp,time.monotonic(),None);continue
                if time.monotonic()-previous[1]<.8:continue
                facts=previous[2]
                if facts is None:
                    try:facts=inspect_pdf(path)
                    except (ValueError,OSError):continue
                    observed[str(path)]=(stamp,previous[1],facts)
                if facts.get('technical_error') or facts.get('document_type')=='error_or_access_page':continue
                own=facts.get('own_dois',[]);expected=doi_key(record['doi'])
                score=title_score(record.get('title',''),facts.get('frontmatter_text',''))
                # Recovery means a candidate was obtained, never body admission.
                # Some publisher headers have no DOI. A strong independent title
                # may recover those files; the ordinary intake gates still run.
                if own and expected not in own:continue
                if expected not in own and score<.95:continue
                if record.get('title') and score<.72:continue
                candidates.append((facts.get('version')!='publisher_formatted_candidate',-stat.st_size,path))
            if not candidates:return None
            if first_valid[0] is None:first_valid[0]=time.monotonic()
            if time.monotonic()-first_valid[0]<2:return None
            path=sorted(candidates,key=lambda x:(x[0],x[1],str(x[2])))[0][2]
            return {'success':True,'file':str(path),'source':'ScanSci已落盘文件（实际来源待核）',
                    'transport_status':'partial_output_recovered'}
        try:
            # Wait for the complete response: ScanSci fetches supplementary
            # files only after saving the main PDF.
            value = self.tool('scansci_pdf_download', request)
        except (TimeoutError, ValueError) as error:
            # Keep a verified body if the supplementary phase stalls or the
            # tool exits after writing the PDF.
            value=None
            for _ in range(8):
                value=recover_output()
                if value:break
                time.sleep(.5)
            error_type = 'timeout' if isinstance(error, TimeoutError) else 'tool_error'
            if value is None:
                record_result({'status': 'waiting_user' if error_type == 'timeout' else 'failed',
                               'error_type': error_type, 'source_status': 'unreported'})
                raise
            value['error_type'] = error_type
        path=recorded_path(value.get('file') or value.get('pdf_path') or '')
        if value.get('success') and path.is_file():
            # Never ingest an arbitrary unrelated path supplied by a remote result.
            if not path.resolve().is_relative_to(output.resolve()):
                raise ValueError('ScanSci产物不在本项目下载目录中')
            supplementary=[]
            for item in value.get('supplementary', []) if isinstance(value.get('supplementary'),list) else []:
                if not isinstance(item,str):continue
                candidate=Path(item).resolve()
                if candidate.is_file() and candidate.is_relative_to(output.resolve()):
                    supplementary.append(str(candidate))
            partial=value.get('transport_status')=='partial_output_recovered'
            return record_result({'status':'obtained','path':str(path.resolve()),'source':str(value.get('source') or 'ScanSci')[:100],
                    'source_url':public_url(value.get('url') or value.get('source_url')),
                    'source_status': 'reported_by_tool' if not partial and value.get('source') else 'unreported',
                    'error_type': str(value.get('error_type') or '')[:100],
                    'transport_status':value.get('transport_status','complete_response'),
                    'supplementary_files':supplementary,
                    'message':('已取得正文；补充材料抓取未完成' if partial else
                               f'已取得正文；补充材料候选{len(supplementary)}件，待逐件核查' if supplementary else
                               '已取得正文；本次未取得补充材料，仍待核查')})
        error=str(value.get('error_type') or value.get('status') or 'download_failed')
        waiting=error in ('paywall','cloudflare_blocked','login_required') or value.get('action')=='login_required'
        return record_result({'status':'waiting_user' if waiting else 'failed','error_type':error[:100],
                              'source_status': 'unreported',
                              'message':'需要机构登录或在出版社手动下载' if waiting else '本渠道未取得可用PDF'})

    def close(self):
        process=getattr(self,'process',None)
        if process:
            try:process.stdin.close()
            except (OSError,ValueError):pass
            if process.poll() is None:
                process.terminate()
                try:process.wait(timeout=5)
                except subprocess.TimeoutExpired:process.kill()


class ScanSciSupplementarySession:
    """One persistent process keeps ScanSci's thread-local browser across articles."""
    def __init__(self, launch=None):
        self.launch=launch
        self.process=None;self.lock=threading.Lock()

    def _start(self):
        launch=self.launch or scansci_launch();executable=Path(launch['command']).parent/'python.exe'
        if not executable.is_file():raise ValueError('未找到ScanSci的Python运行环境')
        from .common import TOOLS_DIR
        worker=TOOLS_DIR/'scansci_supplementary_worker.py'
        env=dict(os.environ)
        for key in ('PYTHONPATH','PYTHONHOME','DEEPSEEK_API_KEY'):env.pop(key,None)
        env.update({str(k):str(v) for k,v in launch.get('env',{}).items()});env['PYTHONIOENCODING']='utf-8'
        self.process=subprocess.Popen([str(executable),'-I',str(worker)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,text=True,encoding='utf-8',bufsize=1,env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
        self.messages=queue.Queue();process=self.process;messages=self.messages
        def reader():
            for line in process.stdout:
                try:messages.put(json.loads(line))
                except ValueError:continue
            messages.put(None)
        threading.Thread(target=reader,daemon=True).start()

    def fetch(self,record,output,pause_event,progress=None):
        with self.lock:
            if self.process is None or self.process.poll() is not None:self._start()
            output=Path(output).resolve();output.mkdir(parents=True,exist_ok=True)
            cancel=output/'cancel.request'
            self.process.stdin.write(json.dumps({'doi':record['doi'],'output_dir':str(output),
                'cancel_file':str(cancel),'verification_wait_seconds':20})+'\n');self.process.stdin.flush()
            deadline=time.monotonic()+240;result=None;last_event=None
            while time.monotonic()<deadline:
                if pause_event.is_set() and not cancel.exists():cancel.touch()
                try:message=self.messages.get(timeout=.25)
                except queue.Empty:continue
                if message is None:break
                if 'event' in message:
                    event=message['event'];verification=event.get('verification') or {}
                    if verification.get('url'):verification['url']=public_url(verification['url'])
                    if event!=last_event and progress:progress(event)
                    last_event=event;continue
                if 'result' in message:result=message['result'];break
            if result is None:
                self.close()
                result={'status':'timeout','files':[],'message':'附件通道超时；请检查浏览器后重试'}
            # Recover complete artifacts even if the worker stalled after writing them.
            files=[str(p) for p in output.iterdir() if p.is_file() and p.name!='cancel.request'
                and p.resolve().is_relative_to(output) and 0<p.stat().st_size<=40*1024*1024]
            verification=result.get('verification') or {}
            if verification.get('url'):verification['url']=public_url(verification['url'])
            return {**result,'files':files,'verification':verification,'source':'ScanSci仅补充材料'}

    def close(self):
        process=self.process
        if process:
            try:process.stdin.close()
            except (OSError,ValueError):pass
            try:process.wait(timeout=5)
            except subprocess.TimeoutExpired:process.terminate()
        self.process=None


def scansci_supplementary(record,output,pause_event):
    session=record.get('_si_session') or ScanSciSupplementarySession()
    try:return session.fetch(record,output,pause_event,record.get('_si_progress'))
    finally:
        if '_si_session' not in record:session.close()


class ZoteroBusyError(ValueError):
    """The plugin is still processing a previously dispatched job."""


class ZoteroBridge:
    BASE='http://127.0.0.1:23119/literature-intake'
    def __init__(self,token='',timeout=12):self.token=token;self.timeout=timeout

    def ensure_running(self,pause_event):
        """Open the installed Zotero when necessary; never bypass pairing or upgrades."""
        try:return self.request('/health')
        except ValueError:pass
        if not self.token:raise ValueError('请先在Zotero工具菜单连接文献资料入库工作台')
        program_files = Path(os.environ.get('ProgramFiles') or Path(Path.home().anchor) / 'Program Files')
        candidates=[program_files/'Zotero/zotero.exe',
                    Path.home()/'AppData/Local/Zotero/zotero.exe']
        executable=next((p for p in candidates if p.is_file()),None)
        if not executable:raise ValueError('未找到已安装的Zotero，请手动打开后续跑')
        subprocess.Popen([str(executable)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        deadline=time.monotonic()+45
        while not pause_event.wait(.8) and time.monotonic()<deadline:
            try:return self.request('/health')
            except ValueError:continue
        if pause_event.is_set():return {}
        raise ValueError('Zotero启动尚未完成，请打开Zotero查看后续跑')

    def request(self,path,data=None):
        headers={'X-Literature-Bridge':self.token,'Content-Type':'application/json'}
        request=urllib.request.Request(self.BASE+path,data=json.dumps(data).encode() if data is not None else None,headers=headers)
        # Local requests never use a system-wide HTTP proxy.
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request,timeout=self.timeout) as response:
                return json.loads(response.read(8*1024*1024))
        except urllib.error.HTTPError as e:
            if e.code==409:
                try:busy=json.loads(e.read(4096)).get('status')=='waiting_user'
                except (ValueError,OSError):busy=False
                if busy:raise ZoteroBusyError('Zotero仍有未完成下载，请处理当前任务或稍后续跑') from None
            if e.code==403:raise ValueError('Zotero桥接尚未配对，请在Zotero工具菜单连接工作台') from None
            if e.code==404:raise ValueError('请安装文献入库桥接插件并打开Zotero') from None
            raise ValueError('Zotero桥接请求未完成，请检查Zotero窗口') from None
        except (urllib.error.URLError,TimeoutError,OSError):
            raise ValueError('Zotero未启动、未启用本地通信或正在等待用户处理') from None

    def download(self,record,output,project,attempt_id):
        if not self.token:return {'status':'unavailable','message':'Zotero桥接尚未配对'}
        try:
            response=self.request('/run',{'job_id':attempt_id,'project_id':project['project_id'],
                 'project_name':project['name'],'doi':record['doi'],'title':record.get('title','')})
        except ZoteroBusyError as e:return {'status':'waiting_user','message':str(e)}
        deadline=time.monotonic()+150
        while response.get('status') in ('queued','running') and time.monotonic()<deadline:
            time.sleep(.8)
            response=self.request('/status?job_id='+attempt_id)
        return self._result(response)

    def download_batch(self,records,project,job_id,pause_event,progress=None):
        """Submit a DOI group once, then collect per-DOI PDF results."""
        if not self.token:return {'status':'unavailable','message':'Zotero桥接尚未配对'}
        payload={'job_id':job_id,'project_id':project['project_id'],'project_name':project['name'],
                 'records':[{'doi':r['doi'],'title':r.get('title','')} for r in records]}
        try:response=self.request('/run-batch',payload)
        except ZoteroBusyError as exc:return {'status':'waiting_user','message':str(exc)}
        except ValueError as exc:
            return {'status':'unavailable','message':'请安装支持批量导入的新版Zotero桥接插件：'+str(exc)}
        deadline=time.monotonic()+3600
        last_progress=None
        while True:
            results=response.get('results',[])
            converted={r['doi']:self._result(r) for r in results}
            snapshot=(response.get('phase'),response.get('prepared'),response.get('total'),
                      sum(r.get('status') in ('complete','failed') for r in results),
                      sum(r.get('status')=='obtained' for r in converted.values()),
                      sum(r.get('status')=='failed' for r in converted.values()),
                      tuple((doi,r.get('path')) for doi,r in converted.items()))
            if progress and snapshot!=last_progress:
                progress({'phase':snapshot[0],'prepared':snapshot[1] or 0,
                          'total':snapshot[2] or len(records),'collected':snapshot[3],
                          'success':snapshot[4],'failed':snapshot[5],'results':converted})
                last_progress=snapshot
            if response.get('status') not in ('queued','running'):break
            if pause_event.is_set() or time.monotonic()>=deadline:
                return {'status':'running' if pause_event.is_set() else 'waiting_user',
                        'results':converted,'message':'Zotero批量任务仍在运行，已取得文件已同步；续跑可回收后续结果'}
            time.sleep(.8)
            response=self.request('/status?job_id='+job_id)
        if response.get('status')!='complete':
            return {'status':response.get('status','failed'),
                    'results':converted,
                    'message':response.get('message','Zotero批量任务未完成')}
        return {'status':'complete','results':converted,
                'total':len(records)}

    def recover_completed(self,attempt_id):
        """Read a previously dispatched job; never create or restart a download."""
        if not self.token:return {'status':'unavailable'}
        return self._result(self.request('/status?job_id='+attempt_id))

    def _result(self,response):
        files=response.get('files',[])
        details={'metadata':response.get('metadata',{}),'metadata_status':response.get('metadata_status',''),
                 'item_key':response.get('item_key')}
        if response.get('status')=='complete':
            available=[]
            for file in files:
                try:
                    path=recorded_path(file['path'])
                    if path.suffix.lower()!='.pdf' or not path.is_file():continue
                    with path.open('rb') as stream:
                        if b'%PDF-' not in stream.read(1024):continue
                    available.append(file)
                except (OSError,KeyError,TypeError):continue
            if available:
                return {**details,'status':'obtained','path':available[0]['path'],'source':'Zotero',
                        'source_url':public_url(available[0].get('url')),'additional_files':available[1:]}
        waiting=response.get('status') in ('queued','running','waiting_user','interrupted')
        return {**details,'status':'waiting_user' if waiting else 'failed',
                'message':response.get('message') or ('Zotero任务未完成，请查看Zotero窗口后续跑' if waiting
                    else 'Zotero附件记录存在，但本地PDF不可用' if files else 'Zotero未取得PDF')}


def resolve_title(doi):
    from urllib.parse import quote
    request=urllib.request.Request('https://api.crossref.org/works/'+quote(doi,safe=''),
                                  headers={'User-Agent':'LiteratureIntake/0.7 (DOI metadata lookup)'})
    with urllib.request.urlopen(request,timeout=12) as response:value=json.loads(response.read(2*1024*1024))
    message=value.get('message',{})
    titles=message.get('title',[])
    if not titles or not isinstance(titles[0],str):raise ValueError('未取得独立题名元数据')
    return {'title':titles[0][:2000],'source':'Crossref DOI metadata'}
