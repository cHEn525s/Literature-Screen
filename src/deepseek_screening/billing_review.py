"""Read-only unknown-call overview; quarantine requires an explicit user action."""
import sqlite3
from .money import micro_cny

class BillingPendingError(ValueError):
    """A controlled, display-safe preflight error; never an SDK exception."""


def snapshot(workspace):
    path=workspace.project/'data/state.sqlite3'
    result={'currency':'CNY','items':[],'hold_micro_usd':0,'held_source_ids':[],'blocked_source_ids':[],
            'resolved_items':[],
            'retry_allowed_source_ids':[],'unacknowledged_count':0,'running_count':0}
    if not path.exists():return result
    db=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True);db.row_factory=sqlite3.Row
    try:
        result['running_count']=db.execute("SELECT COUNT(*) FROM requests WHERE status='running'").fetchone()[0]
        has_holds=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='unknown_holds'").fetchone()
        holds={r['request_id']:dict(r) for r in db.execute('SELECT * FROM unknown_holds')} if has_holds else {}
        has_permissions=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='unknown_retry_permissions'").fetchone()
        permissions={};successful_retries=set()
        if has_permissions:
            for permission in db.execute('SELECT * FROM unknown_retry_permissions WHERE used_by_request_id IS NULL ORDER BY authorized,id'):
                permissions[permission['request_id']]=dict(permission)
            successful_retries={(row['request_id'],row['source_id']) for row in db.execute('''
                SELECT p.request_id,p.source_id FROM unknown_retry_permissions p
                JOIN requests r ON r.id=p.used_by_request_id AND r.source_id=p.source_id
                WHERE r.status='success' ''')}
        currency_column='currency' if 'currency' in {r[1] for r in db.execute('PRAGMA table_info(requests)')} else "'USD' AS currency"
        for row in db.execute("SELECT id,source_id,status,reserved,created,error,"+currency_column+" FROM requests WHERE status IN ('usage_unknown','interrupted_unknown') ORDER BY created"):
            row=dict(row);hold=holds.get(row['id']);held=bool(hold and hold['source_id']==row['source_id'] and hold['reserved']>=row['reserved'])
            permission=permissions.get(row['id'])
            retry=bool(held and permission and permission['source_id']==row['source_id'] and permission['reserved']>=row['reserved'])
            failure={'workbench_process_interrupted':'工作台进程意外退出，响应未保存，费用待核',
                'transport_timeout_usage_unknown':'等待响应超时',
                'transport_connection_usage_unknown':'连接中断',
                'client_failure_usage_unknown':'本地客户端调用异常',
                'missing_usage':'响应缺少用量信息',
                'transport_usage_unknown':'连接或等待异常（旧记录未细分）',
                'triage_transport_failure':'传输异常（旧记录未区分超时或连接中断）'}.get(row.pop('error'),'调用中断，费用仍待核实')
            record=workspace.records.get(row['source_id'],{})
            original_reserved=row['reserved'];original_currency=row['currency']
            row.update(reserved=micro_cny(original_reserved,original_currency),currency='CNY',
                       original_reserved=original_reserved,original_currency=original_currency)
            result['items'].append({**row,'number':record.get('number','未知'),'failure_summary':failure,
                'title':record.get('title',''),'held':held,'acknowledged':hold['acknowledged'] if held else None,
                'retry_authorized':retry,'retry_permission_id':permission['id'] if retry else None,
                'retry_succeeded':held and (row['id'],row['source_id']) in successful_retries})
            if held:
                result['hold_micro_usd']+=row['reserved'];result['held_source_ids'].append(row['source_id'])
            else:result['unacknowledged_count']+=1
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='billing_resolutions'").fetchone():
            bcurrency='b.currency' if 'currency' in {r[1] for r in db.execute('PRAGMA table_info(billing_resolutions)')} else "'USD'"
            qcurrency='q.currency' if 'currency' in {r[1] for r in db.execute('PRAGMA table_info(requests)')} else "'USD'"
            for row in db.execute('''SELECT b.request_id,b.source_id,b.actual_micro_usd,b.confirmed_at,
                    q.reserved,'''+bcurrency+' AS actual_currency,'+qcurrency+''' AS reserved_currency
                    FROM billing_resolutions b JOIN requests q ON q.id=b.request_id ORDER BY b.confirmed_at DESC'''):
                value=dict(row);value['number']=workspace.records.get(row['source_id'],{}).get('number','未知')
                value['actual_micro_cny']=micro_cny(value['actual_micro_usd'],value['actual_currency'])
                value['actual_micro_usd']=value['actual_micro_cny']
                value['reserved']=micro_cny(value['reserved'],value['reserved_currency']);value['currency']='CNY'
                result['resolved_items'].append(value)
    finally:db.close()
    result['held_source_ids']=list(dict.fromkeys(result['held_source_ids']))
    result['hold_micro_cny']=result['hold_micro_usd']
    for sid in result['held_source_ids']:
        own=[row for row in result['items'] if row['source_id']==sid]
        result['retry_allowed_source_ids' if all(row['retry_authorized'] for row in own) else 'blocked_source_ids'].append(sid)
    return result


def ensure_ready(workspace):
    value=snapshot(workspace)
    pending=[row for row in value['items'] if not row['held']]
    if pending:
        numbers='、'.join(dict.fromkeys(str(row['number']) for row in pending))
        amount=sum(row['reserved'] for row in pending)/1e6
        raise BillingPendingError(f'编号 {numbers} 有尚未隔离的费用未确认请求（预留估计 ¥{amount:.6f}）。本批尚未发送，请到“启动与费用”的待核费用区核对并确认隔离，再重新预览计划。')
    if value['running_count']:
        raise BillingPendingError('费用账本中仍有进行中的请求。本批尚未发送，请等待原请求结束，不要重复启动。')
    return value


def quarantine(workspace,request_id,confirmed):
    if confirmed is not True:raise ValueError('请勾选确认保留预留金额并隔离请求')
    from .state_store import StateStore
    with workspace.lock:
        if workspace.busy or getattr(workspace,'queued',False):raise ValueError('任务运行中，请结束后再隔离请求')
        store=StateStore(workspace.project/'data/state.sqlite3')
        try:result=store.quarantine_unknown(request_id,confirmed)
        finally:store.close()
        workspace.plans.clear()
        return result


def authorize_retry(workspace,request_id,confirmed):
    from .state_store import StateStore
    with workspace.lock:
        if workspace.busy or getattr(workspace,'queued',False):raise ValueError('任务运行中，请结束后再授权重试')
        store=StateStore(workspace.project/'data/state.sqlite3')
        try:result=store.authorize_unknown_retry([request_id],confirmed)
        finally:store.close()
        workspace.plans.clear()
        return {'permissions':result}


def reconcile(workspace,request_id,actual_usd,confirmed):
    from decimal import Decimal,InvalidOperation
    from .state_store import StateStore
    try:
        amount=Decimal(str(actual_usd))
        micro=amount*1000000
        if not amount.is_finite() or amount < 0 or micro != micro.to_integral_value():
            raise ValueError('请输入已核实的非负人民币金额，最多6位小数')
        actual_micro_usd=int(micro)
    except (InvalidOperation,TypeError,ValueError,OverflowError):
        raise ValueError('请输入已核实的非负人民币金额，最多6位小数') from None
    with workspace.lock:
        if workspace.busy or getattr(workspace,'queued',False):raise ValueError('任务运行中，请结束后再核账')
        store=StateStore(workspace.project/'data/state.sqlite3')
        try:result=store.reconcile_unknown(request_id,actual_micro_usd,confirmed)
        finally:store.close()
        workspace.plans.clear()
        return {'currency':'CNY','request_id':result['request_id'],'actual_micro_usd':result['actual_micro_usd'],
                'actual_micro_cny':result['actual_micro_usd'],
                'confirmed_at':result['confirmed_at']}
