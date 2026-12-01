"""Read only A/B and curated B ledger; no downloads or old content conclusions."""
from pathlib import Path
from .common import csv_read, read, sha, write, now, safe_id

def inventory(a_path, b_path, candidate_ledger=None):
    a = csv_read(a_path)
    b = read(b_path)
    aid = [x['来源记录号'] for x in a]
    bid = [x['source_id'] for x in b]
    if len(set(aid)) != len(aid) or len(set(bid)) != len(bid):
        raise ValueError('duplicate source_id')
    if set(aid) != set(bid):
        raise ValueError('A/B source_id mismatch')
    amap = {x['来源记录号']: x for x in a}
    ledger = csv_read(candidate_ledger) if candidate_ledger else []
    records = []
    for r in b:
        sid = safe_id(r['source_id'])
        ar = amap[sid]
        conflicts = []
        for ak, bk in [('PMID', 'pmid'), ('DOI', 'original_doi'), ('编号', 'number')]:
            av, bv = ar.get(ak, ''), r.get(bk, '')
            if av and bv and av.casefold() != bv.casefold():
                conflicts.append(ak)
        records.append({k: r.get(k, '') for k in ['source_id','number','pmid','doi','title','original_row']} | {
            'current_A_files': r.get('current_A_files', []), 'identity_conflicts': conflicts,
            'candidate_attachments': [x for x in ledger if x.get('source_id') == sid and
                                      x.get('kind') not in ('evidence', 'image', 'main', 'body')],
            'inventory_status': 'identity_conflict' if conflicts else
                                ('candidates_unconfirmed' if r.get('current_A_files') else 'missing')})
    paths = [a_path, b_path] + ([candidate_ledger] if candidate_ledger else [])
    return {'created_at': now(), 'inputs': [{'path': str(Path(p).resolve()), 'sha256': sha(p)} for p in paths],
            'records': records, 'summary': {'records':len(records), 'unique_source_ids':len(set(bid)),
            'path_records':sum(len(r['current_A_files']) for r in records),
            'original_missing_doi':sum(not r.get('original_doi') for r in b),
            'missing_doi':sum(not r['doi'] for r in records), 'missing_pmid':sum(not r['pmid'] for r in records),
            'identity_conflicts':sum(bool(r['identity_conflicts']) for r in records)}}
