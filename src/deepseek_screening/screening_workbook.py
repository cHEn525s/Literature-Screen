"""Three-sheet XLSX export. Python prepares data; bundled Artifact Tool authors it.

No spreadsheet is saved with openpyxl. Source workbooks are opened read-only and
post-export validation independently checks values, formulas and native formatting.
"""
import json
import re
import subprocess
from copy import copy
from datetime import datetime
from pathlib import Path
from .common import LEGACY_WORKSPACE, PROJECT, digest, now, read, sha, write, resolve_input_path
from .workbook_index import read_workbook, cell_text

SYSTEM_COLUMNS = [
 ('系统_处理状态','screening_status_label'),('系统_是否已判断','judged'),
 ('系统_运行批次','run_id'),('系统_报告版本','report_version'),
 ('系统_导出软件版本','audit_software_version'),('系统_PDF准入状态','admission'),
 ('系统_模型初筛建议','model_suggestion'),('系统_程序初筛建议','program_suggestion'),
 ('系统_复核队列','queue'),('系统_C子类型','c_subtype'),('系统_未明规则','unclear_rules'),
 ('系统_是否有附件','has_attachment'),('系统_附件综合状态','attachment_status_label'),
 ('系统_附件判断依据','basis'),('系统_结果附件线索','result_clue_status'),
 ('系统_EuropePMC附件标志','platform_flag'),('系统_平台来源时间（北京时间）','platform_time'),
 ('系统_PMCID','pmcid'),('系统_检查来源范围','scopes'),('系统_正文检查范围','body_scope'),
 ('系统_历史候选份数','candidate_count'),('系统_候选取得状态','candidate_status'),
 ('系统_附件本体核查','body_content_review'),('系统_结果附件完整性','completeness'),
 ('系统_渠道差异','differences'),('系统_失败与异常','errors'),
 ('系统_附件证据编号','evidence_ids'),('系统_下一步','next_step'),
 ('系统_初筛报告位置','report_path'),('系统_证据核查时间（北京时间）','audit_checked_at'),
 ('系统_正式纳排','formal_eligibility')]
EVIDENCE_COLUMNS = [
 ('来源记录号','source_id'),('原编号','number'),('PMID','pmid'),('DOI','doi'),
 ('附件证据编号','evidence_id'),('证据类型','kind'),('来源渠道','route'),
 ('存在性证据级别','strength'),('页码','pdf_page'),('来源定位','locator'),
 ('原句或节点标签','quote'),('XML引用或文件名','href'),('来源URL','url'),
 ('本地来源路径','path'),('来源文件SHA256','file_sha256'),('候选文件SHA256','candidate_sha256'),
 ('来源时间（北京时间）','source_time'),('本次核查时间（北京时间）','checked_at'),('证据说明','detail'),
 ('附件本体已核查','attachment_content_verified')]


def export_payload(audit_path):
    p=Path(audit_path).resolve();a=read(p)
    if a.get('audit_schema_version')!='1.0' or a.get('scope')!='offline_presence_and_evidence_only':
        raise ValueError('unsupported attachment audit')
    for item in a['inputs']:
        if not resolve_input_path(item['path']).is_file() or sha(item['path'])!=item['sha256']:
            raise ValueError('audit source changed; create a new audit, do not export a mixed snapshot')
    idx=read_workbook(a['workbook']['path'],a['workbook']['sheet'])
    records={r['source_id']:r for r in a['records']}
    if len(records)!=len(a['records']) or set(records)!={r['source_id'] for r in idx['records']}:
        raise ValueError('audit and workbook source_id mismatch or duplicate')
    ids=[e['evidence_id'] for e in a['evidence']]
    if len(ids)!=len(set(ids)):raise ValueError('duplicate evidence_id')
    by_eid={e['evidence_id']:e for e in a['evidence']}
    if set(by_eid)!={eid for r in records.values() for eid in r['evidence_ids']}:
        raise ValueError('unlinked evidence row')
    for r in records.values():
        if any(eid not in by_eid or by_eid[eid]['source_id']!=r['source_id'] for eid in r['evidence_ids']):
            raise ValueError('evidence linkage mismatch')
        if r['judged'] and r['screening_status']!='validated':raise ValueError('failed item cannot be judged')
    def value(x):
        if isinstance(x,bool):return '是' if x else '否'
        if isinstance(x,list):x='；'.join(map(str,x))
        if isinstance(x,str) and len(x)>32767:raise ValueError('Excel cell exceeds 32767 characters; retain full evidence in JSON and define an explicit excerpt')
        return x if x is not None else ''
    system={sid:[value((r|{'audit_software_version':a['software_version']}).get(k,'')) for _,k in SYSTEM_COLUMNS]
            for sid,r in records.items()}
    details=[]
    for e in a['evidence']:
        if e['source_id'] not in records:raise ValueError('evidence source_id outside workbook')
        r=records[e['source_id']]
        item=e|{k:r.get(k,'') for k in ('number','pmid','doi')}
        details.append([value(item.get(k,'')) for _,k in EVIDENCE_COLUMNS])
    from openpyxl import load_workbook
    wb=load_workbook(resolve_input_path(a['workbook']['path']),read_only=False,data_only=False)
    try:
        ws=wb[a['workbook']['sheet']]
        if a['workbook']['header_row']!=1 or len(wb.worksheets)!=1 or ws.max_row!=len(records)+1:
            raise ValueError('this exporter requires one flat source sheet with headers in row 1')
        tables=[{'name':t.name,'ref':t.ref,'start_column':re.sub(r'\d','',t.ref.split(':')[0]),
            'style':t.tableStyleInfo.name,'show_column_stripes':bool(t.tableStyleInfo.showColumnStripes)} for t in ws.tables.values()]
    finally:wb.close()
    return {'audit_path':str(p),'audit_sha256':sha(p),'audit_fingerprint':digest(a),
        'workbook':a['workbook'] | {'path':str(resolve_input_path(a['workbook']['path']))},'created_at':now(),'summary':a['summary'],
        'system_headers':[x[0] for x in SYSTEM_COLUMNS], 'system_rows':system,
        'judged_ids':[r['source_id'] for r in idx['records'] if records[r['source_id']]['judged']],
        'evidence_headers':[x[0] for x in EVIDENCE_COLUMNS],'evidence_rows':details,
        'sheet_names':[a['workbook']['sheet'],'已判断条目','附件与证据明细'],'original_tables':tables,
        'system_date_columns':[i for i,(_,k) in enumerate(SYSTEM_COLUMNS) if k in ('platform_time','audit_checked_at')],
        'evidence_date_columns':[i for i,(_,k) in enumerate(EVIDENCE_COLUMNS) if k in ('source_time','checked_at')]}


def validate_workbook(source, result, payload):
    """Independent read-only check; no repair, save or source normalization."""
    from openpyxl import load_workbook
    def excel_values(row,dates):
        row=list(row)
        for i in dates:
            try:
                value=datetime.fromisoformat(row[i])
                row[i]=value.replace(tzinfo=None,microsecond=value.microsecond//1000*1000)
            except (ValueError,TypeError):pass
        return row
    def equal_values(actual,expected):
        # Excel date serials may round a millisecond on serialization. The sheet
        # displays seconds; the JSON sidecar retains the exact ISO microseconds.
        return len(actual)==len(expected) and all(
            abs((a-e).total_seconds())<=0.001 if isinstance(a,datetime) and isinstance(e,datetime) else a==e
            for a,e in zip(actual,expected))
    original=load_workbook(source,read_only=False,data_only=False)
    output=load_workbook(result,read_only=False,data_only=False)
    try:
        if output.sheetnames!=payload['sheet_names']:raise ValueError('three-sheet structure mismatch')
        src=original[payload['workbook']['sheet']];dst=output[src.title]
        if src.max_row!=dst.max_row:raise ValueError('original row count changed')
        if dst.max_column!=src.max_column+len(SYSTEM_COLUMNS):raise ValueError('system column count mismatch')
        for row in src:
            for c in row:
                o=dst.cell(c.row,c.column)
                if c.value!=o.value or (c.value is not None and c.data_type!=o.data_type):
                    raise ValueError('original cell value/formula/type changed: '+c.coordinate)
                # Compare concrete features, never style IDs (exporters renumber them).
                for attr in ('number_format','alignment','font','fill','border','protection'):
                    if copy(getattr(c,attr))!=copy(getattr(o,attr)):
                        raise ValueError('original cell formatting changed: '+c.coordinate+' '+attr)
        if str(src.freeze_panes)!=str(dst.freeze_panes):raise ValueError('original freeze panes changed')
        for key,dim in src.column_dimensions.items():
            other=dst.column_dimensions[key]
            if abs((dim.width or 0)-(other.width or 0))>0.02 or dim.hidden!=other.hidden:
                raise ValueError('original column width/visibility changed: '+key)
        for key,dim in src.row_dimensions.items():
            other=dst.row_dimensions[key]
            if abs((dim.height or 0)-(other.height or 0))>0.02 or dim.hidden!=other.hidden:
                raise ValueError('original row height/visibility changed: '+str(key))
        if set(src.tables)!=set(dst.tables):raise ValueError('original table identity changed')
        for name in src.tables:
            if src.tables[name].tableStyleInfo!=dst.tables[name].tableStyleInfo:
                raise ValueError('original table style changed')
        ids_col=payload['workbook']['header_columns']['source_id']
        judged=output['已判断条目'];actual=[cell_text(judged.cell(r,ids_col).value) for r in range(2,judged.max_row+1)]
        if actual!=payload['judged_ids']:raise ValueError('judged membership/order mismatch')
        judged_count=len(actual)
        byid={cell_text(dst.cell(r,ids_col).value):r for r in range(2,dst.max_row+1)}
        for sid,expected in payload['system_rows'].items():
            row=byid[sid]
            actual=[dst.cell(row,src.max_column+1+i).value for i in range(len(expected))]
            if not equal_values([x if x is not None else '' for x in actual],excel_values(expected,payload['system_date_columns'])):raise ValueError('system columns linked to wrong source_id')
        detail=output['附件与证据明细']
        actual_details=[list(x) for x in detail.iter_rows(min_row=2,values_only=True)] if payload['evidence_rows'] else []
        if len(actual_details)!=len(payload['evidence_rows']) or any(not equal_values(
                [v if v is not None else '' for v in actual],excel_values(expected,payload['evidence_date_columns']))
                for actual,expected in zip(actual_details,payload['evidence_rows'])):
            raise ValueError('evidence rows lost, truncated or changed')
        for ws in output:
            for row in ws:
                if any(c.data_type=='e' for c in row):raise ValueError('spreadsheet contains an error cell')
        return {'passed':True,'original_cells_checked':src.max_row*src.max_column,
            'all_records':len(byid),'judged_records':judged_count,'evidence_rows':len(actual_details),
            'source_values_formulas_types_styles_preserved':True,'original_table_preserved_and_extended':True,
            'original_inclusion_column_preserved':True,'source_file_sha256':sha(source),
            'timestamp_display':'Beijing local time to seconds; full ISO precision in audit JSON',
            'result_file_sha256':sha(result),'native_Excel_application_tested':False}
    finally:original.close();output.close()


def export_excel(audit_path, output, runtime=None):
    payload=export_payload(audit_path)
    runtime=Path(runtime) if runtime else Path.home()/'.cache/codex-runtimes/codex-primary-runtime/dependencies'
    node=runtime/'node/bin/node.exe' if (runtime/'node/bin/node.exe').is_file() else runtime/'node/bin/node'
    modules=runtime/'node/node_modules'
    if not node.is_file() or not (modules/'@oai/artifact-tool').is_dir():
        raise ValueError('bundled Artifact Tool unavailable; load workspace dependencies before export')
    out=Path(output).resolve();out.mkdir(parents=True,exist_ok=False)
    payload['artifact_module_root']=str(modules);payload['output_dir']=str(out)
    target=out/LEGACY_WORKSPACE.get('workbook_export_name', '文献系统核查.xlsx');payload['output_path']=str(target)
    write(out/'export_payload.json',payload)
    process=subprocess.run([str(node),'--require',str(PROJECT/'tools/offline_node_guard.cjs'),
        str(PROJECT/'tools/build_screening_workbook.mjs'),str(out/'export_payload.json')],
        capture_output=True,text=True,encoding='utf-8',timeout=240)
    if process.returncode:
        # Only the fixed builder error is retained, no environment or account data.
        write(out/'export_status.json',{'status':'failed','stage':'artifact_tool','exit_code':process.returncode,
            'detail':process.stderr[-2500:]})
        raise ValueError('Artifact Tool export failed; inspect the new export_status.json')
    from .xlsx_preservation import preserve_original_native
    from openpyxl import load_workbook
    original=load_workbook(payload['workbook']['path'],read_only=True)
    try:original_columns=original[payload['workbook']['sheet']].max_column
    finally:original.close()
    preserve_original_native(payload['workbook']['path'],target,payload['workbook']['sheet'],original_columns)
    verification=validate_workbook(payload['workbook']['path'],target,payload)
    if sha(payload['workbook']['path'])!=payload['workbook']['sha256']:raise ValueError('original workbook changed during export')
    write(out/'verification.json',verification|{'audit_sha256':payload['audit_sha256'],
        'network_calls':0,'new_downloads':0,'attachment_content_reviewed':False})
    return {'output':str(target),'records':payload['summary']['records'],
        'judged':len(payload['judged_ids']),'evidence_rows':len(payload['evidence_rows']),
        'verification_passed':True,'original_workbook_modified':False,'network_calls':0}
