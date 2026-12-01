"""Isolated project workspace with source-bound machine admission."""
from pathlib import Path
from .common import read, sha, digest, write, reuse_file_hashes
from .intake_manifest import record_binding
from .material_versions import body_binding
from .triage_workspace import Workspace
from .workbook_index import validate_index


def verification_key(workspace, sid, file_hash, *, recheck=False, config_sha=None):
    return digest({'record': record_binding(workspace.records[sid]), 'file': file_hash,
                   'config': config_sha if config_sha is not None else sha(workspace.project/'config/body_matching.yaml'),
                   'contract': 'intake-1-isotope-recheck' if recheck else 'intake-1'})


class ProjectWorkspace(Workspace):
    def __init__(self, project, runtime, pid):
        self.credential_project = runtime
        self.project_id = pid
        self.scoped_project = True
        super().__init__(project, read(project/'data/project_index.json'), {'records': []})

    def replace_index(self, index):
        self.index = validate_index(index)
        self.records = {r['source_id']: r for r in index['records']}
        self.plans.clear()

    def register(self, sid):
        value = super().register(sid)
        config_sha = sha(self.project/'config/body_matching.yaml') if value['files'] else None
        for f in value['files']:
            # Never keep an automatic assertion after the record or policy changed.
            self.decorate_registered_file(sid, f, config_sha=config_sha)
        from .final_assessment import inventory_binding
        value['supplementary_binding'] = inventory_binding(self, sid)
        return value

    def register_reader(self):
        from . import workbench_identity
        checker = Path(workbench_identity.__file__)
        fingerprints = {
            self.project/'config/body_matching.yaml': None,
            checker: None,
            checker.with_name('pdf_identity.py'): None,
        }

        def read_register(sid):
            with reuse_file_hashes(fingerprints):
                return self.register(sid)

        return read_register

    def intake_files(self, sid, config_sha):
        """Read-only list projection; full register() remains the admission path."""
        if sid not in self.records:
            raise ValueError('文献记录不存在')
        path = self.root/'register'/(sid+'.json')
        value = self.display_cache.load(path) if path.is_file() else super().register(sid)
        for file in value['files']:
            self.decorate_registered_file(sid, file, reader=self.display_cache.load, config_sha=config_sha)
        return value['files']

    def decorate_registered_file(self, sid, file, *, reader=None, config_sha=None):
        reader = reader or read
        file.pop('machine_admission', None)
        # save_register() has just inspected the actual PDF. An older intake
        # receipt must not replace that result on save, reload, freeze or plan.
        local = file.get('identity_check') or {}
        if file.get('role') == 'body' and file.get('identity_verified') is True and local.get('local_check_binding'):
            from .workbench_identity import local_check_binding
            valid = (local.get('source_id') == sid and local.get('file_sha256') == file['sha256'] and
                     local['local_check_binding'] == local_check_binding(self,sid,file['sha256'],config_sha))
            file['identity_source_id'] = sid
            file['machine_identity_issues'] = list(local['issues']) if valid else ['identity_check_stale']
            return file
        key = verification_key(self, sid, file['sha256'], config_sha=config_sha)
        recheck_key = verification_key(self, sid, file['sha256'], recheck=True, config_sha=config_sha)
        folder = self.project/'acquisition/verifications'
        p = folder/(recheck_key+'.json')
        if not p.is_file():
            p = folder/(key+'.json')
        if p.is_file():
            receipt = reader(p)
            if receipt.get('source_id') != sid or receipt.get('sha256') != file['sha256']:
                raise ValueError('核验凭证绑定异常')
            file['identity_source_id'] = sid
            file['identity_check'] = receipt['identity_check']
            file['machine_identity_issues'] = receipt['identity_check']['issues']
            prior_path=self.project/'acquisition/source_confirmations'/(key+'.json')
            prior=reader(prior_path) if prior_path.exists() else None
            if receipt['status'] == 'passed' or (prior and prior.get('verification_id')==key and prior.get('sha256')==file['sha256']):
                file['machine_admission'] = {'status': 'passed', 'source_id': sid, 'sha256': file['sha256'],
                    'verification_id': receipt['verification_id'], 'method': 'reused_source_bound_confirmation' if prior else 'strict_pdf_identity_sections_pagination',
                    'resolved_issues':prior.get('resolved_issues',[]) if prior else []}
        return file

    def body_input(self, item):
        r = item['record']
        if (not r.get('title') or any(x.startswith('formula_identity_field:') or x in
            ('invalid_doi', 'invalid_pmid', 'unsafe_source_id', 'duplicate_source_id') for x in r.get('intake_issues', []))):
            return None, None, None
        from .final_assessment import extend_input
        return extend_input(self, item, *super().body_input(item))

    def version(self, body, cache=None):
        return digest({'body_version': super().version(body, cache),
                       'assessment': body.get('_assessment_binding'), 'contract': 'final-assessment-2',
                       'qualification_code': sha(Path(__file__).with_name('qualification.py'))})

    def publish(self, item, cid, result, origin):
        result = dict(result, material_binding_version='all-materials-1' if result.get('assessment_mode') == 'final_api' else 'body-1',
                      body_binding_sha256=body_binding(self, item['record']['source_id'], item['materials']))
        return super().publish(item, cid, result, origin)

    def open_manual_review(self, sid):
        """Open an explicitly non-model review without pretending that OCR succeeded."""
        from .triage import retain
        with self.lock:
            if self.busy or getattr(self, 'queued', False):
                raise ValueError('初筛运行中，请稍后转人工审核')
            if sid not in self.records:
                raise ValueError('文献记录不存在')
            if not self.register(sid)['files']:
                raise ValueError('请先接收本篇PDF')
            old = self.current(sid)
            if old and not old['stale_materials'] and not old['stale_rules'] and old.get('technical_status') not in ('intake_ready','material_review'):
                return old
            c = self.freeze(self.records[sid]['number'])
            value = retain('已打开人工全文审阅。', ['请在本次审阅中核对PDF对应关系、版本及文献资格。'], 'manual_full_text_review')
            return self.present_result(self.publish(c['records'][0], c['collection_id'], value, 'manual_full_text_review'))
