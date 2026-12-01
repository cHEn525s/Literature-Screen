"""Reconcile existing authored packages against current results, then freeze a release.

No inference, workbook authoring or automatic submission. Existing project events
remain the only decision source; a release is an immutable consumer of them.
"""
from collections import Counter
from pathlib import Path, PurePosixPath
import uuid
import zipfile
from .common import recorded_path, read, write, sha, digest, now, safe_id
from .final_decisions import snapshot
from .attachment_status import attachment_items, attachment_notice


def _owned_input(ws, value):
    path = Path(str(value)).resolve()
    runtime = Path(getattr(ws, 'credential_project', ws.project)).resolve()
    # Local authoring outputs and original handoff folders share this workspace.
    boundary = runtime.parent.parent
    if not path.is_relative_to(boundary):
        raise ValueError('交付输入须位于当前工作区')
    return path


def check(ws, data):
    """Read only. Return concrete differences and a content-bound preparation token."""
    if not getattr(ws, 'scoped_project', False):
        raise ValueError('请在独立项目中使用交付流程；历史第一批保持原入口')
    if ws.busy or getattr(ws, 'queued', False):
        raise ValueError('项目任务运行中，请完成后核对交付')
    package = _owned_input(ws, data.get('package_dir') or ws.project/'deliveries/staging/package')
    inventory_path = _owned_input(ws, data.get('inventory_path') or ws.project/'deliveries/staging/inventory.json')
    if not package.is_dir() or not inventory_path.is_file():
        raise ValueError('请提供交付目录和逐文件对应清单JSON')
    inventory = read(inventory_path)
    if not isinstance(inventory, list):
        raise ValueError('文件清单须为数组，包含relative、source_id、sha256')
    books = list(package.glob('*.xlsx'))
    if len(books) != 1:
        raise ValueError('交付目录根须恰有一份最终回填xlsx')
    errors = []; warnings = []; missing = []; resolved_non_results = []; observed = []; seen = set()
    view = snapshot(ws)
    finals = {r['source_id']: r['final'] for r in view['records']}
    states = {sid: f['state'] for sid, f in finals.items()}
    expected = set(); ledger = {}
    for sid, final in finals.items():
        if final['needs_confirmation'] or final['state'] == 'pending':
            errors.append({'source_id': sid, 'problem': '最终结论待核或资料版本需确认'})
        if states[sid] != 'include':
            continue
        reg = ws.register(sid)
        bodies = [f for f in reg['files'] if f['role'] == 'body']
        if len(bodies) != 1:
            errors.append({'source_id': sid, 'problem': '纳入条目须恰有一份登记正文'})
        for f in bodies:
            if not recorded_path(f['path']).is_file() or sha(f['path']) != f['sha256']:
                errors.append({'source_id': sid, 'problem': '登记正文文件缺失或哈希已变化'})
            expected.add((sid, '正文', f['sha256']))
        path = ws.project/'supplementary/records'/(sid+'.json')
        items = read(path).get('items', []) if path.is_file() else []
        ledger[sid] = items
        for item in attachment_items(ws, sid, items, reg['files']):
            status = item['effective_status']
            if status == 'result':
                expected.add((sid, '附件', item.get('sha256')))
            elif status == 'verified_non_result':
                resolved_non_results.append({'source_id': sid, **attachment_notice(item),
                                             **item['non_result_resolution']['proof']})
            elif status in ('missing', 'unobtainable'):
                notice = attachment_notice(item)
                missing.append({'source_id': sid, **notice, 'status': notice['download_status']})
            elif status == 'file_unavailable':
                errors.append({'source_id': sid, **attachment_notice(item),
                               'problem': '登记附件文件缺失或哈希已变化'})
            elif status == 'content_pending':
                errors.append({'source_id': sid, **attachment_notice(item),
                               'problem': '已有附件尚未完成内容分类'})
            elif status == 'body_copy':
                warnings.append(sid+'：候选文件与已登记正文逐字节相同，不作为独立补充附件。')
    for item in inventory:
        rel = str(item.get('relative', '')).replace('\\', '/')
        pp = PurePosixPath(rel)
        if not rel or pp.is_absolute() or '..' in pp.parts or ':' in rel or rel in seen:
            raise ValueError('文件清单含重复或异常路径')
        seen.add(rel); path = package.joinpath(*pp.parts)
        if path.is_symlink() or not path.resolve().is_relative_to(package):
            raise ValueError('交付文件不可链接到目录之外')
        if not path.is_file():
            errors.append({'file': rel, 'problem': '清单文件不存在'});continue
        actual = sha(path)
        observed.append({'relative': rel, 'sha256': actual, 'bytes': path.stat().st_size,
                         'source_id': item.get('source_id', '')})
        if actual != item.get('sha256'):
            errors.append({'file': rel, 'problem': '实物与文件清单哈希不一致'})
    real = {p.relative_to(package).as_posix() for p in package.rglob('*') if p.is_file()}
    if real != seen:
        errors.append({'problem': '实物文件与清单范围不同', 'unlisted': sorted(real-seen), 'absent': sorted(seen-real)})
    delivered = []
    for item in observed:
        parts = PurePosixPath(item['relative']).parts
        if parts[0] in ('正文', '附件'):
            key = (item['source_id'], parts[0], item['sha256']);delivered.append(key)
            if key not in expected:
                errors.append({'source_id': item['source_id'], 'file': item['relative'], 'problem': '文件归属、纳排或内容哈希与系统不一致'})
        elif item['relative'] != books[0].name:
            errors.append({'file': item['relative'], 'problem': '交付包含正文、附件、最终表以外文件'})
    for sid, role, value in expected-set(delivered):
        errors.append({'source_id': sid, 'role': role, 'sha256': value, 'problem': '系统已选正文或结果附件未放入交付包'})
    for key, count in Counter(delivered).items():
        if count > 1:
            errors.append({'source_id': key[0], 'problem': '同文献交付了相同字节的重复副本'})
    from openpyxl import load_workbook
    wb = load_workbook(books[0], read_only=True, data_only=False)
    try:
        if data.get('sheet', 'Sheet1') not in wb.sheetnames:
            raise ValueError('最终表工作表不存在，请核对sheet参数')
        sh = wb[data.get('sheet', 'Sheet1')]
        source_col = data.get('source_column', 'J'); result_col = data.get('result_column', 'M')
        from openpyxl.utils.cell import column_index_from_string
        sc = column_index_from_string(source_col); rc = column_index_from_string(result_col)
        if sc == rc:raise ValueError('来源列与最终结果列不能相同')
        workbook_rows = {}
        for row in sh.iter_rows(min_row=2, values_only=True):
            sid = row[sc-1] if len(row) >= sc else None
            if sid is None and not any(v is not None for v in row):continue
            if sid not in finals or sid in workbook_rows:
                errors.append({'source_id': sid, 'problem': '最终表来源记录未知或重复'});continue
            value = row[rc-1] if len(row) >= rc else None
            workbook_rows[sid] = value
            prefix = '是' if states[sid] == 'include' else '否' if states[sid] == 'exclude' else '待'
            if not isinstance(value, str) or not value.startswith(prefix):
                errors.append({'source_id': sid, 'problem': '最终表纳排与系统不一致'})
            gaps = [x for x in missing if x['source_id'] == sid]
            if gaps and (not isinstance(value, str) or not any(t in value for t in ('未取得', '待核', '缺', '下载不了'))):
                errors.append({'source_id': sid, 'problem': '有未取得材料，但最终表未说明缺件'})
            if final_note := finals[sid].get('delivery_note'):
                if final_note not in str(value):
                    errors.append({'source_id': sid, 'problem': '最终表缺少已保存的交付备注', 'expected_note': final_note})
        for sid in finals.keys()-workbook_rows.keys():
            errors.append({'source_id': sid, 'problem': '最终表缺少来源记录'})
    finally:
        wb.close()
    if missing:warnings.append('存在未取得材料；已披露缺件不表示附件全部齐全。')
    state = {'project_id': ws.project_id, 'records': view['records'], 'inventory': observed,
             'ledger': ledger, 'missing': missing, 'workbook_sha256': sha(books[0]),
             'inventory_sha256': sha(inventory_path), 'sheet': data.get('sheet', 'Sheet1'),
             'source_column': source_col, 'result_column': result_col}
    return {'ok': not errors, 'errors': errors, 'warnings': warnings, 'missing': missing,
            'resolved_non_results': resolved_non_results,
            'counts': view['counts'], 'token': digest(state), 'files': observed,
            'records': [{'source_id': sid, 'state': f['state'], 'final_revision': f['revision'],
                         'judgment_source': f.get('judgment_source', f['source_label']),
                         'confirmation_source': f.get('confirmation_source', f.get('confirmation_method')),
                         'delivery_value': workbook_rows.get(sid)} for sid, f in finals.items()]}


def freeze(ws, data):
    with ws.lock:
        report = check(ws, data)
        if not report['ok']:raise ValueError('交付对账未通过，请先处理逐项差异')
        if report['token'] != data.get('token'):raise ValueError('资料或结果已变化，请重新对账')
        release_id = uuid.uuid4().hex
        folder = ws.project/'deliveries/releases'/release_id
        folder.mkdir(parents=True)
        package = _owned_input(ws, data.get('package_dir') or ws.project/'deliveries/staging/package')
        bundle = folder/'package.zip'
        try:
            with zipfile.ZipFile(bundle, 'x', zipfile.ZIP_DEFLATED) as z:
                for item in report['files']:
                    z.write(package/item['relative'], item['relative'])
            with zipfile.ZipFile(bundle) as z:
                if z.testzip() is not None:raise ValueError('压缩包CRC校验失败')
                import hashlib
                for item in report['files']:
                    if hashlib.sha256(z.read(item['relative'])).hexdigest() != item['sha256']:
                        raise ValueError('打包时文件已变化，请重新对账')
            # Recheck current revisions/materials before publishing the immutable snapshot.
            if check(ws, data)['token'] != report['token']:
                raise ValueError('打包期间系统或材料已变化，请重新对账')
            value = {'release_id': release_id, 'project_id': ws.project_id, 'status': 'prepared',
                     'created_at': now(), 'token': report['token'], 'zip_path': str(bundle),
                     'zip_sha256': sha(bundle), 'records': report['records'],
                     'files': report['files'], 'counts': report['counts'], 'missing': report['missing']}
            write(folder/'snapshot.json', value)
        except Exception:
            # A failed preparation has no snapshot and is never a submitted release.
            bundle.unlink(missing_ok=True)
            raise
        return value


def confirm_submitted(ws, data):
    """Explicit user's actual submission, never automatic after a successful check."""
    if data.get('confirmed') is not True:raise ValueError('请确认此版本已实际提交')
    release_id = safe_id(str(data.get('release_id', '')))
    with ws.lock:
        folder = ws.project/'deliveries/releases'/release_id
        frozen = read(folder/'snapshot.json')
        if frozen['zip_sha256'] != data.get('zip_sha256') or sha(folder/'package.zip') != frozen['zip_sha256']:
            raise ValueError('提交版本指纹不一致')
        submitted_path = folder/'submitted.json'
        if submitted_path.exists():return read(submitted_path)
        value = {**frozen, 'status': 'submitted', 'confirmed_at': now(),
                 'confirmation_method': 'user_chat_instruction' if data.get('origin') == 'codex' else 'local_interface'}
        write(submitted_path, value)
        info = read(ws.project/'project.json')
        info['submitted_delivery'] = {'path': str(submitted_path.relative_to(ws.project)),
                                      'status': 'submitted', 'zip_sha256': value['zip_sha256']}
        write(ws.project/'project.json', info, immutable=False)
        return value
