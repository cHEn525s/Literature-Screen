"""Offline attachment presence/evidence sidecar. No fetching, content classification or billing.

Only explicit input files are used. Legacy B receipts are whitelisted and their raw
XML/JSON/file hashes rechecked; embedded status labels alone are never evidence.
"""
import re
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urlsplit
from .common import recorded_path, PROJECT, VERSION, digest, normalize, now, read, sha, write
from .workbook_index import read_workbook, cell_text
from .pdf_extractor import extractor_config, validate_cache

STATUS_LABELS = {'exists':'有附件', 'clue_only':'仅有线索待核查',
    'not_found_in_checked_sources':'已查来源未见，仍待核查',
    'not_checked':'未核查', 'conflict':'证据异常待核查'}
SCREEN_LABELS = {'validated':'已判断，待复核', 'failed':'技术或证据失败',
    'not_dispatched':'批次停止未发送', 'not_processed':'未处理'}
NEGATION = re.compile(r'\b(?:no|not|without|unavailable)\b', re.I)
MENTION = re.compile(r'\b(?:supplement(?:ary|al)?(?:\s+(?:material|data|appendix|information))?|appendi(?:x|ces)|supporting\s+information|additional\s+files?)\b', re.I)
POSITIVE_BODY = re.compile(r'(?:appendix|supplement(?:ary|al)?|supporting information).{0,220}\b(?:is|are)\s+(?:available|provided)\b', re.I)


def doi(value):
    return re.sub(r'^https?://(?:dx\.)?doi.org/', '', cell_text(value), flags=re.I).casefold()


def check_identity(meta, rec, cloud=False):
    pmid = cell_text(meta.get('pmid' if cloud else 'id'))
    if not cloud and meta.get('source') != 'MED':raise ValueError('metadata_not_MED')
    if rec['pmid'] and pmid != rec['pmid']:raise ValueError('metadata_PMID_conflict')
    if rec['doi'] and meta.get('doi') and doi(meta['doi']) != doi(rec['doi']):raise ValueError('metadata_DOI_conflict')
    if cloud and cell_text(meta.get('pmcid')) != rec.get('pmcid'):raise ValueError('metadata_PMCID_conflict')


def parse_article(raw, rec):
    """Pure, identity-bound XML parser, preserving even nodes with no href.

    Uses legacy B's explicit-node boundary; ordinary graphics are excluded.
    """
    if b'<!ENTITY' in raw.upper():raise ValueError('XML_entity_forbidden')
    try:root = ET.fromstring(raw)
    except ET.ParseError:raise ValueError('invalid_XML') from None
    local = lambda tag: tag.rsplit('}', 1)[-1]
    if local(root.tag) != 'article':raise ValueError('not_article_XML')
    front = root.find('front/article-meta')
    if front is None:raise ValueError('article_meta_missing')
    ids = {n.get('pub-id-type'):''.join(n.itertext()).strip() for n in front.findall('article-id')}
    pmc = ids.get('pmcid') or ids.get('pmc') or ''
    if not pmc or re.sub('^PMC', '', pmc) != rec.get('pmcid', '').removeprefix('PMC'):
        raise ValueError('XML_PMCID_conflict_or_missing')
    if rec['pmid'] and ids.get('pmid') and ids['pmid'] != rec['pmid']:raise ValueError('XML_PMID_conflict')
    if rec['doi'] and ids.get('doi') and doi(ids['doi']) != doi(rec['doi']):raise ValueError('XML_DOI_conflict')
    nodes = []
    for n in root.iter():
        if local(n.tag) not in {'supplementary-material','inline-supplementary-material'}:continue
        hrefs = list(dict.fromkeys(v for e in n.iter() for k,v in e.attrib.items() if local(k)=='href' and v))
        nodes.append({'node':local(n.tag), 'node_id':n.get('id',''), 'hrefs':hrefs,
                      'label':' '.join(''.join(n.itertext()).split())})
    return nodes


def _url(value):
    """Never export receipt headers, cookies or unrecognized URL credentials."""
    u = urlsplit(str(value or ''))
    if u.scheme not in ('https','http') or u.username or u.password:return ''
    if u.hostname not in {'www.ebi.ac.uk','europepmc.org','www.europepmc.org','pmc-oa-opendata.s3.amazonaws.com'}:return ''
    return str(value)


def build_audit(workbook, *, sheet=None, metadata_cache=None, metadata_as_of='',
                b_states=(), reports=(), manifest=None, run_summary=None, cache_root=None):
    index = read_workbook(workbook, sheet)
    stamp = now(); inputs = []; evidence = []; issues = []; existing_files = {}
    rows = {r['source_id']:dict(r, pmcid='', screening_status='not_processed', judged=False,
        report_path='', report_version='', report_fingerprint='', run_id='', model_suggestion='',
        program_suggestion='', queue='', c_subtype='', unclear_rules=[], admission='未提供本批准入清单',
        platform_flag='', platform_time='', audit_checked_at=stamp, source_times=[], scopes=[],
        evidence_ids=[], candidate_hashes=[], candidate_check_performed=False, body_scope='',
        body_content_review='未进行附件本体核查', completeness='未评估', formal_eligibility='未评定',
        result_clues=[], errors=[], differences=[]) for r in index['records']}

    def input_file(path, kind):
        p = recorded_path(path).resolve()
        item = {'path':str(p),'sha256':sha(p),'kind':kind}
        if item not in inputs:inputs.append(item)
        return p

    input_file(workbook, 'original_workbook')

    def add(rec, kind, route, *, path='', file_sha='', url='', time='', locator='', quote='',
            strength='scope_only', href='', candidate_sha='', detail='', page=None):
        e = {'source_id':rec['source_id'],'kind':kind,'route':route,'path':str(path),
             'file_sha256':file_sha,'url':_url(url),'source_time':time,'checked_at':stamp,
             'locator':locator,'quote':quote,'strength':strength,'href':href,'pdf_page':page,
             'candidate_sha256':candidate_sha,'detail':detail,'attachment_content_verified':False}
        e['evidence_id'] = 'att_'+digest({k:v for k,v in e.items() if k!='checked_at'})[:24]
        if e['evidence_id'] not in rec['evidence_ids']:
            evidence.append(e);rec['evidence_ids'].append(e['evidence_id'])
        if route not in rec['scopes']:rec['scopes'].append(route)
        if time and time not in rec['source_times']:rec['source_times'].append(time)
        return e

    def error(rec, code, source=''):
        text = code+(' ['+str(source)+']' if source else '')
        if text not in rec['errors']:rec['errors'].append(text)
        issues.append({'source_id':rec['source_id'],'code':code,'source':str(source)})

    def metadata(meta, rec, source, time, route):
        check_identity(meta, rec)
        pmc = cell_text(meta.get('pmcid'))
        if rec['pmcid'] and pmc and rec['pmcid'] != pmc:raise ValueError('PMCID_conflict_between_sources')
        if pmc:rec['pmcid'] = pmc
        flag = cell_text(meta.get('hasSuppl'))
        if rec['platform_flag'] and flag and rec['platform_flag'] != flag:
            rec['differences'].append('不同时间的平台附件标志不一致')
        rec['platform_flag'] = flag;rec['platform_time'] = time
        add(rec, 'platform_flag', route, path=source, file_sha=sha(source), time=time,
            locator='MED:'+rec['pmid'], quote='hasSuppl='+flag,
            strength='clue' if flag=='Y' else 'scope_only',
            detail='历史平台标志；N、缺PMCID或未收录均不能证明无附件')

    if metadata_cache:
        p = input_file(metadata_cache, 'epmc_metadata_snapshot'); data = read(p)
        if not isinstance(data, list):raise ValueError('metadata cache must be an explicit record list')
        grouped = {}
        for x in data:grouped.setdefault(cell_text(x.get('id')), []).append(x)
        for r in rows.values():
            matches = grouped.get(r['pmid'], []) if r['pmid'] else []
            if len(matches)>1:error(r,'metadata_not_unique',p)
            elif matches:
                try:metadata(matches[0],r,p,metadata_as_of,'Europe PMC历史元数据')
                except ValueError as ex:error(r,str(ex),p)

    seen_b = set()
    for path in b_states:
        p = input_file(path, 'legacy_B_state'); state = read(p);sid = state.get('source_id')
        if sid not in rows:raise ValueError('B source_id not in original workbook')
        if sid in seen_b:raise ValueError('select one B receipt per source_id')
        seen_b.add(sid);r = rows[sid]
        if r['pmid'] and cell_text(state.get('pmid')) != r['pmid']:
            error(r,'B_PMID_conflict',p);continue
        requests = state.get('requests',{}); verified_refs = []

        def raw_request(url):
            item = requests.get(url)
            if not item:raise ValueError('B_raw_response_missing')
            if not _url(url):raise ValueError('B_response_URL_outside_allowed_sources')
            if not item.get('ok'):raise ValueError('B_recorded_request_failed')
            q = recorded_path(item.get('path',''))
            if not q.is_file() or sha(q)!=item.get('sha256'):raise ValueError('B_raw_response_hash_mismatch')
            input_file(q,'verified_B_response')
            return q.read_bytes(),item

        meta_urls = [u for u in requests if '/search?' in u and 'europepmc' in u]
        # Production Europe PMC also uses the ebi.ac.uk host.
        meta_urls += [u for u in requests if '/europepmc/webservices/rest/search?' in u and u not in meta_urls]
        metadata_ok = False
        try:
            if len(meta_urls)!=1:raise ValueError('B_metadata_request_not_unique')
            import json
            raw,item = raw_request(meta_urls[0]); found = json.loads(raw)['resultList']['result']
            if len(found)!=1:raise ValueError('B_metadata_result_not_unique')
            metadata(found[0],r,item['path'],item.get('time',''),'Europe PMC的B批次元数据')
            metadata_ok = True
        except (ValueError,KeyError) as ex:error(r,str(ex),p)
        if not metadata_ok:continue

        # Package responses are containers/failed responses, never automatically
        # attachments. Record their historical transfer result independently.
        for u,item in requests.items():
            endpoint=urlsplit(u).path.rsplit('/',1)[-1]
            if endpoint not in ('fullTextXML','supplementaryFiles'):continue
            if not item.get('ok'):
                add(r,'historical_transfer_failure','历史EPMC取件状态',path=p,file_sha=sha(p),url=u,
                    time=item.get('time',''),locator=endpoint,
                    detail='历史请求失败；HTTP='+str(item.get('http_status','未知'))+'；不代表无附件')
            elif endpoint=='supplementaryFiles':
                try:
                    raw,item=raw_request(u)
                    message='历史包响应哈希已复核；ZIP容器不计作独立附件，候选逐件另列'
                    if not raw.startswith(b'PK'):
                        message='历史HTTP成功响应并非ZIP；不代表取得附件'
                        try:message+='：'+' '.join(ET.fromstring(raw).itertext())[:240]
                        except ET.ParseError:pass
                    add(r,'historical_package_response','历史EPMC候选包响应',path=item['path'],
                        file_sha=item['sha256'],url=u,time=item.get('time',''),locator=endpoint,detail=message)
                except ValueError as ex:error(r,str(ex),u)

        def xml_evidence(url, route):
            raw,item = raw_request(url); nodes = parse_article(raw,r)
            if not nodes:
                add(r,'XML_scope',route,path=item['path'],file_sha=item['sha256'],url=url,
                    time=item.get('time',''),locator='article supplementary nodes',
                    detail='当前可读XML未见明确附件节点；不覆盖出版社或其他版本')
            for n,node in enumerate(nodes,1):
                for href in node['hrefs'] or ['']:
                    e = add(r,'XML_attachment_reference',route,path=item['path'],file_sha=item['sha256'],
                        url=url,time=item.get('time',''),locator=f"{node['node']}[{n}]#{node['node_id']}",
                        quote=node['label'],href=href,strength='exists',
                        detail='已核验文章身份的明确附件节点；内容与完整性未核')
                    if href:verified_refs.append((route,href,e['evidence_id']))

        xml_urls = [u for u in requests if urlsplit(u).path.endswith('/fullTextXML')]
        for u in xml_urls:
            try:xml_evidence(u,'Europe PMC XML')
            except ValueError as ex:error(r,str(ex),u)
        if r['pmcid']:
            cloud_meta = [u for u in requests if urlsplit(u).hostname=='pmc-oa-opendata.s3.amazonaws.com' and urlsplit(u).path.endswith('.json')]
            for u in cloud_meta:
                try:
                    raw,item = raw_request(u);meta = json.loads(raw);check_identity(meta,r,True)
                    prefix = r['pmcid']+'.'+str(meta.get('version'))+'/'
                    if not unquote(urlsplit(u).path).lstrip('/').startswith(prefix):raise ValueError('cloud_version_conflict')
                    xu = meta.get('xml_url','')
                    if xu.startswith('s3://pmc-oa-opendata/'):xu = 'https://pmc-oa-opendata.s3.amazonaws.com/'+xu.removeprefix('s3://pmc-oa-opendata/')
                    if not _url(xu) or not unquote(urlsplit(xu).path).lstrip('/').startswith(prefix):raise ValueError('cloud_XML_outside_article_version')
                    xml_evidence(xu,'PMC云XML '+prefix.rstrip('/'))
                    media_urls=meta.get('media_urls') or []
                    for media in media_urls:
                        name = recorded_path(unquote(urlsplit(media).path)).name
                        if not any(recorded_path(unquote(urlsplit(h).path)).name==name for route,h,_ in verified_refs if route=='PMC云XML '+prefix.rstrip('/')):
                            continue  # Ordinary article images are outside attachment scope.
                        if media.startswith('s3://pmc-oa-opendata/'):
                            media='https://pmc-oa-opendata.s3.amazonaws.com/'+media.removeprefix('s3://pmc-oa-opendata/')
                        if not _url(media) or not unquote(urlsplit(media).path).lstrip('/').startswith(prefix):
                            error(r,'cloud_media_outside_article_version',u);continue
                        if sum(recorded_path(unquote(urlsplit(other).path)).name==name for other in media_urls)!=1:
                            error(r,'cloud_media_basename_ambiguous',u);continue
                        if any(recorded_path(unquote(urlsplit(h).path)).name==name for route,h,_ in verified_refs if route=='PMC云XML '+prefix.rstrip('/')):
                            add(r,'cloud_media_reference','PMC云文件清单',path=item['path'],file_sha=item['sha256'],
                                url=media,time=item.get('time',''),href=name,strength='exists',
                                detail='云清单文件名与该版本XML附件引用匹配；未新增下载')
                except (ValueError,KeyError) as ex:error(r,str(ex),u)
        r['candidate_check_performed'] = True
        for f in state.get('files',[]):
            if f.get('kind')!='attachments':continue
            try:
                if f.get('source_id')!=sid or cell_text(f.get('pmid'))!=r['pmid']:raise ValueError('candidate_identity_conflict')
                if r['doi'] and f.get('doi') and doi(f['doi'])!=doi(r['doi']):raise ValueError('candidate_DOI_conflict')
                href = (f.get('xml_reference') or {}).get('href','')
                if not any(href==h for _,h,_ in verified_refs):raise ValueError('candidate_XML_reference_unverified')
                q = recorded_path(f['path'])
                if not q.is_file() or sha(q)!=f.get('sha256'):raise ValueError('candidate_file_hash_mismatch')
                input_file(q,'historical_candidate_bytes_not_content_reviewed')
                add(r,'cached_candidate',f.get('route','历史候选'),path=q,file_sha=f['sha256'],
                    url=f.get('url',''),time=f.get('time',''),href=href,candidate_sha=f['sha256'],
                    strength='exists',detail='仅复核历史候选文件的身份引用和哈希；未阅读本体或重新下载')
                if f['sha256'] not in r['candidate_hashes']:r['candidate_hashes'].append(f['sha256'])
                existing_files.setdefault(sid,[]).append(str(q))
            except (ValueError,KeyError) as ex:error(r,str(ex),f.get('path',''))

    report_paths = {str(Path(p).resolve()) for p in reports};attempts = {}
    if run_summary:
        p = input_file(run_summary,'explicit_run_summary'); summary = read(p)
        for x in summary['records']:
            sid = x['source_id']
            if sid not in rows or sid in attempts:raise ValueError('unknown or duplicate run-summary source_id')
            attempts[sid]=x;r = rows[sid];r['run_id']=summary.get('run_id','')
            status = x.get('status','')
            r['screening_status']='not_dispatched' if status=='not_dispatched_after_batch_stop' else 'failed' if status in ('failed','failed_validation') else 'not_processed'
            for key in ('result_path','failure_report_path'):
                if x.get(key):report_paths.add(str(Path(x[key]).resolve()))
            if r['screening_status']=='failed':error(r,'screening_attempt_failed',p)

    seen_reports = set(); body_sources = {}
    for path in sorted(report_paths):
        p = input_file(path,'explicit_screening_report'); report = read(p);sid = report.get('source_id')
        if sid not in rows:raise ValueError('report source_id not in original workbook')
        if sid in seen_reports:raise ValueError('select one report version per source_id; never merge old success with new failure')
        seen_reports.add(sid);r = rows[sid];basic=report.get('basic_info',{})
        r['report_path']=str(p);r['report_version']=report.get('version_sha256','');r['report_fingerprint']=digest(report)
        r['run_id']=r['run_id'] or report.get('request_trace',{}).get('run_id','')
        identity_ok = (not r['pmid'] or cell_text(basic.get('pmid'))==r['pmid']) and (not r['doi'] or doi(basic.get('doi'))==doi(r['doi'])) and normalize(basic.get('title',''))==normalize(r['title'])
        if not identity_ok:r['screening_status']='failed';error(r,'report_original_record_identity_conflict',p);continue
        import jsonschema
        schema_ok=not list(jsonschema.Draft202012Validator(read(PROJECT/'config/report_schema.json')).iter_errors(report))
        valid = schema_ok and report.get('validation',{}).get('valid') is True and report.get('technical_status')=='validated_structure_and_quotes'
        if attempts.get(sid,{}).get('status') not in (None,'validated','success','cached'):valid=False
        if run_summary and sid in attempts and report.get('request_trace',{}).get('run_id')!=r['run_id']:valid=False
        if not valid:r['screening_status']='failed';error(r,'report_not_successfully_validated',p);continue
        body = report.get('body',{})
        if not recorded_path(body.get('path','')).is_file() or sha(body['path'])!=body.get('sha256'):
            r['screening_status']='failed';error(r,'report_body_hash_mismatch',p);continue
        r['judged']=True;r['screening_status']='validated'
        model = report.get('model_original') or {};policy = report.get('policy_recommendation') or {}
        r.update(model_suggestion=model.get('recommendation',''),program_suggestion=policy.get('recommendation',''),
            queue=policy.get('queue',''),c_subtype=policy.get('uncertainty_kind',''),
            unclear_rules=list(dict.fromkeys(policy.get('content_unclear_rules',[])+policy.get('external_pending_rules',[]))))
        body_sources[sid]=(body,report)

    if manifest:
        p = input_file(manifest,'explicit_body_admission_manifest');m = read(p);seen_manifest=set()
        if m.get('workbook') and m['workbook'].get('sha256')!=index['workbook']['sha256']:
            raise ValueError('manifest bound to a different original workbook')
        for x in m['records']:
            sid=x['source_id']
            if sid not in rows or sid in seen_manifest:raise ValueError('unknown or duplicate manifest source_id')
            seen_manifest.add(sid);r=rows[sid];r['admission']=x.get('status','unknown')
            if x.get('selected_body') and x.get('status')=='ready':
                from .body_manifest import validate_manifest
                try:
                    validate_manifest(dict(m,records=[x]))
                    if normalize(x.get('title',''))!=normalize(r['title']) or (r['pmid'] and x.get('pmid')!=r['pmid']) or (r['doi'] and doi(x.get('doi'))!=doi(r['doi'])):
                        raise ValueError('manifest_identity_differs_from_original_record')
                    binding=x.get('matching_binding') or {}
                    if binding.get('receipt_path'):input_file(binding['receipt_path'],'verified_manifest_matching_receipt')
                except (ValueError,KeyError,TypeError) as ex:
                    r['admission']='准入凭据异常，待复核';error(r,'manifest_admission_invalid',p);continue
                body=x['selected_body']
                if sid in body_sources and body_sources[sid][0]['sha256']!=body['sha256']:
                    error(r,'manifest_report_body_version_conflict',p)
                else:body_sources[sid]=(body,body_sources.get(sid,(None,None))[1])

    cache_root = Path(cache_root) if cache_root else Path(workbook).parent/'__no_implicit_cache__'
    for sid,(body,report) in body_sources.items():
        r=rows[sid]
        if not recorded_path(body.get('path','')).is_file() or sha(body['path'])!=body.get('sha256'):
            error(r,'selected_body_hash_mismatch',body.get('path',''));continue
        cp=cache_root/body['sha256']/digest(extractor_config())/'pages.json'
        if not cp.is_file():error(r,'body_cache_not_available_no_new_extraction',cp);continue
        try:cache=validate_cache(read(cp),body['sha256'])
        except (ValueError,KeyError):error(r,'body_cache_invalid',cp);continue
        input_file(cp,'verified_body_text_cache');input_file(body['path'],'source_body_hash_only')
        pages={x['segment_id']:x for x in cache['pages']}
        r['body_scope']='既有文本缓存物理页1–'+str(cache['page_count'])+'；仅定位附件引用，未阅读附件'
        bound = {e['evidence_id']:e for e in (report or {}).get('validation',{}).get('bound_evidence',[]) if e.get('quote_verified')}
        for clue in ((report or {}).get('model_original') or {}).get('attachment_clues',[]):
            for eid in clue.get('evidence_ids',[]):
                e=bound.get(eid);page=pages.get(e.get('segment_id')) if e else None
                if not page or e.get('file_sha256')!=body['sha256'] or normalize(e.get('quote','')) not in normalize(page['text']):
                    error(r,'body_clue_not_bound_to_cached_source',eid);continue
                text=' '.join(e['quote'].split())
                positive=bool(POSITIVE_BODY.search(text)) and not NEGATION.search(text)
                kind=clue.get('kind','unclear')
                add(r,'body_verified_clue','正文已验证引文',path=body['path'],file_sha=body['sha256'],
                    time=(report or {}).get('created_at',''),locator=eid,quote=e['quote'],page=e['pdf_page'],
                    strength='exists' if positive else 'clue',
                    detail=kind+'；'+clue.get('description','')+'；仅正文描述，附件本体未核')
                if kind in ('results','mixed'):r['result_clues'].append('正文描述提示'+kind+'；本体未核')
        # Mention detection provides locators only. It never infers result content,
        # absence, clinical eligibility or a positive attachment from keywords.
        in_references=False
        for page in cache['pages']:
            text=page['text'];ref=re.search(r'(?im)^\s*(?:references|bibliography)\s*$',text)
            if in_references:continue
            if ref:text=text[:ref.start()];in_references=True
            for n,match in enumerate(MENTION.finditer(text),1):
                quote=text[max(0,match.start()-90):min(len(text),match.end()+180)]
                add(r,'body_mention_locator','正文缓存引用定位',path=body['path'],file_sha=body['sha256'],
                    time=cache.get('created_at',''),locator=page['segment_id']+':mention'+str(n),quote=quote,
                    page=page['pdf_page'],strength='clue',detail='关键词仅用于定位，可能含否定或非附件语境；需要复核')
        add(r,'body_scope','正文缓存检查范围',path=cp,file_sha=sha(cp),
            time=cache.get('created_at',''),detail=r['body_scope'])

    byid={e['evidence_id']:e for e in evidence}
    for r in rows.values():
        es=[byid[x] for x in r['evidence_ids']]
        positive=[e for e in es if e['strength']=='exists'];clues=[e for e in es if e['strength']=='clue']
        state='exists' if positive else 'clue_only' if clues else 'conflict' if r['errors'] else 'not_found_in_checked_sources' if es else 'not_checked'
        r['attachment_status']=state;r['attachment_status_label']=STATUS_LABELS[state]
        r['has_attachment']='是' if positive else '待核查' if clues or r['errors'] else '未见（仅限已查来源）' if es else '未核查'
        if positive and r['platform_flag']=='N':r['differences'].append('平台hasSuppl=N，但其他来源存在明确附件证据')
        r['result_clue_status']='；'.join(dict.fromkeys(r['result_clues'])) or '未确认结果附件线索；未核查附件本体'
        r['candidate_count']=len(r['candidate_hashes'])
        r['candidate_status']=f"历史候选{r['candidate_count']}份，哈希已复核，本体未查" if r['candidate_count'] else '本批历史取件记录未取得候选' if r['candidate_check_performed'] else '未核对候选取得情况'
        r['basis']='；'.join(dict.fromkeys(e['route']+'：'+(e['quote'][:180] or e['detail'][:180]) for e in positive or clues or es)) or '没有本轮可用证据，保留未核查'
        r['next_step']='核对出版社附件清单及正文引用；需要时另行批准候选下载或本体核查'
        if r['errors']:r['next_step']='先复核证据异常；'+r['next_step']
        r['screening_status_label']=SCREEN_LABELS[r['screening_status']]
    summary={'records':len(rows),'judged':sum(r['judged'] for r in rows.values()),
        'screening_statuses':dict(Counter(r['screening_status'] for r in rows.values())),
        'attachment_statuses':dict(Counter(r['attachment_status'] for r in rows.values())),
        'evidence_rows':len(evidence),'records_with_existing_candidates':sum(r['candidate_count']>0 for r in rows.values()),
        'unique_candidate_files_within_records':sum(r['candidate_count'] for r in rows.values()),
        'records_with_issues':sum(bool(r['errors']) for r in rows.values())}
    # Recheck every input to prevent mixed snapshots while the audit was built.
    if any(sha(i['path'])!=i['sha256'] for i in inputs):raise ValueError('input changed during audit')
    return {'audit_schema_version':'1.0','software_version':VERSION,'created_at':stamp,
        'scope':'offline_presence_and_evidence_only','network_calls':0,'new_downloads':0,
        'attachment_body_classification_performed':False,'formal_eligibility':'not_assessed',
        'workbook':index['workbook'],'inputs':inputs,'records':list(rows.values()),
        'evidence':evidence,'issues':issues,'summary':summary,
        'limitations':['仅限显式输入与可用缓存，历史来源时间不等于本次核查时间',
            '平台未标记、无PMCID、来源失败和未取得候选不能证明无附件',
            '正文分类只是线索，候选哈希核验不代表本体内容或完整性已核',
            '已判断仅指有效初筛报告，不是正式纳入；未处理与失败分开']}


def save_audit(audit, output):
    out=Path(output);out.mkdir(parents=True,exist_ok=False)
    write(out/'attachment_audit.json',audit)
    text='# 附件存在性与证据线索核查\n\n'+ '\n'.join('- '+x for x in audit['limitations'])
    text+='\n\n'+str(audit['summary'])+'\n\n新增网络请求0，新增下载0，附件本体分类0。\n'
    (out/'README.md').write_text(text,'utf-8')
    return audit['summary']|{'output':str(out),'network_calls':0,'new_downloads':0}
