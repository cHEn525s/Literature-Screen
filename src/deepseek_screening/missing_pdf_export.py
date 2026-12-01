"""Export the current missing-PDF list through the bundled Excel runtime."""
import io
import json
import subprocess
import tempfile
import zipfile
from xml.etree import ElementTree as ET
from pathlib import Path
from urllib.parse import quote, urlencode

from .common import PROJECT, read
from .intake_manifest import doi_key
from .intake_service import has_received_pdf


HEADERS = ['原表编号', '题名', 'DOI', '出版社入口', 'PDF状态', '已尝试渠道', '获取情况', '补件入口']


def _native_links(blob, rows):
    """Add native hyperlinks; the bundled calculation engine cannot render HYPERLINK."""
    main='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    rel='http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    package='http://schemas.openxmlformats.org/package/2006/relationships'
    ET.register_namespace('',main);ET.register_namespace('r',rel)
    with zipfile.ZipFile(io.BytesIO(blob)) as source:
        sheet_path=next(n for n in source.namelist() if n.startswith('xl/worksheets/') and n.endswith('.xml') and '/_rels/' not in n)
        part=Path(sheet_path)
        rel_path=str(part.parent/'_rels'/(part.name+'.rels')).replace('\\','/')
        sheet=ET.fromstring(source.read(sheet_path))
        relations=ET.fromstring(source.read(rel_path)) if rel_path in source.namelist() else ET.Element('{'+package+'}Relationships')
        links=ET.Element('{'+main+'}hyperlinks')
        for number,row in enumerate(rows,2):
            for col,index in (('D',3),('H',7)):
                if not row[index]:continue
                link_id=f'missingPdfLink{col}{number}'
                ET.SubElement(links,'{'+main+'}hyperlink',{'ref':f'{col}{number}','{'+rel+'}id':link_id})
                ET.SubElement(relations,'{'+package+'}Relationship',{'Id':link_id,'Type':rel+'/hyperlink',
                    'Target':row[index],'TargetMode':'External'})
        if not len(links):return blob
        sheet.insert(list(sheet).index(sheet.find('{'+main+'}sheetData'))+1,links)
        replacements={sheet_path:ET.tostring(sheet,encoding='utf-8',xml_declaration=True),
                      rel_path:ET.tostring(relations,encoding='utf-8',xml_declaration=True)}
        output=io.BytesIO()
        with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as target:
            for name in source.namelist():target.writestr(name,replacements.pop(name,source.read(name)))
            for name,content in replacements.items():target.writestr(name,content)
        return output.getvalue()


def missing_pdf_payload(workspace, origin):
    state_path = workspace.project/'acquisition/state.json'
    state = read(state_path) if state_path.is_file() else {}
    tasks = {sid: task for task in state.get('tasks', []) for sid in task['source_ids']}
    rows = []
    for sid, record in workspace.records.items():
        if has_received_pdf(workspace.register(sid)['files']):
            continue
        number = next((str(v).strip() for v in (record.get('original_number'),
            record.get('original_fields', {}).get('number'), record.get('number'))
            if v is not None and str(v).strip()), '未提供')
        attempts = tasks.get(sid, {}).get('attempts', [])
        doi = doi_key(record.get('doi'))
        entry = origin+'/?'+urlencode({'project': workspace.project_id, 'numbers': record['number']})
        rows.append([number, record.get('title', ''), record.get('doi', ''),
            'https://doi.org/'+quote(doi, safe='/') if doi else '', '缺PDF（需手动补充）',
            '；'.join(dict.fromkeys(a['channel'] for a in attempts)),
            '；'.join(a.get('message') or a.get('error_type') or a.get('status', '') for a in attempts), entry])
    return {'headers': HEADERS, 'rows': rows}


def export_missing_pdf_xlsx(workspace, origin, runtime=None):
    runtime = Path(runtime) if runtime else Path.home()/'.cache/codex-runtimes/codex-primary-runtime/dependencies'
    node = runtime/'node/bin/node.exe' if (runtime/'node/bin/node.exe').is_file() else runtime/'node/bin/node'
    modules = runtime/'node/node_modules'
    if not node.is_file() or not (modules/'@oai/artifact-tool').is_dir():
        raise ValueError('Excel导出组件不可用，请检查本机工作台运行环境')
    payload = missing_pdf_payload(workspace, origin)
    with tempfile.TemporaryDirectory(prefix='missing-pdf-export-') as folder:
        output = Path(folder)/'missing-pdfs.xlsx'
        payload.update(artifact_module_root=str(modules), output_path=str(output))
        source = Path(folder)/'payload.json'
        source.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        process = subprocess.run([str(node), '--require', str(PROJECT/'tools/offline_node_guard.cjs'),
            str(PROJECT/'tools/build_missing_pdf_workbook.mjs'), str(source)],
            capture_output=True, timeout=120)
        if process.returncode or not output.is_file():
            raise ValueError('Excel清单生成失败，请重试导出')
        return _native_links(output.read_bytes(),payload['rows'])
