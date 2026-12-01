// A separate viewer: opening, paging and zooming never redraw the preparation form.
let filePrepareSequence=0, filePreview=null, filePreviewSequence=0, filePreviewBlob=null, filePreviewAbort=null;
document.head.insertAdjacentHTML('beforeend',`<style>
.imported-file{border-bottom:1px solid #dce3ea;padding:12px 0}
#fileViewer{position:fixed;left:12px;top:12px;bottom:12px;width:min(47vw,850px);z-index:6;background:#fff;border:1px solid #9ab4bf;border-radius:12px;box-shadow:0 10px 45px #12334a44;display:flex;flex-direction:column;overflow:hidden}
.file-viewer-head{padding:14px 16px;border-bottom:1px solid #dce3ea;background:#f4fafa}.file-viewer-head h2{margin:0;font-size:17px}.file-viewer-head .path{margin-bottom:0;max-height:52px;overflow:auto}.file-viewer-toolbar{padding:10px 14px;display:flex;align-items:center;gap:8px;flex-wrap:wrap;border-bottom:1px solid #dce3ea}.file-viewer-toolbar input{width:65px;padding:6px}.file-viewer-toolbar select{padding:6px}.file-viewer-toolbar label{display:flex;gap:6px;align-items:center;margin:0;font-size:13px}.file-viewer-toolbar button{padding:6px 10px;font-size:13px}
.file-preview-open:not(.file-preview-docked) main{margin-left:calc(min(47vw,850px) + 24px);margin-right:0;max-width:none;padding:24px 20px}
.file-preview-open #prepareView>.panel:first-child{display:none}
body.file-preview-docked > main{max-width:none}
.file-preview-docked #prepareView{grid-template-columns:minmax(0,min(47vw,850px)) minmax(0,1fr)}
.file-preview-docked #prepareView>.panel:nth-child(2){grid-area:1 / 2}
#filePreviewSlot{grid-area:1 / 1;position:relative;align-self:stretch;min-width:0;margin-bottom:20px}
#filePreviewSlot #fileViewer{position:absolute;inset:0;width:auto;z-index:auto}
#filePreviewViewport{flex:1;min-height:0;overflow:auto;background:#dfe5ea;padding:12px}#filePreviewImage{display:block;width:100%;max-width:none;height:auto;background:#fff;margin:0 auto}#filePreviewStatus{padding:10px 14px;margin:0;border-bottom:1px solid #dce3ea;font-size:13px;color:#506b80}#fileViewer .viewer-foot{padding:9px 14px;margin:0;font-size:12px;color:#597185}
@media(max-width:900px){#fileViewer{right:12px;width:auto}.file-preview-open:not(.file-preview-docked) main{margin-left:0;padding:14px}}
</style>`);
document.body.insertAdjacentHTML('beforeend',`<aside id="fileViewer" class="hidden" aria-label="文件预览"><div class="file-viewer-head"><div class="topline"><h2 id="filePreviewTitle">文件预览</h2><button type="button" id="closeFilePreview">关闭预览</button></div><p class="path" id="filePreviewPath"></p><label id="filePreviewRecordNav" class="hidden">切换文献 <select id="filePreviewRecord" aria-label="预览中切换文献"></select></label><label id="filePreviewFileNav" class="hidden">切换文件 <select id="filePreviewFile" aria-label="预览中切换文件"></select></label></div><div class="file-viewer-toolbar" id="filePreviewPaging"><button type="button" id="filePreviewFirst">首页</button><button type="button" id="filePreviewPrev">上一页</button><label>页码<input type="number" min="1" id="filePreviewPage" aria-label="预览页码" value="1"></label><span id="filePreviewPages"></span><button type="button" id="filePreviewGo">跳转</button><button type="button" id="filePreviewNext">下一页</button><button type="button" id="filePreviewLast">尾页</button><label>缩放<select id="filePreviewZoom" aria-label="预览缩放"><option value="0.75">75%</option><option value="1" selected>100%</option><option value="1.25">125%</option><option value="1.5">150%</option><option value="2">200%</option></select></label></div><p id="filePreviewStatus" role="status"></p><div id="filePreviewViewport"><img id="filePreviewImage" class="hidden" alt="文件页面预览"></div><div class="file-viewer-toolbar"><button type="button" id="filePreviewOpen">使用本机程序打开</button><button type="button" id="filePreviewFolder">打开所在文件夹</button></div><p class="viewer-foot">仅查看本地文件，不调用模型。关闭预览后可继续核对，未保存的填写内容保留。</p></aside>`);
const previewGrid=$('prepareView');
previewGrid.insertAdjacentHTML('beforeend','<div id="filePreviewSlot" class="hidden"></div>');
const previewDesktop=matchMedia('(min-width:901px)');
function placeFilePreview(){
  const viewer=$('fileViewer'),slot=$('filePreviewSlot');
  const docked=!!filePreview && previewDesktop.matches && !previewGrid.classList.contains('hidden');
  const parent=docked?slot:document.body;
  if(viewer.parentElement!==parent)parent.appendChild(viewer);
  slot.classList.toggle('hidden',!docked);
  document.body.classList.toggle('file-preview-docked',docked);
}
new MutationObserver(placeFilePreview).observe(previewGrid,{attributes:true,attributeFilter:['class']});
previewDesktop.addEventListener('change',placeFilePreview);
function closeFilePreview(){filePrepareSequence++;document.body.classList.remove('file-preview-open');filePreviewSequence++;filePreviewAbort?.abort();filePreviewAbort=null;filePreview=null;$('fileViewer').classList.add('hidden');$('filePreviewImage').removeAttribute('src');if(filePreviewBlob)URL.revokeObjectURL(filePreviewBlob);filePreviewBlob=null;placeFilePreview()}
async function showFilePreview(info){closeFilePreview();document.body.classList.add('file-preview-open');filePreview={...info,page:1,zoom:1};placeFilePreview();updatePreviewFileChoices();$('filePreviewRecordNav').classList.toggle('hidden',rows.length<2);$('filePreviewRecord').innerHTML=rows.map(r=>`<option value="${esc(r.source_id)}">编号 ${esc(r.number)} · PMID ${esc(r.pmid||'缺失')}</option>`).join('');$('filePreviewRecord').value=active;$('fileViewer').classList.remove('hidden');$('filePreviewTitle').textContent=info.name;$('filePreviewPath').textContent=info.path;$('filePreviewPage').value=1;$('filePreviewPage').max=info.pages;$('filePreviewPages').textContent=`/ ${info.pages} 页`;$('filePreviewZoom').value='1';$('filePreviewPaging').classList.toggle('hidden',info.kind==='external');if(info.kind==='external'){$('filePreviewImage').classList.add('hidden');$('filePreviewStatus').textContent=info.preview_error||'此格式请点击下方“使用本机程序打开”，或打开所在文件夹查看。';return}await loadFilePreviewPage()}
async function loadFilePreviewPage(){if(!filePreview)return;const seq=++filePreviewSequence,info=filePreview;filePreviewAbort?.abort();filePreviewAbort=new AbortController();$('filePreviewStatus').textContent=`正在载入第 ${info.page} 页…`;$('filePreviewFirst').disabled=$('filePreviewPrev').disabled=info.page<=1;$('filePreviewLast').disabled=$('filePreviewNext').disabled=info.page>=info.pages;$('filePreviewPage').value=info.page;$('filePreviewImage').classList.add('hidden');try{const q=new URLSearchParams({file_id:info.file_id,page:String(info.page),zoom:String(info.zoom)});const response=await fetch(typeof projectApiUrl==='function'?projectApiUrl('/api/files/page?'+q):'/api/files/page?'+q,{signal:filePreviewAbort.signal});if(!response.ok){const x=await response.json();throw Error(x.error||'页面预览失败')}const blob=await response.blob();if(seq!==filePreviewSequence)return;const url=URL.createObjectURL(blob);if(filePreviewBlob)URL.revokeObjectURL(filePreviewBlob);filePreviewBlob=url;const img=$('filePreviewImage');img.onload=()=>{if(seq!==filePreviewSequence)return;img.classList.remove('hidden');$('filePreviewStatus').textContent=`第 ${info.page} / ${info.pages} 页 · 缩放 ${Math.round(info.zoom*100)}%`;$('filePreviewViewport').scrollTop=0};img.onerror=()=>{if(seq===filePreviewSequence)$('filePreviewStatus').textContent='图像显示失败，请尝试使用本机程序打开'};img.alt=`${info.name} · 第 ${info.page} 页`;img.style.width=(info.zoom*100)+'%';img.src=url}catch(e){if(e.name!=='AbortError'&&seq===filePreviewSequence)$('filePreviewStatus').textContent=e.message}}
async function openPreviewTarget(target){if(!filePreview)return;await api('/api/files/open',{file_id:filePreview.file_id,target});say(target==='folder'?'已请求打开所在文件夹。':'已请求使用本机程序打开文件。')}
function previewFileChoices(){
  const record=rows.find(r=>r.source_id===active);
  const seen=new Set();
  return [...files,...(record?.materials.imported_attachments||[])].filter(f=>{if(!f.path||seen.has(f.path))return false;seen.add(f.path);return true});
}
function updatePreviewFileChoices(){
  if(!filePreview)return;
  const choices=previewFileChoices(),roles={body:'正文',attachment:'附件',candidate:'候选文件'};
  // Keep the current preview identifiable while an unsaved removal is pending.
  if(!choices.some(f=>f.path===filePreview.path))choices.unshift({path:filePreview.path,original_name:filePreview.name,label:'当前预览'});
  $('filePreviewFile').innerHTML=choices.map(f=>`<option value="${esc(f.path)}">${esc(roles[f.role]||f.label||'已导入附件')} · ${esc(f.original_name||f.path.split(/[\\/]/).pop())}</option>`).join('');
  $('filePreviewFile').value=filePreview.path;
  $('filePreviewFileNav').classList.toggle('hidden',choices.length<2);
}
function preferredPreviewFile(record){const registered=record.materials.files||[],all=[...registered,...(record.materials.imported_attachments||[])];return registered.find(f=>f.role==='body')||all.find(f=>/\.(pdf|png|jpe?g|tiff?|gif|bmp|webp)$/i.test(f.path))||all[0]}
async function requestFilePreview(sid,path){closeFilePreview();const sequence=++filePrepareSequence;try{const info=await api('/api/files/prepare',{source_id:sid,path});if(sequence!==filePrepareSequence||sid!==active)return;await showFilePreview(info)}catch(e){if(sequence===filePrepareSequence&&sid===active)say(e.message,true)}}
function autoPreviewRecord(record){const selected=preferredPreviewFile(record);if(selected)return requestFilePreview(record.source_id,selected.path);closeFilePreview();return Promise.resolve()}
$('filePreviewRecord').onchange=()=>edit($('filePreviewRecord').value);
$('filePreviewFile').onchange=()=>requestFilePreview(active,$('filePreviewFile').value);
$('closeFilePreview').onclick=closeFilePreview;
$('filePreviewFirst').onclick=()=>{if(filePreview?.page>1){filePreview.page=1;guard(loadFilePreviewPage)}};
$('filePreviewPrev').onclick=()=>{if(filePreview?.page>1){filePreview.page--;guard(loadFilePreviewPage)}};
$('filePreviewNext').onclick=()=>{if(filePreview&&filePreview.page<filePreview.pages){filePreview.page++;guard(loadFilePreviewPage)}};
$('filePreviewLast').onclick=()=>{if(filePreview&&filePreview.page<filePreview.pages){filePreview.page=filePreview.pages;guard(loadFilePreviewPage)}};
function jumpFilePreview(){if(!filePreview)return;const page=Number($('filePreviewPage').value);if(!Number.isInteger(page)||page<1||page>filePreview.pages){$('filePreviewStatus').textContent=`请输入 1 至 ${filePreview.pages} 的页码`;return}filePreview.page=page;return loadFilePreviewPage()}
$('filePreviewGo').onclick=()=>guard(jumpFilePreview);$('filePreviewPage').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();guard(jumpFilePreview)}};
$('filePreviewZoom').onchange=()=>{if(filePreview){filePreview.zoom=Number($('filePreviewZoom').value);guard(loadFilePreviewPage)}};
$('filePreviewOpen').onclick=()=>guard(()=>openPreviewTarget('file'));$('filePreviewFolder').onclick=()=>guard(()=>openPreviewTarget('folder'));
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&filePreview)closeFilePreview()});

// Publication navigation is read-only and does not redraw or submit the preparation form.
function prepPublicationLinkData(record){
  const rawDoi=String(record.doi??'').trim();
  const normalized=rawDoi.replace(/^https?:\/\/(?:dx\.)?doi\.org\//i,'').replace(/^doi\s*:\s*/i,'').trim();
  const doi=/^10\.\d{4,9}\/[^\s<>]+$/i.test(normalized)?normalized:'';
  const pmid=String(record.pmid??'').trim(),title=String(record.title??'').trim(),links=[];
  if(doi)links.push({kind:'publisher',label:'原始发表页 / 出版社',url:'https://doi.org/'+doi.split('/').map(encodeURIComponent).join('/')});
  if(/^[1-9]\d*$/.test(pmid))links.push({kind:'pubmed',label:'PubMed 文献页',url:'https://pubmed.ncbi.nlm.nih.gov/'+pmid+'/'});
  if(!links.length&&title)links.push({kind:'title_search',label:'按题名查找文献',url:'https://pubmed.ncbi.nlm.nih.gov/?term='+encodeURIComponent(title)});
  links.push({kind:'supplementary',label:'核查本篇补充材料',url:'/supplements?'+new URLSearchParams({project:activeProjectId,sid:record.source_id})});
  return {rawDoi,doi,links};
}
function mountPrepPublicationLinks(){
  const paper=document.querySelector('#editor .prep-paper'),record=rows.find(r=>r.source_id===active);
  if(!paper||!record||paper.querySelector('.prep-publication-links'))return;
  const info=prepPublicationLinkData(record),panel=document.createElement('div');
  panel.className='prep-publication-links';panel.setAttribute('aria-label','文献在线入口');
  const doiLink=info.links.find(x=>x.kind==='publisher');
  const doiText=doiLink?`<a href="${esc(doiLink.url)}" target="_blank" rel="noopener noreferrer">${esc(info.doi)}</a>`:info.rawDoi?`${esc(info.rawDoi)} <span class="prep-link-hint">（原表值）</span>`:'<span class="prep-link-hint">原表未登记</span>';
  panel.innerHTML=`<p class="prep-doi-line"><span>DOI</span> ${doiText}</p>${info.links.length?`<nav class="prep-publication-actions" aria-label="原始发表与索引页面">${info.links.map(item=>`<a class="prep-publication-link" data-kind="${item.kind}" href="${esc(item.url)}" target="_blank" rel="noopener noreferrer">${esc(item.label)} <span aria-hidden="true">↗</span></a>`).join('')}</nav><p class="prep-link-hint">在新标签页打开，便于核查原始发表页面及补充材料。</p><div class="prep-link-hint" data-supplementary-status>正在读取逐份附件台账…</div>`:''}`;
  paper.querySelector('.title').insertAdjacentElement('afterend',panel);
  const line=panel.querySelector('[data-supplementary-status]');
  if(line&&record.materials.supplementary_summary)renderPrepSupplementaryStatus(line,record.materials.supplementary_summary);
}
function renderPrepSupplementaryStatus(line, summary){
 const notices=summary.notices||[];
 const counts=`逐份附件台账：已取得 ${summary.obtained}/${summary.total} 件，缺 ${summary.missing} 件，待判读 ${summary.content_pending} 件。下方附件状态保留原人工登记。`;
 line.innerHTML=`<p>${esc(counts)}</p>${notices.map(item=>{
  const label=`${item.name} · ${item.status_label}`;
  const evidence=item.proof?.publisher_url;
  return `<details><summary>${esc(label)}</summary>${item.reason?`<p>${esc(item.reason)}</p>`:''}${evidence?.startsWith('https://')?`<a href="${esc(evidence)}" target="_blank" rel="noopener noreferrer">出版社原始 XML</a>`:''}</details>`;
 }).join('')}`;
}
function updatePrepSupplementaryStatus(summary){
 const line=document.querySelector('#editor [data-supplementary-status]');
 if(line&&summary)renderPrepSupplementaryStatus(line,summary);
}
const prepPublicationEditor=document.getElementById('editor');
if(prepPublicationEditor){
  new MutationObserver(mountPrepPublicationLinks).observe(prepPublicationEditor,{childList:true});
  mountPrepPublicationLinks();
}
