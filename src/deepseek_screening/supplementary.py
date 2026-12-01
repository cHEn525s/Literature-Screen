"""Source-bound supplementary inventory and recoverable acquisition.

Discovery, possession, content review and article eligibility remain separate.
"""
import hashlib
import copy
import uuid
import re
import threading
import urllib.parse
from pathlib import Path, PurePosixPath

from . import supplementary_sources as sources
from .supplementary_sources import article_links
from .attachment_status import (
    ATTACHMENT_CLUE, ATTACHMENT_GAPS, _non_result_proof,
    action_state, attachment_available, attachment_items, attachment_summary,
)
from .common import recorded_path, digest, now, read, safe_id, sha, write
from .intake_manifest import doi_key

MAX_FILE = 500 * 1024 * 1024
TYPES = {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.txt',
         '.csv', '.rtf', '.zip', '.png', '.jpg', '.jpeg', '.tif', '.tiff'}
MENTION = re.compile(r'(?i)\b(?:supplement(?:ary|al)?|supporting|appendix|additional\s+(?:file|data))\b')


def file_kind(name, content, size=None):
    suffix = Path(name).suffix.lower()
    if suffix not in TYPES:
        raise ValueError('暂不支持此附件格式')
    if not content or (len(content) if size is None else size) > MAX_FILE:
        raise ValueError('附件为空或超过500MB')
    if re.match(br'(?i)\s*(?:<!doctype\s+html|<html[\s>]|<head[\s>]|<body[\s>])',
                content[:1024].removeprefix(b'\xef\xbb\xbf')):
        raise ValueError('下载返回网页而非附件')
    signatures = {'.pdf': b'%PDF-', '.zip': b'PK', '.docx': b'PK', '.xlsx': b'PK',
                  '.pptx': b'PK', '.png': b'\x89PNG', '.jpg': b'\xff\xd8', '.jpeg': b'\xff\xd8'}
    if suffix in signatures and not content.startswith(signatures[suffix]):
        raise ValueError('附件内容与文件格式不符')
    return suffix


def inventory_id(sid, name):
    key = Path(str(name).replace('\\', '/')).name.casefold().strip()
    return 'si_' + digest({'source_id': sid, 'name': key})[:20]


class SupplementaryManager:
    def __init__(self, registry, acquisition):
        self.registry = registry
        self.acquisition = acquisition
        self.lock = threading.RLock()
        self.active = {}
        self.pauses = {}
        self.jobs = {}
        self.classifying = {}
        self.classification_queue = {}
        self.si_sessions = {}
        from .existing_attachment_review import ExistingAttachmentReview
        self.content_review = ExistingAttachmentReview(self)
        from .display_cache import DisplayJsonCache
        self.display_cache = DisplayJsonCache()

    def _path(self, ws, sid):
        safe_id(sid)
        return ws.project / 'supplementary/records' / (sid + '.json')

    def _empty(self, ws, sid):
        return {'version': 1, 'source_id': sid, 'project_id': ws.project_id,
                'pmcid': '', 'sources': [], 'clues': [], 'items': [],
                'publisher_review': 'pending', 'publisher_reviewed_at': '',
                'updated_at': '', 'last_error': ''}

    def _load(self, ws, sid, *, display=False):
        if sid not in ws.records:
            raise ValueError('文献记录不存在')
        path = self._path(ws, sid)
        return (self.display_cache.load(path) if display else read(path)) if path.is_file() else self._empty(ws, sid)

    def _save(self, ws, value):
        self._resolve_manual_verification(value)
        value['updated_at'] = now()
        write(self._path(ws, value['source_id']), value, immutable=False)

    def _sync_register(self, ws, value):
        """Expose reviewed result files in the existing workbench, preserving history."""
        if not getattr(ws, 'scoped_project', False) or not hasattr(ws, 'save_register'):
            return
        sid = value['source_id']
        register = ws.register(sid)
        files = [dict(f) for f in register['files']]
        changed = False
        for item in value['items']:
            prior = item.get('registered_path', '')
            if item.get('registered_by_supplementary') and prior and prior != item.get('path'):
                previous = next((f for f in files if f['path'] == prior), None)
                if previous and previous['role'] == 'attachment':
                    previous['role'] = 'candidate'
                    changed = True
                item['registered_by_supplementary'] = False
                item['registered_path'] = ''
            path = item.get('path', '')
            target = next((f for f in files if f['path'] == path), None) if path else None
            selected = (item['download_status'] == 'obtained' and
                        item['classification'] in ('results', 'mixed'))
            if selected and path and recorded_path(path).is_file():
                if target is None:
                    files.append({'path': path, 'sha256': item['sha256'], 'role': 'attachment',
                                  'original_name': item.get('original_name') or item['name'],
                                  'identity_verified': False, 'complete_verified': False,
                                  'identity_evidence': '逐份附件台账：' + item['item_id']})
                    item['registered_by_supplementary'] = True
                    item['registered_path'] = path
                    changed = True
                elif target['role'] == 'candidate':
                    target['role'] = 'attachment'
                    item['registered_by_supplementary'] = True
                    item['registered_path'] = path
                    changed = True
            elif item.get('registered_by_supplementary') and target and target['role'] == 'attachment':
                target['role'] = 'candidate'
                item['registered_by_supplementary'] = False
                item['registered_path'] = ''
                changed = True
        projected = self._project_value(ws, {**value, 'updated_at': value['updated_at'] or now()}, files)
        summary = attachment_summary(projected)
        status = register['attachment_status']
        if summary['status'] == 'missing':
            status = 'missing'
        elif summary['status'] == 'partial':
            status = 'partial'
        elif summary['status'] == 'content_pending':
            status = 'obtained_unclassified'
        elif summary['result_items']:
            status = 'results_obtained'
        elif summary['status'] == 'checked_none':
            status = 'checked_none'
        elif summary['status'] == 'complete' and value['items']:
            status = 'only_non_result'
        if changed or status != register['attachment_status']:
            ws.save_register(sid, files, status, register.get('notes', ''),preserve_review_history=True)

    def _item(self, value, item_id):
        return next((item for item in value['items'] if item['item_id'] == item_id or
                     any(alias['item_id'] == item_id for alias in item.get('acquisition_aliases', []))), None)

    def _merge(self, value, name, *, label='', source='', source_page='', file_url='', locator=''):
        sid = value['source_id']
        name = Path(str(name).replace('\\', '/')).name[:500]
        if not name:
            return None
        key = inventory_id(sid, name)
        if source != '人工补充' and key in value.get('removed_item_ids', []):
            return {'download_status':'removed', 'file_url':'', 'item_id':key}
        item = self._item(value, key)
        if item is None:
            item = {'item_id': key, 'name': name, 'label': label or name, 'sources': [],
                    'source_page': '', 'file_url': '', 'publisher_source_page': '',
                    'publisher_file_url': '', 'locator': '', 'path': '', 'sha256': '',
                    'download_status': 'missing', 'download_error': '', 'content_hint': '',
                    'classification': 'pending', 'classified_at': '', 'classification_evidence': ''}
            value['items'].append(item)
            if value.get('publisher_review') in ('list_confirmed', 'none_confirmed'):
                value['publisher_review'] = 'pending'
                value['publisher_reviewed_at'] = ''
        if label and item['label'] == item['name']:
            item['label'] = label
        if source and source not in item['sources']:
            item['sources'].append(source)
        for k, v in (('source_page', source_page), ('file_url', file_url), ('locator', locator)):
            if v and not item[k]:
                item[k] = v
        if source.startswith('出版社'):
            if source_page:
                item['publisher_source_page'] = source_page
            if file_url:
                item['publisher_file_url'] = file_url
        return item

    def _store_bytes(self, ws, suffix, blob, file_hash):
        dest = ws.project / 'supplementary/objects' / (file_hash + suffix)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            if sha(dest) != file_hash:
                raise ValueError('附件对象哈希异常')
        else:
            with dest.open('xb') as out:
                try:
                    out.write(blob)
                except OSError:
                    out.close()
                    dest.unlink(missing_ok=True)
                    raise
        return dest

    @staticmethod
    def _record_acquisition_failure(item, source, reason):
        if item['download_status'] == 'removed':
            return
        reason = str(reason).strip()[:2000]
        failures = item.setdefault('acquisition_failures', [])
        if not any(row['source'] == source and row['reason'] == reason for row in failures):
            failures.append({'source': source, 'reason': reason, 'at': now()})
        if item['download_status'] != 'obtained':
            item['download_error'] = reason

    def _retire_attachment_binding(self, ws, value, item, action):
        sid = value['source_id']
        write(ws.project/'supplementary/adjustments'/(uuid.uuid4().hex+'.json'),
              {'action': action, 'source_id': sid, 'item': item, 'at': now()})
        paths = {item.get('path'), item.get('registered_path')}-{None, ''}
        if not paths:
            return
        other_paths = {x.get('path') for x in value['items'] if x is not item}
        register = ws.register(sid)
        files = [f for f in register['files'] if not
                 (f['path'] in paths-other_paths and f['role'] in ('attachment', 'candidate'))]
        if files != register['files']:
            ws.save_register(sid, files, register['attachment_status'], register.get('notes', ''),
                             preserve_review_history=True)
        item.update(registered_by_supplementary=False, registered_path='')

    def _receive(self, ws, value, item, name, *, source, via, content=None, path=None,
                 copy_file=False, file_url='', replace=False):
        """Validate and register one candidate, or add a source to its existing item."""
        if item['download_status'] == 'removed':
            return False
        name = PurePosixPath(str(name).replace('\\', '/')).name[:500]
        if path is not None:
            path = recorded_path(path).resolve()
            size = path.stat().st_size
            with path.open('rb') as stream:
                suffix = file_kind(name, stream.read(1024), size)
                if copy_file:
                    stream.seek(0)
                    content = stream.read(MAX_FILE + 1)
                    file_kind(name, content)
        else:
            suffix = file_kind(name, content)
        file_hash = hashlib.sha256(content).hexdigest() if content is not None else sha(path)
        # Retrying the same existing item must not collapse independently reviewed legacy records.
        if item.get('sha256') == file_hash and self._available(item, verify=True):
            canonical = item
        else:
            canonical = next((other for other in value['items'] if other is not item
                              and other.get('sha256') == file_hash and self._available(other, verify=True)), None)
        if not replace and item.get('sha256') and item['sha256'] != file_hash:
            # A provider may reuse a filename. Keep the previously registered document.
            filename = PurePosixPath(name)
            item = canonical or self._merge(
                value, filename.stem[:430]+'_'+file_hash[:16]+filename.suffix,
                label=item.get('label', ''), source=source, source_page=item.get('source_page', ''),
                file_url=file_url or item.get('file_url', ''), locator=item.get('locator', ''))
            if item['download_status'] == 'removed':
                return False
        if canonical is not None and canonical is not item:
            if item.get('sha256'):
                self._retire_attachment_binding(ws, value, item, 'merge_duplicate_attachment')
            aliases = canonical.setdefault('acquisition_aliases', [])
            aliases.append({k: copy.deepcopy(item[k]) for k in (
                'item_id', 'name', 'label', 'sources', 'source_page', 'file_url', 'publisher_source_page',
                'publisher_file_url', 'locator', 'obtainability_review', 'download_error',
                'acquisition_failures') if k in item})
            aliases.extend(item.get('acquisition_aliases', []))
            value['items'].remove(item)
        elif canonical is None:
            destination = self._store_bytes(ws, suffix, content, file_hash) if content is not None else path
            if item.get('sha256') != file_hash:
                if item.get('sha256') or item.get('non_result_resolution'):
                    self._retire_attachment_binding(ws, value, item, 'replace')
                for field in ('classification_sha256', 'classification_rules_sha256',
                              'classification_quote_spans', 'classification_validation_version',
                              'classification_validation_error', 'classification_review_event',
                              'non_result_resolution', 'archive_expanded', 'acquisition_aliases'):
                    item.pop(field, None)
                item.update(classification='pending', classified_at='', classification_evidence='',
                            classification_origin='', revision=item.get('revision', 0)+1)
            item.update(path=str(destination), sha256=file_hash, download_status='obtained',
                        original_name=name, content_hint='', download_error='', obtained_at=now(),
                        obtained_via=via)
        destination_item = canonical if canonical is not None else item
        destination_item['sources'] = list(dict.fromkeys([
            *destination_item.get('sources', []), *item.get('sources', []), source]))
        if file_url:
            if source.startswith('出版社'):
                destination_item['publisher_file_url'] = file_url
            if not destination_item.get('file_url'):
                destination_item['file_url'] = file_url
        return canonical is None

    def _receive_or_record(self, ws, value, item, name, *, source, **data):
        try:
            return self._receive(ws, value, item, name, source=source, **data)
        except (OSError, ValueError) as error:
            self._record_acquisition_failure(item, source, str(error))
            return False

    def _seed_existing(self, ws, value):
        sid = value['source_id']
        register = ws.register(sid)
        for f in register.get('files', []) + register.get('imported_attachments', []):
            if f.get('role') != 'attachment' and f.get('kind') != 'attachments':
                continue
            path = recorded_path(f.get('path') or '')
            if path.is_file() and path.suffix.lower() in TYPES:
                name = f.get('original_name') or path.name
                item = self._merge(value, name, source='现有工作台文件',
                                   source_page=f.get('url') or article_links(ws.records[sid])['publisher'])
                self._receive_or_record(ws, value, item, path.name, source='现有工作台文件',
                                        via='local_path', path=path)
        if not getattr(ws, 'scoped_project', False):
            return
        state_path = ws.project / 'acquisition/state.json'
        if not state_path.is_file():
            return
        for task in read(state_path).get('tasks', []):
            if sid not in task.get('source_ids', []):
                continue
            for attempt in task.get('attempts', []):
                for item in attempt.get('supplementary_files', []):
                    path = Path(item)
                    if (path.is_file() and path.resolve().is_relative_to(ws.project.resolve())
                            and path.suffix.lower() in TYPES and path.stat().st_size <= MAX_FILE):
                        self._seed_candidate(ws, value, path, path.name, 'ScanSci已下载候选')
                for item in attempt.get('additional_files', []):
                    if not isinstance(item, dict):
                        continue
                    path = recorded_path(item.get('path') or '')
                    if path.is_file() and path.suffix.lower() in TYPES and path.stat().st_size <= MAX_FILE:
                        self._seed_candidate(ws, value, path, item.get('name') or path.name,
                                             'Zotero额外文件候选', item.get('url', ''))

    def _seed_candidate(self, ws, value, path, name, source, url=''):
        item = self._merge(value, name, source=source, file_url=url,
                           source_page=article_links(ws.records[value['source_id']])['publisher'])
        if item is not None:
            self._receive_or_record(ws, value, item, path.name, source=source,
                                    via='platform_candidate', path=path, copy_file=True)

    def _body_clues(self, ws, value):
        clues = []
        value['body_read_error'] = ''
        for file in ws.register(value['source_id']).get('files', []):
            if file.get('role') not in ('body', 'candidate') or any(x.get('path') == file.get('path') for x in value['items']):
                continue
            path = recorded_path(file['path'])
            if not path.is_file() or path.suffix.lower() != '.pdf':
                continue
            try:
                from .supplementary_content import pdf_pages
                pages = pdf_pages(path)
                if not any(text.strip() for text in pages):
                    raise ValueError('empty text')
                for page_no, text in enumerate(pages, 1):
                    for match in list(MENTION.finditer(text))[:3]:
                        snippet = ' '.join(text[max(0, match.start()-65):match.end()+110].split())
                        clues.append({'page': page_no, 'quote': snippet[:260], 'file_sha256': file.get('sha256', '')})
                    if len(clues) >= 12:
                        break
            except Exception:
                value['body_read_error'] = '正文文字读取失败'
        value['clues'] = clues

    def _europe_pmc(self, ws, value):
        sid = value['source_id']
        pmcid, refs, package_url = sources.europe_pmc_references(ws.records[sid], value['sources'])
        if pmcid is not None:
            value['pmcid'] = pmcid
        for ref in refs:
            self._merge(value, ref['name'], label=ref['label'], source=ref['source'],
                        source_page=ref['page'], file_url=ref['file_url'], locator=ref['locator'])
        if not package_url:
            return
        names = (ref['name'] for ref in refs if ref['href'] and
                 self._item(value, inventory_id(sid, ref['name'])) is not None)
        try:
            for name, content, error in sources.europe_pmc_package(package_url, names, MAX_FILE):
                item = self._item(value, inventory_id(sid, name))
                if error:
                    self._record_acquisition_failure(item, 'Europe PMC附件包', error)
                else:
                    self._receive_or_record(ws, value, item, name, source='Europe PMC附件包',
                                            via='europe_pmc', content=content)
            value['sources'].append({'name': 'Europe PMC附件包', 'status': 'checked', 'url': package_url,
                                     'checked_at': now()})
        except Exception as error:
            value['sources'].append({'name': 'Europe PMC附件包', 'status': 'unavailable', 'url': package_url,
                                     'checked_at': now(), 'error': type(error).__name__})
            for ref in refs:
                item = self._item(value, inventory_id(sid, ref['name']))
                if item:
                    self._record_acquisition_failure(item, 'Europe PMC附件包',
                                                     f'开放附件包不可用：{error}')

    def _publisher(self, ws, value):
        landing = sources.publisher_landing(ws.records[value['source_id']], value['sources'])
        if landing is None:
            return
        page_url, raw = landing
        value['publisher_landing_url'] = page_url

        def receive_dynamic(name, label, source_page, href, final_url, content):
            item = self._merge(value, name, label=label or name, source='出版社动态附件链接',
                               source_page=source_page, file_url=href)
            self._receive_or_record(ws, value, item, name, source='出版社直接下载',
                                    via='publisher', file_url=final_url, content=content)

        direct_links = sources.publisher_links(page_url, raw, value['sources'], receive_dynamic,
                                               formats=TYPES, max_file=MAX_FILE)
        for name, label, source_page, href in direct_links:
            item = self._merge(value, name, label=label or name, source='出版社附件链接',
                               source_page=source_page, file_url=href)
            if item['download_status'] in ('obtained','removed','unobtainable'):
                continue
            try:
                final_url, blob = sources.fetch_publisher_attachment(href, MAX_FILE)
                self._receive_or_record(ws, value, item, name, source='出版社直接下载',
                                        via='publisher', file_url=final_url, content=blob)
            except Exception as error:
                self._record_acquisition_failure(item, '出版社直接下载', f'出版社直链未取得：{error}')

    def scan_one(self, ws, sid):
        with ws.lock:
            value = self._load(ws, sid)
            value['sources'] = []
            value['last_error'] = ''
            self._seed_existing(ws, value)
            self._body_clues(ws, value)
            try:
                self._europe_pmc(ws, value)
            except Exception as error:
                value['last_error'] = type(error).__name__
                value['sources'].append({'name': 'Europe PMC', 'status': 'unavailable', 'checked_at': now(),
                                         'error': type(error).__name__})
            try:
                self._publisher(ws, value)
            except Exception as error:
                value['sources'].append({'name': '出版社页面', 'status': 'unavailable', 'checked_at': now(),
                                         'error': type(error).__name__})
            self._sync_register(ws, value)
            self._save(ws, value)
            return value

    def _available(self, item, verify=False):
        return attachment_available(item, verify=verify)

    def _resolve_manual_verification(self,value):
        if not value.get('si_verification'):return
        manual=any(x.get('obtained_via') in ('manual_upload','local_path') and
                   (x['available'] if 'available' in x else self._available(x)) for x in value['items'])
        if manual:
            value['si_verification_resolved']={'reason':'manual_attachment_received','at':now(),
                                              'previous':value['si_verification']}
            value['si_verification']=None
            if value.get('last_error')=='ScanSci等待人工验证':value['last_error']=''

    def _action(self,ws,sid):
        files = ws.register(sid)['files']
        return action_state(self._project_value(ws, self._load(ws, sid), files), files)

    def save_preparation_materials(self, pid, sid, files, attachment_status=None, notes=None, *, removed_files=None):
        """Commit explicit editor removals to the source inventory as well as the register."""
        removed_files = [] if removed_files is None else removed_files
        if not isinstance(removed_files, list) or len(removed_files) > 100:
            raise ValueError('移除文件清单无效')
        removed = set()
        for file in removed_files:
            if not isinstance(file, dict) or not file.get('path') or not re.fullmatch(r'[0-9a-f]{64}', str(file.get('sha256', ''))):
                raise ValueError('移除文件须包含原路径与校验值，请刷新后重试')
            removed.add((str(recorded_path(file['path']).resolve()).casefold(), file['sha256']))
        ws = self.registry.workspace(pid)
        # Keep hashing/body checks outside the shared lock, as in ordinary saves.
        # A failed save must leave the attachment inventory intact.
        saved = ws.save_register(sid, files, attachment_status, notes)
        if not removed:
            return saved
        with ws.lock:
            value = self._load(ws, sid)
            kept_paths = {str(recorded_path(f['path']).resolve()).casefold() for f in saved['files']}
            # A re-added file in the submitted snapshot cancels that path's removal.
            removed = {(p, h) for p, h in removed if p not in kept_paths}
            removed_hashes = {h for _, h in removed}
            kept_hashes = {f['sha256'] for f in saved['files']}
            targets = [item for item in value['items'] if item.get('sha256') in removed_hashes and
                       ((str(recorded_path(item.get('path') or '.').resolve()).casefold(), item['sha256']) in removed or
                        item['sha256'] not in kept_hashes)]
            if targets:
                write(ws.project/'supplementary/adjustments'/(uuid.uuid4().hex+'.json'),
                      {'action':'remove_from_preparation', 'source_id':sid, 'items':targets, 'at':now()})
                ids = {item['item_id'] for item in targets}
                ids.update(alias['item_id'] for item in targets
                           for alias in item.get('acquisition_aliases', []))
                value['items'] = [item for item in value['items'] if item['item_id'] not in ids]
                value['removed_item_ids'] = list(dict.fromkeys([*value.get('removed_item_ids', []), *sorted(ids)]))
                self._sync_register(ws, value)
                self._save(ws, value)
                saved = ws.register(sid)
            return saved

    def preparation_materials(self, pid, sid):
        """Show received files immediately; candidate visibility is not result admission."""
        ws = self.registry.workspace(pid)
        with ws.lock:
            materials = copy.deepcopy(ws.register(sid))
            value = self._project_value(ws, self._load(ws, sid), materials['files'])
            from .workbench_files import OPEN_TYPES
            existing = {str(recorded_path(f['path']).resolve()).casefold(): f for f in materials['files']}
            for item in value['items']:
                if not item['available'] or not item.get('sha256'):
                    continue
                path = recorded_path(item['path']).resolve()
                if path.suffix.lower() not in OPEN_TYPES:
                    continue
                key = str(path).casefold()
                file = existing.get(key)
                if file is None:
                    file = {'path': str(path), 'sha256': item['sha256'],
                            'original_name': item.get('original_name') or item['name'],
                            'role': 'attachment' if item['classification'] in ('results', 'mixed') else 'candidate',
                            'obtained': True, 'identity_verified': False, 'complete_verified': False,
                            'identity_evidence': '', 'provenance': 'supplementary_inventory'}
                    materials['files'].append(file)
                    existing[key] = file
                file.update(supplementary_item_id=item['item_id'],
                            supplementary_classification='archive' if item.get('archive_expanded') else item['classification'])
            materials['supplementary_summary'] = attachment_summary(value)
            return materials

    def _project_value(self, ws, value, files):
        return {**value, 'items': attachment_items(ws, value['source_id'], value['items'], files)}

    def preparation_summary(self, ws, sid, files):
        return attachment_summary(self._project_value(ws, self._load(ws, sid, display=True), files))

    def get(self, pid, sid):
        ws = self.registry.workspace(pid)
        value = self._load(ws, sid)
        links = article_links(ws.records[sid], value.get('pmcid', ''))
        links['publisher_actual'] = value.get('publisher_landing_url', '')
        files = ws.register(sid).get('files', [])
        value = self._project_value(ws, value, files)
        self._resolve_manual_verification(value)
        summary = attachment_summary(value)
        return {**value, 'background_classifying':sid in self.classification_queue.get(pid,[]) or
                self.classifying.get(pid)==sid, 'action': action_state(value, files),
                'record': {k: ws.records[sid].get(k, '') for k in
                                    ('number', 'title', 'doi', 'pmid', 'source_id')},
                'links': links,
                'summary': summary}

    def list(self, pid):
        ws = self.registry.workspace(pid)
        rows = [];waiting_verification=set()
        for sid, rec in ws.records.items():
            # The list needs presence/role only, not final decision bindings.
            register_path = ws.root/'register'/(sid+'.json')
            files = (self.display_cache.load(register_path) if register_path.is_file() else ws.register(sid)).get('files', [])
            value = self._project_value(ws, self._load(ws, sid, display=True), files)
            self._resolve_manual_verification(value)
            if value.get('si_verification'):waiting_verification.add(sid)
            summary = attachment_summary(value)
            rows.append({'source_id': sid, 'number': rec.get('number'), 'title': rec.get('title'),
                         'doi': rec.get('doi'), 'pmid': rec.get('pmid'), 'summary': summary,
                         'action': action_state(value, files),
                         'updated_at': value['updated_at'], 'last_error': value.get('last_error', '')})
        counts = {}
        for row in rows:
            state = row['summary']['status']
            counts[state] = counts.get(state, 0) + 1
        job_path = ws.project / 'supplementary/job.json'
        job = dict(self.jobs.get(pid) or (read(job_path) if job_path.is_file() else
                   {'status': 'idle', 'completed': 0, 'total': 0}))
        if job['status'] == 'running' and not self.active.get(pid):
            job = {**job, 'status': 'interrupted'}
        if 'waiting_user' in job:job['waiting_user']=[s for s in job['waiting_user'] if s in waiting_verification]
        completion_files = list((ws.project/'supplementary/manual_download_events').glob('*.json'))
        completion = (read(max(completion_files, key=lambda p: p.stat().st_mtime_ns))
                      if completion_files else None)
        return {'records': rows, 'counts': counts, 'job': job, 'content_review':self.content_review.status(pid),
                'manual_download_completion': completion,
                'background_classifying':bool(self.classifying.get(pid) or self.classification_queue.get(pid))}

    def start(self, pid, source_ids=None, mode='audit'):
        if mode not in ('audit','scansci_si'):raise ValueError('附件核查模式无效')
        explicit_scope=source_ids is not None
        ws = self.registry.workspace(pid)
        with self.registry.execution_lock, self.lock:
            if self.active.get(pid) or self.classifying.get(pid) or self.content_review.active.get(pid) or ws.busy or getattr(ws, 'queued', False) or self.acquisition.active.get(pid):
                raise ValueError('本项目有任务运行中，请稍后再开始附件核查')
            job_path=ws.project/'supplementary/job.json'
            previous=dict(self.jobs.get(pid) or (read(job_path) if job_path.is_file() else {}))
            if previous.get('status')=='running':previous['status']='interrupted'
            resume=(source_ids is None and previous.get('mode','audit')==mode and previous.get('status') in ('paused','interrupted') and
                    0 <= previous.get('completed',0) < len(previous.get('source_ids',[])))
            if resume:
                source_ids=previous['source_ids']
            elif source_ids is None:
                source_ids = []
                for sid in ws.records:
                    files = ws.register(sid).get('files', [])
                    if not any(f.get('role') in ('body', 'candidate') and
                               recorded_path(f.get('path', '')).suffix.lower() == '.pdf' and recorded_path(f['path']).is_file()
                               for f in files):
                        continue
                    value = self._project_value(ws, self._load(ws, sid), files)
                    if (attachment_summary(value)['status'] in
                            ('not_checked', 'missing', 'partial', 'content_pending', 'no_items')
                            or value.get('last_error')):
                        source_ids.append(sid)
                if mode=='scansci_si':
                    source_ids=[sid for sid in source_ids if (self._action(ws,sid)['category']=='awaiting_attachment' or self._load(ws,sid).get('si_verification'))
                                and doi_key(ws.records[sid].get('doi'))]
            if not isinstance(source_ids, list) or not source_ids or len(source_ids) > len(ws.records):
                raise ValueError('没有待自动核查的正文；可在下方补交缺失文件或处理附件内容')
            if any(sid not in ws.records for sid in source_ids) or len(set(source_ids)) != len(source_ids):
                raise ValueError('文献范围无效')
            force_si=mode=='scansci_si' and explicit_scope and not resume
            # Batch selection skips acquired records; explicit per-article requests may refresh them.
            if force_si and any(not doi_key(ws.records[sid].get('doi')) for sid in source_ids):
                raise ValueError('当前文献缺少有效DOI，请先补充DOI')
            job = {'status': 'running', 'total': len(source_ids), 'completed': 0,'waiting_user':[],
                   'mode':mode,'force_si':force_si,'success':0,'failed':0,'files_received':0,
                   'current_source_id': '', 'started_at': now(), 'source_ids': source_ids}
            if resume:
                job.update(completed=previous.get('completed',0),started_at=previous.get('started_at',now()),
                           resumed_at=now(),errors=previous.get('errors',0))
                for key in ('classification_run_id', 'classification_stopped','success','failed','files_received','waiting_user','force_si'):
                    if key in previous:
                        job[key] = previous[key]
            self._save_job(pid,ws,job)
            self.pauses[pid] = threading.Event()
            self.active[pid] = True
            threading.Thread(target=self._run, args=(pid, job), daemon=True).start()
            return {'status': 'running', 'total': len(source_ids), 'completed':job['completed'],'resumed':resume}

    def _save_job(self,pid,ws,job):
        job['updated_at']=now()
        self.jobs[pid]=job
        write(ws.project/'supplementary/job.json',job,immutable=False)

    def _run(self, pid, job):
        ws = self.registry.workspace(pid)
        try:
            for sid in job['source_ids'][job.get('completed',0):]:
                if self.pauses[pid].is_set():
                    job['status'] = 'paused'
                    break
                job['current_source_id'] = sid
                self._save_job(pid,ws,job)
                try:
                    if job.get('mode')=='scansci_si':
                        result=self._scansci_si(pid,ws,sid,force=job.get('force_si',False))
                        job['files_received']+=result['received']
                        if result['status']=='paused':job['status']='paused';break
                        if result['status']=='waiting_user':
                            job.setdefault('waiting_user',[]).append(sid)
                        else:job['success' if result['available'] else 'failed']+=1
                    else:self.scan_one(ws, sid)
                except Exception:
                    job['errors'] = job.get('errors', 0) + 1
                    if job.get('mode')=='scansci_si':job['failed']+=1
                job['completed'] += 1
                self._save_job(pid,ws,job)
            else:
                job['status'] = 'complete'
        except Exception:
            job['status']='interrupted'
            job['error']='核查已中断，已完成结果保留；点击“核查全部已有正文”可继续剩余文献。'
        finally:
            job['current_source_id'] = ''
            job['finished_at'] = now()
            try:
                self._save_job(pid,ws,job)
            except OSError:
                # The in-memory job still reports interruption; never leave a dead worker active.
                job.update(status='interrupted',error='进度保存暂时失败，已结束本轮；可继续剩余文献。')
                self.jobs[pid]=dict(job)
            finally:
                with self.lock:
                    self.active[pid] = False

    def _scansci_si(self,pid,ws,sid,force=False):
        from .download_adapters import ScanSciSupplementarySession
        with ws.lock:
            value=self._load(ws,sid)
            # Presence is checked again: files may have been manually supplied since dispatch.
            if not force and self._action(ws,sid)['category']!='awaiting_attachment' and not value.get('si_verification'):
                return {'status':'complete','received':0,'available':True}
            doi=doi_key(ws.records[sid].get('doi'))
            if not doi:return {'status':'complete','received':0,'available':False}
        output=ws.project/'supplementary/scansci_downloads'/sid/uuid.uuid4().hex
        session=self.si_sessions.setdefault(pid,ScanSciSupplementarySession())
        def progress(event):
            job=self.jobs.get(pid)
            if job:
                job['si_phase']=event.get('phase','')
                self._save_job(pid,ws,job)
        result = sources.fetch_scansci_attachments(
            {**ws.records[sid], 'doi': doi}, output, self.pauses[pid], session, progress)
        received=0;available=0
        with ws.lock:
            value=self._load(ws,sid)
            for name in result.get('files',[]):
                path=Path(name)
                if not path.resolve().is_relative_to(output.resolve()):continue
                item=self._merge(value,path.name,source='ScanSci附件专用补抓',
                                 source_page=article_links(ws.records[sid])['publisher'])
                if item is None:continue
                if self._receive_or_record(ws, value, item, path.name, source='ScanSci附件专用补抓',
                                            via='scansci_si', path=path, copy_file=True):
                    received += 1
                current = self._item(value, item['item_id'])
                available += bool(current and self._available(current, verify=True))
            value['sources']=[x for x in value['sources'] if x.get('name')!='ScanSci附件专用补抓']
            value['sources'].append({'name':'ScanSci附件专用补抓','status':result['status'],
                'checked_at':now(),'received':received,'message':result.get('message',''),
                'url':article_links(ws.records[sid])['publisher']})
            value['si_verification']=result.get('verification') if result['status']=='waiting_user' else None
            if value['si_verification']:value['last_error']='ScanSci等待人工验证'
            elif value.get('last_error')=='ScanSci等待人工验证':value['last_error']=''
            self._sync_register(ws,value);self._save(ws,value)
            write(ws.project/'supplementary/scansci_receipts'/(uuid.uuid4().hex+'.json'),
                  {'source_id':sid,'doi':doi,'result':result,'received':received,'at':now()})
        return {'status':result['status'],'received':received,'available':available>0}

    def pause(self, pid):
        with self.lock:
            if pid in self.pauses:
                self.pauses[pid].set()
        return {'pause_requested': True}

    def _enqueue_classification(self,pid,sid):
        if any(self.content_review.active.values()):return
        with self.lock:
            queue=self.classification_queue.setdefault(pid,[])
            if sid not in queue:queue.append(sid)
            if self.classifying.get(pid):return
            self.classifying[pid]=sid
            threading.Thread(target=self._classify_uploads,args=(pid,),daemon=True).start()

    def _classify_uploads(self,pid):
        ws=self.registry.workspace(pid)
        while True:
            with self.lock:
                queue=self.classification_queue.setdefault(pid,[])
                if not queue:
                    self.classifying.pop(pid,None);return
                sid=queue.pop(0);self.classifying[pid]=sid
            try:
                with ws.lock:snapshot=copy.deepcopy(self._load(ws,sid))
                from .supplementary_content import classify
                classify(ws,snapshot)  # Network and extraction never hold the project lock.
                with ws.lock:
                    latest=self._load(ws,sid)
                    results={x['item_id']:x for x in snapshot['items']}
                    fields=('classification','classification_evidence','classification_origin','classified_at',
                            'classification_sha256','classification_rules_sha256','classification_quote_spans','classification_validation_version')
                    for item in latest['items']:
                        result=results.get(item['item_id'])
                        if (result and item.get('sha256')==result.get('sha256') and
                            item.get('revision',0)==result.get('revision',0) and item.get('classification')=='pending'):
                            item.update({k:result[k] for k in fields if k in result})
                    latest['classification_error']=snapshot.get('classification_error','')
                    self._sync_register(ws,latest);self._save(ws,latest)
            except Exception:
                with ws.lock:
                    latest=self._load(ws,sid)
                    latest['classification_error']='后台判读未完成，文件已保存；可稍后重新核查。'
                    self._save(ws,latest)

    def adjust_item(self,pid,sid,item_id,action,target_sid=None):
        if action not in ('remove','move'):raise ValueError('附件调整操作无效')
        ws=self.registry.workspace(pid)
        with ws.lock:
            if self.active.get(pid) or ws.busy or getattr(ws,'queued',False):
                raise ValueError('自动核查或审核任务运行中，请先暂停后调整附件')
            value=self._load(ws,sid)
            item=next((x for x in value['items'] if x['item_id']==item_id),None)
            if not item:raise ValueError('附件项不存在，请刷新')
            if action=='move' and (target_sid not in ws.records or target_sid==sid):raise ValueError('请选择另一篇文献')
            if action=='move':
                target=self._load(ws,target_sid);key=inventory_id(target_sid,item['name'])
                if self._item(target, key):raise ValueError('目标文献有同名附件，请先替换或移除该项')
            write(ws.project/'supplementary/adjustments'/(uuid.uuid4().hex+'.json'),
                  {'action':action,'source_id':sid,'target_source_id':target_sid,'item':item,'at':now()})
            if action=='move':
                moved={**copy.deepcopy(item),'item_id':key,'revision':item.get('revision',0)+1,
                       'registered_by_supplementary':False,'registered_path':'','classification':'pending',
                       'classified_at':'','classification_origin':'','classification_evidence':'','sources':['人工调整关联'],
                       'acquisition_aliases':[],
                       'source_page':'','file_url':'','publisher_source_page':'','publisher_file_url':'',
                       'classification_sha256':'','classification_rules_sha256':''}
                target['items'].append(moved)
                target['removed_item_ids']=[x for x in target.get('removed_item_ids',[]) if x!=key]
                self._sync_register(ws,target);self._save(ws,target)
            value['items']=[x for x in value['items'] if x['item_id']!=item_id]
            value['removed_item_ids']=list(dict.fromkeys([*value.get('removed_item_ids',[]),item_id,
                *(alias['item_id'] for alias in item.get('acquisition_aliases', []))]))
            paths={item.get('path'),item.get('registered_path')}-{None,''}
            retained={x.get('path') for x in value['items']}
            register=ws.register(sid)
            files=[f for f in register['files'] if not (f['path'] in paths-retained and f['role'] in ('attachment','candidate'))]
            ws.save_register(sid,files,'not_checked',register.get('notes',''))
            self._sync_register(ws,value);self._save(ws,value)
            if action=='move':self._enqueue_classification(pid,target_sid)
            return self.get(pid,sid)

    def upload(self, pid, sid, item_id, name, content):
        return self._receive_manual(pid, sid, item_id, name, content=content,
                                    source='人工上传', via='manual_upload')

    def bind_path(self, pid, sid, item_id, path):
        if not isinstance(path, str) or not path.strip():
            raise ValueError('请填写文件完整路径')
        candidate = recorded_path(path.strip().strip('"')).resolve()
        return self._receive_manual(pid, sid, item_id, candidate.name, path=candidate,
                                    source='人工登记文件', via='local_path')

    def _receive_manual(self, pid, sid, item_id, name, *, source, via, **data):
        ws = self.registry.workspace(pid)
        with ws.lock:
            value = self._load(ws, sid)
            item = self._item(value, item_id)
            if item is None:
                raise ValueError('附件项不存在，请刷新清单')
            try:
                self._receive(ws, value, item, name, source=source, via=via, replace=True, **data)
            except (OSError, ValueError) as error:
                self._record_acquisition_failure(item, source, str(error))
                self._save(ws, value)
                if isinstance(error, OSError):
                    raise ValueError('附件文件无法读取或保存') from error
                raise
            self._sync_register(ws, value)
            self._save(ws, value)
            return self.get(pid, sid)

    def add_item(self, pid, sid, name, source_page='', file_url=''):
        ws = self.registry.workspace(pid)
        with ws.lock:
            value = self._load(ws, sid)
            if not isinstance(name, str) or not 0 < len(name.strip()) <= 500:
                raise ValueError('请输入附件名称')
            for url in (source_page, file_url):
                if url and (not isinstance(url, str) or len(url) > 4000 or
                            urllib.parse.urlsplit(url).scheme != 'https' or
                            not urllib.parse.urlsplit(url).hostname):
                    raise ValueError('附件网址须为HTTPS地址')
            value['removed_item_ids']=[x for x in value.get('removed_item_ids',[]) if x!=inventory_id(sid,name.strip())]
            item = self._merge(value, name.strip(), source='人工补充',
                               source_page=source_page, file_url=file_url)
            self._sync_register(ws, value)
            self._save(ws, value)
            return {**self.get(pid, sid), 'requested_item_id': item['item_id']}

    def complete_manual_download(self, pid):
        """Project-wide user closure of evidenced gaps; never infer absence from a failed search."""
        ws = self.registry.workspace(pid)
        with self.registry.execution_lock, self.lock, ws.lock:
            acquisition = getattr(self.registry, 'acquisition', self.acquisition)
            if (ws.busy or getattr(ws, 'queued', False) or self.active.get(pid) or
                self.classifying.get(pid) or self.content_review.active.get(pid) or
                (acquisition and acquisition.active.get(pid))):
                raise ValueError('请先暂停本项目正在运行的任务，再确认人工下载完成')
            changed = []; item_count = 0; unlisted_count = 0; newly_marked = 0
            at = now(); event_id = uuid.uuid4().hex
            for sid, record in ws.records.items():
                value = self._load(ws, sid)
                registered = ws.register(sid).get('files', [])
                projected = self._project_value(ws, value, registered)
                gap_ids = {i['item_id'] for i in projected['items']
                           if i['effective_status'] in ATTACHMENT_GAPS}
                missing = [i for i in value['items'] if i['item_id'] in gap_ids]
                has_clue = any(ATTACHMENT_CLUE.search(c.get('quote', '')) for c in value.get('clues', []))
                expected = bool(value['items'] or has_clue or any(
                    s.get('has_suppl_flag') == 'Y' or s.get('reference_count', 0) > 0
                    for s in value.get('sources', [])))
                supplied = any(f.get('role') == 'attachment' and recorded_path(f.get('path', '')).is_file()
                               for f in registered)
                unlisted = expected and not value['items'] and not supplied
                if not expected or (not missing and not unlisted):
                    continue
                is_new = (any(i.get('download_status') != 'unobtainable' for i in missing) or
                          (unlisted and not value.get('manual_download_completion', {}).get('unlisted_expected')))
                newly_marked += int(is_new)
                before = copy.deepcopy(value)
                for item in missing:
                    if item.get('download_status') != 'unobtainable':
                        item['download_status'] = 'unobtainable'
                        item['obtainability_review'] = {'status': 'unobtainable', 'reviewer': 'user',
                            'at': at, 'reason': '用户确认本项目附件人工下载已完成，仍未取得此项'}
                value['manual_download_completion'] = {'at': at, 'reviewer': 'user',
                    'event_id': event_id, 'unlisted_expected': unlisted,
                    'missing_item_ids': [i['item_id'] for i in missing]}
                write(ws.project/'supplementary/adjustments'/(uuid.uuid4().hex+'.json'),
                      {'action': 'manual_supplement_download_completed', 'source_id': sid,
                       'event_id': event_id, 'at': at, 'before': before})
                self._save(ws, value)
                changed.append({'source_id': sid, 'number': record['number']})
                item_count += len(missing); unlisted_count += int(unlisted)
            event = {'event_id': event_id, 'at': at, 'reviewer': 'user', 'scope': 'project',
                     'marked': len(changed), 'missing_items': item_count,
                     'newly_marked': newly_marked, 'already_marked': len(changed)-newly_marked,
                     'unlisted_articles': unlisted_count, 'records': changed}
            write(ws.project/'supplementary/manual_download_events'/(event_id+'.json'), event)
            return event

    def set_obtainability(self, pid, sid, item_id, status, reason=''):
        """Explicit user acquisition decision, independent of content classification."""
        if status not in ('unobtainable', 'missing'):
            raise ValueError('附件获取状态无效')
        ws = self.registry.workspace(pid)
        with ws.lock:
            if ws.busy or self.active.get(pid):
                raise ValueError('请先暂停当前任务，再调整附件获取状态')
            value = self._load(ws, sid)
            item = next((x for x in value['items'] if x['item_id'] == item_id), None)
            if item is None:
                raise ValueError('附件项不存在')
            if self._available(item, verify=True):
                raise ValueError('此项已有文件，不能登记为无法取得；请先核对文件或移除错误关联')
            review = {'status': status, 'reason': str(reason or '')[:2000],
                      'reviewer': 'user', 'at': now()}
            write(ws.project/'supplementary/adjustments'/(uuid.uuid4().hex+'.json'),
                  {'action': 'set_obtainability', 'source_id': sid, 'item_before': item,
                   'review': review})
            item['download_status'] = status
            item['obtainability_review'] = review
            self._save(ws, value)
            return self.get(pid, sid)

    def review(self, pid, sid, item_id=None, classification=None, evidence='', publisher_review=None,
               publisher_url='', *, origin='manual', evidence_item_id=None):
        if origin not in ('manual', 'user_authorized_ai_review'):
            raise ValueError('附件判断来源无效')
        ws = self.registry.workspace(pid)
        with ws.lock:
            value = self._load(ws, sid)
            if evidence_item_id is not None:
                if ws.busy or getattr(ws, 'queued', False) or self.active.get(pid):
                    raise ValueError('请等待当前任务结束后再关联证据')
                if classification != 'non_result' or publisher_review is not None:
                    raise ValueError('请单独关联已核实的非结果证据')
                placeholder = next((x for x in value['items'] if x['item_id'] == item_id), None)
                reviewed = next((x for x in value['items'] if x['item_id'] == evidence_item_id), None)
                proof = _non_result_proof(ws, sid, placeholder, reviewed) if placeholder and reviewed else None
                if not proof:
                    raise ValueError('未找到与该占位对应的原始XML及非结果复核记录')
                if (placeholder.get('non_result_resolution') or {}).get('proof') != proof:
                    event = {'action':'link_non_result_evidence', 'source_id':sid, 'item_id':item_id,
                             'proof':proof, 'origin':origin, 'at':now()}
                    write(ws.project/'supplementary/adjustments'/(uuid.uuid4().hex+'.json'), event)
                    placeholder['non_result_resolution'] = event
                    # This adds evidence only. Keep acquisition history and decision bindings.
                    self._save(ws, value)
                return self.get(pid, sid)
            if publisher_review is not None:
                if publisher_review not in ('list_confirmed', 'none_confirmed', 'unavailable'):
                    raise ValueError('出版社核查状态无效')
                if publisher_review == 'none_confirmed' and value['items']:
                    raise ValueError('已有附件项，不能标记为未见附件')
                url = str(publisher_url or '').strip() or (article_links(ws.records[sid], value.get('pmcid', ''))['publisher']
                    or article_links(ws.records[sid], value.get('pmcid', ''))['pmc'])
                if publisher_review != 'unavailable' and (not url.startswith('https://') or
                        not urllib.parse.urlsplit(url).hostname or len(url) > 4000):
                    raise ValueError('请填写实际核查的出版社或文章网页地址')
                value['publisher_review'] = publisher_review
                value['publisher_reviewed_at'] = now()
                value['publisher_review_url'] = url
            if item_id is not None:
                item = next((x for x in value['items'] if x['item_id'] == item_id), None)
                if item is None:
                    raise ValueError('附件项不存在')
                if classification not in ('results', 'mixed', 'non_result', 'unclear'):
                    raise ValueError('请选择附件内容判断')
                if item['download_status'] != 'obtained' and classification != 'unclear':
                    raise ValueError('尚未取得文件，不能判断附件内容')
                write(ws.project/'supplementary/adjustments'/(uuid.uuid4().hex+'.json'),
                      {'action':'content_review','source_id':sid,'item_before':copy.deepcopy(item),
                       'origin':origin,'classification':classification,'evidence':str(evidence or '')[:2000],'at':now()})
                item.update(classification=classification, classified_at=now(),
                            classification_evidence=str(evidence or '')[:2000], classification_origin=origin)
            self._sync_register(ws, value)
            self._save(ws, value)
            return self.get(pid, sid)
