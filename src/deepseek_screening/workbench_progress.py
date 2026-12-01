"""Read-only status counts. A saved placeholder is not a body assessment."""
from collections import Counter
from .common import read, sha
from .workbench_review import fingerprint
from .material_versions import stale as materials_stale
from .material_versions import review_stale


def details(workspace):
    counts = Counter({k: 0 for k in (
        'api_assessed_results', 'cache_reused_results', 'offline_organized_results',
        'material_review_results', 'technical_pending_results', 'other_pending_results',
        'current_stale_results', 'active_human_reviews', 'stale_human_reviews',
        'missing_results')})
    rules_sha = sha(workspace.project/'config/screening_rules.yaml')
    for sid in workspace.records:
        cp = workspace.root/'current'/f'{sid}.json'
        rp = workspace.root/'reviews'/f'{sid}.json'
        current = read(cp) if cp.is_file() else None
        stale = False
        if current:
            reg = workspace.register(sid)
            stale = (materials_stale(workspace,current,reg) or
                     current.get('rules_sha256') != rules_sha)
            counts['current_stale_results'] += stale
            technical = current.get('technical_status')
            if technical == 'source_bound_triage' and current.get('request_id'):
                counts['api_assessed_results'] += 1
                counts['cache_reused_results'] += current.get('origin') == 'reuse'
            elif current.get('origin') == 'offline_legacy_replay':
                counts['offline_organized_results'] += 1
            elif technical == 'material_review':
                counts['material_review_results'] += 1
            elif technical in ('transport_failure', 'usage_unknown', 'billing_hold', 'not_sent',
                               'response_invalid', 'partial_content_preserved'):
                counts['technical_pending_results'] += 1
            else:
                counts['other_pending_results'] += 1
        else:
            counts['missing_results'] += 1
        if rp.is_file():
            review = read(rp)
            invalid = (not current or stale or review.get('assessment_fingerprint') != fingerprint(current)
                       or review_stale(workspace,review,reg))
            counts['stale_human_reviews' if invalid else 'active_human_reviews'] += 1
    return dict(counts)
