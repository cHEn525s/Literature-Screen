"""Local preparation register, frozen collections, layered caches and bounded calls."""
import copy
import json
import threading
import uuid
from decimal import Decimal
from pathlib import Path

from . import triage_planning
from .common import LEGACY_WORKSPACE, recorded_path, read, write, sha, digest, now, safe_id
from .workbook_index import read_workbook, validate_index
from .pdf_extractor import extract, extractor_config
from .triage import CONTRACT, INDEX_VERSION, snippets, prompt, retain, validate_triage, replay_legacy
from .triage_text_quality import admit_mixed_text,triage_messages,triage_snippets,guard_quality_decision
from .material_versions import identity_admitted,machine_admitted


def select_numbers(expression, records):
    """Map original 编号, never physical Excel row numbers; reject ambiguity atomically."""
    text = str(expression).strip().replace('，', ',').replace('、', ',')
    if not text or len(text) > 6000:
        raise ValueError('请输入原表编号，例如 1,172,354 或 1-5')
    numbers = []
    import re
    for token in re.split(r'[,;；\s]+', text):
        if not token:
            continue
        m = re.fullmatch(r'(\d+)(?:-(\d+))?', token)
        if not m:
            raise ValueError('编号格式错误：'+token)
        lo, hi = int(m[1]), int(m[2] or m[1])
        if lo < 1 or hi < lo or hi-lo > 1000:
            raise ValueError('编号范围无效')
        numbers.extend(str(x) for x in range(lo, hi+1))
    mapping = {}
    for r in records:
        mapping.setdefault(r['number'], []).append(r)
    result = []
    for n in dict.fromkeys(numbers):
        if len(mapping.get(n, [])) != 1:
            raise ValueError('编号不存在或不唯一：'+n)
        if mapping[n][0].get('baseline_issues'):
            raise ValueError('该条原表身份字段需核对：'+n)
        result.append(mapping[n][0])
    if not result:
        raise ValueError('未选中文献')
    return result


def identity_blocked(file):
    from .workbench_identity import manual_title_accepted,manual_doi_accepted,manual_check_accepted
    resolved=manual_title_accepted(file)
    prior_resolved=(file.get('machine_admission') or {}).get('resolved_issues',[]) if machine_admitted(file) else []
    return any(issue != 'pagination_requires_review' and
               issue not in prior_resolved and
               not (issue=='title_not_corroborated' and resolved)
               and not (issue=='own_doi_conflict' and manual_doi_accepted(file))
               and not manual_check_accepted(file,issue)
               for issue in file.get('machine_identity_issues', []))


def complete_for_assessment(file):
    from .workbench_identity import manual_check_accepted
    return (file.get('complete_verified') is True or machine_admitted(file)) and ('pagination_requires_review' not in
        file.get('machine_identity_issues', []) or manual_check_accepted(file,'pagination_requires_review') or
        (machine_admitted(file) and 'pagination_requires_review' in file['machine_admission'].get('resolved_issues',[])))


class Workspace:
    def __init__(self, project, index=None, inventory=None):
        self.project = Path(project).resolve()
        self.root = self.project/'data/local_workbench'
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        from .display_cache import DisplayJsonCache
        self.display_cache = DisplayJsonCache()
        self.busy = False
        self.job = {'status': 'idle', 'results': []}
        self.plans = {}
        if index is None:
            old = read(self.project/'data/body_matching/development_v1/original_excel_index.json')
            index = read_workbook(old['workbook']['path'], old['workbook']['sheet'])
        self.index = validate_index(index)
        self.records = {r['source_id']: r for r in index['records']}
        if inventory is None:
            p = self.project/'data/inventory_snapshots/baseline.json'
            inventory = read(p) if p.exists() else {'records': []}
        self.inventory = {r['source_id']: r for r in inventory['records']}
        self.legacy = {}
        fresh_marker = self.root/'fresh_start.json'
        self.fresh_start = fresh_marker.exists() and read(fresh_marker).get('disable_legacy_import') is True
        legacy_trial = LEGACY_WORKSPACE.get('trial_directory')
        trial = self.project / legacy_trial if legacy_trial else None
        if not self.fresh_start and trial and (trial/'rerun_plan.json').is_file() and (
                trial/'execution_final/live_result_summary.json').is_file():
            entries = {r['source_id']: r for r in read(trial/'execution_final/live_result_summary.json')['records']}
            for r in read(trial/'rerun_plan.json')['records']:
                sid = r['source_id']
                manifest = read(r['manifest_path'])['records'][0]
                if sid in self.records and manifest['source_id'] == sid:
                    from .body_manifest import validate_manifest
                    validate_manifest({'admission_version': '1.0', 'records': [manifest]})
                    self.legacy[sid] = {'manifest': manifest, 'run': entries[sid]}
        batches=list((self.root/'batches').glob('*.json'))
        if batches:
            self.job=read(max(batches,key=lambda path:path.stat().st_mtime_ns))

    def progress_counts(self):
        """Count saved articles, independently of legacy imports and event revisions."""
        with self.lock:
            return {
                'current_results': sum((self.root/'current'/f'{sid}.json').is_file()
                                       for sid in self.records),
                'human_reviews': sum((self.root/'reviews'/f'{sid}.json').is_file()
                                     for sid in self.records),
            }

    def progress_details(self):
        """Separate saved records, body judgments and applicable human reviews."""
        from .workbench_progress import details
        with self.lock:
            return details(self)

    def rules(self):
        import yaml
        return yaml.safe_load((self.project/'config/screening_rules.yaml').read_text('utf-8'))

    def price(self):
        local = self.root/'price_snapshot.json'
        return read(local if local.exists() else self.project/'config/price_snapshot.json')

    def selected(self, expression):
        return select_numbers(expression, list(self.records.values()))

    def register(self, sid):
        safe_id(sid)
        if sid not in self.records:
            raise ValueError('来源记录号不存在')
        p = self.root/'register'/f'{sid}.json'
        if p.exists():
            return self.with_imported_attachments(sid, read(p))
        files = []
        legacy = self.legacy.get(sid)
        if legacy:
            m = legacy['manifest']; b = m['selected_body']; c = m['confirmation']
            files.append({**b, 'role': 'body', 'obtained': True,
                'identity_verified': True, 'complete_verified': c.get('complete') is True,
                'identity_evidence': c.get('identity_evidence'),
                'provenance': 'historical_body_confirmation', 'confirmation': {k: v for k, v in c.items() if k != 'reviewer'}})
        else:
            for f in self.inventory.get(sid, {}).get('current_A_files', []):
                files.append({k: f[k] for k in ('path', 'sha256') if k in f} |
                    {'role': 'candidate', 'obtained': True, 'identity_verified': False,
                     'complete_verified': False, 'provenance': 'historical_inventory_candidate'})
        # Attachment metadata is never upgraded to a confirmed attachment body.
        return self.with_imported_attachments(sid, {
            'source_id': sid, 'files': files, 'attachment_status': 'not_checked',
            'notes': '', 'updated_at': None})

    def with_imported_attachments(self, sid, value):
        """Keep source imports separate from editable PDF registration and judgments."""
        manifest = self.project/'data/imported_attachments/manifest.json'
        with self.lock:
            if not manifest.exists():
                self._imported_attachments_cache = None
                return value
            stat = manifest.stat()
            stamp = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
            cached = getattr(self, '_imported_attachments_cache', None)
            if cached is None or cached[0] != stamp:
                by_source = {}
                for file in read(manifest)['files']:
                    by_source.setdefault(file['source_id'], []).append(file)
                self._imported_attachments_cache = (stamp, by_source)
            imported = copy.deepcopy(self._imported_attachments_cache[1].get(sid, []))
        if not imported:
            return value
        value = copy.deepcopy(value)
        value['imported_attachments'] = imported
        return value

    def save_register(self, sid, files, attachment_status=None, notes=None, *, preserve_review_history=False):
        if not isinstance(files, list) or len(files) > 100:
            raise ValueError('文件清单无效')
        allowed = {'not_checked', 'missing', 'partial', 'obtained_unclassified',
                   'results_obtained', 'only_non_result', 'checked_none'}
        if attachment_status is not None and attachment_status not in allowed:
            raise ValueError('请选择附件状态')
        from .workbench_files import OPEN_TYPES
        normalized = []
        for f in files:
            path = recorded_path(str(f.get('path', '')).strip().strip('"')).resolve()
            if not path.is_file():
                raise ValueError(f'文件不存在或不是具体文件，请核对路径：{path}')
            if f.get('role') not in ('body', 'attachment', 'candidate'):
                raise ValueError('文件角色无效')
            if f['role'] == 'body' and path.suffix.lower() != '.pdf':
                raise ValueError(f'正文须为PDF；此文件可登记为附件或候选文件：{path.name}')
            if path.suffix.lower() not in OPEN_TYPES:
                raise ValueError(f'暂不支持登记此文件格式（{path.suffix or "无扩展名"}）：{path.name}')
            verified = f.get('identity_verified') is True
            evidence = str(f.get('identity_evidence', '')).strip()
            normalized.append({'path': str(path), 'sha256': sha(path), 'role': f['role'],
                'original_name': str(f.get('original_name') or path.name)[:500],
                'obtained': True, 'identity_verified': verified,
                'complete_verified': f.get('complete_verified') is True,
                'identity_evidence': evidence,
                'provenance': 'local_manual_registration', 'registered_at': now()})
            if f['role'] == 'body' and verified:
                from .workbench_identity import check_identity,record_manual_review,record_manual_doi_review,record_issue_reviews
                check=check_identity(self,sid,path)
                normalized[-1].update(identity_source_id=sid,identity_check=check,
                    machine_identity_issues=check['issues'])
                review=record_manual_review(self.records[sid],normalized[-1],
                    f.get('manual_identity_review'),check)
                if review:normalized[-1]['manual_identity_review']=review
                doi_review=record_manual_doi_review(self.records[sid],normalized[-1],
                    f.get('manual_doi_review'),check)
                if doi_review:normalized[-1]['manual_doi_review']=doi_review
                issue_reviews=record_issue_reviews(self.records[sid],normalized[-1],f.get('manual_issue_reviews',{}),check)
                if issue_reviews:normalized[-1]['manual_issue_reviews']=issue_reviews
                # Human checkbox values and machine findings are independent.
                # Conflicts still block automatic body admission; never silently
                # erase what the user explicitly checked when saving the register.
            if hasattr(self,'decorate_registered_file'):
                self.decorate_registered_file(sid,normalized[-1])
        if sum(f['role'] == 'body' for f in normalized) > 1:
            raise ValueError('每篇只能指定一份正文；其他版本请登记为候选')
        safe_id(sid)
        if sid not in self.records:
            raise ValueError('来源记录号不存在')
        with self.lock:
            if self.busy:
                raise ValueError('本批运行中，请结束后再登记')
            if preserve_review_history:
                # Automatic attachment-role changes are not a new human review.
                # Validation above still runs; reuse only the exact persisted
                # review for an unchanged body whose applicability is unchanged.
                persisted = self.register(sid)
                for requested, saved in zip(files, normalized):
                    prior = next((f for f in persisted['files'] if
                        f.get('path') == saved['path'] and f.get('sha256') == saved['sha256']), None)
                    if not prior or any(prior.get(k) != saved.get(k) for k in
                        ('role', 'identity_verified', 'complete_verified', 'identity_evidence')):
                        continue
                    for key in ('manual_identity_review', 'manual_doi_review', 'manual_issue_reviews'):
                        old, fresh = prior.get(key), saved.get(key)
                        if not old or requested.get(key) != old or not fresh:
                            continue
                        same_status = (all(fresh.get(issue, {}).get('status') == review.get('status')
                            for issue, review in old.items()) and fresh.keys() == old.keys()
                            if key == 'manual_issue_reviews' else fresh.get('status') == old.get('status'))
                        if same_status:
                            saved[key] = copy.deepcopy(old)
            # Preserve fields omitted by the preparation editor at commit time.
            # File hashing/identity checks above must not block another article's preview.
            current = self.register(sid) if attachment_status is None or notes is None else {}
            value = {'source_id': sid, 'files': normalized,
                     'attachment_status': current['attachment_status'] if attachment_status is None else attachment_status,
                     'notes': str(current.get('notes', '') if notes is None else notes or '')[:10000],
                     'updated_at': now()}
            event = self.root/'register_events'/sid/(uuid.uuid4().hex+'.json')
            write(event, value)
            write(self.root/'register'/f'{sid}.json', value, immutable=False)
            self.plans.clear()
        return value

    def manual_assessment(self,sid):
        """User-requested local handoff to human full-text review; never load a model."""
        from .workbench_identity import manual_check_accepted
        with self.lock:
            if self.busy or getattr(self,'queued',False):raise ValueError('本批运行中，请结束后再转人工审核')
            if sid not in self.records:raise ValueError('来源记录号不存在')
            reg=self.register(sid);bodies=[f for f in reg['files'] if f['role']=='body']
            if (len(bodies)!=1 or identity_blocked(bodies[0]) or not complete_for_assessment(bodies[0])
                    or not manual_check_accepted(bodies[0],'identity_text_unreadable')):
                raise ValueError('请先逐项完成人工核验，确认正文身份、完整性和人工可读性并保存')
            old=self.current(sid)
            if (old and not old['stale_materials'] and not old['stale_rules'] and
                    old.get('technical_status') in ('manual_full_text_review','source_bound_triage','partial_content_preserved')):
                return old
            collection=self.freeze(self.records[sid]['number']);item=collection['records'][0]
            if any(not check['available'] for check in item['file_checks']):raise ValueError('存在不可用文件，请补件后再审核')
            result=retain('已转人工全文核验，系统未作自动正文判断。',
                ['请对照原文在“人工审核本篇”保存总体去向；无自动规则证据。'],technical='manual_full_text_review')
            if old:result['previous_current_sha256']=sha(self.root/'current'/f'{sid}.json')
            return self.present_result(self.publish(item,collection['collection_id'],result,'manual_full_text_review'))

    def preview(self, expression):
        return [{**r, 'materials': self.register(r['source_id']),
                 'has_legacy_response': r['source_id'] in self.legacy,
                 'current_result': self.current(r['source_id'])} for r in self.selected(expression)]

    def freeze(self, expression):
        return triage_planning.freeze(self, expression)

    def collection(self, cid):
        if not isinstance(cid, str) or len(cid) != 64 or any(c not in '0123456789abcdef' for c in cid):
            raise ValueError('资料集合编号无效')
        c = read(self.root/'collections'/(cid+'.json'))
        self.validate_collection(c)
        return c

    def register_reader(self):
        """Return a register reader for one validation or display pass."""
        return self.register

    def validate_collection(self, c, file_source_id=None):
        """Check all metadata, but only the next record's bytes during execution.

        collection() still performs full validation for freeze/plan/start callers.
        No file hashes or admission results are cached between transmissions.
        """
        if file_source_id is not None and file_source_id not in {x['record']['source_id'] for x in c['records']}:
            raise ValueError('文献不在冻结集合中')
        validate_index(self.index)
        if c['workbook'] != self.index['workbook'] or c['rules_sha256'] != sha(self.project/'config/screening_rules.yaml'):
            raise ValueError('原表或规则变化，请重新冻结资料')
        read_register = self.register_reader()
        for item in c['records']:
            if item['materials'] != read_register(item['record']['source_id']):
                raise ValueError('资料登记变化，请重新冻结')
            if file_source_id is not None and item['record']['source_id'] != file_source_id:
                continue
            for f in item['materials']['files'] + item['materials'].get('imported_attachments', []):
                expected = next((x['available'] for x in item.get('file_checks', []) if x['path'] == f['path']), True)
                exists = recorded_path(f['path']).is_file()
                if exists != expected or (exists and sha(f['path']) != f['sha256']):
                    raise ValueError('冻结后文件变化，请重新登记及冻结')
        return c

    def body_input(self, item):
        bodies = [f for f in item['materials']['files'] if f['role'] == 'body' and identity_admitted(f) and not identity_blocked(f)]
        if len(bodies) != 1:
            return None, None, None
        body = bodies[0]
        if not recorded_path(body['path']).is_file():
            return None, None, None
        if 'identity_text_unreadable' in body.get('machine_identity_issues',[]):
            # Human readability does not repair password, parser, size or page limits.
            # Recheck/replace the file, or use the explicit zero-model human handoff.
            return body, {'pages':[], 'blocked':True, 'page_count':0}, {'snippets':[]}
        try:
            cache = extract(recorded_path(body['path']), body['sha256'], self.project/'data/extraction_cache')
        except Exception:
            # Failed extraction/corrupt text is a technical task, never a reason to exclude
            # or send an unverified substitute. Other selected records remain usable.
            return body, {'pages': [], 'blocked': True, 'page_count': 0}, {'snippets': []}
        cache=admit_mixed_text(cache)
        key = digest({'file': body['sha256'], 'extractor': cache.get('extractor',extractor_config()), 'index': INDEX_VERSION,
                      'code': sha(Path(__file__).with_name('triage.py'))})
        path = self.root/'text_indexes'/(key+'.json')
        if path.exists():
            saved = read(path)
            if saved.get('binding') != key or saved.get('sha256') != digest(saved.get('index')):
                raise ValueError('文字索引缓存损坏')
            index = saved['index']
        else:
            index = triage_snippets(cache)
            write(path, {'binding': key, 'index': index, 'sha256': digest(index)})
        return body, cache, index

    def version(self, body, cache=None):
        # Attachments aren't read yet: changing attachments invalidates the collection,
        # but a stable body/rules/contract can reuse its body assessment.
        from .inference_versions import inference_binding
        return digest({'inference': inference_binding(self.project, 'final_review' if getattr(self, 'scoped_project', False) else 'screening'),
                       'body': body['sha256'], 'extractor': (cache or {}).get('extractor',extractor_config()), 'index': INDEX_VERSION,
                       'rules': sha(self.project/'config/screening_rules.yaml'), 'contract': CONTRACT,
                       'code': sha(Path(__file__).with_name('triage.py'))})

    def cached(self, sid, version):
        path = self.root/'body_results'/sid/(version+'.json')
        if not path.exists():
            return None
        saved = read(path)
        if saved.get('sha256') != digest(saved.get('result')) or saved.get('version') != version:
            raise ValueError('初筛缓存损坏，须核对后再强制重做')
        return saved

    def current(self, sid):
        p = self.root/'current'/f'{safe_id(sid)}.json'
        if not p.exists():
            return None
        return self.present_result(read(p))

    def present_result(self, result):
        from .workbench_review import project_result
        return project_result(self, result)

    def save_review(self, data):
        from .workbench_review import save_review
        return save_review(self, data)

    def build_plan(self, cid, force=False, persist=True):
        return triage_planning.build_plan(self, cid, force, persist)

    def publish(self, item, cid, result, origin):
        sid = item['record']['source_id']
        value = {**copy.deepcopy(result), 'source_id': sid, 'number': item['record']['number'],
                 'title': item['record']['title'], 'pmid': item['record']['pmid'],
                 'collection_id': cid, 'materials_sha256': digest(item['materials']),
                 'rules_sha256': sha(self.project/'config/screening_rules.yaml'),
                 'attachment_status': item['materials']['attachment_status'],
                 'attachments_read': result.get('attachments_read', False), 'origin': origin, 'updated_at': now()}
        value['pending'] = list(value.get('pending', []))
        if result.get('assessment_mode') != 'final_api':
            value['pending'].append('附件本体未判读；资料完整性与初筛去向须分别复核。')
        if any(not f['available'] for f in item.get('file_checks', [])):
            value['pending'].append('登记清单中有文件当前不可用，请补件或更新登记。')
        bodies = [f for f in item['materials']['files'] if f['role'] == 'body' and identity_admitted(f)]
        if len(bodies) != 1 or not complete_for_assessment(bodies[0]):
            value['decision'] = 'retain'; value['pending'].append('正文身份或完整性尚待核对。')
        elif identity_blocked(bodies[0]) or not complete_for_assessment(bodies[0]):
            value['decision'] = 'retain'
            value['pending'].append('人工核对已保存；正文自动核验仍有疑点，请核对文件身份、文字或页数。')
        if value.get('assessment_mode') == 'final_api' and (len(bodies) != 1 or not complete_for_assessment(bodies[0]) or identity_blocked(bodies[0])):
            value['formal_eligibility'] = 'pending'
        write(self.root/'result_events'/sid/(uuid.uuid4().hex+'.json'), value)
        write(self.root/'current'/f'{sid}.json', value, immutable=False)
        return value

    def offline_replay(self, cid):
        c = self.collection(cid); results = []
        for item in c['records']:
            sid = item['record']['source_id']; legacy = self.legacy.get(sid)
            body, cache, _ = self.body_input(item)
            if legacy and body and body['sha256'] == legacy['manifest']['selected_body']['sha256']:
                import sqlite3
                db = sqlite3.connect((self.project/'data/state.sqlite3').as_uri()+'?mode=ro', uri=True)
                db.row_factory = sqlite3.Row
                try:
                    rows = db.execute('SELECT id FROM requests WHERE run_id=? ORDER BY rowid',
                                            (legacy['run']['run_id'],)).fetchall()
                finally:
                    db.close()
                payloads = []
                for row in rows:
                    p = self.project/'data/responses'/legacy['run']['run_id']/(row['id']+'.json')
                    if p.exists():
                        reply = read(p)
                        try:
                            obj = json.loads(reply.get('content') or '')
                            if isinstance(obj, dict):
                                payloads.append((p, obj))
                        except (ValueError, TypeError):
                            pass
                if payloads:
                    # Preserve latest response; do not cherry-pick an old recommendation.
                    p, obj = payloads[-1]
                    key = digest({'response': sha(p), 'body': body['sha256'],
                                  'rules': sha(self.project/'config/screening_rules.yaml'),
                                  'code': sha(Path(__file__).with_name('triage.py'))})
                    fp = self.root/'verified_facts'/(key+'.json')
                    if fp.exists():
                        saved = read(fp)
                        if saved['sha256'] != digest(saved['result']):
                            raise ValueError('事实缓存损坏')
                        result = saved['result']
                    else:
                        result = replay_legacy(obj, cache, self.rules())
                        result['response_source'] = {'path': str(p), 'sha256': sha(p)}
                        result['legacy_audit_status'] = legacy['run']['technical_status']
                        write(fp, {'result': result, 'sha256': digest(result)})
                else:
                    result = retain('没有可解析的历史响应，保留待核。')
            else:
                result = retain('该文件集合没有可复用的历史响应；尚未调用模型。', ['需准备资料或另行启动初筛。'], 'not_assessed')
            results.append(self.publish(item, cid, result, 'offline_legacy_replay'))
        return {'results': results, 'api_calls': 0}

    def execute(self, plan_id, budget_usd, authorize, transport_factory=None):
        """One immutable local approval per batch; never silently renew a budget window."""
        from .cost_control import validate_config, micro_cost, validate_batch_budget
        from .state_store import StateStore
        from .deepseek_client import DeepSeekClient, CallError
        from .evidence_selector import token_upper_bound
        if getattr(self,'scoped_project',False):
            from .evidence_selector import model_content_upper_bound as token_upper_bound
        from .billing_review import ensure_ready,BillingPendingError
        budget = validate_batch_budget(budget_usd)
        with self.lock:
            if self.busy:
                raise ValueError('已有任务运行中，并发固定为1')
            plan = self.plans.get(plan_id)
            if not plan:
                raise ValueError('计划不存在或已使用，请重新预览')
            c = self.collection(plan['collection_id'])
            if plan['max_requests'] and authorize is not True:
                raise ValueError('请在预览计划后点击“按计划开始初筛”授权本批调用')
            validate_batch_budget(budget, plan)
            if plan['max_requests']:
                if hasattr(self,'peer_billing'):
                    peer=self.peer_billing()
                    if peer['unacknowledged_count'] or peer['running_count']:
                        raise BillingPendingError('其他项目有进行中或费用未确认请求，请先在原项目核对；新项目不会绕过费用门控。')
                ensure_ready(self)
                validate_config(plan['config'], plan['price'])
                # Verify config/price again, so a saved plan cannot approve later edits.
                fresh = self.build_plan(plan['collection_id'], plan['force'], persist=False)
                if any(fresh[k] != plan[k] for k in ('items', 'config', 'price','billing_hold_micro_usd')):
                    raise ValueError('配置或缓存已变化，请重新预览运行计划')
            self.busy = True
            self.plans.pop(plan_id)
            self.job = {'status': 'running', 'completed': 0, 'total': len(c['records']), 'results': [], 'api_calls': 0,
                        'not_sent_items': []}
        store = None; transport = None; run_id = None
        try:
            self.checkpoint_job()
            if plan['max_requests']:
                store = StateStore(self.project/'data/state.sqlite3')
                # Global request mutex also covers legacy requests and unknown charges.
                if (store.db.execute("SELECT 1 FROM requests WHERE status='running' LIMIT 1").fetchone()
                        or store.has_unacknowledged_unknown()):
                    ensure_ready(self)
                    raise BillingPendingError('存在进行中或费用未确认请求，本批尚未发送，请查看“启动与费用”。')
                run_id = store.create_run(digest(plan), int(budget*1000000), plan['max_requests'], len(c['records']), 1)
                write(self.root/'approvals'/(run_id+'.json'), {'plan': plan, 'approved_at': now(),
                    'approved_by': 'local_interface_user', 'third_party_transmission_authorized': True,
                    'currency':'CNY','budget_micro_usd': int(budget*1000000), 'run_id': run_id})
            for item, row in zip(c['records'], plan['items']):
                sid = row['source_id']; self.job['current_number'] = row['number']
                body, cache, index = self.body_input(item)
                result = None; origin = row['action']
                if row['action'] == 'reuse':
                    self.validate_collection(c, file_source_id=sid)
                    result = copy.deepcopy(self.cached(sid, row['version'])['result'])
                elif row['action'] == 'send_body':
                    # Startup checked every file. Recheck all metadata and the current
                    # article's bytes after extraction, immediately before transmission.
                    self.validate_collection(c, file_source_id=sid)
                    msgs = triage_messages(self.rules(), index)
                    if token_upper_bound(msgs) > row['input_upper']:
                        raise ValueError('发送范围变化，请重新预览')
                    # Client creation is lazy: offline start/reuse does not read credentials.
                    if transport is None:
                        transport = (transport_factory or DeepSeekClient)(getattr(self,'credential_project',self.project), plan['config'])
                    qid = store.reserve(run_id, sid, row['version'], row['cost_micro_usd'])
                    request = {'messages': msgs, 'config': plan['config'], 'source_id': sid,
                               'collection_id': plan['collection_id'], 'time': now(), 'request_id': qid}
                    write(self.project/'data/requests'/run_id/(qid+'.json'), request)
                    self.job['api_calls'] += 1
                    self.checkpoint_job()
                    try:
                        reply = transport.complete(msgs)
                    except BaseException as e:
                        unknown = not isinstance(e, CallError) or e.unknown
                        safe_code=getattr(e,'code','')
                        if safe_code not in ('transport_timeout_usage_unknown','transport_connection_usage_unknown',
                                'transport_usage_unknown','client_failure_usage_unknown'):
                            safe_code='triage_transport_failure'
                        store.settle(qid, 'usage_unknown' if unknown else 'http_error',
                                     None if unknown else row['cost_micro_usd'], error=safe_code)
                        result = retain('调用异常，保留待核；不会自动重试。', ['请核对费用及技术状态。'], 'transport_failure')
                        detail={'transport_timeout_usage_unknown':'等待响应超时','transport_connection_usage_unknown':'连接中断'}.get(safe_code,'传输异常')
                        self.job['error']=f"编号 {row['number']} 调用发生{detail}，已停止后续发送。"+('费用未确认，请到“启动与费用”核对该请求；本篇不会自动重发。' if unknown else '请核对调用状态后重新预览计划。')
                        self.job['stop_after_record'] = True
                    else:
                        write(self.project/'data/responses'/run_id/(qid+'.json'), reply)
                        usage = reply.get('usage')
                        if not isinstance(usage, dict) or not all(type(usage.get(k)) is int and usage[k] >= 0
                                for k in ('prompt_tokens', 'completion_tokens')):
                            store.settle(qid, 'usage_unknown', error='missing_usage')
                            result = retain('费用信息不明，保留待核并停止本批。', technical='usage_unknown')
                            self.job['error']=f"编号 {row['number']} 响应缺少用量信息，费用未确认；请到“启动与费用”核对该请求。本篇不会自动重发。"
                            self.job['stop_after_record'] = True
                        else:
                            cost = micro_cost(usage['prompt_tokens'], usage['completion_tokens'], plan['price'])
                            result = guard_quality_decision(
                                validate_triage(reply, index, self.rules(), complete_for_assessment(body)), index)
                            store.settle(qid, 'success' if result['technical_status'] == 'source_bound_triage' else 'invalid_response', cost, usage)
                            result['request_id'] = qid; result['run_id'] = run_id
                            result['conservative_micro_usd'] = cost
                            if cost > row['cost_micro_usd']:
                                self.job['stop_after_record'] = True
                    if result['technical_status'] == 'source_bound_triage':
                        write(self.root/'body_results'/sid/(row['version']+'.json'),
                              {'version': row['version'], 'result': result, 'sha256': digest(result)}, immutable=False)
                elif row['action']=='retain_billing_review':
                    result=retain('本篇有未确认费用请求，已隔离待核，不自动重发。',
                        ['费用仍未核实，原预留金额继续占用预算。'],technical='billing_hold')
                else:
                    result = retain('正文缺失、身份未核实、文字质量不足或范围过大，保留待核。',
                                    ['请准备正文并核对身份、文字和完整性。'], 'material_review')
                if row.get('coverage_warning'):
                    result['pending']=list(dict.fromkeys([*result.get('pending',[]),row['coverage_warning']]))
                    result['text_coverage']=row['text_coverage']
                value = self.publish(item, plan['collection_id'], result, origin)
                self.job['results'].append(value); self.job['completed'] += 1
                self.checkpoint_job()
                if self.job.get('stop_after_record'):
                    # Never drop the remaining selected records because another one failed.
                    for rest in c['records'][self.job['completed']:]:
                        value = self.record_not_sent(rest, plan['collection_id'], '本批技术/费用异常停止发送，保留待核。')
                        self.job['results'].append(value); self.job['completed'] += 1
                    break
            self.job['status'] = 'stopped' if self.job.get('stop_after_record') else 'complete'
        except Exception as e:
            self.job['status'] = 'stopped'; self.job['error'] = str(e) if isinstance(e,BillingPendingError) else '本批已停止，请核对计划、凭据配置或费用账本。'
            # Exception text from SDK/transport is never displayed or persisted.
            for rest in ([] if isinstance(e,BillingPendingError) and not self.job['api_calls'] else c['records'][self.job['completed']:]):
                value = self.record_not_sent(rest, plan['collection_id'], '运行异常，保留待核。')
                self.job['results'].append(value); self.job['completed'] += 1
        finally:
            if store:
                store.recover(run_id)
                self.job['usage'] = store.usage(run_id)
                store.db.execute('UPDATE runs SET status=? WHERE id=?', ('complete' if self.job['status'] == 'complete' else 'needs_review', run_id))
                store.close()
            if transport and hasattr(transport, 'close'):
                try:
                    transport.close()
                except Exception:
                    pass
            with self.lock:
                self.busy = False
            write(self.root/'batches'/(plan_id+'.json'), self.job)
            self.checkpoint_job()
        return copy.deepcopy(self.job)

    def checkpoint_job(self):
        checkpoint=getattr(self,'job_checkpoint',None)
        if checkpoint is not None:checkpoint()

    def record_not_sent(self, item, cid, reason):
        """A batch interruption is not a replacement assessment of an article."""
        sid = item['record']['source_id']
        path = self.root/'current'/f'{sid}.json'
        preserved = path.is_file()
        self.job.setdefault('not_sent_items', []).append({
            'source_id': sid, 'number': item['record']['number'], 'reason': reason,
            'current_preserved': preserved,
            'previous_current_sha256': sha(path) if preserved else None})
        if preserved:
            return read(path)
        return self.publish(item, cid, retain(reason, technical='not_sent'), 'not_sent')
