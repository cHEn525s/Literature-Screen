"""Transactional limits. Unknown or in-flight charges keep their full reservation."""
import json
import sqlite3
import uuid
from contextlib import contextmanager
from .common import now
from .money import micro_cny, reserved_cny, cost_cny

class StateStore:
    def __init__(self,path):
        from pathlib import Path
        Path(path).parent.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(str(path),timeout=30,isolation_level=None)
        self.db.row_factory=sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
          budget INTEGER NOT NULL, request_limit INTEGER NOT NULL, record_limit INTEGER NOT NULL,
          per_record INTEGER NOT NULL, status TEXT NOT NULL, created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, run_id TEXT NOT NULL, source_id TEXT NOT NULL,
          version TEXT NOT NULL, status TEXT NOT NULL, reserved INTEGER NOT NULL, cost INTEGER,
          usage TEXT, error TEXT, created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS results(source_id TEXT NOT NULL, version TEXT NOT NULL,
          path TEXT NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY(source_id,version));
        CREATE TABLE IF NOT EXISTS unknown_holds(request_id TEXT PRIMARY KEY, source_id TEXT NOT NULL,
          reserved INTEGER NOT NULL, acknowledged TEXT NOT NULL, statement TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS unknown_retry_permissions(id TEXT PRIMARY KEY,
          request_id TEXT NOT NULL, source_id TEXT NOT NULL, reserved INTEGER NOT NULL,
          authorized TEXT NOT NULL, statement TEXT NOT NULL,
          used_by_request_id TEXT, used_at TEXT);
        CREATE TABLE IF NOT EXISTS billing_resolutions(id TEXT PRIMARY KEY,
          request_id TEXT NOT NULL UNIQUE, source_id TEXT NOT NULL,
          actual_micro_usd INTEGER NOT NULL, confirmed_at TEXT NOT NULL,
          statement TEXT NOT NULL, original_request TEXT NOT NULL);
        ''')
        # Existing rows keep USD units; every newly created run/request is CNY.
        for table, column, definition in (
            ('runs','currency',"TEXT NOT NULL DEFAULT 'USD'"),
            ('requests','currency',"TEXT NOT NULL DEFAULT 'USD'"),
            ('requests','cost_currency','TEXT'),
            ('billing_resolutions','currency',"TEXT NOT NULL DEFAULT 'USD'")):
            if column not in {r[1] for r in self.db.execute('PRAGMA table_info('+table+')')}:
                self.db.execute('ALTER TABLE '+table+' ADD COLUMN '+column+' '+definition)

    def close(self): self.db.close()

    def unknown_hold_total(self):
        return sum(reserved_cny(r) for r in self.db.execute("SELECT q.* FROM requests q JOIN unknown_holds h ON h.request_id=q.id AND h.source_id=q.source_id AND h.reserved>=q.reserved WHERE q.status IN ('usage_unknown','interrupted_unknown')"))

    def has_unacknowledged_unknown(self):
        return self.db.execute("SELECT 1 FROM requests q LEFT JOIN unknown_holds h ON h.request_id=q.id AND h.source_id=q.source_id AND h.reserved>=q.reserved WHERE q.status IN ('usage_unknown','interrupted_unknown') AND h.request_id IS NULL LIMIT 1").fetchone() is not None

    def quarantine_unknown(self,request_id,confirmed):
        if confirmed is not True:raise ValueError('请明确确认保留预留金额并隔离该请求')
        with self.tx():
            row=self.db.execute('SELECT * FROM requests WHERE id=?',(request_id,)).fetchone()
            if not row or row['status'] not in ('usage_unknown','interrupted_unknown'):
                raise ValueError('该请求不属于可隔离的未知费用记录')
            statement='用户明确选择保留原预算占用、隔离待核且禁止同源重发；费用尚未核实，不视为成功或零费用'
            self.db.execute('INSERT OR IGNORE INTO unknown_holds VALUES(?,?,?,?,?)',
                (request_id,row['source_id'],row['reserved'],now(),statement))
            return dict(self.db.execute('SELECT * FROM unknown_holds WHERE request_id=?',(request_id,)).fetchone())

    def pending_retry_permission(self,request):
        return self.db.execute('''SELECT p.* FROM unknown_retry_permissions p
          JOIN unknown_holds h ON h.request_id=p.request_id AND h.source_id=p.source_id
          WHERE p.request_id=? AND p.source_id=? AND p.reserved>=? AND h.reserved>=?
          AND p.used_by_request_id IS NULL ORDER BY p.authorized DESC,p.id DESC LIMIT 1''',
          (request['id'],request['source_id'],request['reserved'],request['reserved'])).fetchone()

    def reconcile_unknown(self,request_id,actual_micro_usd,confirmed):
        """Record a user-verified provider charge without inventing a successful model response."""
        if confirmed is not True:
            raise ValueError('请确认已核对服务商账单中的实际费用')
        if type(actual_micro_usd) is not int or not 0 <= actual_micro_usd <= 9223372036854775807:
            raise ValueError('实际费用须为非负金额')
        with self.tx():
            if self.db.execute("SELECT 1 FROM requests WHERE status='running' LIMIT 1").fetchone():
                raise ValueError('仍有调用进行中，请结束后再核账')
            existing=self.db.execute('SELECT * FROM billing_resolutions WHERE request_id=?',(request_id,)).fetchone()
            if existing:
                if micro_cny(existing['actual_micro_usd'],existing['currency']) != actual_micro_usd:
                    raise ValueError('此请求已核账，不能重复覆盖已确认费用')
                return {**dict(existing),'actual_micro_usd':actual_micro_usd,'currency':'CNY'}
            row=self.db.execute('SELECT * FROM requests WHERE id=?',(request_id,)).fetchone()
            if not row or row['status'] not in ('usage_unknown','interrupted_unknown') or row['cost'] is not None:
                raise ValueError('该请求不属于费用待核记录')
            resolution_id=uuid.uuid4().hex
            statement='用户确认已核对服务商账单并登记实际费用；仅结算费用，不代表请求成功或文献判读完成'
            self.db.execute('INSERT INTO billing_resolutions(id,request_id,source_id,actual_micro_usd,confirmed_at,statement,original_request,currency) VALUES(?,?,?,?,?,?,?,?)',
                (resolution_id,request_id,row['source_id'],actual_micro_usd,now(),statement,
                 json.dumps(dict(row),ensure_ascii=False),'CNY'))
            self.db.execute("UPDATE requests SET status='cost_reconciled',cost=?,cost_currency='CNY' WHERE id=?",
                            (actual_micro_usd,request_id))
            if actual_micro_usd > reserved_cny(row):
                self.db.execute("UPDATE runs SET status='halted_cost_overrun' WHERE id=?",(row['run_id'],))
            return dict(self.db.execute('SELECT * FROM billing_resolutions WHERE id=?',(resolution_id,)).fetchone())

    def authorize_unknown_retry(self,request_ids,confirmed):
        """Permit one new attempt, without settling or releasing the old unknown cost."""
        if confirmed is not True:raise ValueError('请明确授权保留旧费用预留并允许同篇重试一次')
        if not isinstance(request_ids,list) or not request_ids or len(request_ids)>50 or any(not isinstance(x,str) for x in request_ids):
            raise ValueError('待核请求清单无效')
        with self.tx():
            if self.db.execute("SELECT 1 FROM requests WHERE status='running' LIMIT 1").fetchone():
                raise ValueError('仍有请求进行中，请结束后再授权重试')
            results=[]
            for qid in dict.fromkeys(request_ids):
                row=self.db.execute('SELECT * FROM requests WHERE id=?',(qid,)).fetchone()
                if not row or row['status'] not in ('usage_unknown','interrupted_unknown') or row['cost'] is not None:
                    raise ValueError('仅可为费用未知的中断请求授权重试')
                hold=self.db.execute('SELECT * FROM unknown_holds WHERE request_id=?',(qid,)).fetchone()
                if not hold or hold['source_id']!=row['source_id'] or hold['reserved']<row['reserved']:
                    raise ValueError('请先确认保留原费用预留，不能通过重试释放未知费用')
                permission=self.pending_retry_permission(row)
                if not permission:
                    pid=uuid.uuid4().hex
                    statement='用户明确允许同篇新尝试一次；旧请求费用仍未知，预留继续占用，不视为成功或零费用；发送前仍须重新预览并授权新批次'
                    self.db.execute('INSERT INTO unknown_retry_permissions VALUES(?,?,?,?,?,?,NULL,NULL)',
                        (pid,qid,row['source_id'],row['reserved'],now(),statement))
                    permission=self.db.execute('SELECT * FROM unknown_retry_permissions WHERE id=?',(pid,)).fetchone()
                results.append(dict(permission))
            return results

    @contextmanager
    def tx(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            self.db.execute('COMMIT')
        except BaseException:
            self.db.execute('ROLLBACK'); raise

    def create_run(self,fingerprint,budget,request_limit,record_limit,per_record=3):
        if min(budget,request_limit,record_limit,per_record)<=0: raise ValueError('positive limits required')
        rid=uuid.uuid4().hex
        with self.tx():
            self.db.execute('INSERT INTO runs(id,fingerprint,budget,request_limit,record_limit,per_record,status,created,currency) VALUES(?,?,?,?,?,?,?,?,?)',
                (rid,fingerprint,budget,request_limit,record_limit,per_record,'active',now(),'CNY'))
        return rid

    def reserve(self,run_id,sid,version,amount,*,allow_previous_unknown=False,max_in_flight=1):
        if amount<=0: raise ValueError('positive reservation required')
        with self.tx():
            run=self.db.execute('SELECT * FROM runs WHERE id=?',(run_id,)).fetchone()
            if not run or run['status']!='active': raise ValueError('run not active')
            running=self.db.execute("SELECT count(*) FROM requests WHERE status='running'").fetchone()[0]
            if running>=max_in_flight:
                raise ValueError(f'concurrency={max_in_flight}: another request is in flight')
            if allow_previous_unknown is not True and self.has_unacknowledged_unknown():
                raise ValueError('unknown charge across runs; external review required')
            prior_unknown=self.db.execute("SELECT * FROM requests WHERE source_id=? AND status IN ('usage_unknown','interrupted_unknown')",(sid,)).fetchall()
            retry_permissions=[]
            for request in ([] if allow_previous_unknown is True else prior_unknown):
                permission=self.pending_retry_permission(request)
                if not permission:
                    raise ValueError('in-flight/unknown charge for this source_id across runs; explicit retry authorization required')
                retry_permissions.append(permission)
            rows=self.db.execute('SELECT * FROM requests WHERE run_id=?',(run_id,)).fetchall()
            if allow_previous_unknown is not True and any(r['status'] in ('usage_unknown','interrupted_unknown','running') for r in rows):
                raise ValueError('in-flight/unknown charge: review required; automatic resend prohibited')
            if len(rows)>=run['request_limit']: raise ValueError('request limit')
            own=[r for r in rows if r['source_id']==sid]
            if len(own)>=run['per_record']: raise ValueError('record request limit')
            if sid not in {r['source_id'] for r in rows} and len({r['source_id'] for r in rows})>=run['record_limit']:
                raise ValueError('record limit')
            # Attachment review can explicitly allow another attempt without
            # settling old fees. Count every old unknown reservation, including
            # unquarantined ones, exactly once alongside this batch's charges.
            historical=(sum(reserved_cny(r) for r in self.db.execute("SELECT * FROM requests WHERE run_id<>? AND status IN ('usage_unknown','interrupted_unknown')",(run_id,)))
                        if allow_previous_unknown is True else self.unknown_hold_total())
            used=sum(cost_cny(r) if r['cost'] is not None else reserved_cny(r) for r in rows)+historical
            approved=micro_cny(run['budget'],run['currency'],budget=True)
            # Legacy USD approvals keep their historical small-sample cap.
            # New CNY batches reserve strictly against their explicit approval.
            if run['currency'] != 'CNY':approved=min(5000000,approved)
            if used+amount>approved: raise ValueError('budget limit')
            qid=uuid.uuid4().hex
            self.db.execute('INSERT INTO requests(id,run_id,source_id,version,status,reserved,cost,usage,error,created,currency) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (qid,run_id,sid,version,'running',amount,None,None,None,now(),'CNY'))
            for permission in retry_permissions:
                self.db.execute('UPDATE unknown_retry_permissions SET used_by_request_id=?,used_at=? WHERE id=? AND used_by_request_id IS NULL',
                    (qid,now(),permission['id']))
                if self.db.execute('SELECT changes()').fetchone()[0]!=1:
                    raise ValueError('retry authorization already consumed')
            return qid

    def settle(self,qid,status,cost=None,usage=None,error=None):
        if status not in ('success','invalid_response','http_error','usage_unknown','interrupted_unknown'):
            raise ValueError('invalid request status')
        with self.tx():
            r=self.db.execute('SELECT * FROM requests WHERE id=?',(qid,)).fetchone()
            if not r or r['status']!='running': raise ValueError('request not running')
            self.db.execute("UPDATE requests SET status=?,cost=?,usage=?,error=?,cost_currency='CNY' WHERE id=?",
                            (status,cost,json.dumps(usage) if usage else None,error,qid))
            if cost is not None and cost>reserved_cny(r):
                self.db.execute("UPDATE runs SET status='halted_cost_overrun' WHERE id=?",(r['run_id'],))

    def recover(self,run_id):
        with self.tx():
            self.db.execute("UPDATE requests SET status='interrupted_unknown' WHERE run_id=? AND status='running'",(run_id,))

    def result(self,sid,version):
        r=self.db.execute('SELECT * FROM results WHERE source_id=? AND version=?',(sid,version)).fetchone()
        if r:
            from .common import sha
            if sha(r['path'])!=r['sha256']: raise ValueError('stored result corrupt; explicit repair required')
            return dict(r)

    def save_result(self,sid,version,path,expected_sha):
        with self.tx():
            self.db.execute('INSERT INTO results VALUES(?,?,?,?)',(sid,version,str(path),expected_sha))

    def usage(self,run_id=None):
        rows=self.db.execute('SELECT * FROM requests'+(' WHERE run_id=?' if run_id else ''),
                             (run_id,) if run_id else ()).fetchall()
        known=sum(cost_cny(r) or 0 for r in rows)
        pending=sum(reserved_cny(r) for r in rows if r['cost'] is None)
        return {'requests':len(rows),'currency':'CNY','confirmed_micro_cny':known,
            'reserved_or_unknown_micro_cny':pending,'confirmed_micro_usd':known,
            'reserved_or_unknown_micro_usd':pending,
            'items':[dict(r) for r in rows], 'billing_note':'local conservative estimates, not provider billing cap'}
