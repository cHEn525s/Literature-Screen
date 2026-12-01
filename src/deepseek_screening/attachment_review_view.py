"""Read-only project counts and fixed task-file presentation. No model calls."""
import copy


def inventory_summary(plan):
    units=plan['units'];by_source={}
    for unit in units:
        row=by_source.setdefault(unit['source_id'],{'number':unit['number'],'pending':0,'done':0,'confirmation':0,'total':0})
        row[unit['review_state']]+=1;row['total']+=1
    return {'articles':len(by_source),'files':len(units),
        **{key:sum(row[key] for row in by_source.values()) for key in ('pending','done','confirmation')},
        'pending_articles':sum(row['pending']>0 for row in by_source.values()),
        'confirmation_articles':sum(row['confirmation']>0 for row in by_source.values()),
        'by_source':by_source}


def task_view(job,plan,records):
    """Reconstruct legacy tasks without writing them or replacing their scope."""
    if not job.get('id'):return job
    job=copy.deepcopy(job);planned={u['id']:u for u in (plan or {}).get('units',[])}
    outcomes={(r['source_id'],r['sha256']):r for r in job.get('results',[])}
    deferred={(r['source_id'],r['sha256']):r for r in job.get('deferred',[])}
    fixed=job.get('scope_files')
    if fixed is None:
        fixed=[]
        for unit_id in job.get('unit_ids',[]):
            unit=planned.get(unit_id)
            if unit:
                fixed.append({k:unit.get(k,'') for k in ('source_id','number','name','sha256')}|{'unit_id':unit_id})
        # Completed historical jobs can still be explained if plan.json was rebuilt.
        if len(fixed)!=job.get('total',0):
            known=list(job.get('results',[]))+list(job.get('deferred',[]))
            if len(known)==job.get('total',0):
                fixed=[{k:r.get(k,'') for k in ('source_id','number','name','sha256','unit_id')} for r in known]
    files=[]
    for position,item in enumerate(fixed):
        row=copy.deepcopy(item);key=(row['source_id'],row['sha256']);result=outcomes.get(key)
        row['title']=records.get(row['source_id'],{}).get('title',row.get('title',''))
        row.update(state='queued',reason='等待处理')
        if result:row.update(state=result['classification'],reason=result.get('evidence',''))
        elif key in deferred:row.update(state='deferred',reason=deferred[key].get('reason',''))
        elif position==job.get('completed',0):
            if job['status']=='running':row.update(state='processing',reason='正在判读')
            elif job['status'] in ('paused','interrupted'):row.update(state='paused',reason=job.get('error') or '等待继续')
        files.append(row)
    numbers=list(dict.fromkeys(str(r['number']) for r in files));sids={r['source_id'] for r in files}
    mode=job.get('scope_mode','selected' if job.get('file_sha256s') else 'legacy')
    if mode=='offline_revalidation':label='离线重验待确认附件'
    elif len(numbers)==1:label='仅编号 '+numbers[0]
    elif mode=='pending':label='未判读附件'
    elif mode=='confirmations':label='重新判读待确认附件'
    else:label='所选附件'
    job['scope']={'label':label,'mode':mode,'articles':len(sids),'files':job.get('total',len(files)),
        'numbers':numbers,'complete_manifest':len(files)==job.get('total',0)}
    job['files']=files
    return job
