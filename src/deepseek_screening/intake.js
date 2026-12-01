/* Project-scoped intake. A tab never changes another tab's active workspace. */
const el=id=>document.getElementById(id);
const escapeHtml=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let projectId='legacy', projectList=[], intakeData={records:[],unmatched:[]}, listPayload=null, listPreview=null, working=false;
let downloadTimer=null,downloadRunning=false,downloadReading=null,downloadPending=null,downloadState={tasks:[]},channelsLoadedFor=null;
const labels={source_id:'来源记录号',number:'原编号',title:'题名',doi:'DOI',pmid:'PMID',year:'年份',authors:'作者',journal:'期刊'};
const issueLabels={metadata_pending:'题名待补全',invalid_doi:'DOI格式待核',missing_identifier:'缺DOI或PMID',unsafe_source_id:'原来源号格式待核',invalid_pmid:'PMID格式待核',duplicate_source_id:'来源号重复'};
function notify(message,error=false){el('notice').textContent=message;el('notice').className=error?'error':''}
async function request(path,data){const response=await fetch(path,data===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json','X-Workbench-Token':INTAKE_TOKEN},body:JSON.stringify(data)});const value=await response.json();if(!response.ok)throw Error(value.error||'操作失败');return value}
const scoped=(pid,path)=>'/api/projects/'+encodeURIComponent(pid)+path;
function updateDeleteControl(){el('deleteExecute').disabled=working||el('deleteConfirmation').value!=='删除'}
async function guarded(action){if(working)return;working=true;const buttons=[...document.querySelectorAll('button')];buttons.forEach(b=>b.disabled=true);el('projects').disabled=true;try{await action()}catch(error){notify(error.message,true)}finally{working=false;document.querySelectorAll('button').forEach(b=>b.disabled=false);el('projects').disabled=false;updateDeleteControl();window.projectRulePanel?.sync();if(listPreview?.summary.identity_conflicts)el('commitList').disabled=true;downloadControls()}}
async function fileBase64(file){if(file.size>40*1024*1024)throw Error('单个文件最多40MB');const bytes=new Uint8Array(await file.arrayBuffer());let text='';for(let i=0;i<bytes.length;i+=32768)text+=String.fromCharCode(...bytes.subarray(i,i+32768));return btoa(text)}
function projectOptionLabel(p){
  return p.name;
}
function renderProjectOptions(){
  el('projects').innerHTML=projectList.map(p=>`<option value="${escapeHtml(p.project_id)}">${escapeHtml(projectOptionLabel(p))}</option>`).join('');
}
async function loadProjects(chosen){
  const data=await request('/api/projects');
  projectList=data.projects;
  renderProjectOptions();
  el('template').innerHTML='<option value="">请选择适合本项目的规则</option>'+data.templates.map(t=>`<option value="${escapeHtml(t.id)}">${escapeHtml(t.name)}</option>`).join('');
  const requested=chosen||projectId;
  await chooseProject(projectList.some(p=>p.project_id===requested)?requested:'legacy');
}
let syncingProjects=false,renamingProjectId=null;
async function syncProjects(){
  if(syncingProjects||working||!projectList.length||(el('deleteDialog').open||el('renameDialog').open))return;
  syncingProjects=true;
  const selected=projectId;
  try{
    const data=await request('/api/projects');
    if(selected!==projectId)return;
    projectList=data.projects;
    renderProjectOptions();
    const info=projectList.find(p=>p.project_id===selected);
    if(!info){
      await chooseProject('legacy');
      notify('之前选中的项目已删除，已切换到第一批。');
      return;
    }
    el('projects').value=selected;
    
    el('deleteProject').hidden=info.legacy;
  }finally{syncingProjects=false}
}
window.addEventListener('focus',()=>syncProjects().catch(error=>notify(error.message,true)));
document.addEventListener('visibilitychange',()=>{if(!document.hidden)syncProjects().catch(error=>notify(error.message,true))});
async function chooseProject(pid){const info=projectList.find(p=>p.project_id===pid);if(!info)throw Error('项目不存在，请从项目列表选择');if(downloadTimer){clearInterval(downloadTimer);downloadTimer=null}downloadRunning=false;channelsLoadedFor=null;el('channelZotero').checked=true;el('channelScansci').checked=true;projectId=pid;downloadState={status:'idle',tasks:[]};el('downloadStatusFilter').value='all';el('downloadSearch').value='';el('projects').value=pid;el('legacyInfo').hidden=!info.legacy;if(info.legacy)el('legacyProjectName').textContent=info.name;el('managed').hidden=info.legacy;el('deleteProject').hidden=info.legacy;listPayload=null;listPreview=null;el('importPreview').hidden=true;el('importSummary').textContent='';el('listFile').value='';history.replaceState(null,'','/projects?'+new URLSearchParams({project:pid}));window.projectRulePanel?.load(pid);if(!info.legacy)await loadRecords()}
const pdfStatusLabels={received:'已有PDF（获取完成）',manual:'缺PDF（需手动补充）',unobtainable:'正文无法取得'};
function recordHasPdf(record){return (record.files||[]).some(f=>['body','candidate'].includes(f.role)&&/\.pdf$/i.test(f.path||f.original_name||''))}
function originalNumber(record){
  const value=[record.original_number,record.original_fields?.number,record.number].find(v=>v!==undefined&&v!==null&&String(v).trim()!=='');
  return value===undefined?'未提供':String(value).trim();
}
function recordMatchesSearch(record,term){
  if(!term)return true;
  if(/^\d+$/.test(term))return originalNumber(record)===term||String(record.pmid||'')===term;
  return [originalNumber(record),record.title,record.doi,record.pmid].join(' ').toLowerCase().includes(term);
}
function taskOriginalNumbers(task,bySource){
  return [...new Set(task.source_ids.map(sid=>bySource[sid]).filter(Boolean).map(originalNumber))].join('、')||'未提供';
}
function taskTitle(task,bySource){return [...new Set(task.source_ids.map(sid=>bySource[sid]?.title).filter(Boolean))].join(' / ')||'题名待补全'}
function taskMatchesSearch(task,bySource,term){
  if(!term)return true;
  if(/^\d+$/.test(term))return task.source_ids.some(sid=>bySource[sid]&&originalNumber(bySource[sid])===term);
  return [task.doi,...task.source_ids.map(sid=>bySource[sid]?[originalNumber(bySource[sid]),bySource[sid].title].join(' '):'')].join(' ').toLowerCase().includes(term);
}
function recordPdfCategory(record){
  return recordHasPdf(record)?'received':record.pdf_download_status==='unobtainable'?'unobtainable':'manual';
}
function taskPdfCategory(task,bySource){
  const statuses=task.source_ids.map(sid=>bySource[sid]?recordPdfCategory(bySource[sid]):'manual');
  return statuses.length&&statuses.every(s=>'received'===s)?'received':statuses.includes('manual')?'manual':'unobtainable';
}
function pdfOverview(records){
  const counts=Object.fromEntries(Object.keys(pdfStatusLabels).map(k=>[k,0]));
  for(const record of records)counts[recordPdfCategory(record)]++;
  return {total:records.length,...counts};
}
function updateStatusOptions(id,counts,total){
  const select=el(id),chosen=select.value||'all';
  const options=`<option value="all">全部（${total}）</option>`+Object.entries(pdfStatusLabels).map(([key,label])=>`<option value="${key}">${label}（${counts[key]||0}）</option>`).join('');
  if(select.dataset.options!==options){select.innerHTML=options;select.value=chosen==='all'||Object.hasOwn(pdfStatusLabels,chosen)?chosen:'all';select.dataset.options=options;}
}
function acquisitionRows(records,tasks){const attempts=new Map();for(const task of tasks)for(const sid of task.source_ids||[])attempts.set(sid,[...(attempts.get(sid)||[]),...(task.attempts||[])]);return records.map(r=>({task_id:'record:'+r.source_id,source_ids:[r.source_id],doi:r.doi,attempts:attempts.get(r.source_id)||[],manual_pdf_count:r.manual_pdf_count||0}))}
function acquisitionChannelBadge(task,channel){
  const label=channel==='manual'?'人工补充':channel==='zotero'?'Zotero':'ScanSci';
  const attempts=(task.attempts||[]).filter(a=>a.channel===channel);
  const received=channel==='manual'?(task.manual_pdf_count>0?{message:`已补交并匹配 ${task.manual_pdf_count} 份PDF`}:null):attempts.findLast(a=>['obtained','obtained_needs_review','late_attachment_received'].includes(a.status)&&a.downloaded_file);
  const latest=attempts.at(-1);
  const detail=(received||latest)?.message||(received||latest)?.source||latest?.status||'尚无获取记录';
  const description=`${label}：${received?'已取得PDF':'未取得PDF'} · ${detail}`;
  return `<span class="channel-badge ${received?'obtained':'unobtained'}" title="${escapeHtml(description)}" aria-label="${escapeHtml(description)}"><span class="channel-dot" aria-hidden="true"></span>${label}</span>`;
}
async function loadRecords(){
  const pid=projectId;if(downloadReading===pid)await downloadPending;if(pid!==projectId)return;await loadDownloadStatus();if(pid!==projectId)return;
  const info=await request(scoped(pid,'/project-info'));if(pid!==projectId)return;
  const listed=projectList.find(p=>p.project_id===pid);if(listed)listed.records=info.records;
  el('inboxPath').textContent='批次工作目录：'+info.project_directory+' ｜ 待入库 PDF：'+info.manual_inbox;
  
  const option=[...el('projects').options].find(o=>o.value===pid);if(option)option.textContent=projectOptionLabel({...info,legacy:false});
  renderDownloadViews();renderUnmatched();
}
function renderUnmatched(){el('unmatched').innerHTML=intakeData.unmatched.map(f=>`<div class="unmatched-card" data-file="${escapeHtml(f.file_id)}"><b>${escapeHtml(f.original_name)}</b><p>${f.status==='rejected'?'文件内容不是有效PDF，请重新下载。':(f.issues||[]).some(i=>['pdf_parse_or_extract_failed','encrypted_pdf','low_text_or_scanned_page'].includes(i))?'文件已收到，但未能读取文献身份。请选择对应的原表编号。':'文件已收到，但无法唯一匹配文献。请选择对应的原表编号。'}</p>${f.status==='rejected'?'':`<select aria-label="选择此PDF对应的文献"><option value="">请选择文献</option>${intakeData.records.map(r=>`<option value="${escapeHtml(r.source_id)}">${escapeHtml(originalNumber(r)+' · '+(r.title||'题名待补全')+' · DOI '+(r.doi||'未提供'))}</option>`).join('')}</select><button class="assign">关联文献</button>`}<button class="remove-unmatched" type="button">移除</button></div>`).join('');el('unmatched').querySelectorAll('.assign').forEach(button=>button.onclick=()=>guarded(async()=>{const card=button.closest('[data-file]'),sid=card.querySelector('select').value;if(!sid)throw Error('请先选择文献');await request(scoped(projectId,'/assign'),{file_id:card.dataset.file,source_id:sid});await loadRecords();notify('文件已关联，可通过顶部“文献初筛工作台”继续审阅。')}));el('unmatched').querySelectorAll('.remove-unmatched').forEach(button=>button.onclick=()=>guarded(async()=>{const card=button.closest('[data-file]');await request(scoped(projectId,'/unmatched/remove'),{file_id:card.dataset.file});await loadRecords();notify('已从待关联列表移除，PDF原件保留。需要时可重新上传。')}))}
function retainFailedUploads(input,files){
  if(!input)return;
  if(!files.length){input.value='';return}
  if(typeof DataTransfer!=='undefined'){const pending=new DataTransfer();for(const file of files)pending.items.add(file);input.files=pending.files;}
}
function drawUploadResults(results){
  el('uploadResults').innerHTML=results.map(row=>`<div class="upload-result ${row.error?'error':''}"><b>${escapeHtml(row.name)}</b><span>${escapeHtml(row.message)}</span></div>`).join('');
}
async function receiveFiles(files,sid,pid=projectId,input=null){
  if(!files.length)throw Error('请先选择PDF');
  let matched=0,unmatched=0,failed=0;const failures=[],results=[];
  if(input)input.disabled=true;
  el('uploadResults').innerHTML='';
  try{
    for(let i=0;i<files.length;i++){
      const file=files[i];el('uploadProgress').textContent=`正在接收 ${i+1}/${files.length}：${file.name}`;
      try{
        const result=await request(scoped(pid,'/receive'),{name:file.name,content:await fileBase64(file),source_id:sid});
        if(result.status==='rejected'){failed++;failures.push(file);results.push({name:file.name,message:'文件不是有效PDF，请重新下载。',error:true});}
        else if(result.status==='unmatched'){unmatched++;results.push({name:file.name,message:'文件已接收，尚未匹配文献；请在下方关联。'});}
        else if(result.assigned?.length){matched++;const records=result.assigned.map(id=>intakeData.records.find(r=>r.source_id===id)).filter(Boolean);results.push({name:file.name,message:`已匹配原表编号：${records.map(originalNumber).join('、')||'已关联'}。已更新为已有PDF。`});}
        else throw Error('接收结果未返回关联文献，请刷新后核对。');
      }catch(error){failed++;failures.push(file);results.push({name:file.name,message:error.message,error:true});}
      drawUploadResults(results);
    }
    retainFailedUploads(input,failures);
    const summary=`本批 ${files.length} 份：已匹配 ${matched}，已接收待关联 ${unmatched}，失败 ${failed}。`;
    el('uploadProgress').textContent=summary+(failures.length?'选择框仅保留失败文件，可重新提交。':'已接收文件已从选择框移除。');
    if(pid===projectId)await loadRecords();
    notify(summary,failed>0);
  }finally{if(input)input.disabled=false;}
}
function updatePreviewScrollWidth(){
  const rows=el('previewRows'),table=rows.querySelector('table');
  if(!table)return;
  const slider=el('previewScrollTop');
  slider.max=Math.max(0,table.scrollWidth-rows.clientWidth);
  slider.hidden=table.scrollWidth<=rows.clientWidth;
}
function renderListPreview(p){
  const headers=p.headers||[];
  const head=headers.map((h,i)=>`<th scope="col">${escapeHtml(h||'无表头')} <span class="small">(${i+1})</span></th>`).join('');
  const body=p.records.slice(0,15).map(r=>`<tr><th scope="row">${escapeHtml(r.workbook_row)}</th>${headers.map((_,i)=>`<td>${escapeHtml(r.raw_cells?.[i]||'')}</td>`).join('')}<td>${(r.intake_issues||[]).map(x=>escapeHtml(issueLabels[x]||x)).join('；')}</td></tr>`).join('');
  el('previewRows').innerHTML=`<table class="source-preview"><thead><tr><th scope="col">原行</th>${head}<th scope="col">待核事项</th></tr></thead><tbody>${body}</tbody></table><p class="small">预览前15条；确认后导入全部${p.records.length}条。</p>`;
  el('previewRows').scrollLeft=0;
  el('previewScrollTop').value=0;
  updatePreviewScrollWidth();
}
el('previewScrollTop').oninput=()=>{el('previewRows').scrollLeft=Number(el('previewScrollTop').value)};
el('previewRows').onscroll=()=>{el('previewScrollTop').value=el('previewRows').scrollLeft};
window.addEventListener('resize',updatePreviewScrollWidth);
async function previewList(options={}){if(!listPayload){const file=el('listFile').files[0];if(file){if(file.size>15*1024*1024)throw Error('清单最多15MB');listPayload={name:file.name,content:await fileBase64(file)}}else{throw Error('请选择清单文件')}}listPreview=await request(scoped(projectId,'/import-preview'),{...listPayload,...options});const p=listPreview;el('importSummary').textContent=`${p.summary.records}条 · ${p.summary.unique_dois}个唯一DOI · ${p.summary.duplicate_doi_rows}条重复DOI · ${p.summary.pending_records}条需补全或核对`;el('importPreview').hidden=false;el('commitList').disabled=!!p.summary.identity_conflicts;el('columnMapping').innerHTML=p.sheets.length?`<label>工作表<select id="sheet">${p.sheets.map(s=>`<option ${s===p.sheet?'selected':''}>${escapeHtml(s)}</option>`).join('')}</select></label><label>表头行<input id="headerRow" type="number" min="1" max="20" value="${p.header_row}"></label>${Object.entries(labels).map(([k,label])=>`<label>${label}<select data-column="${k}"><option value="">不使用</option>${p.headers.map((h,i)=>`<option value="${i}" ${p.columns[k]===i?'selected':''}>${i+1} · ${escapeHtml(h||'空表头')}</option>`).join('')}</select></label>`).join('')}<button id="remap">更新列对应</button>`:'';renderListPreview(p);if(p.sheets.length){el('sheet').onchange=()=>guarded(()=>previewList({sheet:el('sheet').value}));el('remap').onclick=()=>guarded(()=>previewList({sheet:el('sheet').value,header_row:Number(el('headerRow').value),columns:Object.fromEntries([...el('columnMapping').querySelectorAll('[data-column]')].filter(s=>s.value!=='').map(s=>[s.dataset.column,Number(s.value)]))}))}}
el('projects').onchange=()=>guarded(()=>chooseProject(el('projects').value));
el('renameProject').onclick=()=>{
  const info=projectList.find(p=>p.project_id===projectId);if(!info)return;
  renamingProjectId=projectId;el('renameName').value=info.name;el('renameError').textContent='';el('renameDialog').showModal();el('renameName').focus();el('renameName').select();
};
el('renameCancel').onclick=()=>el('renameDialog').close();
el('renameForm').onsubmit=event=>{event.preventDefault();guarded(async()=>{
  const name=el('renameName').value.trim();if(!name){el('renameError').textContent='请输入项目名称';return}
  try{
    const info=await request(scoped(renamingProjectId,'/rename'),{name});
    projectList=projectList.map(p=>p.project_id===info.project_id?info:p);renderProjectOptions();el('projects').value=projectId;
    if(info.legacy)el('legacyProjectName').textContent=info.name;
    el('renameDialog').close();notify('项目名称已更新。');
  }catch(error){el('renameError').textContent=error.message;}
})};

el('deleteProject').onclick=()=>{
  const info=projectList.find(p=>p.project_id===projectId);
  if(!info||info.legacy)return;
  el('deleteTarget').textContent=projectOptionLabel(info);
  el('deleteConfirmation').value='';
  el('deleteError').textContent='';
  updateDeleteControl();
  el('deleteDialog').showModal();
  el('deleteConfirmation').focus();
};
el('deleteCancel').onclick=()=>el('deleteDialog').close();
el('deleteConfirmation').oninput=updateDeleteControl;
el('deleteExecute').onclick=()=>guarded(async()=>{
  if(el('deleteConfirmation').value!=='删除')throw Error('请输入“删除”后才能删除项目');
  const pid=projectId;
  try{
    await request(scoped(pid,'/delete'),{confirmation:el('deleteConfirmation').value});
  }catch(error){
    const message=error.message==='路径不存在'?'后台尚未加载删除功能。请运行“更新并重启初筛工作台”后刷新页面。':error.message;
    el('deleteError').textContent=message;
    throw Error(message);
  }
  el('deleteDialog').close();
  await loadProjects('legacy');
  notify('项目已删除。');
});
el('create').onclick=()=>guarded(async()=>{const p=await request('/api/projects',{name:el('projectName').value,rules_template:el('template').value});await loadProjects(p.project_id);el('projectName').value='';el('createPanel').open=false;notify('独立项目已创建，可以导入清单。')});
el('previewList').onclick=()=>guarded(()=>previewList());
el('listFile').onchange=()=>{listPayload=null;listPreview=null;el('importPreview').hidden=true};
el('commitList').onclick=()=>guarded(async()=>{if(!listPreview)throw Error('请先预览清单');const r=await request(scoped(projectId,'/import-commit'),{preview_id:listPreview.preview_id});await loadRecords();el('importPreview').hidden=true;notify(`导入完成，项目共${r.records}篇。重复导入会复用已有记录。`)});
el('receiveBulk').onclick=()=>guarded(()=>receiveFiles([...el('bulkFiles').files],undefined,projectId,el('bulkFiles')));
el('scanInbox').onclick=()=>guarded(async()=>{const r=await request(scoped(projectId,'/scan-inbox'),{});await loadRecords();notify(`补件目录扫描完成：${r.processed}份，失败${r.errors.length}份。`)});
el('updateMaterials').onclick=()=>guarded(async()=>{await loadRecords();notify('资料已更新，上方列表和PDF统计已同步。')});
el('downloadStatusFilter').onchange=renderDownloadViews;el('downloadSearch').oninput=renderDownloadViews;
function downloadControls(){el('completeManualBody').disabled=working||downloadRunning;el('downloadStart').disabled=working||downloadRunning;el('downloadRetry').disabled=working||downloadRunning;el('downloadPause').disabled=working||downloadState.status!=='running'}
function downloadProgressText(state){
  const active=state.status==='running',retryMissing=state.retry_missing_only;
  const phases={zotero_starting:'正在打开并连接 Zotero',zotero_local_sync:'正在同步 Zotero 已下载PDF',zotero_batch:'正在通过 Zotero 获取正文',scansci_fallback:'正在通过 ScanSci 获取正文',zotero_results:retryMissing?'正在准备缺失PDF任务':'正在检查已有PDF并整理待下载清单'};
  let text=active?(phases[state.phase]||'正在获取正文'):
    ({pausing:'正在暂停，等待当前请求结束',paused:'已暂停',interrupted:'已中断，可点击续跑',complete:'本轮获取已结束',idle:'尚未开始获取'}[state.status]||'尚未开始获取');
  if(state.phase==='scansci_fallback'&&state.scansci_progress){
    const p=state.scansci_progress;
    text+=` · ${active?'正在补充缺失PDF':'本轮补充缺失PDF'} ${p.done}/${p.total}`;
    let success=p.success,failed=p.failed;
    if(success===undefined||failed===undefined){
      const start=Date.parse(state.started_at);
      if(Number.isFinite(start)){
        const latest=(state.tasks||[]).map(t=>(t.attempts||[]).filter(a=>a.channel==='scansci'&&!['running','paused'].includes(a.status)&&Date.parse(a.finished_at)>=start).slice(-1)[0]).filter(Boolean);
        success=latest.filter(a=>['obtained','obtained_needs_review'].includes(a.status)&&a.downloaded_file).length;
        failed=latest.length-success;
      }
    }
    if(success!==undefined&&failed!==undefined)text+=` · 成功 ${success} · 失败 ${failed}`;
  }else if(state.phase==='zotero_local_sync'&&state.zotero_local_sync?.available){
    const p=state.zotero_local_sync,success=p.received+p.existing;
    text+=` · 已有PDF ${success+p.failed}/${p.total_files} · 成功 ${success} · 失败 ${p.failed}`;
  }else if(state.phase==='zotero_batch'&&state.batch_progress){
    const p=state.batch_progress;
    if(p.phase==='preparing')text+=` · 检索文献信息 ${p.prepared}/${p.total}`;
    else{const phase={zotero_find_files:'Zotero批量查找PDF',plugin_fallback:'Zotero插件补缺',collecting:'同步PDF入库',complete:'Zotero批量完成'}[p.phase]||'Zotero批量获取';text+=` · ${phase} ${p.collected||0}/${p.total}`;if(p.success!==undefined)text+=` · 成功 ${p.success} · 失败 ${p.failed||0}`;}
  }else if(state.phase==='zotero_results'&&state.queue_progress&&(active||retryMissing)){
    text+=` · ${retryMissing?'缺失PDF任务':'整理文献'} ${state.queue_progress.done}/${state.queue_progress.total}`;
  }else if(active){
    const current=(state.tasks||[]).filter(t=>t.status==='running').length;if(current)text+=` · 当前 ${current} 篇`;
  }
  if(retryMissing&&state.run_summary?.missing_identifier)text+=` · ${state.run_summary.missing_identifier} 项缺DOI，补充后可重试`;
  if(state.status==='interrupted'&&state.error)text+=` · ${state.error}`;
  return text;
}
function renderDownloadViews(){
  const state=downloadState,tasks=acquisitionRows(intakeData.records,state.tasks||[]),bySource=Object.fromEntries(intakeData.records.map(r=>[r.source_id,r]));
  const counts=pdfOverview(intakeData.records,tasks,state);
  el('pdfReceivedCount').textContent=counts.received;el('pdfManualCount').textContent=counts.manual;el('pdfUnobtainableCount').textContent=counts.unobtainable;
  el('manualBodyScope').textContent=`当前项目仍缺正文PDF ${counts.manual+counts.unobtainable} 篇；确认人工下载完成后，统一标记为正文无法取得。`;
  el('downloadProgress').textContent=downloadProgressText(state);
  el('downloadProgress').className='download-run-state'+(downloadRunning?' active':'');
  const categories=Object.fromEntries(tasks.map(t=>[t.task_id,taskPdfCategory(t,bySource,state)]));
  const taskCounts={};for(const t of tasks){const c=categories[t.task_id];taskCounts[c]=(taskCounts[c]||0)+1;}
  updateStatusOptions('downloadStatusFilter',taskCounts,tasks.length);
  const selected=el('downloadStatusFilter').value,term=el('downloadSearch').value.trim().toLowerCase();
  const filtered=tasks.filter(t=>(selected==='all'||categories[t.task_id]===selected)&&taskMatchesSearch(t,bySource,term));
  el('downloadTaskCount').textContent=`显示 ${filtered.length} / ${tasks.length} 项`;
  el('downloadTasks').innerHTML=filtered.length?`<table class="compact-downloads"><thead><tr><th scope="col">编号</th><th scope="col">文献标题</th><th scope="col">DOI</th><th scope="col">PDF状态</th><th scope="col">获取途径</th></tr></thead><tbody>${filtered.map(t=>`<tr><td>${escapeHtml(taskOriginalNumbers(t,bySource))}</td><td><span class="download-title" title="${escapeHtml(taskTitle(t,bySource))}">${escapeHtml(taskTitle(t,bySource))}</span></td><td><span class="download-doi" title="${escapeHtml(t.doi||'缺DOI')}">${escapeHtml(t.doi||'缺DOI')}</span></td><td><span class="status ${categories[t.task_id]==='received'?'ready':''}">${pdfStatusLabels[categories[t.task_id]]}</span></td><td><div class="channel-badges">${acquisitionChannelBadge(t,'zotero')}${acquisitionChannelBadge(t,'scansci')}${acquisitionChannelBadge(t,'manual')}</div></td></tr>`).join('')}</tbody></table>`:'<p class="muted">没有符合当前筛选条件的获取任务。</p>';
}
function loadDownloadStatus(){
  if(projectId==='legacy')return Promise.resolve();
  const pid=projectId;if(downloadReading===pid)return downloadPending;downloadReading=pid;
  downloadPending=(async()=>{try{
    const {state,intake:data}=await request(scoped(pid,'/acquisition/status')+'?include_intake=1');
    if(pid!==projectId)return;
    const changed=JSON.stringify(intakeData)!==JSON.stringify(data);
    downloadState=state;intakeData=data;
    if(channelsLoadedFor!==pid){if(Array.isArray(state.channels)){el('channelZotero').checked=state.channels.includes('zotero');el('channelScansci').checked=state.channels.includes('scansci')}channelsLoadedFor=pid;}
    downloadRunning=['running','pausing'].includes(state.status);
    renderDownloadViews();if(changed&&!el('unmatched').contains(document.activeElement))renderUnmatched();downloadControls();
    if(downloadRunning&&!downloadTimer)downloadTimer=setInterval(()=>loadDownloadStatus().catch(e=>notify(e.message,true)),1800);
    if(!downloadRunning&&downloadTimer){clearInterval(downloadTimer);downloadTimer=null;}
  }finally{if(downloadReading===pid)downloadReading=null;}})();return downloadPending;
}
async function startDownload(retry=false){if(!intakeData.records.length)throw Error('请先导入文献清单');const channels=[];if(el('channelZotero').checked)channels.push('zotero');if(el('channelScansci').checked)channels.push('scansci');const started=await request(scoped(projectId,'/acquisition/start'),{channels,retry});await loadDownloadStatus();notify(retry?`本轮仅重试 ${started.tasks} 个缺失PDF任务，已有PDF跳过。`+(started.missing_identifier?`${started.missing_identifier} 项缺DOI，补充后可重试。`:''):'资料获取已启动，准备好的文献可以先进入审核。')}
el('downloadStart').onclick=()=>guarded(()=>startDownload(false));el('downloadRetry').onclick=()=>guarded(()=>startDownload(true));el('downloadPause').onclick=()=>guarded(async()=>{const result=await request(scoped(projectId,'/acquisition/pause'),{});notify(result.message);await loadDownloadStatus()});
el('completeManualBody').onclick=()=>guarded(async()=>{if(el('bulkFiles').files.length)throw Error('请先接收已选择的PDF，再确认人工下载完成');const result=await request(scoped(projectId,'/acquisition/manual-complete'),{});await loadRecords();notify(`正文人工下载已确认完成，当前项目 ${result.marked} 篇仍缺PDF，已标记为正文无法取得。`)});
el('manualList').onclick=()=>guarded(async()=>{
  notify('正在生成Excel清单…');
  const response=await fetch(scoped(projectId,'/acquisition/missing-pdfs.xlsx'));
  if(!response.ok){const error=await response.json();throw Error(error.error||'Excel清单导出失败')}
  const url=URL.createObjectURL(await response.blob());
  const a=document.createElement('a');a.href=url;a.download=projectId+'_缺失PDF清单.xlsx';a.click();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
  notify('已导出缺失PDF清单（.xlsx）。');
});
const bridgeToken=new URLSearchParams(location.hash.slice(1)).get('bridge_token');
if(bridgeToken)history.replaceState(null,'',location.pathname+location.search);
loadProjects(new URLSearchParams(location.search).get('project')||'legacy').then(async()=>{if(bridgeToken){await request('/api/bridge-pair',{token:bridgeToken});notify('Zotero桥接已连接。');}}).catch(error=>notify(error.message,true));
