"""Read-only attachment status and evidence projection shared by workflow views."""
import re
import urllib.parse
from pathlib import Path, PurePosixPath
from .common import recorded_path, read, sha


ATTACHMENT_CLUE = re.compile(
    r'(?i)\b(?:supplement(?:ary|al)?\s+(?:fig(?:ure)?s?\b|tables?\b|data\b|materials?\b|'
    r'information\b|appendix\b|files?\b)|supporting\s+(?:information|files?|data)\b|'
    r'additional\s+files?\b|(?:online|web|electronic)\s+(?:appendix|supplement)\b)'
)


def _non_result_proof(ws, sid, placeholder, reviewed):
    """Bind a historical missing XML to an existing review of the same publisher file."""
    if (placeholder.get('download_status') not in ('missing', 'unobtainable')
            or placeholder.get('path') or placeholder.get('sha256')
            or not placeholder.get('name', '').lower().endswith('.xml')
            or reviewed.get('classification') != 'non_result'
            or reviewed.get('download_status') != 'obtained'):
        return None
    root = ws.project.resolve()
    event_path = recorded_path(reviewed.get('classification_review_event', '')).resolve()
    if not event_path.is_relative_to(root/'supplementary') or not event_path.is_file():
        return None
    try:
        event = read(event_path)
        decision = event.get('decision', {})
        if (event.get('source_id') != sid or event.get('sha256') != reviewed.get('sha256')
                or decision.get('classification') != 'non_result'
                or decision.get('resolution') != 'data_availability_statement'):
            return None
        for evidence in decision.get('external_evidence', []):
            retrieval = evidence.get('retrieval', {})
            url = urllib.parse.urlsplit(retrieval.get('final_url', ''))
            name = PurePosixPath(url.path).name
            if (url.scheme != 'https' or retrieval.get('status') != 200
                    or not (name == placeholder['name'] or name.endswith('-'+placeholder['name']))):
                continue
            xml = recorded_path(retrieval.get('path', '')).resolve()
            if (not xml.is_relative_to(root/'supplementary') or not xml.is_file()
                    or sha(xml) != retrieval.get('sha256')):
                continue
            if xml.read_text('utf-8') != evidence.get('full_xml'):
                continue
            return {'evidence_item_id': reviewed['item_id'],
                    'review_event': str(event_path.relative_to(root)),
                    'review_event_sha256': sha(event_path),
                    'publisher_file': str(xml.relative_to(root)),
                    'publisher_sha256': retrieval['sha256'], 'publisher_url': url.geturl()}
    except (OSError, ValueError):
        return None
    return None


def verified_non_result_resolution(ws, sid, item, items):
    proof = (item.get('non_result_resolution') or {}).get('proof')
    if not proof:
        return False
    reviewed = next((candidate for candidate in items
                     if candidate['item_id'] == proof.get('evidence_item_id')), None)
    return reviewed is not None and _non_result_proof(ws, sid, item, reviewed) == proof


def attachment_available(item, verify=False):
    if item.get('download_status') != 'obtained' or not item.get('path'):
        return False
    path = recorded_path(item['path'])
    try:
        return (path.is_file() and path.stat().st_size > 0
                and (not verify or sha(path) == item.get('sha256')))
    except OSError:
        return False


ATTACHMENT_LABELS = {
    'verified_non_result': '已核实为非结果材料',
    'unobtainable': '无法取得',
    'missing': '待取得',
    'file_unavailable': '登记文件不可用',
    'content_pending': '内容待核',
    'result': '已取得结果附件',
    'non_result': '已判读为非结果材料',
    'body_copy': '与正文内容相同',
    'expanded_archive': '附件包已展开',
}
ATTACHMENT_GAPS = {'unobtainable', 'missing', 'file_unavailable'}
ATTACHMENT_NOTICES = ATTACHMENT_GAPS | {'content_pending', 'verified_non_result'}


def attachment_items(ws, sid, items, files):
    """Read-only status shared by preparation, supplement tasks and delivery."""
    body_hashes = {f['sha256'] for f in files if f['role'] == 'body' and f.get('sha256')}
    projected = []
    for item in items:
        available = attachment_available(item, verify=True)
        if item.get('archive_expanded'):
            status = 'expanded_archive'
        elif verified_non_result_resolution(ws, sid, item, items):
            status = 'verified_non_result'
        elif available:
            classification = item.get('classification')
            if classification in ('results', 'mixed'):
                status = 'result'
            elif classification == 'non_result':
                status = 'non_result'
            else:
                status = 'body_copy' if item.get('sha256') in body_hashes else 'content_pending'
        elif item.get('download_status') == 'obtained':
            status = 'file_unavailable'
        elif item.get('download_status') == 'unobtainable':
            status = 'unobtainable'
        else:
            status = 'missing'
        projected.append({**item, 'available': available, 'effective_status': status,
                          'status_label': ATTACHMENT_LABELS[status],
                          'verified_non_result': status == 'verified_non_result'})
    return projected


def attachment_notice(item):
    history = item.get('obtainability_review') or {}
    status = item['effective_status']
    notice = {'item_id': item['item_id'], 'name': item['name'], 'effective_status': status,
              'status_label': item['status_label'], 'download_status': item.get('download_status'),
              'reason': history.get('reason') or item.get('download_error') or
                        item.get('classification_evidence', '')}
    if status == 'verified_non_result':
        notice.update(proof=item['non_result_resolution']['proof'],
                      acquisition_history={'review': history, 'error': item.get('download_error', '')})
    return notice


def action_state(value, files):
    """Summarize acquisition without estimating how many attachments belong to the article."""
    items = value.get('items', [])
    attachment_paths = {item.get('path') for item in items if item.get('path')}
    pdfs = [f for f in files if f.get('role') in ('body', 'candidate')
            and f.get('path') not in attachment_paths
            and recorded_path(f.get('path', '')).suffix.lower() == '.pdf'
            and recorded_path(f['path']).is_file()]
    unavailable = [i for i in items if i.get('effective_status') == 'unobtainable']
    unlisted_gap = (value.get('manual_download_completion', {}).get('unlisted_expected') and not items)
    if unavailable or unlisted_gap:
        return {'category': 'unobtainable', 'evidence': [
            {'name': '人工登记', 'basis': (f'{len(unavailable)}项附件确认无法取得；保留缺件记录'
                                      if unavailable else '有附件证据，人工下载完成后仍未取得；文件清单尚未列明')}]}
    if not pdfs:
        return {'category': 'body_missing', 'evidence': [{'name': '正文', 'basis': '缺失'}]}

    hashes = {f.get('sha256') for f in pdfs}
    clues = [c for c in value.get('clues', [])
             if (not c.get('file_sha256') or c['file_sha256'] in hashes)
             and ATTACHMENT_CLUE.search(c.get('quote', ''))]
    sources = value.get('sources', [])
    evidence = []

    def add(name, basis):
        entry = {'name': name, 'basis': basis}
        if entry not in evidence:
            evidence.append(entry)

    if clues:
        pages = sorted({c['page'] for c in clues if isinstance(c.get('page'), int)})
        location = '第 ' + '、'.join(map(str, pages)) + ' 页' if pages else ''
        add('正文', location + '提及补充材料')
    for source in sources:
        if source.get('has_suppl_flag') == 'Y':
            add(source['name'], '标记有附件')
        elif source.get('reference_count', 0) > 0:
            add(source['name'], '列出补充材料')

    available = [item for item in items if item.get('available')]
    resolved = [item for item in items if item.get('effective_status') == 'verified_non_result']
    for item in resolved:
        add(item['name'], item['status_label'])
    manual_received=any(item.get('obtained_via') in ('manual_upload','local_path') for item in available)
    if value.get('si_verification') and not manual_received:
        add('ScanSci附件补抓','等待人工验证，页面已保留')
        return {'category':'awaiting_attachment','evidence':evidence}
    remaining = [item for item in items if item.get('effective_status') in ATTACHMENT_GAPS]
    if remaining:
        for item in remaining:
            add(item['name'], item['status_label'])
        return {'category': 'awaiting_attachment', 'evidence': evidence}
    if available or resolved:
        for item in available:
            via = {'manual_upload': '人工补交', 'local_path': '人工登记'}.get(item.get('obtained_via'))
            acquisition_channels = {
                'Europe PMC附件包': 'Europe PMC 附件包',
                '出版社直接下载': '出版社',
                'ScanSci已下载候选': 'ScanSci',
                'ScanSci附件专用补抓': 'ScanSci附件补抓',
                'Zotero额外文件候选': 'Zotero',
            }
            channels = [via] if via else [acquisition_channels[s] for s in item.get('sources', [])
                                          if s in acquisition_channels]
            for name in channels or ['附件登记']:
                add(name, '已取得')
        return {'category': 'obtained_or_none', 'evidence': evidence}

    if items and not evidence:
        for item in items:
            for name in item.get('sources', []) or ['附件登记']:
                add('附件登记' if name == '现有工作台文件' else name, '有附件记录')
    if evidence or items:
        return {'category': 'awaiting_attachment', 'evidence': evidence}

    if any(s.get('name')=='ScanSci附件专用补抓' for s in sources):
        add('ScanSci附件补抓','本次未取得文件；尚无存在附件的证据，无法判断')
        return {'category':'attachment_unknown','evidence':evidence}

    if value.get('publisher_review') == 'none_confirmed':
        add('出版社人工核查', '确认未见附件')
        return {'category': 'obtained_or_none', 'evidence': evidence}

    # A completed body scan can support a provisional “no attachment found” view.
    # A platform miss or inaccessible publisher page alone cannot.
    if sources and not value.get('body_read_error'):
        add('正文', '未见外部附件引用')
        for source in sources:
            if source.get('status') in ('checked', 'no_file_links_seen') and source.get('reference_count') == 0:
                add(source['name'], '未检出附件')
        return {'category': 'obtained_or_none', 'evidence': evidence}

    add('正文', '文字读取失败' if value.get('body_read_error') else '尚无附件核查记录')
    return {'category': 'awaiting_attachment', 'evidence': evidence}


def attachment_summary(value):
    all_items = value['items']
    states = [x['effective_status'] for x in all_items]
    total = len(states) - states.count('expanded_archive') - states.count('verified_non_result')
    missing = sum(status in ATTACHMENT_GAPS for status in states)
    pending = states.count('content_pending')
    if not value['updated_at']:
        status = 'not_checked'
    elif missing:
        status = 'missing' if missing == total else 'partial'
    elif pending:
        status = 'content_pending'
    elif value['publisher_review'] == 'none_confirmed' and not total:
        status = 'checked_none'
    elif not total and 'verified_non_result' not in states:
        status = 'no_items'
    else:
        status = 'complete'
    notices = [attachment_notice(item) for item in all_items
               if item['effective_status'] in ATTACHMENT_NOTICES]
    labels = list(dict.fromkeys(notice['status_label'] for notice in notices))
    if not labels:
        if states.count('result'):
            labels.append(ATTACHMENT_LABELS['result'])
        elif states.count('non_result'):
            labels.append(ATTACHMENT_LABELS['non_result'])
        elif states.count('body_copy'):
            labels.append(ATTACHMENT_LABELS['body_copy'])
        elif status == 'checked_none':
            labels.append('已核查未见附件')
    return {'status': status, 'status_label': ' · '.join(labels), 'total': total,
            'obtained': total-missing, 'missing': missing, 'content_pending': pending,
            'unobtainable': states.count('unobtainable'), 'result_items': states.count('result'),
            'notices': notices}
