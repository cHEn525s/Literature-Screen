"""Read-only Excel baseline, header-aware and source_id keyed. Never save the workbook."""
import re
from pathlib import Path
from .common import now,sha,safe_id,digest,resolve_input_path

ALIASES={
 'source_id':{'来源记录号','source_id','source id','record id'},
 'title':{'标题','题名','title','article title'},'doi':{'doi'},'pmid':{'pmid','pubmed id'},
 'year':{'年份','发表年份','year','publication year'},'number':{'编号','序号','number'},
 'authors':{'作者','第一作者','authors','author','first author'},
 'journal':{'期刊','期刊名','journal','journal title'}}

def cell_text(value):
    if value is None:return ''
    if isinstance(value,bool):return str(value)
    if isinstance(value,float) and value.is_integer():return str(int(value))
    return str(value).strip()

def header_key(s):return re.sub(r'\s+',' ',cell_text(s)).casefold().strip()

def read_workbook(path,sheet=None):
    from openpyxl import load_workbook
    path=Path(path).resolve()
    if path.suffix.casefold() not in {'.xlsx','.xlsm'}:raise ValueError('only .xlsx/.xlsm read-only input is supported')
    before=sha(path)
    wb=load_workbook(resolve_input_path(path),read_only=True,data_only=False,keep_links=False)
    try:
        candidates=[]
        for ws in wb.worksheets:
            if sheet and ws.title!=sheet:continue
            for rowno,row in enumerate(ws.iter_rows(min_row=1,max_row=min(ws.max_row or 0,20)),1):
                mapping={};duplicates=[]
                for colno,c in enumerate(row,1):
                    k=header_key(c.value)
                    for field,names in ALIASES.items():
                        if k in names:
                            if field in mapping:duplicates.append(field)
                            mapping[field]=colno
                if {'source_id','title'}<=set(mapping):
                    if duplicates:raise ValueError('duplicate identity headers: '+','.join(duplicates))
                    candidates.append((ws,rowno,mapping));break
        if len(candidates)!=1:raise ValueError('identity sheet/header missing or ambiguous; select --sheet explicitly')
        ws,header_row,columns=candidates[0];records=[];seen=set()
        for rowno,row in enumerate(ws.iter_rows(min_row=header_row+1),header_row+1):
            bycol={i:c for i,c in enumerate(row,1)}
            raw={k:bycol[i].value if i in bycol else None for k,i in columns.items()}
            if not cell_text(raw.get('source_id')) and not cell_text(raw.get('title')):continue
            if not cell_text(raw.get('source_id')):raise ValueError('source_id missing at workbook row '+str(rowno))
            sid=safe_id(cell_text(raw['source_id']))
            if sid in seen:raise ValueError('duplicate source_id in workbook: '+sid)
            seen.add(sid);issues=[]
            for field,i in columns.items():
                if i in bycol and bycol[i].data_type=='f':issues.append('formula_identity_field:'+field)
            record={k:cell_text(raw.get(k)) for k in ALIASES}
            if not record['title']:issues.append('missing_title')
            record.update(source_id=sid,workbook_row=rowno,sheet=ws.title,
                source_cells={k:bycol[i].coordinate for k,i in columns.items() if i in bycol and hasattr(bycol[i],'coordinate')},
                baseline_issues=issues)
            records.append(record)
        if not records:raise ValueError('workbook contains no identity records')
        if sha(path)!=before:raise ValueError('workbook changed during read')
        return {'index_version':'1.0','created_at':now(),'workbook':{'path':str(path),'sha256':before,
            'sheet':ws.title,'header_row':header_row,'header_columns':columns},'records':records,
            'summary':{'records':len(records),'unique_source_ids':len(seen),
                'missing_doi':sum(not r['doi'] for r in records),'missing_pmid':sum(not r['pmid'] for r in records),
                'rows_with_issues':sum(bool(r['baseline_issues']) for r in records)}}
    finally:wb.close()

def validate_index(index,check_source=True):
    version=index.get('index_version')
    if version not in ('1.0','2.0'):raise ValueError('workbook index version invalid')
    ids=[r['source_id'] for r in index['records']]
    if (not ids and version=='1.0') or len(ids)!=len(set(ids)):raise ValueError('workbook index duplicate/empty')
    if version=='2.0' and index['workbook'].get('records_sha256')!=digest(index['records']):
        raise ValueError('project index fingerprint invalid')
    if check_source and sha(index['workbook']['path'])!=index['workbook']['sha256']:
        raise ValueError('workbook baseline changed; rebuild matching results')
    if check_source and version=='2.0':
        for source in index.get('inputs',[]):
            if sha(source['path'])!=source['sha256']:raise ValueError('project input changed; re-import the list')
    return index
