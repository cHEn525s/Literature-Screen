"""Recover interrupted workbench approvals only after a new server owns its port."""
from .common import read,write,now


def recover_interrupted_batches(registry,project_id=None):
    from .state_store import StateStore
    recovered=[]
    for info in registry.list():
        if project_id is not None and info['project_id']!=project_id:continue
        project=registry.legacy.project if info['project_id']=='legacy' else registry.path(info['project_id'])
        from .workbench_worker import live_worker
        if live_worker(project):continue
        if not (project/'data/state.sqlite3').is_file():
            continue
        root=project/'data/local_workbench'
        store=StateStore(project/'data/state.sqlite3')
        try:
            for row in store.db.execute("SELECT id FROM runs WHERE status='active' ORDER BY created").fetchall():
                run_id=row['id']
                approval=root/'approvals'/(run_id+'.json')
                if not approval.is_file():
                    continue  # A separate CLI/attachment approval has its own recovery owner.
                plan=read(approval)['plan']
                request_rows=[dict(r) for r in store.db.execute('SELECT * FROM requests WHERE run_id=? ORDER BY created',(run_id,))]
                interrupted=[r for r in request_rows if r['status']=='running']
                recovery={'run_id':run_id,'recovered_at':now(),'previous_requests':interrupted,
                          'reason':'workbench_process_interrupted','new_requests':0,
                          'fee_status':'unknown_for_inflight_requests','results_preserved':True}
                # Save original request state before changing only its technical status.
                receipt=root/'recoveries'/(run_id+'.json')
                if not receipt.exists():write(receipt,recovery)
                with store.tx():
                    store.db.execute("UPDATE requests SET status='interrupted_unknown',error='workbench_process_interrupted' WHERE run_id=? AND status='running'",(run_id,))
                    store.db.execute("UPDATE runs SET status='needs_review' WHERE id=? AND status='active'",(run_id,))
                results=[]
                for item in plan['items']:
                    path=root/'current'/(item['source_id']+'.json')
                    if path.is_file():
                        current=read(path)
                        if current.get('run_id')==run_id:results.append(current)
                sent={r['source_id'] for r in request_rows}
                not_sent=[{'source_id':r['source_id'],'number':r['number'],
                           'reason':'工作台进程中断，本篇尚未发送，已有资料与结果保留。',
                           'current_preserved':(root/'current'/(r['source_id']+'.json')).is_file()}
                          for r in plan['items'] if r['source_id'] not in sent and r['action']=='send_body']
                pending_numbers=[str(r['number']) for r in plan['items'] if r['source_id'] in
                                 {q['source_id'] for q in interrupted}]
                notice=('编号 '+'、'.join(pending_numbers)+' 的请求已发出但本地未保存到响应，费用待核；'
                        '请到“启动与费用”核对并隔离，勿直接重发。') if pending_numbers else ''
                job={'status':'stopped','completed':len(results),'total':len(plan['items']),
                     'api_calls':len(request_rows),'results':results,'not_sent_items':not_sent,
                     'current_number':pending_numbers[0] if pending_numbers else None,
                     'error':'工作台上次意外退出，本批已停止；已保存结果保留。'+notice,
                     'usage':store.usage(run_id),'recovered':True,'recovered_at':recovery['recovered_at']}
                write(root/'batches'/(plan['plan_id']+'.json'),job,immutable=False)
                ws=registry.workspace(info['project_id'])
                ws.job=job
                recovered.append({'project_id':info['project_id'],'run_id':run_id,
                                  'saved_results':len(results),'interrupted_requests':len(interrupted),
                                  'not_sent':len(not_sent)})
        finally:
            store.close()
    return recovered
