const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const project=new URLSearchParams(location.search).get('project')||'legacy';
const scoped=path=>project==='legacy'?path:'/api/projects/'+encodeURIComponent(project)+path.slice(4);
const statusNames={
 awaiting_attachment:'附件待取得',
 unobtainable:'附件无法取得',
 obtained_or_none:'附件已取得或无附件',
 body_missing:'无法判断',
};
function processingCategory(record){return record.action.category==='attachment_unknown'?'body_missing':record.action.category}
function classificationEvidence(record){
 const evidence=record.action.evidence;
 return `<section class="classification-evidence" aria-label="分类依据"><h3>分类依据</h3>
 <dl>${evidence.map(({name,basis})=>`<div><dt>${esc(name)}</dt><dd>${esc(basis)}</dd></div>`).join('')}</dl></section>`;
}
const classNames={pending:'待判读',results:'保留 · 实际结果',mixed:'保留 · 结果与方案混合',non_result:'不收录 · 非结果材料',unclear:'待人工确认'};
let rows=[],current=null,timer=null,addingAttachments=false,initialFilter=true,selectionVersion=0;
const wanted=new URLSearchParams(location.search).get('sid');
function message(s,error=false){$('message').textContent=s;$('message').className=error?'error':''}
function link(url,label){try{const u=new URL(url);return u.protocol==='https:'?`<a href="${esc(u.href)}" target="_blank" rel="noopener noreferrer">${esc(label)} ↗</a>`:''}catch{return ''}}
async function api(path,data){const r=await fetch(scoped(path),data===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json','X-Workbench-Token':SUPPLEMENTARY_TOKEN},body:JSON.stringify(data)});const x=await r.json();if(!r.ok)throw Error(x.error||'操作失败');return x}
async function uploadAttachment(sid,item_id,file){
 if(!file.size||file.size>500*1024*1024)throw Error('单个附件最多500MB，文件不能为空');
 const query=new URLSearchParams({source_id:sid,item_id,name:file.name});
 const response=await fetch(scoped('/api/supplementary/upload')+'?'+query,{method:'POST',headers:{'Content-Type':'application/octet-stream','X-Workbench-Token':SUPPLEMENTARY_TOKEN},body:file});
 const result=await response.json();if(!response.ok)throw Error(result.error||'附件上传失败');return result;
}
async function guard(fn){try{await fn()}catch(e){message(e.message,true)}}
function ordered(){const q=$('search').value.toLowerCase().trim(),f=$('filter').value;return rows.filter(r=>[r.number,r.title,r.doi,r.pmid].join(' ').toLowerCase().includes(q)).filter(r=>processingCategory(r)===f).sort((a,b)=>Number(a.number)-Number(b.number))}
function drawList(){
 const subset=ordered();
 $('records').innerHTML=subset.length?subset.map(r=>{
  const title=esc(r.title||'题名待补充');
  const selected=current?.source_id===r.source_id;
  return `<button class="record ${selected?'selected':''}" data-sid="${esc(r.source_id)}" title="${title}">
   <strong>编号 ${esc(r.number)}</strong>
   <span class="record-title">${title}</span>
   <span class="badge">${esc(statusNames[processingCategory(r)])}</span>
   ${(r.summary?.notices||[]).filter(x=>['verified_non_result','content_pending'].includes(x.effective_status)).map(x=>`<span class="badge">${esc(x.status_label)}</span>`).join('')}
  </button>`;
 }).join(''):'<p class="muted">当前筛选下没有文献。</p>';
 $('records').querySelectorAll('button[data-sid]').forEach(b=>b.onclick=()=>guard(()=>select(b.dataset.sid)));
}
function drawCounts(){const counts={awaiting_attachment:0,unobtainable:0,obtained_or_none:0,body_missing:0};for(const r of rows)counts[processingCategory(r)]++;$('counts').innerHTML=Object.entries(statusNames).map(([key,label])=>`<span>${esc(label)} ${counts[key]}</span>`).join('');for(const option of $('filter').options)option.textContent=`${statusNames[option.value]}（${counts[option.value]}）`}
let contentBudgetRenewal=false,contentReviewSnapshot=null,contentSubmitting=false,contentShownJob='';
function updateContentActions(){
 const value=contentReviewSnapshot||{},overview=value.overview||{},job=value.job||{},running=job.status==='running';
 const own=overview.by_source?.[current?.source_id]||{pending:0,confirmation:0};
 const resumable=['paused','interrupted'].includes(job.status)&&['pending','confirmations','selected'].includes(job.scope_mode);
 $('reviewContent').textContent=resumable?(contentBudgetRenewal?'继续本次（新批≤5元）':'继续本次任务'):`判读未处理附件（${overview.pending||0}份）`;
 $('reviewContent').disabled=running||contentSubmitting||(!resumable&&!overview.pending);
 $('reviewContentOne').textContent=current?`判读当前篇：编号${current.record.number}（${own.pending}份）`:'判读当前篇（先选择文献）';
 $('reviewContentOne').disabled=running||contentSubmitting||!current||!own.pending;
 $('reviewContentUnclear').textContent=`重判待确认附件（${overview.confirmation||0}份）`;
 $('reviewContentUnclear').disabled=running||contentSubmitting||!overview.confirmation;
 $('reviewContentOneUnclear').textContent=current?`重判编号${current.record.number}待确认附件（${own.confirmation}份）`:'重判当前篇待确认附件（先选择文献）';
 $('reviewContentOneUnclear').disabled=running||contentSubmitting||!current||!own.confirmation;
 $('prepareContent').disabled=running||contentSubmitting;$('pauseContent').disabled=!running;

}
function contentReasonLabel(row){
 if(row.state==='queued')return '尚未开始';
 if(row.state==='processing')return '正在判读';
 if(row.state==='unclear'&&/文字覆盖不完整|文字覆盖不足|complete_text[^\n]{0,12}false/.test(row.reason))return '文字覆盖不完整';
 if(row.state==='unclear'&&/引文|引用|定位/.test(row.reason))return '引文或证据需确认';
 return '查看依据';
}
function drawContentReview(value={}){
 contentReviewSnapshot=value;
 const job=value.job||{status:'idle'},overview=value.overview||{},running=job.status==='running';
 $('contentInventoryTotal').textContent=`${overview.articles||0} 篇文献 · ${overview.files||0} 份文件`;
 const totals=[['pending','未判读'],['done','已完成'],['confirmation','待确认']];
 $('contentPlan').innerHTML=totals.map(([key,label])=>`<div class="review-total ${key}"><span>${label}</span><strong>${overview[key]||0}<small>份</small></strong></div>`).join('');
 contentBudgetRenewal=job.budget_renewal_required===true;
 updateContentActions();
 $('contentTask').hidden=job.status==='idle'||!job.id;
 if($('contentTask').hidden)return running;
 $('contentTaskTitle').textContent=job.status==='complete'?'上次任务':'本次任务';
 const offline=job.execution==='offline';
 $('contentTaskState').textContent={running:offline?'正在离线校验':'正在判读',complete:'已完成',paused:'已暂停',interrupted:'已中断'}[job.status]||job.status;
 const scope=job.scope||{},files=job.files||[];
 $('contentTaskScope').textContent=`${scope.label||'所选附件'} · ${scope.articles||0} 篇文献、${job.total||0} 份附件`;
 $('contentJob').hidden=!running&&!['paused','interrupted'].includes(job.status);
 const nextFile=files[job.completed||0];
 const currentText=running?`正在处理：编号 ${job.current_number||'—'} · ${job.current_file||'正在准备文件'}${job.current_title?'｜'+job.current_title:''}`:
  `暂停位置：编号 ${nextFile?.number||job.current_number||'—'} · ${nextFile?.name||job.current_file||'等待继续'}`;
 if($('contentJob').textContent!==currentText)$('contentJob').textContent=currentText;
 const parts=String(job.current_part||'').split('/'),partTotal=job.current_part_total||Number(parts[1])||0,partDone=job.current_part_completed??(Number(parts[0])||0);
 $('contentProgressText').textContent=`文件进度 ${job.completed||0}/${job.total||0}${running?(partTotal?` · 当前文件分段 ${partDone}/${partTotal}`:' · 正在读取文件'):''}`;
 $('contentFileProgress').max=Math.max(1,job.total||0);$('contentFileProgress').value=job.completed||0;
 $('contentCost').textContent=offline?'离线校验 · 新增API费用 ¥0':`本批费用 ¥${((job.budget_cost_micro_cny??job.cost_micro_cny??0)/1e6).toFixed(6)} / ${((job.budget_micro_cny||5000000)/1e6).toFixed(2)}`;
 $('contentResults').textContent=`保留 ${job.kept||0} 份 · 不收录 ${job.excluded||0} 份 · 待确认 ${job.manual||0} 份${job.deferred?.length?' · 跳过 '+job.deferred.length+' 份':''}`;
 $('contentTaskError').hidden=!job.error;$('contentTaskError').textContent=job.error||'';
 $('contentFilesSummary').textContent=`本次文件清单（${files.length}份）`;
 $('contentScopeNumbers').textContent=scope.numbers?.length>1?'文献编号：'+scope.numbers.join('、'):'';
 const html=files.map(row=>{
  const label={queued:'等待处理',processing:'正在判读',results:'保留',mixed:'保留',non_result:'不收录',unclear:'待确认',paused:'已暂停',deferred:'已跳过'}[row.state]||row.state;
  const note=contentReasonLabel(row),details=row.reason&&!['queued','processing'].includes(row.state)?`<details data-review-reason="${esc(row.sha256)}"><summary>${esc(note)}</summary><p>${esc(row.reason)}</p></details>`:esc(note);
  return `<tr class="review-file-${esc(row.state)}"><td title="${esc(row.title)}">编号 ${esc(row.number)}</td><td class="review-file-name">${esc(row.name)}</td><td><span class="review-file-status">${esc(label)}</span></td><td>${details}</td><td><button type="button" data-review-locate="${esc(row.source_id)}" data-review-sha="${esc(row.sha256)}">定位</button></td></tr>`;
 }).join('');
 if($('contentFiles').innerHTML!==html){
  const expanded=new Set([...$('contentFiles').querySelectorAll('details[open]')].map(el=>el.dataset.reviewReason));
  $('contentFiles').innerHTML=html;
  for(const el of $('contentFiles').querySelectorAll('details'))el.open=expanded.has(el.dataset.reviewReason);
  for(const button of $('contentFiles').querySelectorAll('[data-review-locate]'))button.onclick=()=>guard(()=>locateReviewFile(button.dataset.reviewLocate,button.dataset.reviewSha));
 }
 if(contentShownJob!==job.id){$('contentFilesDetails').open=files.length<=8;contentShownJob=job.id;}
 $('contentCallDetails').textContent=offline?'使用已保存的API响应与本机原文件重新核验，新增API调用0次。':`API累计 ${job.api_calls||0} 次 · 本批 ${job.budget_api_calls??job.api_calls??0} 次 · 缓存复用 ${job.cache_hits||0} 次${partTotal?' · 最近文件共 '+partTotal+' 段':''}`;
 return running;
}
async function startContentReview(mode='pending',sourceIds=null,resume=false){
 if(contentSubmitting)return;contentSubmitting=true;updateContentActions();
 try{
  const job=contentReviewSnapshot?.job||{},body={authorize:true,budget_cny:'5',mode:resume?(job.scope_mode||'pending'):mode};
  if(sourceIds)body.source_ids=sourceIds;
  if(resume)body.renew_budget=contentBudgetRenewal;
  const result=await api('/api/supplementary/content/start',body);
  message(result.status==='nothing_to_do'?'所选范围没有需要处理的附件，未调用API。':`已${result.resumed?'继续':'启动'}本次任务，共 ${result.total} 份文件；每批上限5元。`);
  await load();
 }finally{contentSubmitting=false;updateContentActions();}
}
async function locateReviewFile(sid,hash){
 const record=rows.find(r=>r.source_id===sid);if(record){$('filter').value=processingCategory(record);$('search').value='';}
 await select(sid);
 const item=$('detail').querySelector(`[data-file-sha="${CSS.escape(hash)}"]`);
 if(item){item.classList.add('review-located');item.tabIndex=-1;item.focus({preventScroll:true});window.scrollTo({top:window.scrollY+item.getBoundingClientRect().top-80,behavior:'auto'});}
}
function drawJob(job,background=false,contentRunning=false,completion=null){
 const record=rows.find(r=>r.source_id===job.current_source_id);
 $('job').textContent=job.status==='running'?`正在核查 ${job.completed}/${job.total}${record?' · 当前原表编号 '+record.number:''}`:job.status==='idle'?'尚未启动':`本批${{complete:'完成',paused:'已暂停，可续跑',interrupted:'中断，可继续剩余文献'}[job.status]||job.status} · ${job.completed}/${job.total}`;
 if(job.mode==='scansci_si')$('job').textContent=`${job.status==='running'?'ScanSci正在补抓附件':'ScanSci附件补抓'+({complete:'完成',paused:'已暂停',interrupted:'已中断'}[job.status]||'')} ${job.completed}/${job.total} · 成功 ${job.success||0} · 未取得 ${job.failed||0} · 新增文件 ${job.files_received||0}${record?' · 原表编号 '+record.number:''}`;
 if(job.mode==='scansci_si'&&(job.waiting_user||[]).length)$('job').textContent+=` · 等待人工验证 ${job.waiting_user.length} 篇`;
 if(job.status==='running'&&job.si_phase==='verification_wait')$('job').textContent+=' · 检测到验证，请在ScanSci浏览器中完成；页面将保留';
 $('scanAll').textContent=job.mode!=='scansci_si'&&['paused','interrupted'].includes(job.status)?'继续核查剩余文献':'自动核查与判读';
 $('scanSi').textContent=job.mode==='scansci_si'&&['paused','interrupted'].includes(job.status)?'继续ScanSci补抓附件':'ScanSci补抓缺失附件';
 $('scanSi').disabled=$('scanSiOne').disabled=job.status==='running'||contentRunning;
 $('scanAll').disabled=$('scanOne').disabled=job.status==='running'||contentRunning;$('pause').disabled=job.status!=='running';
 if(completion&&job.status!=='running'&&!background&&!contentRunning&&Date.parse(completion.at)>=Date.parse(job.updated_at||job.started_at||'1970-01-01T00:00:00Z')){const unavailable=rows.filter(r=>processingCategory(r)==='unobtainable').length,unknown=rows.filter(r=>processingCategory(r)==='body_missing').length;$('job').textContent=`人工下载已完成 · 附件无法取得 ${unavailable} 篇 · 无法判断 ${unknown} 篇`;}
 $('completeManualSupplements').disabled=job.status==='running'||background||contentRunning;
 if(background)$('job').textContent+=' · 附件正在后台判读，可继续补件';
 if((job.status==='running'||background||contentRunning)&&!timer)timer=setInterval(()=>load().catch(e=>message(e.message,true)),2500);
 if(job.status!=='running'&&!background&&!contentRunning&&timer){clearInterval(timer);timer=null}
}
async function load(){const x=await api('/api/supplementary');rows=x.records;if(initialFilter){$('filter').value=Object.keys(statusNames).find(c=>rows.some(r=>processingCategory(r)===c))||'awaiting_attachment';initialFilter=false;}drawCounts();drawJob(x.job,x.background_classifying,drawContentReview(x.content_review),x.manual_download_completion);drawList();if(current&&x.job.status!=='running'&&!addingAttachments&&!$('detail').contains(document.activeElement)){const found=rows.find(r=>r.source_id===current.source_id);if(found)await select(found.source_id,false)}}
async function select(sid,redraw=true){const version=++selectionVersion;const result=await api('/api/supplementary?sid='+encodeURIComponent(sid));if(version!==selectionVersion)return;current=result;if(redraw)drawList();drawDetail();updateContentActions();history.replaceState(null,'','/supplements?'+new URLSearchParams({project,sid}))}
async function addSupplementaryFiles(files){
 if(!files.length||addingAttachments||!current)return;
 const sid=current.source_id;
 addingAttachments=true;$('addItem').disabled=true;
 let added=0;const failures=[];
 try{
  for(let i=0;i<files.length;i++){
   const file=files[i];message(`正在添加附件 ${i+1}/${files.length}：${file.name}`);
   try{
    if(!file.size||file.size>500*1024*1024)throw Error('单个附件最多500MB，文件不能为空');
    const updated=await api('/api/supplementary/add',{source_id:sid,name:file.name});
    const item=updated.items.find(x=>x.item_id===updated.requested_item_id||x.name.toLowerCase()===file.name.toLowerCase());
    if(!item)throw Error('未找到新添加的附件项');
    await uploadAttachment(sid,item.item_id,file);
    added++;
   }catch(error){failures.push(file.name+'：'+error.message);}
  }
  await load();
  message(`已处理 ${added} 份上传。新附件可在待判读列表查看。`+(failures.length?'未成功：'+failures.join('；'):''),failures.length>0);
 }finally{addingAttachments=false;if($('addItem'))$('addItem').disabled=false;if(current?.source_id===sid)await select(sid,false);}
}
function attachmentList(items){
 if(!items.length)return '';
 const entries=items.map(item=>{
  const name=item.original_name||item.name||item.label||'附件';
  const status=item.status_label||'待核';
  const classification=item.effective_status==='result'?classNames[item.classification]:'';
  const source=item.sources?.length?'来源 '+item.sources.join('、'):'';
  const summary=[status,classification,source].filter(Boolean).join(' · ');
  const reason=item.obtainability_review?.reason||item.download_error||item.classification_evidence;
  const proof=item.verified_non_result?item.non_result_resolution?.proof:null;
  const basis=reason||proof?`<details><summary>${proof?'原获取记录与证据':'查看依据'}</summary>${reason?`<p>${esc(reason)}</p>`:''}${proof?link(proof.publisher_url,'出版社原始 XML'):''}</details>`:'';
  return `<li data-file-sha="${esc(item.sha256||'')}"><strong>${esc(name)}</strong><span>${esc(summary)}</span>${basis}<div class="attachment-controls" data-item="${esc(item.item_id)}"><button data-replace>替换文件</button><input type="file" data-file hidden><button data-remove>移除</button>${!item.available&&!item.verified_non_result?`<button data-obtainability="${item.download_status==='unobtainable'?'missing':'unobtainable'}">${item.download_status==='unobtainable'?'恢复待补':'标记无法取得'}</button>`:''}<details><summary>改关联文献</summary><select data-target><option value="">请选择原表编号</option>${rows.filter(x=>x.source_id!==current.source_id).map(x=>`<option value="${esc(x.source_id)}">编号 ${esc(x.number)} · ${esc(x.title)}</option>`).join('')}</select><button data-move>确认关联</button></details></div></li>`;
 }).join('');
 return `<h3>逐份附件</h3><ul class="attachment-list" role="list">${entries}</ul>`;
}
function drawDetail(){const r=current;if(!r)return;const links=r.links;
 $('detail').innerHTML=`<h2>编号 ${esc(r.record.number)} · ${esc(statusNames[processingCategory(r)])}</h2><p><b>${esc(r.record.title)}</b></p><p class="small">DOI ${esc(r.record.doi||'未提供')} · PMID ${esc(r.record.pmid||'未提供')}</p><div class="links">${link(links.publisher,'原始发表页 / 出版社')}${link(links.pubmed,'PubMed')}${link(links.pmc,'PMC文章页')}${link(links.title_search,'按题名查找')}</div>
 ${classificationEvidence(r)}
 ${r.si_verification?`<div class="notice">ScanSci检测到${r.si_verification.kind==='access_required'?'访问限制':'人机验证'}，本次未作为普通下载失败处理。请切换到ScanSci打开的浏览器完成验证，再点击下方按钮；请勿关闭该浏览器。<p><button id="retrySi">验证后重试本篇附件</button></p></div>`:''}
 ${attachmentList(r.items)}
 <div class="attachment-add"><button id="addItem" type="button">添加附件项</button><input id="newAttachmentFiles" type="file" accept=".pdf,.doc,.docx,.xls,.xlsx,.ppt,.pptx,.txt,.csv,.rtf,.zip,.png,.jpg,.jpeg,.tif,.tiff" multiple hidden></div>`;

 if(links.publisher_actual&&links.publisher_actual!==links.publisher)$('detail').querySelector('.links')?.insertAdjacentHTML('beforeend',link(links.publisher_actual,'实际出版社网页'));
 for(const source of r.sources.filter(x=>x.name==='出版社补充材料页'&&x.url))$('detail').querySelector('.links')?.insertAdjacentHTML('beforeend',link(source.url,'补充材料页面'));
 $('addItem').onclick=()=>$('newAttachmentFiles').click();
 $('newAttachmentFiles').onchange=event=>guard(()=>addSupplementaryFiles([...event.target.files]));
 if($('retrySi'))$('retrySi').onclick=()=>guard(async()=>{await api('/api/supplementary/start',{mode:'scansci_si',source_ids:[r.source_id]});message('正在复用ScanSci会话重试本篇附件。');await load()});
 for(const controls of $('detail').querySelectorAll('[data-item]')){
  const sid=r.source_id,item_id=controls.dataset.item,fileInput=controls.querySelector('[data-file]');
  controls.querySelector('[data-replace]').onclick=()=>fileInput.click();
  fileInput.onchange=()=>guard(async()=>{const file=fileInput.files[0];if(!file)return;await uploadAttachment(sid,item_id,file);if(current?.source_id===sid)await select(sid,false);await load();message('已处理上传。新文件可在待判读列表查看。')});
  async function adjust(action){const target_source_id=controls.querySelector('[data-target]').value;if(action==='move'&&!target_source_id)throw Error('请选择目标文献');await api('/api/supplementary/adjust',{source_id:sid,item_id,action,target_source_id});if(current?.source_id===sid)await select(sid,false);await load();message(action==='remove'?'已移除附件关联，原文件保留。':'已调整到目标文献。')}
  const availability=controls.querySelector('[data-obtainability]');
  if(availability)availability.onclick=()=>guard(async()=>{await api('/api/supplementary/obtainability',{source_id:sid,item_id,status:availability.dataset.obtainability});if(current?.source_id===sid)await select(sid,false);await load();message(availability.dataset.obtainability==='unobtainable'?'已登记附件无法取得，保留缺件记录。':'已恢复为待补附件。')});
  controls.querySelector('[data-remove]').onclick=()=>guard(()=>adjust('remove'));
  controls.querySelector('[data-move]').onclick=()=>guard(()=>adjust('move'));
 }

}
$('search').oninput=drawList;$('filter').onchange=drawList;
$('prepareContent').onclick=()=>guard(async()=>{const button=$('prepareContent');button.disabled=true;message('正在刷新本机附件统计…');try{await api('/api/supplementary/content/prepare',{});await load();message('统计已更新，本次任务范围保持不变，未调用API。')}finally{updateContentActions()}});
$('reviewContent').onclick=()=>guard(()=>startContentReview('pending',null,['paused','interrupted'].includes(contentReviewSnapshot?.job?.status)&&['pending','confirmations','selected'].includes(contentReviewSnapshot?.job?.scope_mode)));
$('reviewContentOne').onclick=()=>guard(async()=>{if(!current)throw Error('请先选择文献');await startContentReview('pending',[current.source_id])});
$('reviewContentUnclear').onclick=()=>guard(()=>startContentReview('confirmations'));
$('reviewContentOneUnclear').onclick=()=>guard(async()=>{if(!current)throw Error('请先选择文献');await startContentReview('confirmations',[current.source_id])});
$('pauseContent').onclick=()=>guard(async()=>{await api('/api/supplementary/content/pause',{});message('将在当前附件判读结束后暂停。');await load()});
$('completeManualSupplements').onclick=()=>guard(async()=>{const button=$('completeManualSupplements');button.disabled=true;try{const result=await api('/api/supplementary/manual-complete',{});await load();if(current){$('filter').value=processingCategory(current);drawList();}message(`人工下载已完成：本次新增 ${result.newly_marked??result.marked} 篇无法取得，已有 ${result.already_marked||0} 篇保持无法取得。`)}finally{button.disabled=false}});
$('scanAll').onclick=()=>guard(async()=>{const x=await api('/api/supplementary/start',{});message(x.resumed?`已继续核查，保留前 ${x.completed} 篇结果，剩余 ${x.total-x.completed} 篇。`:`已开始核查 ${x.total} 篇已有正文的文献。`);await load()});
$('scanSi').onclick=()=>guard(async()=>{const x=await api('/api/supplementary/start',{mode:'scansci_si'});message(`已${x.resumed?'继续':'启动'}ScanSci附件专用补抓，共 ${x.total} 篇，仅抓补充材料，不重新下载正文；缺DOI文献需人工补件。`);await load()});
$('scanOne').onclick=()=>guard(async()=>{if(!current)throw Error('请先选择文献');await api('/api/supplementary/start',{source_ids:[current.source_id]});message('已开始重新核查当前篇。');await load()});
$('scanSiOne').onclick=()=>guard(async()=>{if(!current)throw Error('请先选择文献');if(!current.record.doi)throw Error('当前文献缺少DOI，请先补充DOI');const sid=current.source_id,number=current.record.number;await api('/api/supplementary/start',{mode:'scansci_si',source_ids:[sid]});message(`已启动ScanSci重新抓取原表编号 ${number} 的附件和补充材料，仅处理本篇，不下载正文；已有文件保留并去重。`);await load()});
$('pause').onclick=()=>guard(async()=>{await api('/api/supplementary/pause',{});message('将在当前篇核查结束后暂停。')});
load().then(()=>{const target=rows.find(r=>r.source_id===wanted);if(target){$('filter').value=processingCategory(target);return select(wanted)}const first=ordered()[0];if(first)return select(first.source_id)}).catch(e=>message(e.message,true));
