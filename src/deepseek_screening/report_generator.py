"""One renderer for normal exports and complete, immutable review packs."""
import csv
import json
from collections import Counter
from pathlib import Path
from .common import write,digest
from .review_tasks import build_tasks,C_LABELS


def citation_coverage(report, displayed_ids=None):
    model=report.get('model_original') or {}
    ids=[e['evidence_id'] for e in model.get('evidence',[])]
    uses={}
    def add(eids,label):
        for eid in eids:uses.setdefault(eid,[]).append(label)
    for r in model.get('rules',[]):add(r['evidence_ids'],'rule:'+r['rule_id'])
    for name in ('attachment_clues','study_links'):
        for i,c in enumerate(model.get(name,[])):add(c['evidence_ids'],name+':'+str(i+1))
    add((model.get('report_context') or {}).get('evidence_ids',[]),'report_context')
    for r in (model.get('document_checks') or {}).get('language_pages',[]):add(r['evidence_ids'],'language:'+r['segment_id'])
    bound={e['evidence_id']:e for e in report.get('validation',{}).get('bound_evidence',[])}
    defined=set(ids);displayed=set(ids if displayed_ids is None else displayed_ids)
    missing=sorted(set(uses)-defined)
    duplicate=sorted(k for k,v in Counter(ids).items() if v>1)
    invalid=sorted(eid for eid in uses if eid in defined and not bound.get(eid,{}).get('quote_verified'))
    omitted=sorted(set(uses)&defined-displayed)
    return {'source_id':report['source_id'],'uses':uses,'defined_ids':ids,
            'undefined_ids':missing,'duplicate_ids':duplicate,'unverified_ids':invalid,
            'display_omissions':omitted,'complete':not(missing or duplicate or invalid or omitted)}


def _cell(value):return str(value).replace('|',r'\|').replace('\n',' ')


def markdown(report,annotations=None,task_projection=None):
    p=report['policy_recommendation'];model=report.get('model_original') or {};val=report.get('validation',{})
    coverage=citation_coverage(report);effective=p.get('semantic_review',{}).get('effective_rule_statuses',{})
    lines=[f"# {report['source_id']} 完整初筛审阅报告",'',
        f"标题：{report['basic_info']['title']}",f"正文 SHA256：{report['body']['sha256']}",
        f"报告版本：{report['version_sha256']}；模型契约：{model.get('schema_version','历史契约')}；报告契约：{report.get('report_schema_version','历史契约')}",
        f"程序建议：{p['recommendation']}；队列：{p['queue']}（A也只是可能纳入）",
        f"模型原建议：{model.get('recommendation','无')}",
        '正式纳排：未评定；医学准确性：未验收。历史模型意见不因本次展示被改写。','',
        f"复核类型：{C_LABELS.get(p.get('uncertainty_kind'),p.get('uncertainty_kind','历史未细分'))}；正文未明：{', '.join(p.get('content_unclear_rules',[])) or '无/历史未细分'}；外查待办：{', '.join(p.get('external_pending_rules',[])) or '见任务'}。",'',
        '## 逐规则判断（原状态与程序有效状态分列）','',
        '| 规则 | 模型原状态 | 程序有效状态 | 原解释 | 证据 |', '|---|---|---|---|---|']
    for r in model.get('rules',[]):
        lines.append('| '+' | '.join(_cell(x) for x in [r['rule_id'],r['status'],effective.get(r['rule_id'],r['status']),r['explanation'],', '.join(r['evidence_ids']) or '无'])+' |')
    lines+=['','## 当前报告、当前分析与母试验','',json.dumps(model.get('report_context',{'status':'历史契约未提供；不补造'}),ensure_ascii=False,indent=2)]
    if p.get('semantic_review',{}).get('flags'):
        lines+=['','## 程序证据充分性提示','']
        for f in p['semantic_review']['flags']:lines.append(f"- {f['rule_id']}：{f['code']}；有效状态按 unclear，需复核。")
    lines+=['','## 完整证据目录（含仅供附件、关联、角色和语言使用的证据）','']
    bound={e['evidence_id']:e for e in val.get('bound_evidence',[])}
    for e in model.get('evidence',[]):
        eid=e['evidence_id'];q=val.get('evidence_quality',{}).get(eid,{})
        lines += [f"### {eid}",'',f"PDF第{e['pdf_page']}页 / {e['segment_id']}；逐字绑定：{bound.get(eid,{}).get('quote_verified','未记录')}。",
            f"用途：{', '.join(coverage['uses'].get(eid,[])) or '未引用'}；对象：{e.get('assessment_scope','历史未声明')}；维度：{', '.join(e.get('support_dimensions',[])) or '历史未声明'}。",
            f"章节依据：{json.dumps(q or e.get('section_basis',{'status':'历史未声明'}),ensure_ascii=False)}",'',
            '> '+e['quote'].replace('\n','\n> '),'']
    for name,label in [('attachment_clues','附件线索（正文描述不等于附件本体已核）'),('study_links','试验关系线索（不等于外查完成）')]:
        lines+=['','## '+label,'']
        for clue in model.get(name,[]):
            lines.append('- '+clue['description']+'；证据：'+', '.join(clue['evidence_ids'])+'；状态：'+clue['status'])
            if clue.get('kind'):lines.append('  类别：'+clue['kind']+'；原文值：'+clue['raw_value']+'；标准化值：'+str(clue.get('normalized_value')))
        if not model.get(name):lines.append('未提供线索；检查范围：'+json.dumps(model.get('relationship_check',{'status':'历史未结构化'}),ensure_ascii=False))
    lines+=['','## 全文语言、章节与覆盖核查','',json.dumps(val.get('document_quality',{'status':'历史契约未核；不补造'}),ensure_ascii=False,indent=2),
        '','## 新增源文复核意见（与模型原输出分开）','']
    for a in annotations or []:
        if a['source_id']==report['source_id']:
            lines+=['```json',json.dumps(a,ensure_ascii=False,indent=2),'```']
    if not annotations:lines.append('无本轮源文注释；这不表示旧判断已被独立确认。')
    lines+=['','## 负责人裁定','',json.dumps(report.get('review',{}),ensure_ascii=False,indent=2),
            '','## 复核任务及可逆状态','']
    projection=task_projection or build_tasks([report])
    for t in projection['tasks']:
        if t['source_id']==report['source_id']:lines.append(f"- {t['type']}：{t['status']}；排除复核必需：{t['required_for_exclusion']}；{t['description']}；ID {t['task_id']}")
    lines+=['','## 引用覆盖检查','',json.dumps(coverage,ensure_ascii=False,indent=2),
            '','## 完整原始审阅数据','', '```json',json.dumps(report,ensure_ascii=False,indent=2),'```','']
    return '\n'.join(lines)


def save_report(project,report):
    from .common import read
    import jsonschema
    jsonschema.Draft202012Validator(read(Path(project)/'config/report_schema.json')).validate(report)
    path=Path(project)/'data/screening_results'/report['source_id']/(report['version_sha256']+'.json')
    write(path,report)
    md=Path(project)/'data/readable_reports'/report['source_id']/(report['version_sha256']+'.md')
    md.parent.mkdir(parents=True,exist_ok=True)
    with md.open('x',encoding='utf-8') as f:f.write(markdown(report))
    return path


def export_reports(reports,output,annotations=None):
    from .review_annotations import validate_annotations
    annotations=validate_annotations(reports,annotations)
    import re
    if any(not re.fullmatch('[a-f0-9]{64}',r['version_sha256']) for r in reports):raise ValueError('invalid report version')
    projection=build_tasks(reports)
    output=Path(output);output.mkdir(parents=True,exist_ok=False)
    write(output/'reports.json',reports);write(output/'annotations.json',{'annotations':annotations})
    coverage=[citation_coverage(r) for r in reports]
    write(output/'citation_coverage.json',coverage);write(output/'review_tasks.json',projection)
    write(output/'provenance.json',{'input_reports':[{'source_id':r['source_id'],'fingerprint':digest(r)} for r in reports],
        'new_API_requests':0,'mode':'offline_presentation_and_source_annotations_only','historical_reports_rewritten':False})
    with (output/'summary.csv').open('x',encoding='utf-8-sig',newline='') as f:
        fields=['source_id','version_sha256','model_recommendation','policy_recommendation','queue','risks']
        w=csv.DictWriter(f,fieldnames=fields);w.writeheader()
        for r in reports:
            p=r['policy_recommendation'];w.writerow({'source_id':r['source_id'],'version_sha256':r['version_sha256'],
                'model_recommendation':(r.get('model_original') or {}).get('recommendation',''),
                'policy_recommendation':p['recommendation'],'queue':p['queue'],'risks':'|'.join(p['risks'])})
    for r in reports:
        with (output/(r['source_id']+'_'+r['version_sha256'][:12]+'.md')).open('x',encoding='utf-8') as f:f.write(markdown(r,annotations,projection))
    (output/'README.md').write_text('# 完整离线审阅包\n\n原模型、程序、源文注释和负责人裁定分列。附件线索不是附件本体核查；历史回放不是新版实测。\n\n'+
        '\n'.join('- ['+r['source_id']+']('+r['source_id']+'_'+r['version_sha256'][:12]+'.md)' for r in reports)+'\n','utf-8')
    return {'exported':len(reports),'citation_coverage_complete':all(c['complete'] for c in coverage),'output':str(output)}
