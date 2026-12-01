"""Append-only, source-bound external checks entered by the reviewer; no network."""
import copy
import uuid
from .common import read,write,digest,sha,now,safe_id


def binding(raw):
    return digest({k:raw.get(k) for k in ('source_id','rules_sha256','materials_sha256',
        'body_binding_sha256','request_id','run_id')})


def receipts(workspace,raw,register=None,rules_sha=None):
    values={}
    if (raw.get('rules_sha256')!=(rules_sha if rules_sha is not None else sha(workspace.project/'config/screening_rules.yaml')) or
            raw.get('materials_sha256')!=digest(register if register is not None else workspace.register(raw['source_id']))):return values
    folder=workspace.root/'external_checks'/safe_id(raw['source_id'])
    for path in sorted(folder.glob('*.json')):
        event=read(path)
        if event.get('binding')!=binding(raw):continue
        rid=event.get('rule_id')
        if rid not in values or (event['checked_at'],event['check_id'])>(values[rid]['checked_at'],values[rid]['check_id']):
            values[rid]=event
    return values


def apply(workspace,raw,register=None,rules_sha=None):
    if not raw.get('rule_evaluations'):return raw
    from .qualification import decide
    result=copy.deepcopy(raw)
    if (raw.get('screening_recommendation')=='exclude' and raw.get('decision')=='retain'
            and raw.get('formal_eligibility')=='pending'):
        result['qualification_quality_blocked']=True
        result['qualification_quality_notice']='排除建议的文字质量或覆盖范围尚待人工核对。'
    saved=receipts(workspace,raw,register,rules_sha)
    for row in result['rule_evaluations']:
        event=saved.get(row['rule_id'])
        if not row['external_required'] or not event:continue
        row.update(status=event['status'],validated=True,explanation=event['explanation'],
                   external_verified=event['status'] in ('met','not_met'),
                   status_source='external_review',external_review=event)
        row['validation_errors']=[]
        result['final_validation_errors']=[e for e in result['final_validation_errors']
                                            if not e.startswith(row['rule_id']+'：')]
    return decide(result)


def save(workspace,data):
    with workspace.lock:
        if workspace.busy or getattr(workspace,'queued',False):raise ValueError('批次运行中，请结束后登记核查')
        sid=safe_id(str(data.get('source_id','')))
        if sid not in workspace.records or not getattr(workspace,'scoped_project',False):raise ValueError('项目或文献无效')
        current=workspace.current(sid)
        if not current or not current.get('rule_evaluations'):raise ValueError('请先完成本篇响应的离线校验')
        if current['assessment_fingerprint']!=data.get('assessment_fingerprint'):raise ValueError('结果已更新，请刷新后核查')
        if current['stale_rules'] or current['stale_materials']:raise ValueError('规则或资料已变化，请先核对')
        from .final_decisions import files_intact
        if not files_intact(workspace,workspace.register(sid),'all_materials'):raise ValueError('依据文件缺失或内容已变化，请先核对')
        rule=next((r for r in workspace.rules()['rules'] if r['rule_id']==data.get('rule_id')),None)
        if not rule or not rule.get('external_or_cross_record'):raise ValueError('本项不是外部核查项')
        status=data.get('status');reference=data.get('reference','');explanation=data.get('explanation','')
        if status not in ('met','not_met','unclear') or data.get('confirmed') is not True:raise ValueError('请选择状态并确认已按所填来源核查')
        if not isinstance(reference,str) or not reference.strip() or len(reference)>6000:raise ValueError('请填写实际核查来源、范围或记录')
        if not isinstance(explanation,str) or not explanation.strip() or len(explanation)>6000:raise ValueError('请填写本项核查结论及依据')
        event={'check_id':uuid.uuid4().hex,'source_id':sid,'rule_id':rule['rule_id'],
            'status':status,'reference':reference.strip(),'explanation':explanation.strip(),
            'binding':binding(current),'checked_at':now(),'method':'local_reviewer_entry',
            'confirmed':True}
        write(workspace.root/'external_checks'/sid/(event['check_id']+'.json'),event)
        return workspace.current(sid)
