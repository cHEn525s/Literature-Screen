"""Local identity diagnostics and separately audited human title/DOI reviews."""
import re
from pathlib import Path
from .common import sha, now, digest


def local_check_binding(workspace, sid, file_sha256, config_sha=None):
    """Bind a server-generated diagnostic to the exact file, record and checker."""
    from .intake_manifest import record_binding
    return digest({'contract': 'local-identity-check-1', 'file': file_sha256,
                   'record': record_binding(workspace.records[sid]),
                   'policy': config_sha or sha(workspace.project/'config/body_matching.yaml'),
                   'checker': sha(Path(__file__)),
                   'pdf_inspector': sha(Path(__file__).with_name('pdf_identity.py'))})

EXTRA_REVIEW_STATEMENTS={
    'pagination_requires_review':'已核对首页、末页和中间页面，确认正文连续完整，页码差异不代表缺页',
    'own_pmid_conflict':'已对照首页题名、作者、年份及PMID等书目信息，确认属于当前文献',
    'not_main_article':'已阅读文件，确认这是当前文献的完整正文，不是纯附件、方案、摘要或错误页',
    'identity_text_unreadable':'已在预览或本机阅读器核对文献身份并逐页查看，确认正文可读且完整；系统文字提取与人工阅读结论分别保留',
}


def check_identity(workspace, sid, path):
    from .pdf_identity import inspect_pdf, config
    if sid not in workspace.records:
        raise ValueError('来源记录号不存在')
    path=Path(path).resolve()
    if path.suffix.lower() != '.pdf':
        raise ValueError('正文身份核验仅支持PDF')
    cfg=config(workspace.project);facts=inspect_pdf(path,cfg)
    result = diagnose_facts(workspace.records[sid], facts, cfg)
    file_sha256 = facts.get('file_sha256') or sha(path)
    return {**result, 'file_sha256':file_sha256,
            'local_check_binding':local_check_binding(workspace,sid,file_sha256)}


def diagnose_facts(record, facts, cfg):
    """Evaluate an inspected PDF against one record without extracting the PDF again."""
    from .pdf_identity import title_score, normalize_doi
    from .body_matching import NON_BODY
    issues=[];score=0.
    if facts.get('technical_error'):
        issues.append('identity_text_unreadable')
    else:
        score=title_score(record['title'],facts['frontmatter_text'])
        if facts['document_type'] in NON_BODY:issues.append('not_main_article')
        if score < cfg['review_title_score']:issues.append('title_not_corroborated')
        if record.get('doi') and facts['own_dois'] and normalize_doi(record['doi']) not in facts['own_dois']:
            issues.append('own_doi_conflict')
        if record.get('pmid') and facts['own_pmids'] and record['pmid'] not in facts['own_pmids']:
            issues.append('own_pmid_conflict')
        if facts['pagination']['count_mismatch']:issues.append('pagination_requires_review')
    return {'source_id':record['source_id'],'file_sha256':facts.get('file_sha256'),
        'checked_at':now(),'inspector_version':facts.get('inspector_version'),
        'expected':{k:record.get(k,'') for k in ('title','doi','pmid','year','authors')},
        'frontmatter':facts.get('frontmatter_text','')[:6500],
        'found_dois':facts.get('own_dois',[]),'found_pmids':facts.get('own_pmids',[]),
        'title_score':score,'page_count':facts.get('page_count'),
        'pagination':facts.get('pagination',{}),'document_type':facts.get('document_type'),
        'technical_error':facts.get('technical_error'),'quality_flags':facts.get('quality_flags',[]),
        'issues':issues,'manual_review_allowed':'title_not_corroborated' in issues,
        'manual_doi_review_allowed':'own_doi_conflict' in issues}


def record_manual_review(record, file, request, check):
    if not request or request.get('confirmed') is not True:
        return None
    if (request.get('source_id') != record['source_id'] or request.get('file_sha256') != file['sha256']
            or request.get('expected_title',record['title']) != record['title']):
        raise ValueError('人工题名复核对应的文献或文件已变化，请取消人工复核并保存登记，再查看首页后重新确认')
    note=request.get('note','')
    if not isinstance(note,str) or len(note)>3000:
        raise ValueError('人工题名复核备注格式无效或过长')
    applicable=(file['role']=='body' and file['identity_verified'] is True and check['manual_review_allowed'])
    return {'confirmed':True,'source_id':record['source_id'],'file_sha256':file['sha256'],
        'expected_title':record['title'],'method':'pdf_first_page_visual_review',
        'statement':'用户确认已对照PDF首页题名、作者及年份等书目信息，属于当前文献',
        'status':'accepted_for_title_only' if applicable else 'not_applicable',
        'reviewed_at':now(),'note':note.strip()}


def manual_title_accepted(file):
    review=file.get('manual_identity_review') or {}
    return (review.get('confirmed') is True and review.get('status')=='accepted_for_title_only'
        and review.get('method')=='pdf_first_page_visual_review'
        and review.get('source_id')==file.get('identity_source_id')
        and bool(file.get('sha256')) and review.get('file_sha256')==file['sha256'])


def record_manual_doi_review(record,file,request,check):
    from .pdf_identity import normalize_doi
    if not request or request.get('confirmed') is not True:
        return None
    if (request.get('source_id') != record['source_id'] or request.get('file_sha256') != file['sha256']
            or request.get('expected_doi',record.get('doi','')) != record.get('doi','')
            or request.get('expected_title',record['title']) != record['title']):
        raise ValueError('DOI人工复核对应的文献或文件已变化，请取消旧复核并保存后重新确认')
    printed=normalize_doi(request.get('printed_doi',''))
    if printed and not re.fullmatch(r'10\.\d{4,9}/[^\s<>"\u201c\u201d]+',printed):
        raise ValueError('此前填写的DOI格式无效，请取消旧复核并保存后重新确认')
    title_ok=('title_not_corroborated' not in check['issues'] or manual_title_accepted(file))
    applicable=(file['role']=='body' and file['identity_verified'] is True and
                check['manual_doi_review_allowed'] and title_ok)
    return {'confirmed':True,'source_id':record['source_id'],'file_sha256':file['sha256'],
        'expected_title':record['title'],'expected_doi':record.get('doi',''),
        'detected_dois':check['found_dois'],'printed_doi':printed,
        'method':'pdf_first_page_doi_visual_review',
        'confirmation_mode':'visual_confirmation',
        'statement':'用户确认已对照PDF首页核对DOI、题名、作者及年份，属于当前文献，继续后续判断；无需重新填写DOI',
        'status':'accepted_for_doi_only' if applicable else 'not_applicable','reviewed_at':now()}


def manual_doi_accepted(file):
    review=file.get('manual_doi_review') or {}
    return (review.get('confirmed') is True and review.get('status')=='accepted_for_doi_only'
        and review.get('method')=='pdf_first_page_doi_visual_review'
        and (review.get('confirmation_mode')=='visual_confirmation' or bool(review.get('printed_doi')))
        and review.get('source_id')==file.get('identity_source_id')
        and bool(file.get('sha256')) and review.get('file_sha256')==file['sha256'])


def record_issue_reviews(record,file,requests,check):
    if not isinstance(requests,dict) or set(requests)-set(EXTRA_REVIEW_STATEMENTS):
        raise ValueError('人工核验项目无效')
    result={}
    for issue,request in requests.items():
        if not isinstance(request,dict):raise ValueError('人工核验记录格式无效')
        if request.get('confirmed') is not True:continue
        if (request.get('source_id')!=record['source_id'] or request.get('file_sha256')!=file['sha256']
                or any(request.get('expected_'+key,record.get(key,''))!=record.get(key,'')
                       for key in ('title','doi','pmid'))):
            raise ValueError('人工核验对应的文献或文件已变化，请取消旧复核并保存后重新确认')
        applicable=(issue in check['issues'] and file['role']=='body' and file['identity_verified'] is True)
        if issue in ('pagination_requires_review','identity_text_unreadable'):
            applicable=applicable and file['complete_verified'] is True
        result[issue]={'confirmed':True,'issue':issue,'source_id':record['source_id'],
            'file_sha256':file['sha256'],'expected_title':record['title'],
            'expected_doi':record.get('doi',''),'expected_pmid':record.get('pmid',''),
            'method':'pdf_issue_visual_review','statement':EXTRA_REVIEW_STATEMENTS[issue],
            'status':'accepted_for_this_issue' if applicable else 'not_applicable',
            'reviewed_at':now(),'automatic_findings':{k:check.get(k) for k in
                ('found_pmids','document_type','page_count','pagination','technical_error','quality_flags')}}
    return result


def manual_check_accepted(file,issue):
    review=(file.get('manual_issue_reviews') or {}).get(issue,{})
    return (issue in EXTRA_REVIEW_STATEMENTS and review.get('confirmed') is True
        and review.get('issue')==issue and review.get('status')=='accepted_for_this_issue'
        and review.get('method')=='pdf_issue_visual_review'
        and review.get('source_id')==file.get('identity_source_id')
        and bool(file.get('sha256')) and review.get('file_sha256')==file['sha256'])
