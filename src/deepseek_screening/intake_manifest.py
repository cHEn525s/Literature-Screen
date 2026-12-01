"""Read-only list parsing. Every nonempty input row remains a project record."""
import io
import re
import zipfile
from collections import Counter

from .common import digest
from .workbook_index import ALIASES, cell_text, header_key

FIELDS = tuple(ALIASES)
MAX_INPUT = 15 * 1024 * 1024


def doi_key(value):
    value = str(value or '').strip()
    value = re.sub(r'^(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)', '', value, flags=re.I)
    return value.casefold() if re.fullmatch(r'10\.\d{4,9}/[^\s<>"\x00-\x1f]+', value) else ''


def preview(name, content, sheet=None, columns=None, header_row=None):
    if not content or len(content) > MAX_INPUT:
        raise ValueError('清单为空或超过15MB')
    if str(name).lower().endswith('.xlsx'):
        # Bound expansion before handing a user-supplied ZIP to the XML reader.
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as z:
                if sum(x.file_size for x in z.infolist()) > 100*1024*1024:
                    raise ValueError('工作簿解压后超过100MB')
            from openpyxl import load_workbook
            wb = load_workbook(io.BytesIO(content), read_only=True, data_only=False, keep_links=False)
        except (ValueError, zipfile.BadZipFile):
            raise ValueError('无法读取XLSX清单，或工作簿超出限制') from None
        try:
            sheets = wb.sheetnames
            chosen = sheet or sheets[0]
            if chosen not in sheets:
                raise ValueError('工作表不存在')
            ws = wb[chosen]
            if (ws.max_row or 0) > 20001 or (ws.max_column or 0) > 200:
                raise ValueError('清单最多20000行、200列')
            rows = list(ws.iter_rows(values_only=False))
            candidates = []
            for n, row in enumerate(rows[:20], 1):
                keys = [header_key(c.value) for c in row]
                score = sum(any(k in aliases for k in keys) for aliases in ALIASES.values())
                candidates.append((score, -n, n))
            first = int(header_row or (max(candidates)[2] if candidates else 1))
            if first < 1 or first > len(rows):
                raise ValueError('表头行无效')
            headers = [cell_text(c.value) for c in rows[first-1]]
            inferred = {}
            for field, aliases in ALIASES.items():
                hits = [i for i, h in enumerate(headers) if header_key(h) in aliases]
                if len(hits) == 1:
                    inferred[field] = hits[0]
            mapping = inferred if columns is None else columns
            if not isinstance(mapping, dict) or any(k not in FIELDS or type(v) is not int or not 0 <= v < len(headers)
                                                     for k, v in mapping.items()):
                raise ValueError('列对应无效；列编号从0开始')
            if len(set(mapping.values())) != len(mapping):
                raise ValueError('同一列不能对应多个字段')
            if not ({'doi', 'title', 'pmid'} & set(mapping)):
                raise ValueError('请指定DOI、题名或PMID列')
            raw_rows = []
            for n, row in enumerate(rows[first:], first+1):
                raw = [cell_text(c.value) for c in row]
                if not any(raw):
                    continue
                values = {k: (raw[i] if i < len(raw) else '') for k, i in mapping.items()}
                formulas = [k for k, i in mapping.items() if i < len(row) and row[i].data_type == 'f']
                raw_rows.append((n, raw, values, formulas))
        finally:
            wb.close()
    else:
        if not str(name).lower().endswith(('.txt', '.csv', '.tsv')):
            raise ValueError('请使用XLSX工作簿或每行一个DOI的TXT清单')
        try:
            text = content.decode('utf-8-sig')
        except UnicodeDecodeError:
            raise ValueError('DOI文本请保存为UTF-8编码') from None
        sheets, chosen, first, headers, mapping = [], 'DOI清单', 0, ['DOI'], {'doi': 0}
        raw_rows = [(n, [line], {'doi': line.strip()}, []) for n, line in enumerate(text.splitlines(), 1) if line.strip()]
    if not raw_rows or len(raw_rows) > 20000:
        raise ValueError('清单须包含1至20000条非空记录')
    records, occurrences = [], Counter()
    for n, raw, values, formulas in raw_rows:
        r = {k: cell_text(values.get(k)) for k in FIELDS}
        original = dict(r)
        normalized = doi_key(r['doi'])
        issues = ['formula_identity_field:'+k for k in formulas]
        if r['doi'] and not normalized:
            issues.append('invalid_doi')
        if not r['doi'] and not r['pmid']:
            issues.append('missing_identifier')
        if not r['title']:
            issues.append('metadata_pending')
        if r['pmid'] and not re.fullmatch(r'[1-9]\d{3,10}', r['pmid']):
            issues.append('invalid_pmid')
        semantic = {k: r[k] for k in ('title', 'doi', 'pmid', 'year', 'authors', 'journal')}
        semantic['doi'] = normalized or r['doi']
        key = digest(semantic)[:18]
        occurrences[key] += 1
        sid = r['source_id']
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', sid):
            if sid:
                issues.append('unsafe_source_id')
            sid = f'rec_{key}_{occurrences[key]}'
        records.append({**r, 'source_id': sid, 'doi': normalized or r['doi'], 'doi_key': normalized,
                        'original_number': r['number'], 'original_fields': original, 'raw_cells': raw,
                        'workbook_row': n, 'sheet': chosen, 'source_cells': {},
                        'intake_issues': issues, 'baseline_issues': []})
    ids = Counter(r['source_id'] for r in records)
    for r in records:
        if ids[r['source_id']] > 1:
            r['intake_issues'].append('duplicate_source_id')
    keys = Counter(r['doi_key'] for r in records if r['doi_key'])
    return {'name': str(name), 'sheets': sheets, 'sheet': chosen, 'header_row': first,
            'headers': headers, 'columns': mapping, 'records': records,
            'summary': {'records': len(records), 'unique_dois': len(keys),
                        'duplicate_doi_rows': sum(v-1 for v in keys.values()),
                        'pending_records': sum(bool(r['intake_issues']) for r in records),
                        'identity_conflicts': sum(ids[r['source_id']] > 1 for r in records)}}


def record_binding(record):
    return digest({k: record.get(k, '') for k in ('source_id', 'title', 'doi', 'pmid', 'year', 'authors', 'journal')})
