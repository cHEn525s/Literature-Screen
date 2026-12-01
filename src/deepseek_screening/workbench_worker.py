"""A paid batch survives loss of the HTTP process; never restart a paid worker."""
import copy
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

from .common import read,write,now,PROJECT
from .process_identity import process_identity,process_alive


def control_path(workspace):
    return workspace.root/'worker.json'


def live_worker(project):
    path=Path(project)/'data/local_workbench/worker.json'
    if not path.is_file():return None
    state=read(path)
    if process_alive(state.get('pid',0),state.get('process_identity')):return state
    return None


def _sync(workspace,state):
    progress=Path(state['task_path']).with_name('progress.json')
    if progress.is_file():
        job=read(progress)
        with workspace.lock:workspace.job=job


def _monitor(registry,workspace,state,process=None):
    try:
        while process_alive(state['pid'],state['process_identity']):
            try:_sync(workspace,state)
            except (OSError,ValueError):pass  # A transient reader error must not release the busy guard.
            time.sleep(.3)
        if process is not None:process.wait()
        _sync(workspace,state)
        # Native worker failure is never treated as a free or retryable call.
        from .workbench_recovery import recover_interrupted_batches
        recovered=recover_interrupted_batches(registry,project_id=workspace.project_id)
        if not recovered and workspace.job.get('status') in ('queued','running'):
            workspace.job={**workspace.job,'status':'stopped',
                'error':'独立批处理进程已退出，已有结果保留；请核对费用并重新预览。系统没有自动重发。'}
            write(workspace.root/'batches'/(state['plan_id']+'.json'),workspace.job,immutable=False)
    finally:
        with workspace.lock:
            workspace.busy=False
            workspace.queued=False


def attach_workers(registry):
    """Run before abandoned-run recovery so a surviving worker retains its ledger."""
    attached=[]
    for info in registry.list():
        project=registry.legacy.project if info['project_id']=='legacy' else registry.path(info['project_id'])
        state=live_worker(project)
        if not state:continue
        workspace=registry.workspace(info['project_id'])
        with workspace.lock:
            workspace.busy=True
            workspace.queued=True
            workspace.job={'status':'running','results':[],'worker_pid':state['pid']}
            _sync(workspace,state)
        threading.Thread(target=_monitor,args=(registry,workspace,state),daemon=True).start()
        attached.append(info['project_id'])
    return attached


def launch_worker(registry,workspace,plan,budget,authorize,*,command_factory=None):
    """Authorization is already checked by the local endpoint; hand it off once."""
    if plan['max_requests'] and authorize is not True:raise ValueError('未授权本批调用')
    if live_worker(workspace.project):raise ValueError('独立批处理仍在运行，请等待完成')
    folder=workspace.root/'workers'/uuid.uuid4().hex
    task_path=folder/'task.json'
    write(task_path,{'runtime':str(registry.runtime),'project_id':workspace.project_id,
        'project':str(workspace.project),'index':workspace.index,
        'inventory':{'records':list(workspace.inventory.values())},
        'plan':plan,'budget_cny':str(budget),'authorize':authorize is True,'created_at':now()})
    command=(command_factory(task_path) if command_factory else
             [sys.executable,str(PROJECT/'start_workbench.py'),'--batch-worker',str(task_path)])
    kwargs={'cwd':str(PROJECT),'stdin':subprocess.DEVNULL,'stdout':subprocess.DEVNULL,'stderr':subprocess.DEVNULL}
    if os.name=='nt':kwargs['creationflags']=subprocess.CREATE_NO_WINDOW|subprocess.CREATE_NEW_PROCESS_GROUP
    else:kwargs['start_new_session']=True
    process=subprocess.Popen(command,**kwargs)
    identity=process_identity(process.pid)
    if identity is None:
        process.wait()
        raise ValueError('独立批处理未能启动，本批未发送')
    state={'pid':process.pid,'process_identity':identity,'task_path':str(task_path),
           'plan_id':plan['plan_id'],'created_at':now()}
    # Child waits for this exact handoff receipt before loading credentials.
    write(control_path(workspace),state,immutable=False)
    write(folder/'launch.json',state)
    workspace.plans.pop(plan['plan_id'],None)
    workspace.busy=True
    workspace.queued=True
    workspace.job={'status':'queued','results':[],'completed':0,'api_calls':0,'total':len(plan['items'])}
    threading.Thread(target=_monitor,args=(registry,workspace,state,process),daemon=True).start()
    return state


def run_worker(task_path,transport_factory=None):
    task_path=Path(task_path).resolve()
    task=read(task_path)
    launch=task_path.with_name('launch.json')
    for _ in range(100):
        if launch.is_file():break
        time.sleep(.1)
    else:raise RuntimeError('worker_handoff_missing')
    state=read(launch)
    if state['pid']!=os.getpid() or state['process_identity']!=process_identity(os.getpid()):
        raise RuntimeError('worker_handoff_mismatch')
    from .triage_workspace import Workspace
    from .project_registry import ProjectRegistry
    from .project_workspace import ProjectWorkspace
    if task['project_id']=='legacy':
        workspace=Workspace(task['project'],task['index'],task['inventory'])
        workspace.project_id='legacy'
    else:workspace=ProjectWorkspace(Path(task['project']),Path(task['runtime']),task['project_id'])
    # The peer scan only needs this object's project path; it does not mutate peers.
    from types import SimpleNamespace
    registry=ProjectRegistry(task['runtime'],SimpleNamespace(project=Path(task['runtime']),records={}))
    workspace.peer_billing=lambda:registry.peer_billing(task['project_id'])
    plan=task['plan'];workspace.plans[plan['plan_id']]=plan
    progress=task_path.with_name('progress.json')
    workspace.job_checkpoint=lambda:write(progress,copy.deepcopy(workspace.job),immutable=False)
    try:
        workspace.execute(plan['plan_id'],task['budget_cny'],task['authorize'],transport_factory)
    except Exception:
        workspace.job={**workspace.job,'status':'stopped','error':
            ('独立批处理发生本地错误；已有结果保留，请核对费用，系统不会自动重发。'
             if workspace.job.get('api_calls') else
             '启动校验未通过，本批未发送；已有结果保留，请重新预览计划并核对资料与费用。')}
        workspace.job_checkpoint()
