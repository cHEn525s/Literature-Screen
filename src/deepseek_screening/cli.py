import argparse
import json
from pathlib import Path
from .common import recorded_path, PROJECT,read,write,owned,sha,digest,now

def parser():
    p=argparse.ArgumentParser(description='DeepSeek 证据初筛；默认离线，真实调用须单独授权；不作正式纳排')
    p.add_argument('--project',type=Path,default=PROJECT,help='系统根目录（测试可用独立临时目录）')
    sub=p.add_subparsers(dest='command')
    x=sub.add_parser('match-index',help='只读原始Excel，按表头建立来源记录号基准')
    x.add_argument('--workbook',type=Path,required=True);x.add_argument('--sheet')
    x.add_argument('--output',default='data/body_matching/workbook_index.json')
    x=sub.add_parser('match-pdfs',help='离线核对任意输入PDF与原Excel，并检查正文类型/版本/完整性')
    x.add_argument('--index',type=Path,required=True);x.add_argument('--pdf',type=Path,nargs='*')
    x.add_argument('--pdf-dir',type=Path,nargs='*');x.add_argument('--inventory',type=Path)
    x.add_argument('--ids',nargs='*');x.add_argument('--all-inventory-files',action='store_true')
    x.add_argument('--output',required=True,help='项目内新的输出目录，不覆盖已有批次')
    x=sub.add_parser('body-select',help='从核对/人工确认清单选择具体记录，不改变正文状态')
    x.add_argument('--manifest',type=Path,required=True);x.add_argument('--ids',nargs='+',required=True)
    x.add_argument('--output',required=True)
    x=sub.add_parser('inventory',help='只读盘点 A/B；无网络')
    x.add_argument('--a',type=Path,required=True); x.add_argument('--b',type=Path,required=True)
    x.add_argument('--candidate-ledger',type=Path); x.add_argument('--output',default='data/inventory_snapshots/inventory.json')
    x=sub.add_parser('prepare',help='生成未确认正文清单；不任意选正文')
    x.add_argument('--inventory',type=Path,required=True); x.add_argument('--ids',nargs='*')
    x.add_argument('--output',default='data/body_manifests/draft.json')
    x=sub.add_parser('confirm',help='独立回查正文后记录确认；不作纳排')
    x.add_argument('--manifest',type=Path,required=True); x.add_argument('--source-id',required=True)
    x.add_argument('--body',type=Path,required=True); x.add_argument('--sha256',required=True)
    x.add_argument('--reviewer',required=True); x.add_argument('--identity-evidence',required=True)
    x.add_argument('--version',required=True); x.add_argument('--pages',type=int,required=True)
    x.add_argument('--complete',action='store_true'); x.add_argument('--output',required=True)
    x=sub.add_parser('extract',help='本地逐页提取；可技术验证 C 缓存')
    x.add_argument('--manifest',type=Path,required=True); x.add_argument('--c-cache-root',type=Path)
    x=sub.add_parser('render',help='本地渲染物理页')
    x.add_argument('--body',type=Path,required=True); x.add_argument('--page',type=int,required=True)
    x.add_argument('--output',required=True)
    x=sub.add_parser('dry-run',help='离线预算/正文/版本检查；不读取Key、不联网')
    x.add_argument('--manifest',type=Path,required=True); x.add_argument('--max-records',type=int,default=3)
    x.add_argument('--max-requests',type=int,default=9); x.add_argument('--budget-cny','--budget-usd',dest='budget_cny',type=float,default=5,help='人民币预算上限；旧参数名仅兼容')
    x.add_argument('--output',default='data/requests/proposed_plan.json')
    x=sub.add_parser('check-api',help='默认仅Key配置状态；--online才查询模型列表，不做推理探测')
    x.add_argument('--online',action='store_true'); x.add_argument('--manifest',type=Path)
    x.add_argument('--plan',type=Path); x.add_argument('--approval',type=Path)
    for name in ['run','resume']:
        x=sub.add_parser(name,help='真实付费命令；必须批准具体manifest和限制')
        x.add_argument('--manifest',type=Path,required=True); x.add_argument('--plan',type=Path,required=True)
        x.add_argument('--approval',type=Path,required=True)
        if name=='resume':
            x.add_argument('--run-id',required=True); x.add_argument('--retry-failed',action='store_true')
    x=sub.add_parser('usage',help='只读本地请求与费用账本')
    x.add_argument('--run-id')
    for name in ['export','review-queue']:
        x=sub.add_parser(name,help='从同源JSON生成导出或唯一风险队列')
        x.add_argument('--reports',type=Path,nargs='+',required=True); x.add_argument('--output',required=True)
        if name=='review-queue':
            x.add_argument('--seed',type=int,default=None); x.add_argument('--rate',type=float,default=None)
            x.add_argument('--non-pilot',action='store_true')
    x=sub.add_parser('review-pack',help='离线生成同源完整审阅包；不修改历史结果')
    x.add_argument('--reports',type=Path,nargs='+',required=True)
    x.add_argument('--annotations',type=Path);x.add_argument('--output',required=True)
    x=sub.add_parser('review-tasks',help='离线投影独立复核任务和事件；不接触费用数据库')
    x.add_argument('--reports',type=Path,nargs='+',required=True)
    x.add_argument('--events',type=Path);x.add_argument('--output',required=True)
    x=sub.add_parser('attachment-audit',help='仅用显式缓存核查附件存在性与证据线索；不取件、不分类本体')
    x.add_argument('--workbook',type=Path,required=True);x.add_argument('--sheet')
    x.add_argument('--metadata-cache',type=Path);x.add_argument('--metadata-as-of',default='')
    x.add_argument('--b-states',type=Path,nargs='*',default=[])
    x.add_argument('--reports',type=Path,nargs='*',default=[])
    x.add_argument('--manifest',type=Path);x.add_argument('--run-summary',type=Path)
    x.add_argument('--cache-root',type=Path);x.add_argument('--output',required=True)
    x=sub.add_parser('export-excel',help='将离线附件核查与有效初筛结果导出三表新Excel；原列保持原值')
    x.add_argument('--audit',type=Path,required=True);x.add_argument('--output',required=True)
    x=sub.add_parser('workflow',help='通过现有本机服务保存结果或执行交付对账，不直接改台账')
    x.add_argument('--project-id',required=True)
    x.add_argument('--action',required=True,choices=['final-save','attachment-review','attachment-adjust','attachment-obtainability','delivery-check','delivery-freeze','delivery-submitted'])
    x.add_argument('--input',type=Path,required=True,help='请求JSON；保存决定须含当前revision/version_token')
    x.add_argument('--output',help='指定系统内回执路径；默认归入当前批次 receipts/workflow')
    return p

def dispatch(a):
    project=a.project.resolve()
    if a.command=='workflow':
        import urllib.request,re
        from .common import safe_id
        from .project_registry import project_path
        import uuid
        if a.output:
            receipt = owned(project, a.output)
        else:
            batch = project if a.project_id == 'legacy' else project_path(project, a.project_id)
            if not batch.is_dir():
                raise ValueError('找不到当前批次的回执目录')
            receipt = batch/'receipts/workflow'/(a.action+'_'+uuid.uuid4().hex+'.json')
        host='http://127.0.0.1:8765'
        with urllib.request.urlopen(host+'/',timeout=30) as response:page=response.read().decode('utf-8')
        token=re.search(r"const token='([^']+)'",page)
        if token is None:raise ValueError('未找到本机工作台校验令牌')
        routes={'final-save':'final-decision','attachment-review':'supplementary/review',
                'attachment-adjust':'supplementary/adjust','attachment-obtainability':'supplementary/obtainability',
                'delivery-check':'delivery/check','delivery-freeze':'delivery/freeze','delivery-submitted':'delivery/submitted'}
        data=read(a.input)
        request=urllib.request.Request(host+'/api/projects/'+safe_id(a.project_id)+'/'+routes[a.action],
            data=json.dumps(data,ensure_ascii=False).encode('utf-8'),
            headers={'Content-Type':'application/json','Origin':host,'X-Workbench-Token':token[1]})
        with urllib.request.urlopen(request,timeout=600) as response:result=json.load(response)
        write(receipt,result,immutable=not a.output)
        return {'action':a.action,'output':a.output or str(receipt),'ok':result.get('ok',True)}
    if a.command=='match-index':
        from .workbook_index import read_workbook
        index=read_workbook(a.workbook,a.sheet);write(owned(project,a.output),index)
        return index['summary']|{'output':a.output,'network_calls':0,'workbook_modified':False}
    if a.command=='match-pdfs':
        from .body_matching import reconcile,make_manifest,matching_markdown
        from .pdf_identity import config
        paths=list(a.pdf or [])
        for directory in a.pdf_dir or []:
            root=directory.resolve()
            if not root.is_dir():raise ValueError('PDF input directory missing')
            paths += [p for p in root.rglob('*') if p.is_file() and p.suffix.casefold()=='.pdf' and p.resolve().is_relative_to(root)]
        inv=read(a.inventory) if a.inventory else None
        if inv and not paths:
            if not a.ids and not a.all_inventory_files:
                raise ValueError('select --ids or explicitly --all-inventory-files; no implicit whole-library PDF scan')
            if a.ids and not set(a.ids)<={r['source_id'] for r in inv['records']}:raise ValueError('unknown inventory source_id')
            paths=[recorded_path(f['path']) for r in inv['records'] if not a.ids or r['source_id'] in a.ids for f in r['current_A_files']]
        result=reconcile(read(a.index),paths,inv,config(project))
        dest=owned(project,a.output);dest.mkdir(parents=True,exist_ok=False)
        receipt=write(dest/'matching_result.json',result)
        selected=a.ids if a.ids is not None else [r['source_id'] for r in result['records'] if r['status']!='missing']
        write(dest/'body_manifest.json',make_manifest(result,receipt,selected))
        ready=[r['source_id'] for r in result['records'] if r['status']=='ready' and r['source_id'] in selected]
        write(dest/'ready_manifest.json',make_manifest(result,receipt,ready))
        (dest/'matching_report.md').write_text(matching_markdown(result),'utf-8')
        return result['summary']|{'output':str(dest),'network_calls':0}
    if a.command=='body-select':
        m=read(a.manifest);known={r['source_id'] for r in m['records']}
        if not set(a.ids)<=known:raise ValueError('unknown source_id')
        m['records']=[r for r in m['records'] if r['source_id'] in a.ids]
        write(owned(project,a.output),m)
        return {'records':len(m['records']),'ready':sum(r['status']=='ready' for r in m['records'])}
    if a.command=='inventory':
        from .inventory_adapter import inventory
        inv=inventory(a.a,a.b,a.candidate_ledger); write(owned(project,a.output),inv)
        return inv['summary']
    if a.command=='prepare':
        from .body_manifest import prepare
        m=prepare(read(a.inventory),a.ids); write(owned(project,a.output),m)
        return {'records':len(m['records']),'ready':0,'output':a.output}
    if a.command=='confirm':
        from .body_manifest import confirm
        from .pdf_identity import config
        m=read(a.manifest); found=False
        for n,r in enumerate(m['records']):
            if r['source_id']==a.source_id:
                m['records'][n]=confirm(r,a.body,a.sha256,a.reviewer,a.identity_evidence,a.version,a.complete,a.pages,config(project)); found=True
        if not found: raise ValueError('unknown source_id')
        write(owned(project,a.output),m); return {'source_id':a.source_id,'status':'ready','output':a.output}
    if a.command=='extract':
        from .pdf_extractor import extract,extractor_config,locate_c_cache
        from .body_manifest import validate_manifest
        from .pdf_identity import config
        m=read(a.manifest); validate_manifest(m,config(project)); results=[]
        for r in m['records']:
            b=r['selected_body']; cc=None
            if a.c_cache_root:
                cc=locate_c_cache(a.c_cache_root,b['sha256'])
            c=extract(recorded_path(b['path']),b['sha256'],project/'data/extraction_cache',cc)
            results.append({'source_id':r['source_id'],'pages':c['page_count'],'blocked':c['blocked'],'origin':c['origin']})
        return results
    if a.command=='render':
        from .pdf_extractor import render_page
        dest=owned(project,a.output); dest.parent.mkdir(parents=True,exist_ok=True)
        if dest.exists(): raise ValueError('render destination exists')
        render_page(a.body,a.page,dest); return {'output':str(dest),'sha256':sha(dest)}
    if a.command=='dry-run':
        from .screening_runner import dry_run
        plan=dry_run(project,read(a.manifest),{'max_records':a.max_records,'max_requests':a.max_requests,'budget_usd':a.budget_cny})
        write(owned(project,a.output),plan)
        # Draft is deliberately not an authorization.
        write(owned(project,a.output+'.approval.example.json'),{'approved':False,'approved_by':'','approved_at':'',
            'third_party_transmission_authorized':False,'model_list_authorized':False,'plan_sha256':plan['plan_sha256']})
        return {'plan_sha256':plan['plan_sha256'],'records':len(plan['records']),
                'currency':'CNY','worst_case_cny':plan['worst_case_micro_usd']/1e6,'actual_api_calls':0,'output':a.output}
    if a.command=='check-api':
        from .deepseek_client import key_status,DeepSeekClient
        if not a.online: return {'key':key_status(project),'network_calls':0,'inference_calls':0}
        if not all([a.manifest,a.plan,a.approval]): raise ValueError('online check requires manifest, plan and approval')
        from .screening_runner import dry_run,approval_check
        plan=read(a.plan); current=dry_run(project,read(a.manifest),plan['limits'])
        approval_check(read(a.approval),current,diagnostic=True)
        if plan['plan_sha256']!=current['plan_sha256']: raise ValueError('stale plan')
        c=DeepSeekClient(project,plan['config'])
        try: return c.models()
        finally: c.close()
    if a.command in ['run','resume']:
        from .screening_runner import execute,dry_run,approval_check
        from .deepseek_client import DeepSeekClient
        m=read(a.manifest); plan=read(a.plan); approval=read(a.approval)
        current=dry_run(project,m,plan['limits']); approval_check(approval,current)
        c=DeepSeekClient(project,plan['config'])
        try: return execute(project,m,plan,c,approval,getattr(a,'run_id',None),getattr(a,'retry_failed',False))
        finally: c.close()
    if a.command=='usage':
        from .state_store import StateStore
        s=StateStore(project/'data/state.sqlite3')
        try: return s.usage(a.run_id)
        finally:s.close()
    if a.command=='export':
        from .report_generator import export_reports
        export_reports([read(p) for p in a.reports],owned(project,a.output)); return {'exported':len(a.reports)}
    if a.command=='review-pack':
        from .report_generator import export_reports
        return export_reports([read(p) for p in a.reports],owned(project,a.output),read(a.annotations) if a.annotations else None)
    if a.command=='review-tasks':
        from .review_tasks import build_tasks
        result=build_tasks([read(p) for p in a.reports],read(a.events) if a.events else None)
        write(owned(project,a.output),result)
        return {'tasks':len(result['tasks']),'events':len(result['events']),'network_calls':0,'database_modified':False}
    if a.command=='attachment-audit':
        from .attachment_audit import build_audit,save_audit
        audit=build_audit(a.workbook,sheet=a.sheet,metadata_cache=a.metadata_cache,
            metadata_as_of=a.metadata_as_of,b_states=a.b_states,reports=a.reports,
            manifest=a.manifest,run_summary=a.run_summary,cache_root=a.cache_root or project/'data/extraction_cache')
        return save_audit(audit,owned(project,a.output))
    if a.command=='export-excel':
        from .screening_workbook import export_excel
        return export_excel(a.audit,owned(project,a.output))
    if a.command=='review-queue':
        from .review_queue import queues
        from .risk_config import load_risk_config
        q=queues([read(p) for p in a.reports],a.seed,a.rate,not a.non_pilot,load_risk_config(project))
        write(owned(project,a.output),q); return {k:len(v) for k,v in q['queues'].items()}

def main(argv=None):
    p=parser(); a=p.parse_args(argv)
    if not a.command: p.print_help(); return 0
    try:
        result=dispatch(a)
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 1 if isinstance(result,dict) and result.get('status') in ('needs_review','interrupted') else 0
    except (ValueError,FileNotFoundError,FileExistsError) as e:
        print(json.dumps({'error':str(e),'status':'blocked'},ensure_ascii=False)); return 2
    except Exception:
        # Never print SDK exceptions or environment/headers. Raw diagnostic dumps can contain credentials.
        print('{"error":"operation_failed_no_secret_details","status":"blocked"}'); return 2
