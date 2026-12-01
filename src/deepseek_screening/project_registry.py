"""Project-owned inputs and append-only import receipts; legacy storage stays in place."""
import copy
import hashlib
import re
import shutil
import threading
import uuid
from pathlib import Path

from .common import recorded_path, read, write, sha, digest, now, safe_id, owned
from .intake_manifest import preview, record_binding

LEGACY_ID = 'legacy'
TEMPLATE = 'lung-rct-v1'


def batch_root(runtime):
    layout = runtime/'batch_storage.json'
    if layout.is_file():
        return owned(runtime.parent.parent, read(layout)['directory'])
    return runtime/'projects'


def project_path(runtime, pid):
    if not isinstance(pid, str) or not pid.startswith('prj_'):
        raise ValueError('项目编号无效')
    safe_id(pid)
    legacy = runtime/'projects'/pid
    root = batch_root(runtime)
    candidates = [p for p in root.glob('*__'+pid) if p.is_dir()]
    if legacy.is_dir():
        candidates.append(legacy)
    if len(candidates) > 1:
        raise ValueError('项目编号对应多个目录，请核对批次资料')
    if candidates:
        path = candidates[0]
        if path.resolve() != path:
            raise ValueError('项目目录不能重定向')
        return path
    return legacy


class ProjectRegistry:
    def __init__(self, runtime, legacy):
        self.runtime = Path(runtime).resolve()
        self.legacy = legacy
        self.root = self.runtime/'projects'
        self.lock = threading.RLock()
        self.execution_lock = threading.RLock()
        self.workspaces = {LEGACY_ID: legacy}
        legacy.project_id = LEGACY_ID
        legacy.peer_billing = lambda: self.peer_billing(LEGACY_ID)

    def path(self, pid):
        return project_path(self.runtime, pid)

    def info(self, pid):
        if pid == LEGACY_ID:
            display = self.root/'legacy_display.json'
            name = read(display)['name'] if display.exists() else '肺癌文献第一批'
            return {'project_id': pid, 'name': name, 'legacy': True,
                    'records': len(self.legacy.records), 'rules_template': TEMPLATE}
        p = self.path(pid)
        value = read(p/'project.json')
        if value['project_id'] != pid:
            raise ValueError('项目编号与目录不一致')
        submitted = value.get('submitted_delivery', {})
        if submitted.get('path'):
            release = read(owned(p, submitted['path']))
            if release.get('zip_path'):
                value['submitted_delivery'] = {**submitted, 'zip_path': str(recorded_path(release['zip_path']))}
        return {**value, 'records': len(read(p/'data/project_index.json')['records']), 'legacy': False,
                'project_directory': str(p), 'manual_inbox': str(p/'manual_inbox')}

    def list(self):
        values = [self.info(LEGACY_ID)]
        dirs = list(self.root.glob('prj_*'))
        batches = batch_root(self.runtime)
        if batches != self.root:
            dirs.extend(batches.glob('*__prj_*'))
        for p in sorted(dirs):
            if (p/'project.json').is_file():
                values.append(self.info(read(p/'project.json')['project_id']))
        return values

    def create(self, name, template):
        name = str(name or '').strip()
        if not name or len(name) > 100:
            raise ValueError('项目名称须为1至100个字符')
        from .project_rules import template as rule_template
        selected_template = rule_template(self.runtime, template)
        with self.lock:
            pid = 'prj_'+uuid.uuid4().hex[:16]
            batches = batch_root(self.runtime)
            if batches == self.root:
                p = self.path(pid)
            else:
                label = re.sub(r'[^\w-]+', '_', name)[:36].strip('_') or '批次'
                p = owned(batches, label+'__'+pid)
            p.mkdir(parents=True, exist_ok=False)
            try:
                for folder in ('manual_inbox', 'inputs', 'library', 'supplementary', 'deliveries/staging/package'):
                    (p/folder).mkdir(parents=True)
                for folder in ('config', 'prompts'):
                    shutil.copytree(self.runtime/folder, p/folder)
                if template != TEMPLATE:
                    shutil.copyfile(selected_template['path'], p/'config/screening_rules.yaml')
                anchor = p/'inputs/project_anchor.json'
                write(anchor, {'project_id': pid, 'created_at': now()})
                index = {'index_version': '2.0', 'project_id': pid, 'records': [], 'inputs': [],
                         'workbook': {'path': str(anchor), 'sha256': sha(anchor), 'sheet': '项目清单',
                                      'records_sha256': digest([])}}
                write(p/'data/project_index.json', index)
                write(p/'data/local_workbench/fresh_start.json', {'disable_legacy_import': True})
                value = {'project_id': pid, 'name': name, 'created_at': now(), 'rules_template': template,
                         'rules_sha256': sha(p/'config/screening_rules.yaml'), 'schema_version': '1.0'}
                write(p/'project.json', value)
            except Exception:
                shutil.rmtree(p)
                raise
            return self.info(pid)

    def rename(self, pid, name):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
            raise ValueError('项目名称须为1至100个字符')
        with self.lock:
            current = self.info(pid)
            if name.strip() == current['name']:
                return current
            if pid == LEGACY_ID:
                path = self.root/'legacy_display.json'
                value = {'project_id': pid}
            else:
                path = self.path(pid)/'project.json'
                value = read(path)
            write(path, {**value, 'name': name.strip(), 'updated_at': now()}, immutable=False)
            return self.info(pid)

    def delete(self, pid, confirmation):
        if pid == LEGACY_ID:
            raise ValueError('第一批原有项目不能删除')
        if confirmation != '删除':
            raise ValueError('请输入“删除”后才能删除项目')
        # A project must be a real direct child of this registry. Never follow a
        # replacement symlink or remove anything outside the projects directory.
        with self.execution_lock:
            acquisition = getattr(self, 'acquisition', None)
            lock = acquisition.lock if acquisition else threading.RLock()
            with lock, self.lock:
                p = self.path(pid)
                root = p.parent
                allowed_roots = {self.root.resolve(), batch_root(self.runtime).resolve()}
                if root not in allowed_roots or p.is_symlink() or not p.is_dir():
                    raise ValueError('项目目录无效，已停止删除')
                info = self.info(pid)
                ws = self.workspace(pid)
                with ws.lock:
                    supplementary = getattr(self, 'supplementary', None)
                    if ws.busy or getattr(ws, 'queued', False) or (acquisition and acquisition.active.get(pid)) or (supplementary and supplementary.active.get(pid)):
                        raise ValueError('项目任务正在运行，请结束后再删除')
                    from .billing_review import snapshot
                    billing = snapshot(ws)
                    if billing['running_count'] or billing['items']:
                        raise ValueError('项目有待核费用记录，请先在工作台核对，暂不能删除')
                    # Recheck the resolved target immediately before recursive removal.
                    if p.resolve() != p or p.parent != root:
                        raise ValueError('项目目录已变化，已停止删除')
                    shutil.rmtree(p)
                    self.workspaces.pop(pid, None)
                    if acquisition:
                        acquisition.active.pop(pid, None)
                        acquisition.pauses.pop(pid, None)
                return {'project_id': pid, 'name': info['name'], 'deleted': True}

    def workspace(self, pid):
        if pid == LEGACY_ID:
            return self.legacy
        with self.lock:
            info = self.info(pid)
            if pid not in self.workspaces:
                from .project_workspace import ProjectWorkspace
                self.workspaces[pid] = ProjectWorkspace(self.path(pid), self.runtime, pid)
                self.workspaces[pid].peer_billing = lambda: self.peer_billing(pid)
            return self.workspaces[pid]

    def peer_billing(self, pid):
        from types import SimpleNamespace
        from .billing_review import snapshot
        total = {'hold_micro_usd': 0, 'unacknowledged_count': 0, 'running_count': 0}
        for info in self.list():
            other = info['project_id']
            if other == pid:
                continue
            project = self.legacy.project if other == LEGACY_ID else self.path(other)
            value = snapshot(SimpleNamespace(project=project, records={}))
            for key in total:
                total[key] += value[key]
        return total

    def preview_import(self, pid, name, content, **options):
        if pid == LEGACY_ID:
            raise ValueError('请新建项目导入清单；旧肺癌项目保留原始清单')
        self.info(pid)
        result = preview(name, content, **options)
        token = digest({'content': hashlib.sha256(content).hexdigest(),
                        'sheet': result['sheet'], 'header_row': result['header_row'], 'columns': result['columns']})
        p = self.path(pid)
        suffix = '.xlsx' if str(name).lower().endswith('.xlsx') else '.txt'
        source = p/'inputs/staged'/(token+suffix)
        source.parent.mkdir(parents=True, exist_ok=True)
        if not source.exists():
            with source.open('xb') as f:
                f.write(content)
        receipt = {**result, 'preview_id': token, 'source_path': str(source), 'source_sha256': sha(source)}
        rp = p/'inputs/previews'/(token+'.json')
        if not rp.exists():
            write(rp, receipt)
        return receipt

    def commit_import(self, pid, token):
        if pid == LEGACY_ID:
            raise ValueError('旧项目不接受新清单，请新建项目')
        if not isinstance(token, str) or len(token) != 64 or any(c not in '0123456789abcdef' for c in token):
            raise ValueError('导入预览编号无效')
        with self.lock:
            ws = self.workspace(pid)
            with ws.lock:
                if ws.busy or getattr(ws, 'queued', False):
                    raise ValueError('初筛运行中，请结束后再导入')
                if getattr(self,'acquisition',None) and self.acquisition.active.get(pid):
                    raise ValueError('资料获取运行中，请结束后再导入清单')
                p = self.path(pid)
                receipt = read(p/'inputs/previews'/(token+'.json'))
                source = recorded_path(receipt['source_path'])
                if not source.resolve().is_relative_to(p/'inputs') or sha(source) != receipt['source_sha256']:
                    raise ValueError('导入原件已变化，请重新预览')
                event = p/'inputs/imports'/(token+'.json')
                if event.exists():
                    previous = read(event)
                    if previous.get('committed'):
                        self.refresh_queue(pid)
                        return {**previous, 'records':len(ws.records), 'reused': True}
                if receipt['summary']['identity_conflicts']:
                    raise ValueError('来源记录号重复，请修正清单后重新导入')
                index = copy.deepcopy(ws.index)
                known = {r['source_id']: r for r in index['records']}
                added, reused = [], []
                numbers = {r['number'] for r in known.values()}
                next_number = max([int(n) for n in numbers if n.isdigit()] or [0])+1
                original_counts = {}
                for r in receipt['records']:
                    n = r['original_number']
                    original_counts[n] = original_counts.get(n, 0)+1
                for raw in receipt['records']:
                    r = copy.deepcopy(raw)
                    old = known.get(r['source_id'])
                    if old:
                        if record_binding(old) != record_binding(r):
                            raise ValueError('来源记录号对应不同书目信息：'+r['source_id'])
                        reused.append(r['source_id'])
                        continue
                    n = r['original_number']
                    if not n.isdigit() or int(n) < 1 or n in numbers or original_counts[n] > 1:
                        while str(next_number) in numbers:
                            next_number += 1
                        n = str(next_number)
                        next_number += 1
                    r.update(number=n, import_id=token, input_sha256=receipt['source_sha256'])
                    numbers.add(n)
                    known[r['source_id']] = r
                    index['records'].append(r)
                    added.append(r['source_id'])
                if not any(x['sha256'] == receipt['source_sha256'] for x in index['inputs']):
                    index['inputs'].append({'path': str(source), 'sha256': receipt['source_sha256']})
                index['workbook']['records_sha256'] = digest(index['records'])
                index['updated_at'] = now()
                # The index is the transaction boundary. A retry reconciles a missing receipt.
                write(p/'data/project_index.json', index, immutable=False)
                ws.replace_index(index)
                result = {'preview_id': token, 'project_id': pid, 'added': added, 'reused_records': reused,
                          'records': len(index['records']), 'committed': True, 'created_at': now()}
                write(event, result, immutable=False)
                self.refresh_queue(pid)
                return result

    def refresh_queue(self, pid):
        ws = self.workspace(pid)
        groups = {}
        for r in ws.records.values():
            key = r.get('doi_key') or 'record:'+r['source_id']
            task = groups.setdefault(key, {'task_id': digest({'project': pid, 'key': key}),
                                          'doi': r.get('doi_key', ''), 'source_ids': [], 'status': 'pending'})
            task['source_ids'].append(r['source_id'])
            if not r.get('doi_key'):
                task['status'] = 'identifier_review'
        write(self.path(pid)/'acquisition/queue.json', {'tasks': list(groups.values())}, immutable=False)

    def update_record(self, pid, sid, values, internal=False):
        return self.update_records(pid,{sid:values},internal=internal)[sid]

    def update_records(self,pid,updates,internal=False,source='local_user_edit'):
        """Validate a bibliography batch, then refresh the project index/queue once."""
        if pid == LEGACY_ID:
            raise ValueError('旧项目书目基准保持只读')
        if not isinstance(updates,dict) or not updates:raise ValueError('书目更新不能为空')
        from .intake_manifest import doi_key
        with self.lock:
            ws = self.workspace(pid)
            with ws.lock:
                if ws.busy or getattr(ws, 'queued', False):
                    raise ValueError('初筛运行中，请稍后更新书目信息')
                if not internal and getattr(self,'acquisition',None) and self.acquisition.active.get(pid):
                    raise ValueError('资料获取运行中，请结束后再更改书目身份')
                index = copy.deepcopy(ws.index)
                records={r['source_id']:r for r in index['records']};changed={}
                for sid,values in updates.items():
                    r=records.get(sid)
                    if r is None:raise ValueError('文献记录不存在')
                    if not isinstance(values,dict) or set(values)-{'title','doi','pmid','year','authors','journal'}:
                        raise ValueError('只允许更新书目字段')
                    for k,v in values.items():
                        if not isinstance(v,str) or len(v)>2000:raise ValueError('书目字段无效或过长')
                        r[k]=v.strip()
                    r['doi_key']=doi_key(r.get('doi'))
                    if r.get('doi') and not r['doi_key']:raise ValueError('DOI格式无效')
                    import re
                    if r.get('pmid') and not re.fullmatch(r'[1-9]\d{3,10}',r['pmid']):raise ValueError('PMID格式无效')
                    r['intake_issues']=[x for x in r.get('intake_issues',[]) if x not in
                        ('metadata_pending','invalid_doi','missing_identifier','invalid_pmid')]
                    if not r.get('title'):r['intake_issues'].append('metadata_pending')
                    if not r.get('doi_key') and not r.get('pmid'):r['intake_issues'].append('missing_identifier')
                    r['metadata_source']=source;changed[sid]=r
                index['workbook']['records_sha256'] = digest(index['records'])
                for r in changed.values():
                    write(self.path(pid)/'inputs/metadata_events'/(uuid.uuid4().hex+'.json'), {'record': r, 'time': now()})
                write(self.path(pid)/'data/project_index.json', index, immutable=False)
                ws.replace_index(index)
                self.refresh_queue(pid)
                return changed
