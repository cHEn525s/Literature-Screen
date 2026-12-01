"""Loopback-only workbench. No credentials loaded until an approved paid batch."""
import argparse
import base64
import json
import secrets
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler
from .workbench_http import WorkbenchHTTPServer
from .workbench_project_routes import get_project_route, post_project_route
from pathlib import Path

from .common import PROJECT, VERSION, write, digest, read
from .triage_workspace import Workspace


def bridge_package(runtime):
    """Serve the same release version that the bridge build script packages."""
    version = read(PROJECT/'integrations/zotero_intake_bridge/manifest.json')['version']
    relative = 'outputs/zotero_intake_bridge/literature-intake-bridge-'+version+'.xpi'
    package = Path(runtime)/relative
    return package if package.is_file() else PROJECT/relative


def make_server(workspace, port=8765, transport_factory=None, test_label=False):
    from .workbench_files import FileAccess
    from .project_registry import ProjectRegistry, LEGACY_ID
    from .intake_service import IntakeService
    registry = ProjectRegistry(workspace.project, workspace)
    from .acquisition import AcquisitionManager
    acquisition = AcquisitionManager(registry)
    registry.acquisition = acquisition
    from .supplementary import SupplementaryManager
    supplementary = SupplementaryManager(registry, acquisition)
    registry.supplementary = supplementary
    viewers = {LEGACY_ID: FileAccess(workspace)}
    token = secrets.token_urlsafe(32)
    html = Path(__file__).with_name('workbench.html').read_text('utf-8').replace('__TOKEN__', token)
    if test_label:
        html = html.replace('文献初筛工作台', '离线软件验收（合成资料）').replace('本机运行 · v0.7.0', '隔离测试 · 无真实API')
    shared_top, preparation, api_review, shared_tail = html.split('<!-- workbench-view -->')
    preparation_html = (shared_top + preparation + shared_tail).replace('<script src="/workbench_review.js"></script>', '')
    api_review_html = (shared_top + api_review + shared_tail).replace('<script src="/workbench_files.js"></script>', '')
    api_review_html = api_review_html.replace('资料完整性与对应核对', 'API 纳排复核', 2).replace(
        '核对原表、正文与附件的对应关系和完整性', '冻结已核对的资料，预览计划并运行 API 纳排复核', 1)

    class Handler(BaseHTTPRequestHandler):
        def context(self, path):
            pid = LEGACY_ID
            if path.startswith('/api/projects/'):
                parts = path.split('/', 4)
                pid = parts[3]
                path = '/api/'+(parts[4] if len(parts) == 5 and parts[4] else 'project-info')
            ws = registry.workspace(pid)
            with registry.lock:
                if pid not in viewers:
                    viewers[pid] = FileAccess(ws)
            return ws, viewers[pid], path, pid

        def log_message(self, *args):
            pass

        def send(self, value, code=200, kind='application/json; charset=utf-8', headers=None):
            if isinstance(value, (dict,list)):
                from .money import financial_view
                from .common import display_paths
                value=display_paths(financial_view(value,'CNY'))
            raw = value if isinstance(value, bytes) else value.encode('utf-8') if isinstance(value, str) else json.dumps(value, ensure_ascii=False).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            for key,value in (headers or {}).items():
                self.send_header(key,value)
            self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' blob:; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers(); self.wfile.write(raw)

        def valid_host(self):
            return self.headers.get('Host') == f'127.0.0.1:{self.server.server_port}'

        def do_GET(self):
            if not self.valid_host():
                return self.send({'error': '仅允许本机地址访问'}, 403)
            p = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(p.query)
            try:
                workspace, file_access, route, pid = self.context(p.path)
                p = p._replace(path=route)
                console_assets = {'/console_theme.css': 'text/css; charset=utf-8',
                                  '/console_nav.js': 'text/javascript; charset=utf-8',
                                  '/final_review.css': 'text/css; charset=utf-8',
                                  '/final_review.js': 'text/javascript; charset=utf-8',
                                  '/project_rules.js': 'text/javascript; charset=utf-8'}
                if p.path in console_assets:
                    return self.send(Path(__file__).with_name(p.path[1:]).read_text('utf-8'), kind=console_assets[p.path])
                if p.path in ('/projects','/intake.js','/intake.css','/supplements','/supplementary.js','/supplementary.css'):
                    assets={'/projects':('intake.html','text/html; charset=utf-8'),
                            '/intake.js':('intake.js','text/javascript; charset=utf-8'),
                            '/intake.css':('intake.css','text/css; charset=utf-8'),
                            '/supplements':('supplements.html','text/html; charset=utf-8'),
                            '/supplementary.js':('supplementary.js','text/javascript; charset=utf-8'),
                            '/supplementary.css':('supplementary.css','text/css; charset=utf-8')}
                    name,kind=assets[p.path]
                    return self.send(Path(__file__).with_name(name).read_text('utf-8').replace('__TOKEN__',token),kind=kind)
                if p.path == '/api/projects':
                    from .project_rules import public_templates
                    return self.send({'projects':registry.list(),'templates':public_templates(registry.runtime)})
                if p.path == '/api/project-rules':
                    from .project_rules import state
                    return self.send(state(registry, pid))
                if p.path == '/final-review':
                    return self.send(Path(__file__).with_name('final_review.html').read_text('utf-8').replace('__TOKEN__',token), kind='text/html; charset=utf-8')
                if get_project_route(self.send, p.path, query, workspace, pid, acquisition,
                                     supplementary, self.server.server_port):
                    return
                if p.path == '/zotero-intake-bridge.xpi':
                    package = bridge_package(registry.runtime)
                    return self.send(package.read_bytes(),kind='application/x-xpinstall')
                if p.path == '/api/project-info':
                    return self.send(registry.info(pid))
                if p.path == '/api/intake':
                    return self.send(IntakeService(workspace).records())
                if p.path == '/api/queue':
                    qp=workspace.project/'acquisition/queue.json'
                    return self.send(read(qp) if qp.exists() else {'tasks':[]})
                if p.path == '/api/server-status':
                    active=[{'project_id':key,'status':ws.job['status']} for key,ws in registry.workspaces.items()
                            if ws.busy or getattr(ws,'queued',False)]
                    active += [{'project_id':key,'status':'acquiring'} for key,running in acquisition.active.items() if running]
                    active += [{'project_id':key,'status':'supplementary'} for key,running in supplementary.active.items() if running]
                    active += [{'project_id':key,'status':'attachment_classification'} for key,running in supplementary.classifying.items() if running]
                    active += [{'project_id':key,'status':'existing_attachment_review'} for key,running in supplementary.content_review.active.items() if running]
                    return self.send({'status':'running' if active else 'idle','active_projects':active})
                if p.path == '/':
                    if query.get('review') == ['1']:
                        return self.send('', 302, 'text/html; charset=utf-8', {'Location': '/api-review?' + p.query})
                    return self.send(preparation_html, kind='text/html; charset=utf-8')
                if p.path == '/api-review':
                    return self.send(api_review_html, kind='text/html; charset=utf-8')
                if p.path == '/health':
                    return self.send({'application': 'screening-local-workbench', 'version': VERSION})
                if p.path == '/workbench_review.js':
                    return self.send(Path(__file__).with_name('workbench_review.js').read_text('utf-8'), kind='text/javascript; charset=utf-8')
                if p.path == '/workbench_files.js':
                    return self.send(Path(__file__).with_name('workbench_files.js').read_text('utf-8'), kind='text/javascript; charset=utf-8')
                if p.path == '/workbench_prepare.css':
                    return self.send(Path(__file__).with_name('workbench_prepare.css').read_text('utf-8'), kind='text/css; charset=utf-8')
                if p.path == '/api/files/page':
                    return self.send(file_access.page(query.get('file_id', [''])[0],
                        query.get('page', ['1'])[0], query.get('zoom', ['1'])[0]), kind='image/png')
                if p.path == '/api/rules':
                    from .workbench_review import catalog
                    return self.send(catalog(workspace))
                if p.path == '/api/preview':
                    records = workspace.preview(query.get('numbers', [''])[0])
                    if query.get('attachment_status') == ['1']:
                        for record in records:
                            materials = record['materials']
                            materials['supplementary_summary'] = supplementary.preparation_summary(
                                workspace, record['source_id'], materials['files'])
                    return self.send({'records': records})
                if p.path == '/api/status':
                    return self.send({**workspace.job, 'results': [workspace.present_result(r) for r in workspace.job.get('results', [])]})
                if p.path == '/api/result':
                    return self.send(workspace.current(query.get('sid', [''])[0]))
                if p.path == '/api/summary':
                    from .billing_review import snapshot as billing_snapshot
                    return self.send({**workspace.progress_counts(), **workspace.progress_details(),'project_id':pid,
                                      'records': len(workspace.records), 'busy': workspace.busy,
                                      'legacy_responses': len(workspace.legacy), 'credentials_loaded': False,
                                      'price': workspace.price(),'billing':billing_snapshot(workspace)})
                return self.send({'error': '路径不存在'}, 404)
            except (ValueError, FileNotFoundError) as e:
                return self.send({'error': str(e)[:500] if p.path in ('/api/files/page','/api/acquisition/missing-pdfs.xlsx') else '编号或资料状态无效，请核对输入及文件是否仍在原位置。'}, 400)
            except Exception:
                if p.path in ('/api/project-rules','/api/rules'):
                    import traceback
                    with (workspace.root/'rule_read_errors.log').open('a',encoding='utf-8') as output:
                        output.write(p.path+'\n'+traceback.format_exc()+'\n')
                return self.send({'error': '读取失败，请核对本地资料。'}, 500)

        def do_POST(self):
            origin = f'http://127.0.0.1:{self.server.server_port}'
            if not self.valid_host() or self.headers.get('Origin') != origin or not secrets.compare_digest(self.headers.get('X-Workbench-Token', ''), token):
                return self.send({'error': '本机界面校验失败，请重新打开工作台'}, 403)
            try:
                length = int(self.headers.get('Content-Length', '0'))
                parsed_upload=urllib.parse.urlsplit(self.path)
                if self.headers.get('Content-Type','').split(';')[0]=='application/octet-stream':
                    from .supplementary import MAX_FILE
                    workspace,file_access,path,pid=self.context(parsed_upload.path)
                    if path not in ('/api/supplementary/upload','/api/upload'):raise ValueError('此接口不接受文件上传')
                    if not 0<length<=MAX_FILE:raise ValueError('单个附件最多500MB，文件不能为空')
                    if workspace.busy or getattr(workspace,'queued',False):raise ValueError('任务正在运行，请结束后再上传附件')
                    params=urllib.parse.parse_qs(parsed_upload.query)
                    if path=='/api/upload' and params.get('source_id',[''])[0] not in workspace.records:
                        raise ValueError('文献记录不存在，请重新选择文献')
                    content=self.rfile.read(length)
                    if len(content)!=length:raise ValueError('文件上传不完整，请重新选择上传')
                    if path=='/api/upload':
                        from .workbench_files import store_preparation_upload
                        return self.send(store_preparation_upload(workspace,params.get('name',[''])[0],
                            content,params['source_id'][0]))
                    return self.send(supplementary.upload(pid,params.get('source_id',[''])[0],
                        params.get('item_id',[''])[0],params.get('name',[''])[0],content))
                if not 0 < length <= 56*1024*1024:
                    raise ValueError('请求大小无效，请通过文件上传入口提交大文件')
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('请求无效')
                path = urllib.parse.urlsplit(self.path).path
                workspace, file_access, path, pid = self.context(path)
                if path == '/api/projects':
                    return self.send(registry.create(data.get('name'),data.get('rules_template')))
                if path == '/api/bridge-pair':
                    return self.send(acquisition.pair(data.get('token')))
                if workspace.busy and path not in ('/api/start', '/api/files/prepare', '/api/files/open'):
                    raise ValueError('任务正在运行，请结束后再修改资料或计划')

                if post_project_route(self.send, path, data, workspace, pid, acquisition, supplementary):
                    return
                if path == '/api/rename':
                    result=registry.rename(pid,data.get('name'))
                elif path == '/api/project-rules/preview':
                    from .project_rules import preview
                    result=preview(registry,pid,data.get('template_id'))
                elif path == '/api/project-rules/change':
                    from .project_rules import change
                    result=change(registry,pid,data.get('template_id'),data.get('preview_token'),data.get('confirmed'))
                elif path == '/api/delete':
                    result=registry.delete(pid,data.get('confirmation'))
                    with registry.lock:
                        viewers.pop(pid,None)
                elif path == '/api/import-preview':
                    blob=base64.b64decode(data['content'],validate=True) if 'content' in data else str(data.get('text','')).encode('utf-8')
                    result=registry.preview_import(pid,data.get('name','dois.txt'),blob,
                        sheet=data.get('sheet'),columns=data.get('columns'),header_row=data.get('header_row'))
                elif path == '/api/import-commit':
                    result=registry.commit_import(pid,data.get('preview_id'))
                elif path == '/api/receive':
                    result=IntakeService(workspace).receive(data.get('name','document.pdf'),
                        base64.b64decode(data['content'],validate=True),data.get('source_id'))
                elif path == '/api/assign':
                    result=IntakeService(workspace).assign(data.get('file_id'),data.get('source_id'))
                elif path == '/api/unmatched/remove':
                    result=IntakeService(workspace).remove_unmatched(data.get('file_id'))
                elif path == '/api/recheck':
                    result=IntakeService(workspace).recheck(data.get('source_id'))
                elif path == '/api/scan-inbox':
                    result=IntakeService(workspace).scan_inbox()
                elif path == '/api/metadata':
                    result=registry.update_record(pid,data.get('source_id'),data.get('values'))
                elif path == '/api/manual-review':
                    if pid == LEGACY_ID:raise ValueError('请使用原工作台的人工审核入口')
                    result=workspace.open_manual_review(data.get('source_id'))
                elif path == '/api/files/prepare':
                    result = file_access.prepare(data['source_id'], data['path'])
                elif path == '/api/files/open':
                    result = file_access.open(data['file_id'], data.get('target'))
                elif path == '/api/identity/check':
                    from .workbench_identity import check_identity
                    checked_path,_ = file_access.resolve(data['source_id'],data['path'])
                    result = check_identity(workspace,data['source_id'],checked_path)
                elif path == '/api/billing/quarantine':
                    from .billing_review import quarantine
                    result=quarantine(workspace,data.get('request_id'),data.get('confirmed'))
                elif path == '/api/billing/authorize-retry':
                    from .billing_review import authorize_retry
                    result=authorize_retry(workspace,data.get('request_id'),data.get('confirmed'))
                elif path == '/api/billing/reconcile':
                    from .billing_review import reconcile
                    if 'actual_cny' not in data:raise ValueError('费用登记已改为人民币，请刷新页面后填写人民币金额')
                    result=reconcile(workspace,data.get('request_id'),data.get('actual_cny'),data.get('confirmed'))
                elif path == '/api/register':
                    sid = data['source_id']
                    result = supplementary.save_preparation_materials(pid, sid, data['files'],
                        data.get('attachment_status'), data.get('notes'), removed_files=data.get('removed_files'))
                elif path == '/api/manual-assessment':
                    result = workspace.manual_assessment(data['source_id'])
                elif path == '/api/review':
                    result = workspace.save_review(data)
                elif path == '/api/upload':
                    from .workbench_files import store_preparation_upload
                    result = store_preparation_upload(workspace,str(data.get('name','')),
                        base64.b64decode(data['content'],validate=True),data.get('source_id',''))
                elif path == '/api/freeze':
                    result = workspace.freeze(data['numbers'])
                elif path == '/api/plan':
                    result = workspace.build_plan(data['collection_id'], data.get('force') is True)
                elif path == '/api/replay':
                    with workspace.lock:
                        if workspace.busy:
                            raise ValueError('任务运行中')
                        result = workspace.offline_replay(data['collection_id'])
                        result['results'] = [workspace.present_result(r) for r in result['results']]
                elif path == '/api/start':
                    with registry.execution_lock, workspace.lock:
                        if acquisition.active.get(pid):raise ValueError('本项目资料获取运行中，请先暂停并等待当前请求结束')
                        if supplementary.active.get(pid):raise ValueError('本项目补充材料核查运行中，请等待当前任务结束')
                        if any(ws is not workspace and (ws.busy or getattr(ws,'queued',False)) for ws in registry.workspaces.values()):
                            raise ValueError('其他项目正在初筛，请等待完成后再启动')
                        if workspace.busy or getattr(workspace, 'queued', False):
                            raise ValueError('已有任务运行中，并发固定为1')
                        # Validate before dispatch so missing authorization/budget errors
                        # are visible without creating a job or touching credentials.
                        plan = workspace.plans.get(data.get('plan_id'))
                        if not plan:
                            raise ValueError('请先生成运行计划')
                        from .cost_control import validate_batch_budget
                        validate_batch_budget(data.get('budget_cny',data.get('budget_usd', '0')), plan)
                        if plan['max_requests'] and data.get('authorize') is not True:
                            raise ValueError('请在预览计划后点击“按计划开始初筛”授权本批调用')
                        if plan['max_requests']:
                            from .billing_review import ensure_ready
                            ensure_ready(workspace)
                        queued_collection = workspace.collection(plan['collection_id'])
                        workspace.queued = True
                        workspace.job = {'status': 'queued', 'results': []}

                        def run():
                            try:
                                if transport_factory is None:
                                    from .workbench_worker import launch_worker
                                    launch_worker(registry,workspace,plan,data.get('budget_cny',data.get('budget_usd')),
                                                  data.get('authorize') is True)
                                else:
                                    workspace.execute(data['plan_id'], data.get('budget_cny',data.get('budget_usd')), data.get('authorize') is True,
                                                      transport_factory=transport_factory)
                            except Exception as error:
                                from .billing_review import BillingPendingError
                                results=[current for item in queued_collection['records']
                                         if (current:=workspace.current(item['record']['source_id']))]
                                workspace.job = {'status': 'stopped', 'results': results, 'api_calls': 0,
                                    'completed':0,'total':len(queued_collection['records']),
                                    'error':str(error) if isinstance(error,BillingPendingError) else
                                    '启动校验未通过，本批未发送，已有结果保留。请重新预览计划并核对价格、费用上限及资料状态。'}
                            finally:
                                # The independent worker monitor owns this flag until exit.
                                if not workspace.busy:workspace.queued = False
                        threading.Thread(target=run, daemon=True).start()
                    result = {'status': 'queued'}
                else:
                    return self.send({'error': '路径不存在'}, 404)
                return self.send(result)
            except (ValueError, KeyError, FileNotFoundError) as e:
                # These errors are local input validation only. Never expose SDK errors.
                return self.send({'error': str(e)[:500]}, 400)
            except Exception:
                return self.send({'error': '本地操作失败，请核对输入、资料及缓存。'}, 500)

    server = WorkbenchHTTPServer(('127.0.0.1', port), Handler)
    server.registry = registry
    server.acquisition = acquisition
    return server


def main():
    p = argparse.ArgumentParser(description='本地初筛工作台：准备资料与判断独立；默认不调用API')
    p.add_argument('--project', type=Path, default=PROJECT)
    p.add_argument('--port', type=int, default=8765)
    p.add_argument('--open', action='store_true')
    a = p.parse_args()
    url = f'http://127.0.0.1:{a.port}/'
    # Double-clicking again opens the existing instance without another server.
    try:
        import urllib.request
        with urllib.request.urlopen(url+'health', timeout=1) as r:
            if json.load(r).get('application') == 'screening-local-workbench':
                if a.open:
                    webbrowser.open(url)
                return
    except Exception:
        pass
    ws = Workspace(a.project)
    server = make_server(ws, a.port)
    from .workbench_worker import attach_workers
    attach_workers(server.registry)
    # Binding succeeded and the previous server is gone. Recover its saved
    # approvals without resending a request or treating unknown fees as zero.
    from .workbench_recovery import recover_interrupted_batches
    recover_interrupted_batches(server.registry)
    write(ws.root/'server.json', {'url': url, 'version': VERSION}, immutable=False)
    if a.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
