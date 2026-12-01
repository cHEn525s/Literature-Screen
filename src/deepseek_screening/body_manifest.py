from pathlib import Path
from .common import recorded_path, now, sha, digest, safe_id

STATUSES = {'ready','needs_identity_review','needs_version_review','incomplete','missing','extraction_blocked'}

def prepare(inventory, ids=None):
    if ids and not set(ids) <= {r['source_id'] for r in inventory['records']}:
        raise ValueError('unknown source_id')
    records = []
    for r in inventory['records']:
        if ids and r['source_id'] not in ids:
            continue
        files = r['current_A_files']
        records.append({'source_id': safe_id(r['source_id']), 'title':r['title'], 'doi':r['doi'], 'pmid':r['pmid'],
            'candidates':files, 'candidate_attachments':r['candidate_attachments'],
            'status':'missing' if not files else 'needs_identity_review', 'selected_body':None,
            'confirmation':None, 'blockers':r['identity_conflicts'] or ['正文身份/版本/完整性尚未独立确认']})
    return {'created_at':now(),'inventory_sha256':digest(inventory),'records':records}

def confirm(record, path, expected_sha, reviewer, identity_evidence, version, complete, page_count,identity_config=None):
    if not complete or not reviewer or len(identity_evidence.strip()) < 30 or not version or page_count < 1:
        raise ValueError('confirmation requires identity, version, completeness, reviewer and page count')
    selected = next((c for c in record['candidates'] if recorded_path(c['path']).resolve() == recorded_path(path).resolve()
                     and c['sha256'] == expected_sha), None)
    if not selected or sha(path) != expected_sha:
        raise ValueError('body not bound to trusted inventory or file changed')
    # Human confirmation is not a way to override known wrong identity or a non-body PDF.
    from .pdf_identity import inspect_pdf,title_score,normalize_doi,config
    from .body_matching import NON_BODY
    cfg=identity_config or config();facts=inspect_pdf(path,cfg)
    if facts.get('technical_error'):raise ValueError('PDF identity extraction blocked')
    if facts['document_type'] in NON_BODY:raise ValueError('PDF is a non-body document; no automatic record exclusion')
    if any(x in facts['quality_flags'] for x in ['low_text_or_scanned_page','garbled_text']):
        raise ValueError('PDF needs text/OCR quality review before body confirmation')
    if title_score(record['title'],facts['frontmatter_text'])<cfg['review_title_score']:
        raise ValueError('PDF frontmatter title does not corroborate the expected record')
    if record.get('doi') and facts['own_dois'] and normalize_doi(record['doi']) not in facts['own_dois']:
        raise ValueError('PDF own DOI conflicts with expected record')
    if record.get('pmid') and facts['own_pmids'] and record['pmid'] not in facts['own_pmids']:
        raise ValueError('PDF own PMID conflicts with expected record')
    if facts['page_count']!=page_count:raise ValueError('confirmed page count differs from actual PDF')
    if facts['pagination']['count_mismatch']:raise ValueError('citation page range indicates missing/extra pages')
    record = dict(record)
    record.update(status='ready', selected_body={'path': str(recorded_path(path).resolve()), 'sha256':expected_sha},
        confirmation={'reviewer':reviewer,'method':'independent_source_review','time':now(),
                      'identity_evidence':identity_evidence,'version':version,'complete':True,'page_count':page_count,
                      'machine_identity_check':{'inspector_version':facts['inspector_version'],
                          'own_dois':facts['own_dois'],'document_type':facts['document_type'],
                          'title_score':title_score(record['title'],facts['frontmatter_text'])},
                      'reviewed_blockers':record.get('blockers',[])}, blockers=[])
    return record

def validate_manifest(manifest,identity_config=None):
    ids = [r['source_id'] for r in manifest['records']]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError('empty/duplicate manifest')
    for r in manifest['records']:
        safe_id(r['source_id'])
        if r['status'] not in STATUSES:
            raise ValueError('invalid body status')
        if r['status'] != 'ready':
            raise ValueError('body not ready: ' + r['source_id'])
        c = r['confirmation']
        if not c or not c.get('complete') or not c.get('identity_evidence') or r['blockers']:
            raise ValueError('invalid confirmation')
        body = r['selected_body']
        if not any(recorded_path(x['path']).resolve()==recorded_path(body['path']).resolve() and x['sha256']==body['sha256'] for x in r['candidates']):
            raise ValueError('unbound body')
        if sha(body['path']) != body['sha256']:
            raise ValueError('body changed')
        binding=r.get('matching_binding')
        if manifest.get('admission_version')=='1.0' and not binding:
            raise ValueError('Excel/PDF matching binding missing')
        if binding:
            from .common import read
            from .body_matching import NON_BODY
            from .pdf_identity import config
            if sha(binding['receipt_path'])!=binding['receipt_sha256'] or sha(binding['workbook_path'])!=binding['workbook_sha256']:
                raise ValueError('Excel baseline or matching receipt changed')
            receipt=read(binding['receipt_path'])
            if receipt['workbook']['path']!=binding['workbook_path'] or receipt['workbook']['sha256']!=binding['workbook_sha256']:
                raise ValueError('workbook receipt binding mismatch')
            if digest(receipt['matching_config'])!=binding['matching_config_sha256'] or digest(identity_config or config())!=binding['matching_config_sha256']:
                raise ValueError('matching configuration changed; rebuild admission receipt')
            original=next((x for x in receipt['records'] if x['source_id']==r['source_id']),None)
            if not original or any(r.get(k,'')!=original.get(k,'') for k in ['title','doi','pmid','year']):
                raise ValueError('manifest identity differs from original Excel binding')
            files=[f for f in receipt['files'] if f['pdf'].get('file_sha256')==body['sha256']]
            if not any(recorded_path(body['path']).resolve() in (recorded_path(v).resolve() for v in f['identical_content_paths']) and
                       f['matched_source_id']==r['source_id'] and f['identity_status']!='conflict' and
                       f['pdf'].get('document_type') not in NON_BODY and f['file_status'] not in
                       ('incomplete','extraction_blocked','non_body_document') for f in files):
                raise ValueError('selected PDF not independently bound to Excel identity')
            if c['method']=='automatic_identity_sections_and_printed_pagination' and (
                    original['status']!='ready' or body!=original['selected_body']):
                raise ValueError('automated admission not supported by original matching result')
    return True
