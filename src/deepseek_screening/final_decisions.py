"""Legacy final decisions: immutable delivery baseline and explicit user events.

No old assessment, human triage review, source document or billing is rewritten.
"""
import os
import uuid
from pathlib import Path
from .common import recorded_path, read, write, digest, sha, now, safe_id, read_input_relocations
from .display_cache import DisplayJsonCache
from .material_versions import body_binding

STATES = {'include': '纳入', 'exclude': '排除', 'pending': '资格待核'}


def origin_details(event, raw):
    """Keep accepting a result distinct from personally reviewing the paper."""
    method = (event or {}).get('confirmation_method')
    if method == 'assistant_fulltext_review':
        judgment, confirmation = 'AI全文复核（用户授权）', 'AI复核记录（非新增人工审核）'
    elif method == 'local_interface':
        judgment, confirmation = '本机人工最终审核', '用户在本机界面确认'
    elif method == 'user_chat_instruction':
        judgment = (event or {}).get('judgment_source', '沿用既有判断（见历史依据）')
        confirmation = '用户聊天指令确认采用'
    elif event:
        judgment, confirmation = '历史判断来源待核', '历史确认来源待核'
    else:
        judgment = '已保存API响应的离线复核' if raw.get('offline_reassessment') else 'API判断' if raw.get('assessment_mode') == 'final_api' else '尚无最终判断'
        confirmation = '尚无单独用户最终确认'
    return {'judgment_source': judgment, 'confirmation_source': confirmation}


def root(ws):
    return ws.root / 'final_decisions'


def baseline(ws):
    if getattr(ws, 'scoped_project', False) or getattr(ws, 'project_id', 'legacy') != 'legacy':
        return None
    p = root(ws) / 'baseline.json'
    if not p.is_file():
        return None
    stamp = (p.stat().st_mtime_ns, p.stat().st_size)
    cached = getattr(ws, '_final_baseline', None)
    if cached and cached[0] == stamp:
        return cached[1]
    value = read(p)
    if value.get('version') != 'legacy-final-1' or value.get('project_id') != 'legacy':
        raise ValueError('最终结论来源配置无效')
    if value.get('baseline_id') != digest({k: v for k, v in value.items() if k != 'baseline_id'}):
        raise ValueError('最终结论来源校验失败')
    rows = value['records']
    if len(rows) != len({r['source_id'] for r in rows}) or any(r['state'] not in STATES for r in rows):
        raise ValueError('最终结论来源记录无效')
    value['_by_id'] = {r['source_id']: r for r in rows}
    ws._final_baseline = (stamp, value)
    return value


def bindings(ws, sid, reg=None, *, raw=None, rules_sha=None):
    reg = reg if reg is not None else ws.register(sid)
    current_path = ws.root / 'current' / (sid + '.json')
    review_path = ws.root / 'reviews' / (sid + '.json')
    from .workbench_review import fingerprint
    raw = raw if raw is not None else read(current_path) if current_path.exists() else {}
    extras = sorted((f['sha256'], f['role']) for f in reg.get('files', []) + reg.get('imported_attachments', []) if f.get('role') != 'body')
    return {'body': body_binding(ws, sid, reg),
            'identity': digest({k: ws.records[sid].get(k, '') for k in ('source_id', 'title', 'doi', 'pmid', 'year', 'authors', 'journal')}),
            'rules': rules_sha if rules_sha is not None else sha(ws.project / 'config/screening_rules.yaml'),
            'other_materials': digest({'files': extras, 'attachment_status': reg.get('attachment_status')}),
            'assessment': fingerprint(raw),
            'historical_review': sha(review_path) if review_path.exists() else None}


def latest(ws, sid):
    with ws.lock:
        files = sorted((root(ws) / 'events' / safe_id(sid)).glob('*.json'))
        reader = ws.display_cache.load if hasattr(ws, 'display_cache') else read
        values = [reader(p) for p in files]
    if any(v.get('source_id') != sid or v.get('state') not in STATES for v in values):
        raise ValueError('最终决定事件无效')
    return max(values, key=lambda v: (v['confirmed_at'], v['decision_id'])) if values else None


def files_intact(ws, register, scope, *, relocations=None):
    """Detect externally replaced/missing files without repeatedly hashing unchanged files."""
    cache = getattr(ws, '_final_file_hashes', {})
    ws._final_file_hashes = cache
    files = register.get('files', []) + (register.get('imported_attachments', []) if scope != 'body' else [])
    for file in files:
        if scope == 'body' and file.get('role') != 'body':
            continue
        path = recorded_path(os.path.abspath(file['path']))
        try:
            if relocations and path in relocations:
                # A relocated target can change independently of the recorded path.
                actual = sha(path, relocations=relocations)
            else:
                key = (str(path), DisplayJsonCache.stamp(path))
                actual = cache.get(key)
                if actual is None:
                    actual = sha(path, relocations=relocations)
                    cache[key] = actual
            if actual != file['sha256']:
                return False
        except (OSError, ValueError):
            return False
    return True


def present(ws, raw, reg=None):
    if getattr(ws, 'scoped_project', False):
        return present_project(ws, raw, reg)
    base = baseline(ws)
    sid = raw.get('source_id')
    if not base or sid not in base['_by_id'] or sid not in ws.records:
        return None
    entry = base['_by_id'][sid]
    event = latest(ws, sid)
    current = bindings(ws, sid, reg)
    bound = event['bindings'] if event else entry['bindings']
    notices = []
    for key, label in [('body', '正文或正文核验信息'), ('identity', '文献身份'), ('rules', '筛选规则'), ('assessment', '系统判断'), ('historical_review', '旧人工审核')]:
        if current[key] != bound[key]:
            notices.append(label + '已变化，请确认是否沿用最终结论')
    if current['other_materials'] != bound['other_materials'] and (not event or event['material_scope'] == 'all_materials'):
        notices.append('附件或其他资料已变化，请核对本次决定的依据范围')
    reg = reg if reg is not None else ws.register(sid)
    actual_files_intact = files_intact(ws, reg, event['material_scope'] if event else 'all_materials')
    if not actual_files_intact:
        notices.append('决定依据文件缺失或实际内容发生变化，请先核对资料')
    changed_since_handoff = current != entry['bindings'] or not actual_files_intact
    revision = event['decision_id'] if event else 'baseline:' + base['baseline_id']
    state = event['state'] if event else entry['state']
    ai_review = bool(event and event.get('confirmation_method') == 'assistant_fulltext_review')
    human_confirmation = bool(event and event.get('confirmation_method') in ('local_interface', 'user_chat_instruction'))
    source_label = ('本次AI全文复核（用户授权）' if ai_review else '本次人工最终决定' if human_confirmation
                    else '本次最终决定（来源待核）' if event else '上轮正式交付（未新增人工复核）')
    return {'source_id': sid, 'state': state, 'label': STATES[state],
            'source_label': source_label,
            'reason': event['reason'] if event else entry['reason'], 'delivery_reason': entry['reason'],
            'delivery_state': entry['state'], 'delivery_label': STATES[entry['state']],
            'confirmed_at': event['confirmed_at'] if event else None,
            'confirmation_method': event.get('confirmation_method') if event else None,
            'reference': event.get('reference', '') if event else '',
            'material_scope': event['material_scope'] if event else 'historical_scope_unknown',
            'revision': revision, 'version_token': digest({'bindings': current, 'register': digest(reg)}),
            'needs_confirmation': bool(notices), 'notices': notices,
            'historical_version_difference': entry['historical_version_difference'],
            'handoff_group': entry['handoff_group'],
            'handoff_intact': not changed_since_handoff,
            'historical_difference_reconciled': entry['historical_version_difference'] and not changed_since_handoff,
            'technical_notice': entry.get('technical_notice', False),
            'new_human_confirmation': human_confirmation, 'ai_fulltext_review': ai_review,
            'has_final_decision_event': bool(event), 'historical_human_disposition': entry['historical_human_disposition']}


def snapshot(ws):
    base = baseline(ws)
    if getattr(ws, 'scoped_project', False):
        rows = []
        rules_sha = sha(ws.project/'config/screening_rules.yaml')
        read_register = ws.register_reader()
        relocations = read_input_relocations()
        for sid, record in ws.records.items():
            path = ws.root/'current'/(sid+'.json')
            raw = read(path) if path.exists() else {'source_id': sid}
            rows.append({**{k: record.get(k, '') for k in ('source_id', 'number', 'title', 'doi', 'pmid')},
                         'system_decision': raw.get('decision'),
                         'final': present_project(ws, raw, rules_sha=rules_sha,
                                                  read_register=read_register, relocations=relocations)})
        info_path = ws.project/'project.json'
        info = read(info_path) if info_path.is_file() else {}
        submitted = info.get('submitted_delivery', {})
        if submitted.get('path'):
            path = (ws.project/submitted['path']).resolve()
            if not path.is_relative_to(ws.project.resolve()):
                raise ValueError('交付快照路径不属于本项目')
            release = read(path)
            archived = {r['source_id']: r for r in release['records']}
            for row in rows:
                record = archived.get(row['source_id'])
                if record:
                    row['final']['submitted_delivery'] = {
                        'status': release['status'], 'label': STATES[record['state']],
                        'revision': record['final_revision'],
                        'matches_current_revision': record['final_revision'] == row['final']['revision']}
        return {'available': True, 'records': rows,
                'counts': {s: sum(r['final']['state'] == s for r in rows) for s in STATES}}
    if not base:
        return {'available': False}
    rows = []
    for entry in base['records']:
        sid = entry['source_id']
        if sid not in ws.records:
            continue
        current_path = ws.root / 'current' / (sid + '.json')
        raw = read(current_path) if current_path.exists() else {'source_id': sid}
        value = present(ws, raw)
        record = ws.records[sid]
        rows.append({'source_id': sid, 'number': record['number'], 'title': record['title'],
                     'doi': record.get('doi', ''), 'pmid': record.get('pmid', ''),
                     'system_decision': raw.get('decision'), 'final': value})
    return {'available': True, 'records': rows,
            'counts': {state: sum(r['final']['state'] == state for r in rows) for state in STATES},
            'needs_confirmation': sum(r['final']['needs_confirmation'] for r in rows),
            'explicit_user_decisions': sum(r['final']['new_human_confirmation'] for r in rows),
            'explicit_ai_decisions': sum(r['final']['ai_fulltext_review'] for r in rows),
            'historical_differences_reconciled': sum(r['final']['historical_difference_reconciled'] for r in rows),
            'delivery_counts': base['delivery_counts']}


def save(ws, data, confirmation_method='local_interface'):
    if confirmation_method not in ('local_interface','user_chat_instruction','assistant_fulltext_review'):
        raise ValueError('最终确认来源无效；API判断由原发布流程保存')
    with ws.lock:
        if ws.busy or getattr(ws, 'queued', False):
            raise ValueError('任务运行中，请结束后保存最终决定')
        sid = safe_id(str(data.get('source_id', '')))
        if sid not in ws.records or (not baseline(ws) and not getattr(ws, 'scoped_project', False)):
            raise ValueError('本项目没有可承接的最终结论')
        raw_path = ws.root / 'current' / (sid + '.json')
        raw = read(raw_path) if raw_path.exists() else {'source_id': sid}
        value = present(ws, raw)
        if not value:
            raise ValueError('该来源记录不在承接清单中')
        if data.get('revision') != value['revision'] or data.get('version_token') != value['version_token']:
            raise ValueError('决定或资料已更新，请刷新后再确认')
        state = data.get('state')
        if state not in STATES or data.get('confirmed') is not True:
            raise ValueError('请选择最终结论并勾选确认')
        reason = data.get('reason', '')
        reference = data.get('reference', '')
        scope = data.get('material_scope', 'all_materials')
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 6000:
            raise ValueError('请填写本次决定的理由或沿用依据（最多6000字）')
        if not isinstance(reference, str) or len(reference) > 3000 or scope not in ('body', 'all_materials'):
            raise ValueError('依据范围或来源记录无效')
        delivery_note = data.get('delivery_note', value.get('delivery_note', '') if state == value['state'] else '')
        if not isinstance(delivery_note, str) or len(delivery_note) > 2000:
            raise ValueError('交付备注须为2000字以内文本')
        reg = ws.register(sid)
        chosen = reg.get('files', []) + (reg.get('imported_attachments', []) if scope == 'all_materials' else [])
        for f in chosen:
            if scope == 'body' and f.get('role') != 'body':
                continue
            if not recorded_path(f['path']).is_file() or sha(f['path']) != f['sha256']:
                raise ValueError('决定依据文件缺失或内容变化，请先核对资料')
        if state == 'include':
            from .triage_workspace import identity_blocked, complete_for_assessment
            from .material_versions import identity_admitted
            bodies = [f for f in reg['files'] if f['role'] == 'body']
            if len(bodies) != 1 or not identity_admitted(bodies[0]) or identity_blocked(bodies[0]) or not complete_for_assessment(bodies[0]):
                raise ValueError('请先核对正文身份及完整性，再确认纳入')
        event = {'event_version': 'legacy-final-1', 'decision_id': uuid.uuid4().hex,
                 'source_id': sid, 'state': state, 'reason': reason.strip(), 'reference': reference.strip(),
                 'confirmed_at': now(), 'confirmation_method': confirmation_method,
                 'material_scope': scope, 'bindings': bindings(ws, sid, reg),
                 'previous_revision': value['revision'], 'baseline_id': (baseline(ws) or {}).get('baseline_id')}
        event['delivery_note'] = delivery_note.strip()
        if confirmation_method == 'user_chat_instruction' and state == value['state']:
            event['judgment_source'] = value.get('judgment_source', value['source_label'])
        write(root(ws) / 'events' / sid / (event['confirmed_at'].replace(':', '-') + '_' + event['decision_id'] + '.json'), event)
        return present(ws, raw)


def assessment_material_changes(ws, raw, reg):
    """Explain why an existing assessment is historical, without changing its validity."""
    cid = raw.get('collection_id', '')
    if not isinstance(cid,str) or len(cid)!=64 or any(c not in '0123456789abcdef' for c in cid):
        return ['正文、附件登记或附件台账版本已变化']
    path=ws.root/'collections'/(cid+'.json')
    if not path.is_file():return ['原冻结资料快照不可用，无法逐项比较']
    cache=getattr(ws,'_final_applicability_collections',{})
    ws._final_applicability_collections=cache
    stamp=path.stat().st_mtime_ns
    if cid not in cache or cache[cid][0]!=stamp:cache[cid]=(stamp,read(path))
    entry=next((i for i in cache[cid][1]['records'] if i['record']['source_id']==raw['source_id']),None)
    if not entry or digest(entry['materials'])!=raw.get('materials_sha256'):
        return ['原冻结资料与此API结果的绑定不一致，需核对历史记录']
    old=entry['materials'];changes=[]
    old_files=old.get('files',[])+old.get('imported_attachments',[])
    files=reg.get('files',[])+reg.get('imported_attachments',[])
    old_hashes={f['sha256'] for f in old_files};hashes={f['sha256'] for f in files}
    if old_hashes!=hashes:changes.append('登记文件新增、移除或内容哈希变化')
    elif {(f['sha256'],f['role']) for f in old_files}!={(f['sha256'],f['role']) for f in files}:
        changes.append('文件角色（正文、附件或候选）已调整；文件内容哈希未变')
    elif old.get('files')!=reg.get('files'):
        changes.append('文件内容及角色未变，核验勾选或登记信息已更新')
    if old.get('attachment_status')!=reg.get('attachment_status'):changes.append('附件取得或分类状态已更新')
    if old.get('supplementary_binding')!=reg.get('supplementary_binding'):changes.append('附件台账版本已更新')
    return changes or ['登记备注、时间或其他资料元数据已更新']


def present_project(ws, raw, reg=None, *, rules_sha=None, read_register=None, relocations=None):
    from .offline_reassessment import resolve
    from .external_checks import apply
    sid = raw.get('source_id')
    if sid not in ws.records:
        return None
    from .material_versions import stale
    reg = reg if reg is not None else (read_register or ws.register)(sid)
    original_raw = raw
    raw=apply(ws,resolve(ws,raw),reg,rules_sha)
    event = latest(ws, sid)
    current = bindings(ws, sid, reg, raw=original_raw, rules_sha=rules_sha)
    notices = []
    prior_api = None
    if event:
        changed = event['bindings'] != current or not files_intact(
            ws, reg, event['material_scope'], relocations=relocations)
        if changed:
            notices.append('决定依据或资料已变化，请重新核对。')
        state, reason = event['state'], event['reason']
        method = event.get('confirmation_method')
        origin = {'local_interface':'人工最终决定',
                  'user_chat_instruction':'用户确认采用（聊天指令）',
                  'assistant_fulltext_review':'AI全文复核（用户授权）'}.get(method,'最终决定（历史来源待核）')
        revision = event['decision_id']
        reference = event.get('reference', '')
    else:
        has_api = raw.get('assessment_mode') == 'final_api'
        material_changed = stale(ws,raw,reg)
        rules_changed = raw.get('rules_sha256') != (rules_sha if rules_sha is not None else sha(ws.project/'config/screening_rules.yaml'))
        intact = files_intact(ws, reg, 'all_materials', relocations=relocations) if has_api else True
        valid = has_api and not material_changed and not rules_changed and intact
        state = raw.get('formal_eligibility', 'pending') if valid else 'pending'
        if state not in STATES:
            state = 'pending'
        reason = raw.get('reason', '尚未执行最终API复核。') if valid else '尚无适用于当前资料的最终API结论。'
        origin, revision = ('已保存API响应的离线复核' if valid and raw.get('offline_reassessment') else 'API最终复核' if valid else '等待最终复核'), digest(raw)
        if valid and raw.get('screening_label'):
            reason=raw['screening_label']+'。'+('待完成外部核查：'+'、'.join(raw['external_pending'])+'。' if raw.get('external_pending') else '')
        previous=(raw.get('original_model_result') or {}).get('formal_eligibility')
        if valid and raw.get('offline_reassessment') and previous is not None and state!=previous:
            notices.append('离线校验更新了系统建议，请审阅后确认；原始结果及人工决定均保留。')
        reference = '\n'.join((e.get('source_file_name', '正文')+' '+e.get('source_location', '')+' '+
                     ', '.join('第'+str(p['pdf_page'])+'页' for p in e.get('locations', []))+'：'+e.get('quote_original', ''))
                     for e in raw.get('evidence', [])) if valid else ''
        if has_api and not valid:
            changes=[]
            if material_changed:changes.extend(assessment_material_changes(ws,raw,reg))
            if rules_changed:changes.append('筛选规则已变化')
            if not intact:changes.append('决定依据文件缺失或实际内容校验不一致')
            notices.extend(changes)
            reason='本篇已有API复核结果，尚不能直接沿用于当前资料：'+'；'.join(changes)+'。'
            origin='已有API结果，待核对适用性'
            prior_api={'assessed_at':raw.get('updated_at'),'reason':raw.get('screening_label') or raw.get('reason',''),
                       'formal_eligibility':raw.get('formal_eligibility','pending'),
                       'changes':changes,'request_id':raw.get('request_id'),
                       'reference':'\n'.join((e.get('source_file_name','正文')+' '+e.get('source_location','')+' '+
                           ', '.join('第'+str(p['pdf_page'])+'页' for p in e.get('locations',[]))+'：'+e.get('quote_original',''))
                           for e in raw.get('evidence',[]))}
    return {'source_id': sid, 'state': state, 'label': STATES[state], 'reason': reason,
            **origin_details(event, raw),
            'screening_recommendation':raw.get('screening_recommendation'),
            'screening_label':raw.get('screening_label'),'external_pending':raw.get('external_pending',[]),
            'source_label': origin, 'reference': reference, 'revision': revision,
            'confirmation_method': event.get('confirmation_method') if event else None,
            'delivery_note': event.get('delivery_note', '') if event else '',
            'previous_api_assessment':prior_api,
            'version_token': digest({'bindings': current, 'register': digest(reg),
                'qualification':digest({k:raw.get(k) for k in ('rule_evaluations','offline_reassessment')})}),
            'needs_confirmation': bool(notices), 'notices': notices,
            'confirmed_at': event['confirmed_at'] if event else raw.get('updated_at') if not prior_api else None,
            'delivery_label': '', 'delivery_reason': '', 'handoff_group': '',
            'new_human_confirmation': bool(event and event.get('confirmation_method') in ('local_interface','user_chat_instruction')),
            'ai_fulltext_review': bool(event and event.get('confirmation_method') == 'assistant_fulltext_review') or (not event and raw.get('assessment_mode') == 'final_api')}
