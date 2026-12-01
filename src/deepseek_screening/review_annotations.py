"""Source-review sidecars; never rewrite a model report or invent human decisions."""
from pathlib import Path
from .common import recorded_path, digest, sha, normalize


def validate_annotations(reports, annotations):
    from pypdf import PdfReader
    from .evidence_validator import RULE_IDS
    if annotations is None:return []
    rows=annotations.get('annotations',[]) if isinstance(annotations,dict) else annotations
    if not isinstance(rows,list):raise ValueError('annotations must be a list')
    byid={r['source_id']:r for r in reports};out=[];seen=set()
    for row in rows:
        r=byid.get(row.get('source_id'))
        if not r or row.get('version_sha256')!=r['version_sha256'] or row.get('body_sha256')!=r['body']['sha256'] or row.get('report_fingerprint')!=digest(r):
            raise ValueError('stale annotation binding')
        if row.get('actor_kind') not in ('codex','human') or not row.get('actor') or not row.get('time'):
            raise ValueError('annotation provenance required')
        path=recorded_path(r['body']['path'])
        if sha(path)!=r['body']['sha256']:raise ValueError('annotation source changed')
        pages=[p.extract_text(extraction_mode='plain') or '' for p in PdfReader(path).pages]
        ids=set()
        for e in row.get('evidence',[]):
            key=(row['source_id'],e['evidence_id'])
            if key in seen:raise ValueError('duplicate annotation evidence ID')
            seen.add(key);ids.add(e['evidence_id']);page=e['pdf_page']
            if not 1<=page<=len(pages) or len(normalize(e['quote']))<12 or normalize(e['quote']) not in normalize(pages[page-1]):
                raise ValueError('annotation quote or page invalid')
        original={e['evidence_id'] for e in (r.get('model_original') or {}).get('evidence',[])}
        if ids & original:raise ValueError('annotation cannot replace original evidence IDs')
        for opinion in row.get('rule_opinions',[]):
            if opinion['rule_id'] not in RULE_IDS or opinion['status'] not in ('met','not_met','unclear') or not set(opinion['evidence_ids'])<=ids or not opinion.get('explanation'):
                raise ValueError('annotation opinion lacks source evidence')
            if opinion['status']!='unclear' and not opinion['evidence_ids']:
                raise ValueError('definitive annotation opinion requires evidence')
        for clue in row.get('clues',[]):
            if not set(clue.get('evidence_ids',[]))<=ids:raise ValueError('annotation clue references undefined evidence')
        out.append(dict(row,quote_binding_verified=True,semantic_truth_verified=False,
                        formal_eligibility='not_assessed'))
    return out
