"""Versioned bindings: legacy results retain their original strict comparison."""
from .common import digest


def body_binding(workspace, sid, register):
    def stable(value):
        if isinstance(value,dict):
            return {k:stable(v) for k,v in value.items() if k not in ('time','checked_at','reviewed_at','registered_at')}
        if isinstance(value,list):return [stable(v) for v in value]
        return value
    bodies = []
    for f in register.get('files', []):
        if f.get('role') == 'body':
            bodies.append({k: v for k, v in f.items() if k not in
                           ('registered_at', 'original_name', 'path', 'provenance', 'identity_check')})
    record = workspace.records[sid]
    return digest({'body': stable(bodies), 'identity': {k: record.get(k, '') for k in
                  ('source_id', 'title', 'doi', 'pmid', 'year', 'authors', 'journal')}})


def review_binding(workspace,sid,register):
    return digest({'body':body_binding(workspace,sid,register),
                   'attachment_status':register.get('attachment_status'),
                   'other_files':sorted((f['sha256'],f['role']) for f in
                         register.get('files',[])+register.get('imported_attachments',[]) if f.get('role')!='body')})


def review_stale(workspace,review,register):
    return (review.get('material_scope')=='all_materials' and
            review.get('review_material_binding')!=review_binding(workspace,review['source_id'],register))


def stale(workspace, result, register):
    if result.get('material_binding_version') == 'body-1':
        return result.get('body_binding_sha256') != body_binding(workspace, result['source_id'], register)
    return result.get('materials_sha256') != digest(register)


def machine_admitted(file):
    check = file.get('machine_admission') or {}
    return (check.get('status') == 'passed' and check.get('sha256') == file.get('sha256')
            and check.get('source_id') == file.get('identity_source_id'))


def identity_admitted(file):
    return file.get('identity_verified') is True or machine_admitted(file)
