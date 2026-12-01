"""Explicit project rule changes; keep materials, judgments and billing immutable."""
import os
import uuid
from pathlib import Path

from .common import read, write, sha, digest, now

LUNG = 'lung-rct-v1'
BATCH2 = 'batch2-cancer-v1'
RULE_ORDER = [f'I{i:02d}' for i in range(1, 6)] + [f'X{i:02d}' for i in range(1, 12)]


def templates(runtime):
    values = [{'id': LUNG, 'name': '肺癌RCT筛选规则',
               'description': '原肺癌规则，I01限定确诊肺癌。',
               'path': Path(runtime)/'config/screening_rules.yaml'}]
    manifest = Path(runtime)/'config/rule_templates/catalog.json'
    if manifest.is_file():
        for entry in read(manifest)['templates']:
            path = (Path(runtime)/entry['path']).resolve()
            if not path.is_relative_to(Path(runtime).resolve()/'config/rule_templates') or sha(path) != entry['sha256']:
                raise ValueError('已确认规则模板校验失败，请先核对规则文件')
            values.append({**entry, 'path': path})
    return values


def public_templates(runtime):
    return [{k: v for k, v in t.items() if k != 'path'} | {'sha256': sha(t['path'])}
            for t in templates(runtime)]


def template(runtime, template_id):
    match = next((t for t in templates(runtime) if t['id'] == template_id), None)
    if not match:
        raise ValueError('请选择已登记并确认的筛选规则')
    import yaml
    rules = yaml.safe_load(match['path'].read_text('utf-8'))
    if [r['rule_id'] for r in rules.get('rules', [])] != RULE_ORDER:
        raise ValueError('规则编号或顺序无效')
    return match


def state(registry, pid):
    ws = registry.workspace(pid)
    current_sha = sha(ws.project/'config/screening_rules.yaml')
    choices = public_templates(registry.runtime)
    match = next((t for t in choices if t['sha256'] == current_sha), None)
    return {'project_id': pid, 'editable': pid != 'legacy',
            'current': {'id': match['id'] if match else None,
                        'name': match['name'] if match else '项目自有规则',
                        'sha256': current_sha, 'version': ws.rules().get('version')},
            'templates': choices,
            'notice': '切换保留清单、文件、对应和完整性核对、历史判断及费用。旧规则筛选结果需重新核对，调用前须重新冻结资料。'}


def preview(registry, pid, target_id):
    if pid == 'legacy':
        raise ValueError('第一批已完成项目的规则保持只读')
    ws = registry.workspace(pid)
    with ws.lock:
        target = template(registry.runtime, target_id)
        current_sha = sha(ws.project/'config/screening_rules.yaml')
        target_sha = sha(target['path'])
        current = [read(p) for p in (ws.root/'current').glob('*.json')]
        preparation = {'intake_ready', 'material_review', 'manual_full_text_review'}
        # Include content digests so changes between preview and apply require a new preview.
        paths = [ws.project/'data/project_index.json']
        for folder in (ws.root/'current', ws.root/'reviews', ws.root/'collections',
                       ws.root/'final_decisions/events', ws.root/'register',
                       ws.project/'supplementary/records'):
            paths.extend(folder.rglob('*.json'))
        binding = {str(p.relative_to(ws.project)): sha(p) for p in sorted(paths) if p.is_file()}
        impact = {'records': len(ws.records), 'registered_records': len(list((ws.root/'register').glob('*.json'))),
                  'preparation_records': sum(r.get('technical_status') in preparation for r in current),
                  'saved_assessments': sum(r.get('technical_status') not in preparation for r in current),
                  'api_assessments': sum(bool(r.get('request_id')) or r.get('assessment_mode') == 'final_api' for r in current),
                  'human_reviews': len(list((ws.root/'reviews').glob('*.json'))),
                  'final_decision_events': len(list((ws.root/'final_decisions/events').rglob('*.json'))),
                  'frozen_collections': len(list((ws.root/'collections').glob('*.json'))),
                  'supplementary_records': len(list((ws.project/'supplementary/records').glob('*.json')))}
        result = {'project_id': pid, 'target_id': target_id, 'target_name': target['name'],
                  'current_sha256': current_sha, 'target_sha256': target_sha,
                  'unchanged': current_sha == target_sha, 'impact': impact}
        import yaml
        old_rules = {r['rule_id']: r for r in ws.rules()['rules']}
        new_rules = yaml.safe_load(target['path'].read_text('utf-8'))['rules']
        result['rule_changes'] = [{'rule_id': r['rule_id'], 'label': r['label'],
                                  'before': old_rules[r['rule_id']]['target_clause'],
                                  'after': r['target_clause'],
                                  'explanation_before': old_rules[r['rule_id']]['operational_definition'],
                                  'explanation_after': r['operational_definition']}
                                 for r in new_rules if old_rules.get(r['rule_id']) != r]
        result['preview_token'] = digest({**result, 'binding': binding})
        return result


def atomic_bytes(path, content):
    path = Path(path)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_bytes(content)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def change(registry, pid, target_id, preview_token, confirmed):
    if confirmed is not True:
        raise ValueError('请先预览影响并确认切换规则')
    # Match task-start lock order; nothing can start with a mixture of rule versions.
    with registry.execution_lock, registry.lock:
        if pid == 'legacy':
            raise ValueError('第一批已完成项目的规则保持只读')
        ws = registry.workspace(pid)
        with ws.lock:
            acquisition = getattr(registry, 'acquisition', None)
            supplementary = getattr(registry, 'supplementary', None)
            active = ws.busy or getattr(ws, 'queued', False)
            active = active or (acquisition and acquisition.active.get(pid))
            active = active or (supplementary and (supplementary.active.get(pid) or
                supplementary.classifying.get(pid) or supplementary.content_review.active.get(pid)))
            if active:
                raise ValueError('本项目有任务运行中，请等待结束后切换规则')
            plan = preview(registry, pid, target_id)
            if preview_token != plan['preview_token']:
                raise ValueError('规则或项目资料已变化，请重新预览影响')
            if plan['unchanged']:
                return {**plan, 'changed': False}
            target = template(registry.runtime, target_id)
            rule_path = ws.project/'config/screening_rules.yaml'
            project_path = ws.project/'project.json'
            old_bytes, old_metadata = rule_path.read_bytes(), project_path.read_bytes()
            new_bytes = target['path'].read_bytes()
            import hashlib
            if hashlib.sha256(new_bytes).hexdigest() != plan['target_sha256']:
                raise ValueError('规则模板已变化，请重新预览')
            folder = ws.project/'receipts/rule_changes'/uuid.uuid4().hex
            folder.mkdir(parents=True)
            (folder/'before.yaml').write_bytes(old_bytes)
            (folder/'after.yaml').write_bytes(new_bytes)
            receipt = {**plan, 'changed_at': now(), 'confirmed': True, 'status': 'prepared',
                       'previous_project': read(project_path),
                       'preserved': ['inputs', 'library', 'register', 'acquisition', 'supplementary',
                                     'current', 'reviews', 'final_decisions', 'billing'],
                       'api_called': False}
            write(folder/'event.json', receipt)
            try:
                atomic_bytes(rule_path, new_bytes)
                value = {**receipt['previous_project'], 'rules_template': target_id,
                         'rules_sha256': plan['target_sha256'], 'rules_updated_at': receipt['changed_at']}
                write(project_path, value, immutable=False)
                write(folder/'event.json', {**receipt, 'status': 'applied'}, immutable=False)
            except Exception:
                atomic_bytes(rule_path, old_bytes)
                atomic_bytes(project_path, old_metadata)
                write(folder/'event.json', {**receipt, 'status': 'rolled_back'}, immutable=False)
                raise
            ws.plans.clear()
            return {**plan, 'changed': True, 'receipt_id': folder.name,
                    'notice': '规则已切换。资料和历史记录保留；旧规则判断需重新核对，请重新冻结资料并预览API计划。'}
