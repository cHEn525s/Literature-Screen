"""Offline, append-by-new-output review task projection; never opens the billing DB."""
from .common import digest, safe_id
from datetime import datetime

C_LABELS={'external_checks_only':'仅待外查','content':'需正文复核',
          'content_and_external':'正文与外查均需','content_conflict':'内容冲突',
          'invalid_evidence':'技术/证据异常','technical':'技术阻断','none':'无未决问题'}


def build_tasks(reports, events=None):
    events=events or []
    if isinstance(events,dict):events=events.get('events',[])
    if not isinstance(events,list):raise ValueError('review events must be a list')
    byid={r['source_id']:r for r in reports}
    if len(byid)!=len(reports):raise ValueError('select one report version per source_id')
    tasks=[]; history=[]; event_ids=set(); states={};task_ids=set()
    for report in reports:
        sid=safe_id(report['source_id']);policy=report['policy_recommendation']
        model=report.get('model_original') or {};reasons=set(policy.get('exclusion_reasons',[]))
        binding={'source_id':sid,'version_sha256':report['version_sha256'],
                 'body_sha256':report['body']['sha256'],'report_fingerprint':digest(report)}
        specs=[('original_source_review',[],True,None),
               ('retraction_check',[],'X08' in reasons,None),
               ('first_report_relationship',[],bool(reasons & {'X04','X05'}),None)]
        specs += [('attachment_review',clue['evidence_ids'],False,clue)
                  for clue in model.get('attachment_clues',[])]
        reason_ids={eid for r in model.get('rules',[]) if r['rule_id'] in reasons for eid in r['evidence_ids']}
        for kind,eids,required,clue in specs:
            required=required or bool(set(eids)&reason_ids)
            if kind=='original_source_review':status='pending'
            elif policy['queue']=='B' and not required:status='deferred_pending_exclusion_review'
            elif clue and clue.get('kind') in ('administrative_description','methods_only_description'):
                status='deferred_based_on_body_description'
            else:status='pending'
            task_id=digest([binding,kind,sorted(eids),clue])[:24]
            if task_id in task_ids:continue
            task_ids.add(task_id)
            tasks.append(binding|{'task_id':task_id,'type':kind,'evidence_ids':eids,
                'required_for_exclusion':required,'status':status,'initial_status':status,
                'basis':'body_description_only_not_attachment_content_verified' if clue else 'preliminary_report_only',
                'description':clue['description'] if clue else kind,
                'attachment_content_verified':False,'restore_condition':'exclusion overturned or relevant result/mixed clue confirmed',
                'history':[]})
        states[sid]='unreviewed'
    for event in events:
        required={'event_id','source_id','version_sha256','body_sha256','report_fingerprint',
                  'action','actor','actor_kind','time','reason','evidence_ids'}
        if not isinstance(event,dict) or not required <= set(event):raise ValueError('review event fields missing')
        eid=event['event_id']
        if eid in event_ids:raise ValueError('duplicate review event_id')
        event_ids.add(eid)
        sid=event['source_id'];r=byid.get(sid)
        if not r or event['version_sha256']!=r['version_sha256'] or event['body_sha256']!=r['body']['sha256'] or event['report_fingerprint']!=digest(r):
            raise ValueError('stale review event binding')
        if not all(isinstance(event[k],str) and event[k].strip() for k in ('actor','time','reason')):
            raise ValueError('review actor/time/reason required')
        try:
            if datetime.fromisoformat(event['time']).utcoffset() is None:raise ValueError()
        except ValueError:raise ValueError('review event needs ISO time with timezone') from None
        if event['actor_kind'] not in ('human','codex'):raise ValueError('review actor_kind invalid')
        valid_ids=set(r.get('validation',{}).get('valid_evidence_ids',[]))
        if not valid_ids:valid_ids={e['evidence_id'] for e in r.get('validation',{}).get('bound_evidence',[]) if e.get('quote_verified')}
        if not set(event['evidence_ids'])<=valid_ids:raise ValueError('unverified review event evidence')
        own=[t for t in tasks if t['source_id']==sid]
        action=event['action']
        if action in ('confirm_exclusion','overturn_exclusion'):
            if event['actor_kind']!='human' or not event['evidence_ids']:
                raise ValueError('explicit responsible human review with evidence required')
            if action=='confirm_exclusion':
                if r['policy_recommendation']['recommendation']!='potential_exclude':
                    raise ValueError('no proposed exclusion to confirm')
                states[sid]='confirmed_exclusion'
                for t in own:
                    t['status']='completed_by_responsible_review' if t['required_for_exclusion'] else 'not_required_after_reviewed_exclusion'
            else:
                if states[sid]!='confirmed_exclusion' and r['policy_recommendation']['queue']!='B':
                    raise ValueError('no reviewed/proposed B exclusion to overturn')
                states[sid]='overturned'
                for t in own:
                    if t['status'] in ('not_required_after_reviewed_exclusion','deferred_pending_exclusion_review','completed_by_responsible_review'):
                        t['status']='deferred_based_on_body_description' if t['initial_status']=='deferred_based_on_body_description' else 'pending'
        elif action in ('require_for_exclusion','restore_task'):
            target=next((t for t in own if t['task_id']==event.get('task_id')),None)
            if target is None or not event['evidence_ids']:raise ValueError('known task and source evidence required')
            if action=='require_for_exclusion':target['required_for_exclusion']=True
            # A result/mixed clue invalidates an earlier administrative-only description.
            if action=='restore_task' and target['type']=='attachment_review' and event.get('clue_kind') not in ('results','mixed'):
                raise ValueError('restoring attachment requires a results/mixed clue')
            target['status']='pending'
            if states[sid]=='confirmed_exclusion':states[sid]='needs_recheck'
            own=[target]
        else:raise ValueError('unknown review action')
        for t in own:t['history'].append(eid)
        history.append(dict(event))
    return {'task_schema_version':'1.0','tasks':tasks,'events':history,'review_states':states,
            'formal_eligibility':'not_assessed','database_modified':False,
            'event_authority':'Explicit supplied review records; actor text is provenance, not authenticated identity.'}
