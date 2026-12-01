"""PDF-to-original-Excel reconciliation and conservative main-body admission."""
from pathlib import Path
from .common import recorded_path, now,sha,digest,read,write
from .workbook_index import validate_index
from .pdf_identity import config,inspect_pdf,title_score,normalize_doi,title_text

NON_BODY={'error_or_access_page','supplement_or_appendix','protocol','abstract_or_poster'}

def match_facts(facts,index,cfg=None,expected_source_ids=None):
    c=cfg or config();result={'pdf':facts,'candidates':[],'matched_source_id':None,
        'identity_status':'unmatched','file_status':'needs_identity_review','blockers':[]}
    if facts.get('technical_error'):
        result.update(file_status='extraction_blocked',blockers=[facts['technical_error']]);return result
    own={normalize_doi(d) for d in facts['own_dois']};candidates=[]
    for r in index['records']:
        score=title_score(r['title'],facts['frontmatter_text'])
        doi=normalize_doi(r.get('doi'));doi_match=bool(doi and doi in own)
        pmid_match=bool(r.get('pmid') and r['pmid'] in facts['own_pmids'])
        if score<c['review_title_score'] and not doi_match and not pmid_match:continue
        blockers=list(r.get('baseline_issues',[]))
        if doi and own and not doi_match:blockers.append('printed_doi_conflicts_with_excel')
        if len(own)>1:blockers.append('multiple_article_identifier_candidates')
        if (doi_match or pmid_match) and score<c['review_title_score']:blockers.append('identifier_title_conflict')
        if score<c['strong_title_score']:blockers.append('title_requires_review')
        if facts['own_pmids'] and r.get('pmid') and not pmid_match:blockers.append('printed_pmid_conflicts_with_excel')
        year_agrees=bool(r.get('year') and r['year'] in facts['years_in_frontmatter'])
        corroboration={'year':year_agrees}
        for field in ['authors','journal']:
            v=title_text(r.get(field,''));corroboration[field]=bool(len(v)>=4 and ' '+v+' ' in ' '+title_text(facts['frontmatter_text'])+' ')
            if r.get(field) and not corroboration[field]:blockers.append('bibliographic_'+field+'_requires_review')
        if r.get('year') and facts.get('publication_year_candidates') and r['year'] not in facts['publication_year_candidates']:
            blockers.append('bibliographic_year_requires_review')
        # No identifier on the page: require title+year+author+journal for automatic identity.
        strong=(doi_match or pmid_match or all(corroboration.values())) and score>=c['strong_title_score'] and not blockers
        candidates.append({'source_id':r['source_id'],'title':r['title'],'title_score':score,
            'doi_match':doi_match,'pmid_match':pmid_match,'corroboration':corroboration,
            'identity_strong':bool(strong),'blockers':blockers,'workbook_row':r['workbook_row'],
            'workbook_sheet':r['sheet']})
    candidates.sort(key=lambda x:(not(x['doi_match'] or x['pmid_match']),-x['title_score'],x['source_id']))
    result['candidates']=candidates
    if not candidates:
        hard=[x for x in facts['quality_flags'] if x in ('low_text_or_scanned_page','garbled_text')]
        if hard:result.update(file_status='extraction_blocked',blockers=hard)
        return result
    conflicts=[x for x in candidates if (x['doi_match'] or x['pmid_match'] or x['title_score']>=c['strong_title_score']) and any(b in x['blockers'] for b in
        ['printed_doi_conflicts_with_excel','identifier_title_conflict','printed_pmid_conflicts_with_excel'])]
    strong=[x for x in candidates if x['identity_strong']]
    identifier_hits=[x for x in candidates if x['doi_match'] or x['pmid_match']]
    if conflicts:
        result.update(identity_status='conflict',blockers=['identity_conflict']);return result
    if len(identifier_hits)>1 or len(strong)>1:
        result.update(identity_status='ambiguous',blockers=['multiple_excel_records_match']);return result
    chosen=strong[0] if len(strong)==1 else candidates[0] if len(candidates)==1 else None
    if not chosen:
        result.update(identity_status='ambiguous',blockers=['multiple_title_candidates']);return result
    result['matched_source_id']=chosen['source_id']
    if expected_source_ids and set(expected_source_ids)!={chosen['source_id']}:
        result.update(identity_status='conflict',blockers=['existing_inventory_binding_conflict']);return result
    result['identity_status']='matched_strong' if chosen['identity_strong'] else 'needs_review'
    blocks=list(chosen['blockers'])
    if not chosen['identity_strong']:blocks.append('insufficient_identity_corroboration')
    if facts['document_type'] in NON_BODY:
        if facts['document_type']=='protocol':
            result['article_relationship']={'identity':'correct_record' if chosen['identity_strong'] else 'needs_review',
                'file_role':'protocol_article','qualification':'pending_X02_source_review',
                'ordinary_screening_admission':False,'formal_eligibility':'not_assessed'}
        result.update(file_status='non_body_document',blockers=blocks+['not_main_body:'+facts['document_type']]);return result
    if any(x in facts['quality_flags'] for x in ['low_text_or_scanned_page','garbled_text']):
        result.update(file_status='extraction_blocked',blockers=blocks+facts['quality_flags']);return result
    if facts['version']=='proof_manuscript_or_preprint_review':
        result.update(file_status='needs_version_review',blockers=blocks+['version_requires_review']);return result
    if facts['pagination']['count_mismatch']:
        result.update(file_status='incomplete',blockers=blocks+['citation_page_count_mismatch']);return result
    if facts['document_type']!='full_text_candidate':blocks.append('full_text_sections_not_established')
    if not facts['pagination']['verified']:blocks.append('completeness_requires_review')
    if facts['version']=='unconfirmed':blocks.append('version_requires_review')
    result['blockers']=list(dict.fromkeys(blocks))
    result['file_status']='ready_candidate' if not blocks else 'needs_identity_review'
    return result

def reconcile(index,pdf_paths,inventory=None,cfg=None):
    validate_index(index);c=cfg or config()
    paths=sorted({Path(p).resolve() for p in pdf_paths})
    if not paths:raise ValueError('no PDF inputs supplied')
    owners={};expected_hashes={};inventory_conflicts={}
    if inventory:
        byid={r['source_id']:r for r in index['records']}
        for r in inventory['records']:
            sid=r['source_id']
            if sid not in byid:raise ValueError('inventory source_id not found in original Excel: '+sid)
            raw=byid[sid];conf=[]
            if raw.get('doi') and r.get('doi') and normalize_doi(raw['doi'])!=normalize_doi(r['doi']):conf.append('inventory_doi_conflict')
            if raw.get('pmid') and r.get('pmid') and raw['pmid']!=r['pmid']:conf.append('inventory_pmid_conflict')
            if conf:inventory_conflicts[sid]=conf
            for f in r.get('current_A_files',[]):
                p=str(recorded_path(f['path']).resolve());owners.setdefault(p,[]).append(sid)
                if f.get('sha256'):expected_hashes.setdefault(p,set()).add(f['sha256'])
    files=[];seen={}
    for path in paths:
        if not path.is_file():
            files.append({'pdf':{'path':str(path),'technical_error':'file_missing'},'candidates':[],
                'matched_source_id':None,'identity_status':'unmatched','file_status':'extraction_blocked','blockers':['file_missing']});continue
        h=sha(path)
        if h in seen:
            previous=files[seen[h]];previous['identical_content_paths'].append(str(path))
            previous['inventory_expected_source_ids']=sorted(set(previous['inventory_expected_source_ids'])|set(owners.get(str(path),[])))
            if previous['inventory_expected_source_ids'] and set(previous['inventory_expected_source_ids'])!={previous['matched_source_id']}:
                previous.update(identity_status='conflict',file_status='needs_identity_review')
                previous['blockers'].append('existing_inventory_binding_conflict')
            if expected_hashes.get(str(path)) and h not in expected_hashes[str(path)]:
                previous['file_status']='needs_version_review';previous['blockers'].append('existing_inventory_file_hash_changed')
            continue
        facts=inspect_pdf(path,c);m=match_facts(facts,index,c,owners.get(str(path)))
        m['inventory_expected_source_ids']=owners.get(str(path),[])
        if expected_hashes.get(str(path)) and h not in expected_hashes[str(path)]:
            m['file_status']='needs_version_review';m['blockers'].append('existing_inventory_file_hash_changed')
        m['identical_content_paths']=[str(path)];seen[h]=len(files);files.append(m)
    records=[]
    for record in index['records']:
        sid=record['source_id']
        linked=[f for f in files if f['matched_source_id']==sid or
                (f['identity_status'] in ('ambiguous','conflict') and any(x['source_id']==sid for x in f['candidates'])) or
                sid in f.get('inventory_expected_source_ids',owners.get(f['pdf']['path'],[]))]
        candidates=[{'path':f['pdf']['path'],'sha256':f['pdf'].get('file_sha256'),
                     'kind':'excel_pdf_identity_checked_candidate','provenance':'read_only_original_excel_matching'}
                    for f in linked if f['pdf'].get('file_sha256')]
        ready=[f for f in linked if f['matched_source_id']==sid and f['file_status']=='ready_candidate']
        credible=[f for f in linked if f['matched_source_id']==sid and f['identity_status']=='matched_strong' and f['pdf'].get('document_type') not in NON_BODY]
        status='missing';body=None;confirmation=None;blocks=['no_input_pdf_for_record']
        if linked:status='needs_identity_review';blocks=sorted({b for f in linked for b in f['blockers']}) or ['identity_needs_review']
        if any(f['file_status']=='incomplete' for f in linked):status='incomplete'
        if linked and all(f['file_status']=='extraction_blocked' for f in linked):status='extraction_blocked'
        if len(credible)>1:status='needs_version_review';blocks=['multiple_distinct_body_candidates']
        elif len(ready)==1:
            f=ready[0];status='ready';blocks=[];body={'path':f['pdf']['path'],'sha256':f['pdf']['file_sha256']}
            confirmation={'reviewer':'program:strict_excel_pdf_matching_v1','method':'automatic_identity_sections_and_printed_pagination',
                'time':now(),'identity_evidence':'Printed article identifier and frontmatter title match original Excel; full-text sections and physical printed page range checked.',
                'version':f['pdf']['version'],'complete':True,'page_count':f['pdf']['page_count']}
        elif any(f['file_status']=='needs_version_review' for f in linked):status='needs_version_review'
        if any(f['identity_status'] in ('conflict','ambiguous') for f in linked):
            status='needs_identity_review';body=None;confirmation=None
            blocks=sorted(set(blocks+['candidate_identity_conflict_or_ambiguity']))
        if inventory_conflicts.get(sid):status='needs_identity_review';blocks+=inventory_conflicts[sid];body=None;confirmation=None
        records.append({k:record.get(k,'') for k in ['source_id','title','doi','pmid','year']}|{
            'workbook_row':record['workbook_row'],'workbook_sheet':record['sheet'],'candidates':candidates,
            'candidate_attachments':[],'status':status,'selected_body':body,'confirmation':confirmation,
            'blockers':list(dict.fromkeys(blocks)),'matched_file_sha256s':[f['pdf'].get('file_sha256') for f in linked],
            'article_type_reviews':[f['article_relationship']|{'pdf_sha256':f['pdf'].get('file_sha256')} for f in linked if f.get('article_relationship')]})
    result={'matching_version':'1.0','created_at':now(),'workbook':index['workbook'],
        'workbook_index_sha256':digest(index),'matching_config':c,'matching_config_sha256':digest(c),
        'files':files,'records':records,'summary':{'records':len(records),'supplied_paths':len(paths),
            'unique_file_contents':len(seen),'ready':sum(r['status']=='ready' for r in records),
            'not_supplied':sum(r['status']=='missing' for r in records),
            'needs_review':sum(r['status'] not in ('ready','missing') for r in records)},
        'medical_eligibility':'not_assessed','network_calls':0}
    return result

def make_manifest(result,receipt_path,ids=None):
    receipt_path=recorded_path(receipt_path).resolve()
    if read(receipt_path)!=result:raise ValueError('matching result differs from immutable receipt')
    records=[dict(r) for r in result['records'] if ids is None or r['source_id'] in ids]
    if ids is not None and set(ids)!={r['source_id'] for r in records}:raise ValueError('unknown source IDs in requested manifest')
    for r in records:
        r['matching_binding']={'receipt_path':str(receipt_path),'receipt_sha256':sha(receipt_path),
            'workbook_path':result['workbook']['path'],'workbook_sha256':result['workbook']['sha256'],
            'matching_config_sha256':result['matching_config_sha256']}
    return {'admission_version':'1.0','created_at':now(),'records':records,
        'workbook':result['workbook'],'purpose':'main-body identity admission only; not eligibility or API authorization'}

def matching_markdown(result):
    lines=['# PDF与原始Excel匹配及正文准入报告','',
        '这是文件身份和正文准入核对，不是文献纳排。未提供PDF不表示原文不存在。',
        f"原表：{result['workbook']['path']}；工作表：{result['workbook']['sheet']}",
        f"记录{result['summary']['records']}；输入路径{result['summary']['supplied_paths']}；明确ready {result['summary']['ready']}。",'',
        '| 来源记录号 | 原表行 | 正文状态 | 阻塞原因 |','|---|---:|---|---|']
    for r in result['records']:
        if r['status']=='missing':continue
        lines.append(f"| {r['source_id']} | {r['workbook_row']} | {r['status']} | {', '.join(r['blockers']) or '无'} |")
    lines+=['','## 逐文件证据','']
    for f in result['files']:
        p=f['pdf'];lines+=[f"### {recorded_path(p['path']).name}",'',f"路径：{p['path']}",f"SHA256：{p.get('file_sha256','未取得')}",
            f"身份：{f['identity_status']}；文件：{f['file_status']}；匹配来源：{f['matched_source_id'] or '未唯一确定'}。",
            f"文章自身DOI候选：{', '.join(p.get('own_dois',[])) or '未确认'}；类型：{p.get('document_type','无法提取')}。",
            f"阻塞：{', '.join(f['blockers']) or '无'}。",'']
        for x in f['candidates']:
            lines.append(f"- {x['source_id']}：题名匹配分数{x['title_score']}；自身DOI匹配{x['doi_match']}；原表{ x['workbook_sheet']}第{x['workbook_row']}行。")
        if f.get('article_relationship'):
            lines.append('- 类型复核：身份正确不表示资格符合；方案文章待X02源文复核，普通ready/付费通道仍阻挡。')
    lines+=['','自动核对基于可提取正文、标识符和出版页码，不能证明不存在任意内容替换；没有可靠总页码时须核对完整性，扫描件须OCR/补件。人工复核不应仅凭文件名。','']
    return '\n'.join(lines)
