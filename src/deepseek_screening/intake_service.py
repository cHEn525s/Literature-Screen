"""Recoverable PDF copy -> verify -> register pipeline, with immutable receipts."""
import hashlib
import uuid
from pathlib import Path

from .common import recorded_path, read, write, sha, now, digest, safe_id, owned
from .intake_manifest import record_binding
from .pdf_identity import inspect_pdf, config as identity_config
from .body_matching import match_facts
from .project_workspace import verification_key
from .material_versions import body_binding, identity_admitted

MAX_PDF = 40*1024*1024


def has_received_pdf(files):
    """Receiving a body or candidate PDF completes acquisition, not review."""
    return any(f.get('role') in ('body', 'candidate') and
               recorded_path(f.get('path') or f.get('original_name', '')).suffix.lower() == '.pdf'
               for f in files)


def body_completion_state(workspace):
    path = workspace.project/'acquisition/manual_download_completion.json'
    return read(path) if path.is_file() else {'records': {}}


def body_download_status(record, files, completion):
    # Existing files always take precedence over an earlier declaration of absence.
    if has_received_pdf(files):
        return 'received'
    prior = completion.get('records', {}).get(record['source_id'], {})
    return ('unobtainable' if prior.get('record_binding') == record_binding(record)
            else 'manual')


class IntakeService:
    def __init__(self, workspace):
        self.ws = workspace
        if not getattr(workspace, 'scoped_project', False):
            raise ValueError('请在独立项目中接收资料')

    def receive(self, name, content, source_id=None, source='manual_upload', source_url=''):
        if not isinstance(content, bytes) or not content or len(content) > MAX_PDF:
            raise ValueError('PDF为空或超过40MB')
        if len(str(name)) > 500 or len(str(source_url)) > 4000:
            raise ValueError('文件名或来源地址过长')
        h = hashlib.sha256(content).hexdigest()
        ws = self.ws
        with ws.lock:
            if ws.busy or getattr(ws, 'queued', False):
                raise ValueError('本项目初筛运行中，请结束后再入库')
            if source_id is not None and source_id not in ws.records:
                raise ValueError('文献记录不存在')
            staged = ws.project/'acquisition/objects'/(h+'.pdf')
            staged.parent.mkdir(parents=True, exist_ok=True)
            if staged.exists() and sha(staged) != h:
                raise ValueError('接收缓存内容异常')
            if not staged.exists():
                with staged.open('xb') as f:
                    f.write(content)
            if b'%PDF-' not in content[:1024]:
                return self._unmatched(staged, h, name, source, source_url, 'rejected', ['not_pdf_bytes'], [])
            facts = inspect_pdf(staged, identity_config(ws.project))
            if source_id:
                targets = [source_id]
            else:
                matches = match_facts(facts, ws.index, identity_config(ws.project))
                candidates = matches.get('candidates', [])
                targets = [matches['matched_source_id']] if matches.get('matched_source_id') else []
                # A single DOI retrieval can supply several original list rows.
                if not targets and candidates:
                    hits = [c['source_id'] for c in candidates if c.get('doi_match')]
                    keys = {ws.records[s].get('doi_key') for s in hits}
                    if hits and len(keys) == 1 and None not in keys and '' not in keys:
                        targets = hits
                if not targets:
                    return self._unmatched(staged, h, name, source, source_url, 'unmatched',
                                           matches.get('blockers') or ['record_assignment_required'], candidates)
            results = []
            for sid in targets:
                try:
                    results.append(self._attach(sid, staged, facts, name, source, source_url))
                except Exception as e:
                    write(ws.project/'receipts/intake_failures'/(uuid.uuid4().hex+'.json'),
                          {'source_id': sid, 'sha256': h, 'stage': 'registration_pending', 'time': now()})
                    # Retry reuses the content object and the versioned verification.
                    raise ValueError('文件已接收，登记尚未完成；可重新提交同一PDF继续入库。') from e
            pending=ws.project/'acquisition/unmatched'/(h+'.json')
            if pending.exists():
                value=read(pending)
                write(pending,{**value,'status':'assigned','assigned_source_ids':targets,
                               'assigned_source_id':targets[0],'assigned_at':now()},immutable=False)
            return {'sha256': h, 'results': results, 'assigned': targets}

    def _unmatched(self, staged, h, name, source, url, status, issues, candidates):
        value = {'file_id': h, 'sha256': h, 'path': str(staged), 'original_name': Path(name).name,
                 'source': str(source)[:100], 'source_url': str(url), 'status': status,
                 'issues': issues, 'candidates': candidates, 'received_at': now()}
        p = self.ws.project/'acquisition/unmatched'/(h+'.json')
        if not p.exists():
            write(p, value)
        elif read(p).get('status') == 'removed':
            # Explicitly submitting the file again restores it to the inbox.
            write(p, {**read(p), **value, 'resubmitted_at': now()}, immutable=False)
        return value

    def remove_unmatched(self, file_id):
        if not isinstance(file_id, str) or len(file_id) != 64 or any(c not in '0123456789abcdef' for c in file_id):
            raise ValueError('文件编号无效')
        with self.ws.lock:
            path = self.ws.project/'acquisition/unmatched'/(file_id+'.json')
            if not path.is_file():
                raise ValueError('待关联文件不存在，请刷新列表')
            receipt = read(path)
            if receipt['status'] == 'assigned':
                raise ValueError('文件已关联文献，不能从待关联列表移除')
            if receipt['status'] != 'removed':
                write(path, {**receipt, 'status': 'removed', 'removed_at': now()}, immutable=False)
            return {'file_id': file_id, 'status': 'removed'}

    def assign(self, file_id, sid):
        if not isinstance(file_id, str) or len(file_id) != 64 or any(c not in '0123456789abcdef' for c in file_id):
            raise ValueError('文件编号无效')
        receipt = read(self.ws.project/'acquisition/unmatched'/(file_id+'.json'))
        if receipt['status'] == 'removed':
            raise ValueError('文件已从待关联列表移除；需要时可重新上传')
        if receipt['status'] == 'rejected':
            raise ValueError('此文件不是有效PDF，请补交')
        path = owned(self.ws.project, 'acquisition/objects/'+file_id+'.pdf')
        if sha(path) != file_id:
            raise ValueError('待匹配文件已变化')
        result = self.receive(receipt['original_name'], path.read_bytes(), sid, receipt['source'], receipt['source_url'])
        write(self.ws.project/'acquisition/unmatched'/(file_id+'.json'),
              {**receipt, 'status': 'assigned', 'assigned_source_id': sid}, immutable=False)
        return result

    def _attach(self, sid, staged, facts, name, source, url):
        ws = self.ws
        safe_id(sid)
        h = facts['file_sha256']
        record = ws.records[sid]
        key = verification_key(ws, sid, h)
        base_receipt = ws.project/'receipts/intake'/(key+'.json')
        previous = read(base_receipt) if base_receipt.exists() else {}
        source_confirmation = ws.project/'acquisition/source_confirmations'/(key+'.json')
        recheck_key = verification_key(ws, sid, h, recheck=True)
        recheck_receipt = base_receipt.with_name(recheck_key+'.json')
        reg = ws.register(sid)
        existing = next((f for f in reg['files'] if f['sha256'] == h), None)
        if recheck_receipt.exists() or (source == 'recheck' and existing and existing['role'] in ('body', 'candidate')
                                        and previous.get('status') == 'needs_review'):
            key = recheck_key
        final_receipt = base_receipt.with_name(key+'.json')
        if final_receipt.exists() and existing:
            receipt = read(final_receipt)
            sources = list(dict.fromkeys([*receipt.get('sources', []), receipt.get('source', ''), str(source)[:100]]))
            upgraded=source_confirmation.exists() and receipt['status']!='ready'
            if not upgraded and recorded_path(existing['path']).is_file() and sha(existing['path']) == h:
                if receipt.get('sources') != sources:
                    receipt = {**receipt, 'sources': sources}
                    write(final_receipt, receipt, immutable=False)
                return {**receipt, 'role': existing['role'], 'reused': True}
        path = ws.project/'library'/sid/(h[:24]+'.pdf')
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and sha(path) != h:
            raise ValueError('库文件名称冲突')
        if not path.exists():
            with path.open('xb') as f:
                f.write(staged.read_bytes())
        if sha(path) != h:
            raise ValueError('复制后的文件哈希不符')
        # Per-record matching handles duplicate DOI rows without merging their identity.
        match = match_facts(facts, {**ws.index, 'records': [record]}, identity_config(ws.project), [sid])
        from .workbench_identity import check_identity
        diagnostic = check_identity(ws, sid, path)
        passed = (match['file_status'] == 'ready_candidate' or source_confirmation.exists()) and not record.get('intake_issues')
        problems = list(dict.fromkeys(match['blockers'] + record.get('intake_issues', [])))
        if match.get('matched_source_id') != sid:
            problems.append('record_identity_not_established')
        verification = {'verification_id': key, 'source_id': sid, 'sha256': h,
                        'record_binding': record_binding(record), 'status': 'passed' if passed else 'needs_review',
                        'identity_check': diagnostic, 'match': match, 'checked_at': now(), 'problems': problems}
        vp = ws.project/'acquisition/verifications'/(key+'.json')
        if not vp.exists():
            write(vp, verification)
        other_body = next((f for f in reg['files'] if f['role'] == 'body' and f['sha256'] != h), None)
        # File type and identity verification are independent at intake.
        role = existing['role'] if existing else 'candidate' if other_body else 'body'
        # A verified replacement can take over the provisional default.
        replaced_hash = None
        if (role == 'candidate' and passed and other_body and not identity_admitted(other_body)
                and not other_body.get('complete_verified')):
            replaced_hash = other_body['sha256']
            other_body = None
        if role == 'candidate' and passed and not other_body:
            role = 'body'
        file = {**(existing or {}), 'path': str(path), 'sha256': h, 'role': role,
                'original_name': Path(name).name, 'obtained': True,
                'identity_verified': bool((existing or {}).get('identity_verified')),
                'complete_verified': bool((existing or {}).get('complete_verified')),
                'identity_evidence': (existing or {}).get('identity_evidence', '')}
        files = [{**f, 'role': 'candidate'} if f['sha256'] == replaced_hash else f
                 for f in reg['files'] if f['sha256'] != h] + [file]
        saved = ws.save_register(sid, files, reg['attachment_status'], reg.get('notes', ''))
        admitted = next(f for f in saved['files'] if f['sha256'] == h)
        receipt = {'project_id': ws.project_id, 'source_id': sid, 'sha256': h,
                   'path': str(path), 'original_name': Path(name).name, 'source': str(source)[:100],
                   'source_url': str(url), 'verification_id': key, 'received_at': now(),
                   'status': 'version_review' if other_body else 'ready' if passed else 'needs_review',
                   'problems': problems, 'role': role}
        previous = read(final_receipt) if final_receipt.exists() else previous
        receipt['sources'] = list(dict.fromkeys([*previous.get('sources', []),
                                                *([previous['source']] if previous.get('source') else []),
                                                str(source)[:100]]))
        write(final_receipt, receipt, immutable=False)
        write(ws.project/'library'/sid/'来源与核验记录.json', {'files': [
            {'sha256': f['sha256'], 'path': str(recorded_path(f['path']).relative_to(ws.project)),
             'role': f['role'], 'original_name': f.get('original_name', '')} for f in saved['files']],
             'latest_receipt': str(final_receipt.relative_to(ws.project))}, immutable=False)
        old = ws.current(sid)
        if not old or old['stale_materials']:
            from .triage import retain
            c = ws.freeze(record['number'])
            result = retain('正文已入库，可开始初筛或人工审核。' if passed else '资料已接收，正文身份或完整性仍待核验。',
                            problems, 'intake_ready' if passed else 'material_review')
            ws.publish(c['records'][0], c['collection_id'], result, 'intake')
        return receipt

    def reuse_confirmed(self,sid,source_record,source_file,source_register_path):
        """Reuse an actual historical human confirmation, never fabricate a new one."""
        from .pdf_identity import title_score
        from .triage_workspace import identity_blocked,complete_for_assessment
        from .intake_manifest import doi_key
        from .workbench_identity import check_identity
        current=self.ws.records[sid]
        if (not source_file.get('identity_verified') or not complete_for_assessment(source_file) or identity_blocked(source_file)
            or doi_key(current.get('doi'))!=doi_key(source_record.get('doi'))
            or title_score(current.get('title'),source_record.get('title',''))<.94
            or (current.get('pmid') and source_record.get('pmid') and current['pmid']!=source_record['pmid'])):
            return None
        path=recorded_path(source_file['path'])
        if not path.is_file() or sha(path)!=source_file['sha256']:return None
        import json
        register_bytes=recorded_path(source_register_path).read_bytes()
        source_register=json.loads(register_bytes.decode('utf-8-sig'))
        if not any(f==source_file for f in source_register['files']):return None
        diagnostic=check_identity(self.ws,sid,path)
        if set(diagnostic['issues'])-set(source_file.get('machine_identity_issues',[])):return None
        key=verification_key(self.ws,sid,source_file['sha256'])
        receipt={'verification_id':key,'source_id':sid,'sha256':source_file['sha256'],
                 'method':'reused_source_bound_confirmation','confirmed_at_source':source_file.get('registered_at'),
                 'source_record':source_record,'source_file_confirmation':source_file,
                 'source_register_path':str(source_register_path),'source_register_sha256':hashlib.sha256(register_bytes).hexdigest(),
                 'resolved_issues':diagnostic['issues'],'reused_at':now()}
        p=self.ws.project/'acquisition/source_confirmations'/(key+'.json')
        if not p.exists():write(p,receipt)
        return self.receive(source_file.get('original_name',path.name),path.read_bytes(),sid,'existing_source_bound_confirmation')

    def records(self, source_ids=None):
        result = []
        completion = body_completion_state(self.ws)
        # Only matched intake receipts count as manual supplementation; unmatched uploads do not.
        manual_sources = {'manual_upload', 'project_manual_inbox'}
        manual_hashes = {}
        for path in (self.ws.project/'receipts/intake').glob('*.json'):
            receipt = self.ws.display_cache.load(path)
            if manual_sources.intersection([receipt.get('source', ''), *receipt.get('sources', [])]):
                manual_hashes.setdefault(receipt['source_id'], set()).add(receipt['sha256'])
        records = self.ws.records.values() if source_ids is None else (self.ws.records[s] for s in source_ids)
        matching_sha = sha(self.ws.project/'config/body_matching.yaml')
        for r in records:
            files = self.ws.intake_files(r['source_id'], matching_sha)
            bodies = [f for f in files if f['role'] == 'body']
            from .triage_workspace import complete_for_assessment, identity_blocked
            ready = len(bodies) == 1 and identity_admitted(bodies[0]) and not identity_blocked(bodies[0]) and complete_for_assessment(bodies[0])
            manual_count = len({f['sha256'] for f in files
                                if has_received_pdf([f]) and f['sha256'] in manual_hashes.get(r['source_id'], set())})
            result.append({**r, 'files': files, 'ready': ready, 'manual_pdf_count': manual_count,
                           'pdf_download_status': body_download_status(r, files, completion),
                           'status': 'ready' if ready else 'needs_review' if files else 'missing'})
        unmatched = [self.ws.display_cache.load(p) for p in (self.ws.project/'acquisition/unmatched').glob('*.json')] if source_ids is None else []
        return {'records': result, 'unmatched': [f for f in unmatched if f['status'] not in ('assigned', 'removed')],
                'summary': {'records': len(result), 'ready': sum(r['ready'] for r in result),
                            'registered_files': sum(len(r['files']) for r in result),
                            'unique_pdf_contents': len({f['sha256'] for r in result for f in r['files']}),
                            'pending_verification': sum(r['status']=='needs_review' for r in result),
                            'missing': sum(r['status'] == 'missing' for r in result)}}

    def recheck(self, sid):
        if sid not in self.ws.records:
            raise ValueError('文献记录不存在')
        results=[]
        for f in self.ws.register(sid)['files']:
            if f['role'] not in ('body', 'candidate') or recorded_path(f['path']).suffix.lower() != '.pdf':
                continue
            path=recorded_path(f['path']).resolve()
            if not path.is_relative_to(self.ws.project/'library') or sha(path)!=f['sha256']:
                raise ValueError('库文件已变化，请重新接收')
            results.append(self.receive(f.get('original_name',path.name),path.read_bytes(),sid,'recheck'))
        return {'results':results}

    def complete_manual_download(self):
        """Close only currently missing PDFs, bound to the exact current records."""
        with self.ws.lock:
            rows = self.records()['records']
            value = body_completion_state(self.ws)
            marked = [r for r in rows if not has_received_pdf(r['files'])]
            event = {'action': 'manual_body_download_completed', 'at': now(),
                     'reviewer': 'user', 'source_ids': [r['source_id'] for r in marked],
                     'numbers': [r['number'] for r in marked]}
            for record in marked:
                value['records'][record['source_id']] = {
                    'record_binding': record_binding(record), 'at': event['at'],
                    'status': 'unobtainable', 'reviewer': 'user'}
            value['last_completion'] = event
            write(self.ws.project/'acquisition/manual_download_events'/(uuid.uuid4().hex+'.json'), event)
            write(self.ws.project/'acquisition/manual_download_completion.json', value, immutable=False)
            return {'marked': len(marked), 'numbers': event['numbers'], 'scope': 'project'}

    def scan_inbox(self):
        results=[];errors=[]
        inbox=(self.ws.project/'manual_inbox').resolve()
        paths=sorted(inbox.glob('*.pdf'))[:100]
        for p in paths:
            if not p.resolve().is_relative_to(inbox):
                errors.append({'name':p.name,'error':'补件路径超出项目目录'});continue
            try:
                results.append(self.receive(p.name,p.read_bytes(),source='project_manual_inbox'))
            except (ValueError,OSError):
                errors.append({'name':p.name,'error':'接收失败，请核对文件与项目状态'})
        return {'processed':len(paths),'results':results,'errors':errors}
