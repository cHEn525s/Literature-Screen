import {el, native, saveExport, toast} from './client.js';
import {dropArea, esc, fmt, modal, on} from './project_ui.js';
import {inventoryRow, reader} from './supplement_reader.js';

const buckets = {all:['neutral','全部'], incomplete:['warn','待补齐'], review:['brand','待复核'],
  unchecked:['neutral','未核查'], complete:['ok','已完成']};
const handoffStates = {unchecked:'未核查',needs_verification:'待补齐',detected:'待补齐',manual_needed:'待补齐',
  pending_ai:'待判读',ready:'已齐／未检出',unobtainable:'已登记缺件'};
const evidence = {found:['brand','有线索'], miss:['neutral','未检出'], unknown:['warn','待核实'], unchecked:['neutral','未核查']};
const channelNames = {body:'正文',epmc:'EPMC',publisher:'出版社'};
const stageNames = {metadata:'元数据查询',xml:'全文 XML 查询',publisher:'出版社页面核查'};
const probeStatuses = {found:'检出线索',miss:'未检出',unknown:'待核实',matched:'已匹配',unavailable:'请求未完成',
  no_full_text_xml:'无全文 XML',checked:'已核查',no_unique_match:'未能唯一匹配',identifier_missing:'缺少标识或地址',
  links_found:'检出附件',no_file_links_seen:'未检出附件',attachment_area_unverified:'附件区未能核查'};
const stopNames = {completed:'完成',file_limit:'达到份数上限',budget_limit:'达到人民币预算上限',
  cost_overrun:'用量超过预留，已停机',interrupted:'上次运行中断',paused:'已暂停',error:'任务中断'};
const dot = ([tone,label]) => `<span class="status-dot ${tone}">${esc(label)}</span>`;
const pill = ([tone,label]) => `<span class="pill pill-${tone}">${esc(label)}</span>`;
const openGaps = row => row.gaps.filter(gap=>!gap.reason);
const articleTitle = row => row.title || row.doi || row.source_id;

function probeDetails(row) {
  const entries = [...(row.probe_history || []), {checked_at:row.checked_at,probes:row.probes}].reverse();
  const logs = entries.filter(entry=>entry.probes?.length).map(entry=>`<details><summary>${esc(entry.checked_at)} · ${entry.probes.length} 条探测记录</summary>
    ${entry.probes.map(p=>`<p>${esc([stageNames[p.stage] || p.name || p.method,probeStatuses[p.status] || p.status || p.outcome,
      p.detail,p.url,p.has_suppl_flag && 'hasSuppl='+p.has_suppl_flag,p.exception_type,p.http_status && 'HTTP '+p.http_status,
      Number.isInteger(p.elapsed_ms) && fmt(p.elapsed_ms)+' ms'].filter(Boolean).join(' · '))}</p>`).join('')}
    <details><summary>原始记录</summary><pre>${esc(JSON.stringify(entry.probes,null,2))}</pre></details></details>`).join('');
  const ignored = (row.gap_reviews || []).map(event=>
    `<p>${esc(event.at)} · 人工忽略 ${event.references.length} 项缺件</p>`).join('');
  return `<div id="probeLog" hidden><strong>综合判断 · ${esc(row.verdict)}</strong>
    ${row.channels.map(c=>`<p>${esc(c.name)} · ${esc(c.detail)}</p>`).join('')}${logs}${ignored}</div>`;
}

export function supplementDetails(row, busy) {
  if (!row) return '<div class="page-message">当前筛选下没有文献。</div>';
  const off = busy ? 'disabled' : '';
  const nav = (key,title) => row.links[key] ? `<button class="btn btn-sm" data-out="${key}">↗ ${title}</button>` : '';
  const missing = openGaps(row).length;
  const high = row.files.filter(file=>file.high_confidence).length;
  return `<header class="supp-article">
    <div class="supp-article-line"><div class="supp-article-id"><span class="supp-number">#${esc(row.number)}${row.pmid ? ' · PMID '+esc(row.pmid) : ''}</span>
      ${pill(buckets[row.bucket])}<span class="hint">${row.decision_status==='pending'?'待核实':'已纳入'}</span></div>
      <div class="supp-article-actions">
        ${missing ? `<button class="btn btn-sm supp-ignore" id="suppIgnoreGaps" ${off}>忽略剩余 ${fmt(missing)} 项缺件</button>` : ''}
        <button class="btn btn-sm" id="suppAddFileBtn" ${off}>＋ 添加附件</button></div></div>
    <h2>${esc(articleTitle(row))}</h2>
    <div class="supp-meta-line" id="existenceCard">
      ${nav('publisher','出版社')}${nav('pmc','PMC')}${nav('pubmed','PubMed')}
      <div class="supp-channels">${row.channels.map(c=>
        `<span class="channel-pill">${esc(channelNames[c.key] || c.name)} ${dot(evidence[c.state] || evidence.unknown)}</span>`).join('')}</div>
      <button class="btn btn-ghost btn-sm" id="probeToggle" aria-expanded="false" aria-controls="probeLog">核查明细 ▸</button></div>
    ${probeDetails(row)}
  </header>
  <div class="supp-review-toolbar">
    <h3>附件裁决 · ${fmt(row.files.length)} 份 <span class="hint">（还剩 ${fmt(row.review_count)} 份待复核）</span></h3>
    ${row.files.length ? `<div class="supp-review-actions"><button class="btn btn-sm supp-accept" id="suppAccept" ${busy || !high?'disabled':''}>✓ 一键采纳高置信度 AI 建议 (${fmt(high)})</button>
      <span class="supp-keys"><span><kbd>1</kbd> 保留</span><span><kbd>2</kbd> 跳过</span><span><kbd>Space</kbd> 看原件</span><span><kbd>↑</kbd><kbd>↓</kbd> 切换</span></span></div>` : ''}
  </div>
  <section id="suppInventory" aria-label="附件裁决列表">
    ${row.files.map(file=>inventoryRow(file,busy)).join('') || '<div class="supp-drop-hint">暂无附件，可拖入文件或点击「添加附件」。</div>'}
    ${row.gaps.length ? `<details class="supp-gap-list" ${row.files.length?'':'open'}><summary>缺件记录 · ${fmt(row.gaps.length)} 项</summary>
      ${row.gaps.map(g=>`<div class="supp-gap"><div><strong>${esc(g.name)}</strong>
        <div class="hint">${esc(g.reason || '待补齐')}</div></div>
        <div class="project-actions">${g.specific===false?'':`<button class="btn btn-sm" data-fill="${esc(g.key)}" ${off}>补传此项</button>`}
        <button class="btn btn-ghost btn-sm" data-missing="${esc(g.key)}" ${off}>${g.reason?'更改原因':'登记无法取得'}</button></div></div>`).join('')}</details>` : ''}
    ${row.archives.filter(a=>a.unsupported?.length).map(a=>`<p class="hint">${esc(a.filename)} · 未支持成员 ${a.unsupported.map(esc).join('、')}</p>`).join('')}
  </section>`;
}

function progressLine(data) {
  const p = data.progress;
  return `<span class="supp-kpis"><span>已入库 <b>${fmt(p.received)}/${fmt(data.counts.all)}</b> 篇</span>
    <span>附件 <b>${fmt(p.total_files)}</b> 份</span><span>待复核 <b>${fmt(p.pending_review)}</b></span>
    <span>已保留 <b>${fmt(p.kept)}</b></span></span>`;
}

function reviewJob(job) {
  if (job.kind!=='classify') return '';
  const status = ({running:'运行中',pausing:'正在完成已发出的请求'})[job.state] || stopNames[job.reason] || '已停止';
  return `AI 判读 ${fmt(job.done)}/${fmt(job.total)} · ${status}${job.failed ? ' · '+fmt(job.failed)+' 项失败' : ''}`;
}

async function previewHandoff(ctx, post, payload) {
  const data = await ctx.call('supplements/handoff/preview','POST',payload);
  if (!ctx.alive()) return;
  const labels = {ready:'可导入',deferred:'延后',invalid:'需修正',unchanged:'已导入'};
  const eligible = data.rows.filter(r=>r.state==='ready');
  const rows = data.rows.map(r=>{
    const changes = r.after ? `${handoffStates[r.after] || r.after} · 新增 ${r.added_files} 份 · 待判读 ${r.pending_classifications} 份 · 缺件 ${r.gaps} 项` : '';
    const filenames = r.added_filenames?.length ? r.added_filenames : r.filenames || [];
    const fileLabel = r.added_filenames?.length ? '<small>新增原件</small>' : '';
    const warning = r.unsupported?.length ? ' · 未支持的 ZIP 成员：'+r.unsupported.join('、') : '';
    return `<tr><td><input type="checkbox" data-handoff-id="${esc(r.source_id)}" aria-label="选择 ${esc(r.source_id)}" ${r.state==='ready'?'checked':'disabled'}></td>
      <td><strong>${esc(r.title || r.source_id)}</strong><small>${esc(r.source_id)}</small></td><td>${fileLabel}${filenames.map(f=>`<div>${esc(f)}</div>`).join('') || '—'}</td><td>${labels[r.state]}</td><td>${esc((r.detail || changes)+warning)}</td></tr>`;
  }).join('');
  const scopeButton = data.scope==='include+pending' && !payload.include_pending && !payload.source_ids
    ? '<button class="btn btn-sm" id="handoffPending">将人工待核实条目加入预览</button>' : '';
  const body = `<div class="handoff-summary"><button class="btn btn-sm" id="handoffFolder">更换目录</button><span>${esc(payload.folder_path)}</span><p>${esc(data.package_id)} · ${Object.entries(data.counts).map(([k,v])=>labels[k]+' '+v).join(' · ')}</p>
    ${scopeButton}</div><div class="handoff-scroll"><table><colgroup><col class="pick"><col class="title"><col class="files"><col class="state"><col></colgroup><thead><tr><th>选择</th><th>文献题名</th><th>附件清单</th><th>状态</th><th>核对结果</th></tr></thead><tbody>${rows}</tbody></table></div>`;
  modal('外部交接包预览',body,eligible.length ? '确认导入' : null,async()=>{
    const ids = [...el('modalBox').querySelectorAll('[data-handoff-id]:checked')].map(n=>n.dataset.handoffId);
    if (!ids.length) throw new Error('请选择要导入的条目。');
    if (ids.length !== eligible.length || data.counts.invalid) {
      return previewHandoff(ctx,post,{...payload,source_ids:ids});
    }
    const result = await post('handoff/import',{...payload,token:data.token,confirmed:true});
    toast(`已导入 ${result.counts.ready || 0} 篇 · 已有回执 ${result.counts.unchanged || 0} 篇`);
  });
  on(el('handoffFolder'),async()=>{
    const folder = await native('pick_directory');
    if (folder && ctx.alive()) await previewHandoff(ctx,post,{folder_path:folder,include_pending:false});
  });
  if (el('handoffPending')) on(el('handoffPending'),()=>previewHandoff(ctx,post,{...payload,include_pending:true}));
}

export async function renderSupplements(ctx,state) {
  const pageSize = 40;
  let turn = 0;
  let navigation = {};
  const files = reader(ctx,state,refresh);

  async function refresh(request) {
    if (request) navigation = request;
    const ticket = ++turn;
    const params = new URLSearchParams({bucket:state.filter,include_pending:state.pending,offset:state.offset,limit:pageSize});
    if (navigation.after) params.set('next_review_after',navigation.after);
    if (navigation.anchor) params.set('anchor',navigation.anchor);
    const data = await ctx.call('supplements?'+params);
    if (!ctx.alive() || turn!==ticket) return;
    const intent = navigation;
    navigation = {};
    const {job, counts, bucket_counts:categories, progress} = data;
    const busy = ['running','pausing'].includes(job.state);
    const jobLabel = reviewJob(job);
    const current = data.rows.find(row=>row.source_id===(data.focus_id || state.sid)) || data.rows[0];
    const same = el('suppDetail')?.dataset.source===current?.source_id;
    const queueTop = intent.resetQueue ? 0 : el('suppQueue')?.scrollTop || 0;
    const listTop = same ? el('suppInventory')?.scrollTop || 0 : 0;
    state.filter = data.bucket;
    state.offset = data.offset;
    state.sid = current?.source_id || '';
    if (!same) state.sha = null;

    ctx.title('补充材料审阅台',progressLine(data),
      `<button class="btn btn-sm" id="suppExport" ${categories.incomplete+categories.unchecked?'':'disabled'}>导出待补清单</button>
      <button class="btn btn-primary btn-sm" id="suppHandoff" ${busy?'disabled':''}>导入外部交接包</button>
      <button class="btn btn-sm" id="suppExternal" ${busy?'disabled':''}>外部 AI 判读</button>
      <button class="btn btn-sm" id="suppAi" ${busy && job.kind==='classify' || !busy && progress.pending_ai?'':'disabled'}>AI 内容判读</button>`);
    el('projectView').innerHTML = `<div id="suppWorkbench">
      <aside class="supp-queue" aria-label="文献队列">
        <div class="supp-queue-controls"><div class="supp-small-kpis">${progressLine(data)}</div>
          <div class="supp-filters" role="group" aria-label="附件状态">${Object.entries(buckets).map(([key,label])=>
            `<button class="chip ${state.filter===key?'active':''}" data-sf="${key}" aria-pressed="${state.filter===key}" data-count="${key==='all'?counts.all:categories[key]}">${label[1]} <b>${fmt(key==='all'?counts.all:categories[key])}</b></button>`).join('')}</div>
          <label class="hint"><input id="suppPending" type="checkbox" ${state.pending?'checked':''}> 同时查看待核实文献</label>
          ${jobLabel ? `<span class="hint" id="suppJob" role="status">${esc(jobLabel)}</span>` : ''}
        </div>
        <div id="suppQueue">${data.rows.map(row=>{
          const missing = openGaps(row).length;
          return `<button class="supp-queue-item ${row===current?'selected':''}" data-sid="${esc(row.source_id)}" aria-pressed="${row===current}">
            <span class="supp-queue-line"><span class="supp-number">#${esc(row.number)}${row.pmid?' · '+esc(row.pmid):''}</span>${dot(buckets[row.bucket])}</span>
            <span class="supp-queue-title" title="${esc(articleTitle(row))}">${esc(articleTitle(row))}</span>
            <span class="supp-queue-count">${fmt(row.files.length)} 份附件${missing ? `<span> · ${fmt(missing)} 项缺件</span>` : ''}</span></button>`;
        }).join('') || '<div class="page-message">当前队列为空</div>'}</div>
        ${data.count>pageSize ? `<div class="intake-footer"><button class="btn btn-sm" id="suppPrev" ${state.offset?'':'disabled'}>上一页</button>
          <span>${state.offset+1}–${state.offset+data.rows.length} / ${fmt(data.count)}</span><button class="btn btn-sm" id="suppNext" ${state.offset+pageSize>=data.count?'disabled':''}>下一页</button></div>` : ''}
      </aside><section id="suppDetail" data-source="${esc(state.sid)}" aria-label="当前文献">${supplementDetails(current,busy)}</section></div>`;
    document.querySelector('[data-view=supplements] .nav-count').textContent = fmt(counts.all);
    el('suppQueue').scrollTop = queueTop;
    if (el('suppInventory')) el('suppInventory').scrollTop = listTop;
    if (intent.focus || intent.after) {
      const queue = el('suppQueue'), selected = queue.querySelector('[aria-pressed=true]');
      if (selected) {
        const rect = selected.getBoundingClientRect(), viewport = queue.getBoundingClientRect();
        if (rect.top<viewport.top) queue.scrollTop -= viewport.top-rect.top+8;
        else if (rect.bottom>viewport.bottom) queue.scrollTop += rect.bottom-viewport.bottom+8;
      }
    }

    const scope = {include_pending:state.pending};
    async function post(route,payload,move) {
      const result = await ctx.call('supplements/'+route,'POST',payload);
      if (ctx.alive()) await refresh(move);
      return result;
    }
    const bind = (id,fn) => { if (el(id)) on(el(id),fn); };
    for (const button of el('suppWorkbench').querySelectorAll('[data-sf]')) on(button,()=>{
      state.filter = button.dataset.sf;
      state.offset = 0;
      return refresh({resetQueue:true});
    });
    el('suppPending').onchange = event => {
      state.pending = event.target.checked;
      state.offset = 0;
      refresh({resetQueue:true}).catch(error=>toast(error.message));
    };
    for (const button of el('suppQueue').querySelectorAll('[data-sid]')) on(button,()=>{
      state.sid = button.dataset.sid;
      return refresh({focus:true});
    });
    bind('suppPrev',()=>{state.offset-=pageSize; return refresh({resetQueue:true});});
    bind('suppNext',()=>{state.offset+=pageSize; return refresh({resetQueue:true});});
    bind('suppExport',()=>saveExport(ctx.base+'supplements/missing.json?'+new URLSearchParams(scope),'补充材料待补清单.json'));
    bind('suppHandoff',async()=>{
      const folder = await native('pick_directory');
      if (folder && ctx.alive()) await previewHandoff(ctx,post,{folder_path:folder,include_pending:false});
    });
    bind('suppExternal',()=>{
      modal('补充材料外部 AI 判读',`<p>当前范围有 ${fmt(progress.pending_review)} 份附件待人工复核。导出原件供外部 AI 阅读，导入答复后在附件卡片查看建议和证据。</p>
        <div class="project-actions"><button class="btn" id="suppReviewExport" ${progress.pending_review?'':'disabled'}>批量导出原件</button>
        <button class="btn btn-primary" id="suppReviewImport">批量导入 JSON 答复</button></div>`);
      bind('suppReviewExport',async()=>{
        const path = await native('pick_external_review_export','supplement');
        if (!path || !ctx.alive()) return;
        const result = await ctx.call('supplements/external-review/export','POST',{path,...scope});
        if (ctx.alive()) modal('附件判读包已导出',`<p>已打包 ${fmt(result.total)} 份原件。</p>${result.errors.map(e=>'<p>'+esc(e)+'</p>').join('')}`);
      });
      bind('suppReviewImport',async()=>{
        const paths = await native('pick_files',true);
        if (!paths.length || !ctx.alive()) return;
        let imported = 0, unchanged = 0, first = '';
        const errors = [];
        for (const path of paths) {
          try {
            const r = await ctx.call('supplements/external-review/import','POST',{path});
            imported += r.imported;
            unchanged += r.unchanged;
            first ||= r.first_source_id;
            errors.push(...r.errors);
          } catch (error) { errors.push(error.message); }
          if (!ctx.alive()) return;
        }
        if (first) { state.filter = 'all'; state.sid = first; }
        await refresh(first ? {anchor:first,focus:true} : {});
        if (ctx.alive()) modal('附件判读导入结果',`<p>已导入 ${fmt(imported)} 份，已有相同结果 ${fmt(unchanged)} 份。</p>${errors.map(e=>'<p>'+esc(e)+'</p>').join('')}`);
      });
    });
    bind('suppAi',()=>{
      if (busy) {
        modal('AI 附件内容判读',`<p>${esc(jobLabel)}</p>`,job.state==='running'?'暂停判读':null,
          ()=>post('classify/pause',{task_id:job.id}));
        return;
      }
      modal('AI 附件内容判读',`<span>当前范围有 ${fmt(progress.pending_ai)} 份待预审</span>
        <label class="field">本次份数上限<input class="input" id="suppLimit" type="number" min="1" step="1" value="${Math.min(50,progress.pending_ai)}"></label>
        <label class="field">人民币上限（元）<input class="input" id="suppBudget" type="number" min="0.000001" step="any" value="${esc(ctx.budget || 5)}"></label>`,
        '开始判读',()=>post('classify/start',{...scope,pending_only:true,max_files:Number(el('suppLimit').value),budget_cny:el('suppBudget').value}));
    });
    files.bind(current,busy,intent.focus);
    if (!current) return;
    bind('suppAccept',files.adopt);
    const sid = current.source_id;
    const toggle = el('probeToggle');
    const showLog = open => {
      el('probeLog').hidden = !open;
      toggle.setAttribute('aria-expanded',String(open));
      toggle.textContent = open ? '核查明细 ▾' : '核查明细 ▸';
    };
    showLog(state.logSid===sid);
    toggle.onclick = () => {
      state.logSid = el('probeLog').hidden ? sid : null;
      showLog(state.logSid===sid);
    };
    for (const button of el('existenceCard').querySelectorAll('[data-out]')) {
      on(button,()=>native('open_url',current.links[button.dataset.out]));
    }
    bind('suppIgnoreGaps',async()=>{
      const references = openGaps(current).map(gap=>gap.key);
      const result = await ctx.call('supplements/ignore-gaps','POST',{source_id:sid,references});
      if (!ctx.alive() || state.sid!==sid) return;
      if (state.filter==='incomplete') state.filter = current.review_count ? 'review' : 'complete';
      await refresh({anchor:sid,focus:true});
      toast(`已登记忽略 ${fmt(result.ignored)} 项缺件`);
    });
    async function upload(reference) {
      const paths = await native('pick_files',true);
      if (!ctx.alive() || !paths?.length) return;
      for (const path of paths) await ctx.call('supplements/upload','POST',{source_id:sid,path,reference});
      await refresh();
    }
    bind('suppAddFileBtn',()=>upload());
    if (!busy) dropArea(el('suppDetail'),async entries=>{
      for (const file of entries) {
        const query = new URLSearchParams({source_id:sid,name:file.name});
        await ctx.call('supplements/upload/drop?'+query,'POST',file);
      }
      await refresh();
    });
    for (const button of el('suppInventory').querySelectorAll('[data-fill]')) on(button,()=>upload(button.dataset.fill));
    for (const button of el('suppInventory').querySelectorAll('[data-missing]')) on(button,()=>{
      modal('登记缺件原因',`<label class="field">原因<select class="input" id="suppGapReason">
        ${data.reasons.map(reason=>`<option>${esc(reason)}</option>`).join('')}</select></label>`,'保存',async()=>{
        await post('obtainability',{source_id:sid,reference:button.dataset.missing,reason:el('suppGapReason').value});
      });
    });
  }

  await refresh();
  return refresh;
}
