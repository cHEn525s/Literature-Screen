"""Freeze material versions and plan the batch before authorizing execution."""
import copy
import uuid
from pathlib import Path

from .common import recorded_path, digest, now, sha, write
from .triage_text_quality import coverage_warning, triage_messages
from .workbook_index import validate_index


def freeze(workspace, expression):
    with workspace.lock:
        if workspace.busy:
            raise ValueError('本批运行中')
        validate_index(workspace.index)
        records = []
        for r in workspace.selected(expression):
            reg = workspace.register(r['source_id']); reg = copy.deepcopy(reg)
            file_checks = []
            for f in reg['files'] + reg.get('imported_attachments', []):
                exists = recorded_path(f['path']).is_file()
                file_checks.append({'path': f['path'], 'available': exists})
                if exists and sha(f['path']) != f['sha256']:
                    raise ValueError('登记后文件已变化，请重新登记：'+r['number'])
            records.append({'record': r, 'materials': reg, 'file_checks': file_checks})
        value = {'created_at': now(), 'workbook': workspace.index['workbook'], 'records': records,
                 'rules_sha256': sha(workspace.project/'config/screening_rules.yaml')}
        value['collection_id'] = digest({k: v for k, v in value.items() if k != 'created_at'})
        path = workspace.root/'collections'/(value['collection_id']+'.json')
        if not path.exists():
            write(path, value)
        return value


def build_plan(workspace, cid, force=False, persist=True):
    from .screening_runner import load_config
    from .cost_control import micro_cost
    from .evidence_selector import token_upper_bound
    if getattr(workspace,'scoped_project',False):
        from .evidence_selector import model_content_upper_bound as token_upper_bound
    c = workspace.collection(cid); config = load_config(workspace.project)
    # Keep the selected official model/thinking setting, one request, no whole-answer repair.
    config = {**config, 'max_requests_per_record': 1, 'max_attempts': 1, 'max_schema_repairs': 0}
    price = workspace.price(); items = []
    from .billing_review import snapshot as billing_snapshot
    billing=billing_snapshot(workspace)
    peer_billing = workspace.peer_billing() if hasattr(workspace,'peer_billing') else {}
    billing['hold_micro_usd'] += peer_billing.get('hold_micro_usd',0)
    for item in c['records']:
        sid = item['record']['source_id']; body, cache, index = workspace.body_input(item)
        row = {'source_id': sid, 'number': item['record']['number'], 'title': item['record']['title'],
               'pmid': item['record']['pmid'], 'action': 'retain_material_review', 'cost_micro_usd': 0}
        if index and index.get('text_coverage'):
            row.update(text_coverage=index['text_coverage'],coverage_warning=coverage_warning(index))
        saved=None
        if body and cache['pages'] and not cache['blocked']:
            version=workspace.version(body,cache);saved=workspace.cached(sid,version)
        if sid in billing['blocked_source_ids'] and not (saved and not force):
            row['action']='retain_billing_review';items.append(row);continue
        if body and cache['pages'] and not cache['blocked']:
            row['version'] = version
            row['cache_status'] = 'reusable' if saved else 'new_or_changed_dependencies'
            if saved and not force:
                row['action'] = 'reuse'
            else:
                messages = triage_messages(workspace.rules(), index)
                bound = token_upper_bound(messages)
                row.update(input_upper=bound, output_upper=config['max_tokens'], context_limit=1000000)
                if index.get('context_compaction'):
                    row['context_compaction']=copy.deepcopy(index['context_compaction'])
                if bound+config['max_tokens'] <= 1000000:
                    row.update(action='send_body', input_upper=bound,
                               cost_micro_usd=micro_cost(bound, config['max_tokens'], price),
                               body_sha256=body['sha256'], pages=cache['page_count'])
                    if sid in billing['retry_allowed_source_ids']:
                        row['unknown_retry_permission_ids']=[r['retry_permission_id'] for r in billing['items']
                            if r['source_id']==sid and r['retry_authorized']]
                else:
                    row['action'] = 'retain_context_review'
                    row['blocking_reason']=(f"正文和附件的输入保守上界 {bound:,}，加输出预留 "
                        f"{config['max_tokens']:,}，超过单次请求上限 1,000,000。"
                        '资料身份核对已通过，但当前完整文字无法放入一次请求；本条未发送，费用为0。')
        items.append(row)
    value = {'collection_id': cid, 'created_at': now(), 'force': bool(force), 'items': items,
             'currency':'CNY','billing_hold_micro_usd':billing['hold_micro_usd'],
             'config': config, 'price': price,
             'max_requests': sum(r['action'] == 'send_body' for r in items),
             'worst_case_micro_usd': sum(r['cost_micro_usd'] for r in items),
             'scope': ('原规则白名单及正文可提取文字片段；部分异常页文字不发送，具体页码见逐篇提示；附件本体不发送、不判读。'
                       if any(r.get('text_coverage',{}).get('excluded_text_pages') for r in items) else
                       '原规则白名单及已核对正文的全部文字片段；附件本体不发送、不判读。')}
    if getattr(workspace, 'scoped_project', False):
        value['scope'] = '已核对正文、已收录结果附件的可提取文字及原规则；用于最终纳排复核。'
    value['plan_id'] = uuid.uuid4().hex
    if persist:
        with workspace.lock:
            workspace.plans[value['plan_id']] = copy.deepcopy(value)
        write(workspace.root/'plans'/(value['plan_id']+'.json'), value)
    return value
