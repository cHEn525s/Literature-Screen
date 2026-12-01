import {el, native, toast} from './client.js';
import {closeModal, dropArea, esc, fmt, modal, on} from './project_ui.js';

const states = {all:['neutral','全部'], unchecked:['neutral','未核查'], needs_verification:['warn','附件待核实'], detected:['brand','待抓取'],
  manual_needed:['danger','待人工补齐'], pending_ai:['warn','待判读'], ready:['ok','已齐／未检出'], unobtainable:['neutral','无法取得']};
const kinds = {results:'保留 · 实际结果', mixed:'保留 · 混合结果', non_result:'跳过 · 非结果', unclear:'判读待核', pending:'待判读'};
const evidence = {found:['brand','有线索'], miss:['neutral','未检出'], unknown:['warn','待核实'], unchecked:['neutral','未核查']};
const taskNames = {detect:'附件核查', fetch:'自动抓取', classify:'内容判读'};
const stopNames = {completed:'完成', file_limit:'达到份数上限', budget_limit:'达到人民币预算上限',
  waiting_user:'等待人工验证', cost_overrun:'用量超过预留，已停机', interrupted:'上次运行中断', paused:'已暂停', error:'任务中断'};
const dot = ([tone,label]) => `<span class="status-dot ${tone}">${esc(label)}</span>`;

export function supplementDetails(r, busy) {
  if (!r) return '<div class="card"><div class="card-body page-message">当前筛选下没有文献。</div></div>';
  const off = busy ? 'disabled' : '';
  const nav = (key, title) => r.links[key] ? `<button class="btn btn-sm" data-out="${key}">↗ ${title}</button>` : '';
  const stages = {metadata:'元数据查询', xml:'全文 XML 查询', publisher:'出版社网页核查'};
  const statuses = {matched:'已匹配', unavailable:'请求未完成', no_full_text_xml:'无全文 XML', checked:'已核查',
    no_unique_match:'未能唯一匹配', identifier_missing:'缺少标识或地址', links_found:'检出附件',
    no_file_links_seen:'未检出附件', attachment_area_unverified:'附件区未能核查'};
  const probeLines = (probes, publisher = false) => (probes || []).filter(p => p.stage in stages && (p.stage === 'publisher') === publisher).map(p => `<p class="hint">${esc(stages[p.stage])} · ${esc(statuses[p.status] || '待核实')}
    ${p.detail ? ' · ' + esc(p.detail) : ''}${publisher && p.url ? ' · ' + esc(p.url) : ''}
    ${p.has_suppl_flag ? ' · hasSuppl=' + esc(p.has_suppl_flag) : ''}${p.exception_type ? ' · ' + esc(p.exception_type) : ''}
    ${p.http_status ? ' · HTTP ' + esc(p.http_status) : ''}${Number.isInteger(p.elapsed_ms) ? ' · ' + fmt(p.elapsed_ms) + ' ms' : ''}</p>`).join('');
  const probes = probeLines(r.probes);
  const publisherProbes = probeLines(r.probes, true);
  const previous = (r.probe_history || []).toReversed().map(entry => {
    const lines = probeLines(entry.probes);
    return lines ? `<div><strong>${esc(new Date(entry.checked_at).toLocaleString('zh-CN',{hour12:false}))}</strong>${lines}</div>` : '';
  }).join('');
  const specific = r.gaps.some(g => g.specific !== false);
  const canFetch = !r.checked_at || r.gaps.some(g => !g.reason);
  return `<div class="card"><div class="card-body">
    <div class="project-actions"><span class="q-num">#${esc(r.number)}${r.pmid ? ' · PMID '+esc(r.pmid) : ''}</span>${dot(states[r.status])}<span class="hint">${r.decision_status === 'pending'?'待核实':'已纳入'}</span></div>
    <h2 class="supp-title">${esc(r.title || r.doi || r.source_id)}</h2><div class="project-actions">${nav('publisher','出版社页面')}${nav('pmc','PMC')}${nav('pubmed','PubMed')}${nav('title_search','按题名检索')}
    <button class="btn btn-ghost btn-sm" id="suppRedetectBtn" ${off}>重新核查</button><button class="btn btn-ghost btn-sm" id="suppSingleFetch" ${busy || !canFetch ? 'disabled' : ''}>抓取本篇</button></div>
    ${r.verification ? `<div class="ai-summary-card pending"><strong>请在 ScanSci 浏览器完成人工验证</strong><div class="project-actions"><button class="btn btn-sm" id="retrySiBtn" ${off}>验证后续抓本篇</button></div></div>` : ''}
    ${r.fetch?.errors?.length ? `<details class="hint"><summary>${r.fetch.errors.length} 条抓取提示</summary>${r.fetch.errors.map(esc).join('<br>')}</details>` : ''}
    </div></div>
    <section class="card" id="existenceCard"><div class="card-head"><h3>附件存在性核查</h3><span class="pill ${r.channels.some(c=>c.state==='found')?'pill-brand':'pill-neutral'}">综合判断 · ${esc(r.verdict)}</span></div>
    <div class="card-body"><div class="channel-grid">${r.channels.map(c=>`<div class="channel-card"><div class="channel-card-top"><span>${esc(c.name)}</span></div>${dot(evidence[c.state])}<p>${esc(c.detail)}</p></div>`).join('')}</div>
    ${probes || previous ? `<details class="body-health-details"><summary>Europe PMC 探测明细</summary>${probes}
      ${previous ? `<details><summary>历史探测</summary>${previous}</details>` : ''}</details>` : ''}
    ${publisherProbes ? `<details class="body-health-details"><summary>出版社探测明细</summary>${publisherProbes}</details>` : ''}
    </div></section>
    <section class="card" id="suppInventory"><div class="card-head"><h3>附件列表 <span class="hint">${r.files.length} 份已取得</span></h3>${specific ? '' : `<button class="btn btn-primary btn-sm" id="suppAddFileBtn" ${off}>＋ 添加附件</button>`}</div>
    <div class="card-body">${r.files.map(f=>`<div class="check-row"><div><strong>${esc(f.filename)}</strong><div class="hint">${esc(f.origin)} · ${esc(kinds[f.classification] || '待判读')}${f.classification_origin==='manual'?' · 人工确认':''}</div>
      ${f.classification_evidence?`<details class="hint"><summary>判读依据</summary>${esc(f.classification_evidence)}</details>`:''}</div>
      <button class="btn btn-ghost btn-sm" data-review="${esc(f.sha256)}" ${off}>保留／跳过</button></div>`).join('')}
    ${r.gaps.map(g=>`<div class="check-row"><div><strong>${esc(g.name)}</strong><div class="hint">${esc(g.reason ? '无法取得 · '+g.reason : '待补齐')}</div></div>
      <div class="project-actions">${g.specific === false ? '' : `<button class="btn btn-sm" data-fill="${esc(g.key)}" ${off}>补传此项</button>`}<button class="btn btn-ghost btn-sm" data-missing="${esc(g.key)}" ${off}>${g.reason?'更改原因':'标记无法取得'}</button></div></div>`).join('')}
    ${r.archives.map(a=>`<div class="hint">ZIP 已展开 · ${esc(a.filename)}${a.unsupported?.length?' · 未支持成员：'+a.unsupported.map(esc).join('、'):''}</div>`).join('')}
    <div class="hint">可将附件拖到此处，每个文件 ≤ 500 MB。</div></div></section>`;
}

export async function renderSupplements(ctx, state) {
  let turn = 0;
  async function refresh() {
    const ticket = ++turn;
    const params = new URLSearchParams({filter:state.filter, include_pending:state.pending, offset:state.offset, limit:40});
    const data = await ctx.call('supplements?' + params);
    if (!ctx.alive() || turn !== ticket) return;
    const counts = data.counts, job = data.job, busy = ['running','pausing'].includes(job.state);
    const canPause = ['detect','classify'].includes(job.kind) && job.state === 'running';
    const isClassification = job.kind === 'classify';
    const current = data.rows.find(r => r.source_id === state.sid) || data.rows[0];
    state.offset = data.offset;
    const same = state.sid === current?.source_id;
    const top = same ? el('suppDetail')?.scrollTop || 0 : 0;
    const queueTop = el('suppQueue')?.scrollTop || 0;
    state.sid = current?.source_id || '';
    const progress = job.state === 'pausing' ? (isClassification ? '正在完成已发出的请求' : '正在结束当前篇') : job.verification ? '等待人工验证' : '运行中';
    const task = job.kind ? `${taskNames[job.kind]} ${job.done}/${job.total} · ${busy ? progress : stopNames[job.reason] || ''}${job.failed ? ' · '+job.failed+' 项失败' : ''}` : '';
    ctx.title('补充材料中心', '', `<span class="hint" id="suppJob" role="status">${esc(task)}</span>
      ${canPause ? `<button class="btn btn-sm" id="suppPause">${isClassification ? '已发出的请求结束后暂停' : '当前篇结束后暂停'}</button>` : ''}
      <button class="btn btn-sm" id="suppDoneBtn" ${busy || !(counts.detected+counts.manual_needed) ? 'disabled':''}>剩余缺件收口</button>`);
    const pipeline = (title, sub, key, caption, button, id, number, disable) => `<div class="pipe-step"><div class="pipe-step-head"><span>${title}</span>${dot([states[key][0],fmt(number)+' '+caption])}</div>
      <div class="pipe-step-sub">${sub}</div><button class="btn btn-sm ${id==='stepFetchBtn'?'btn-primary':''}" id="${id}" ${disable?'disabled':''}>${button}</button></div>`;
    el('projectView').innerHTML = `<div class="supp-pipeline">
      ${pipeline('1. 附件核查','正文线索 · Europe PMC · 出版社页','unchecked','未查','多途径核查','stepDetectBtn',counts.unchecked,busy || !counts.all)}
      ${pipeline('2. 自动抓取','EPMC · 出版社直链 · '+(data.scansci?'ScanSci':'ScanSci 未配置'),'detected','待抓','自动抓取附件','stepFetchBtn',counts.detected,busy || !(counts.detected+counts.manual_needed))}
      ${pipeline('3. 人工补齐','出版社直达 · Downloads 自动捕获','manual_needed','待补','查看待补文献','stepManualFilterBtn',counts.manual_needed,!counts.manual_needed)}
      ${pipeline('4. 内容判读','识别实际结果、混合结果与非结果附件','pending_ai','份','AI 内容判读','stepAiBtn',counts.files,busy || !counts.files)}
      </div><div class="two-col-view" id="suppGrid"><section class="two-col-left"><div class="queue-controls">
      <label class="hint"><input id="suppPending" type="checkbox" ${state.pending?'checked':''}> 同时查看待核实文献</label>
      <div class="filter-chips">${Object.entries(states).map(([k,s])=>`<button class="chip ${state.filter===k?'active':''}" data-sf="${k}">${dot(s)} ${fmt(counts[k])}</button>`).join('')}</div></div>
      <div class="queue-list" id="suppQueue">${data.rows.map(r=>`<button class="q-item ${r===current?'selected':''}" data-sid="${esc(r.source_id)}"><div class="q-item-top"><span class="q-num">#${esc(r.number)} ${esc(r.pmid)}</span>${dot(states[r.status])}</div><div class="q-title">${esc(r.title || r.doi)}</div></button>`).join('') || '<div class="page-message">当前队列为空</div>'}</div>
      ${data.count>40 ? `<div class="intake-footer"><button class="btn btn-sm" id="suppPrev" ${state.offset?'':'disabled'}>上一页</button><span>${state.offset+1}–${state.offset+data.rows.length} / ${fmt(data.count)}</span><button class="btn btn-sm" id="suppNext" ${state.offset+40>=data.count?'disabled':''}>下一页</button></div>`:''}</section>
      <section class="two-col-right" id="suppDetail">${supplementDetails(current,busy)}</section></div>`;
    document.querySelector('[data-view=supplements] .nav-count').textContent = fmt(counts.all);
    el('suppDetail').scrollTop = top;
    el('suppQueue').scrollTop = queueTop;
    const scope = {include_pending:state.pending};
    async function post(route, payload) {
      const res = await ctx.call('supplements/'+route, 'POST', payload);
      if (ctx.alive()) await refresh();
      return res;
    }
    const start = (route, sid) => post(route, {...scope, ...(sid ? {source_ids:[sid]} : {})});
    const bind = (id, fn) => { if (el(id)) on(el(id),fn); };
    bind('suppPause',()=>post(job.kind+'/pause',{task_id:job.id}));
    const filter = key => { state.filter=key; state.offset=0; return refresh(); };
    el('suppPending').onchange = event => { state.pending=event.target.checked; state.offset=0; refresh().catch(e=>toast(e.message)); };
    document.querySelectorAll('[data-sf]').forEach(b=>on(b,()=>filter(b.dataset.sf)));
    el('suppQueue').querySelectorAll('[data-sid]').forEach(b=>on(b,()=>{
      if (state.sid === b.dataset.sid) return;
      state.sid = b.dataset.sid;
      el('suppDetail').replaceChildren();
      el('suppDetail').setAttribute('aria-busy','true');
      return refresh();
    }));
    bind('suppPrev',()=>{state.offset-=40;return refresh();});
    bind('suppNext',()=>{state.offset+=40;return refresh();});
    bind('stepDetectBtn',()=>start('detect'));
    bind('stepFetchBtn',()=>start('fetch'));
    bind('stepManualFilterBtn',()=>filter('manual_needed'));
    bind('stepAiBtn',()=>modal('AI 附件内容判读',`<span>待判读 ${fmt(counts.files)} 份</span>
      <label class="field">本次份数上限<input class="input" id="suppLimit" type="number" min="1" step="1" value="${Math.min(50,counts.files)}"></label>
      <label class="field">人民币上限（元）<input class="input" id="suppBudget" type="number" min="0.000001" step="any" value="${esc(ctx.budget || 5)}"></label>`,
      '开始判读',()=>post('classify/start',{...scope,max_files:Number(el('suppLimit').value),budget_cny:el('suppBudget').value})));
    bind('suppDoneBtn',()=>modal('剩余缺件收口','<p>为当前范围内已核查、仍待补齐的附件登记「人工补齐后仍无法取得」。已取得附件继续内容判读。</p>','确认收口',async()=>{
      const res=await post('manual-complete',{...scope,confirmed:true});toast(`已登记 ${res.marked} 项剩余缺件。`);
    }));
    if (!current) return;
    const sid = current.source_id;
    bind('suppRedetectBtn',()=>start('detect',sid));
    bind('suppSingleFetch',()=>start('fetch',sid));
    bind('retrySiBtn',()=>start('fetch',sid));
    for (const b of el('suppDetail').querySelectorAll('[data-out]')) on(b, async()=>{
      await ctx.call('intake/watch','POST',{source_id:sid});
      if(ctx.alive()) await native('open_url',current.links[b.dataset.out]);
    });
    async function upload(reference) {
      const paths = await native('pick_files',true);
      if (!ctx.alive() || !paths?.length) return;
      for (const path of paths) await post('upload',{source_id:sid,path,reference});
    }
    bind('suppAddFileBtn',()=>upload());
    if (!busy) dropArea(el('suppInventory'),async files=>{
      for (const file of files) {
        const query = new URLSearchParams({source_id:sid,name:file.name});
        await post('upload/drop?'+query,file);
      }
    });
    for (const b of el('suppDetail').querySelectorAll('[data-fill]')) on(b,()=>upload(b.dataset.fill));
    function choices(title, labels, choose) {
      modal(title,`<div class="tag-grid">${labels.map(([val,label])=>`<button class="reason-tag" data-choice="${esc(val)}">${esc(label)}</button>`).join('')}</div>`);
      el('modalBox').querySelectorAll('[data-choice]').forEach(b=>on(b,async()=>{await choose(b.dataset.choice);closeModal();}));
    }
    for (const b of el('suppDetail').querySelectorAll('[data-missing]')) on(b,()=>choices('标记无法取得',
      data.reasons.map(r=>[r,r]),reason=>post('obtainability',{source_id:sid,reference:b.dataset.missing,reason})));
    for (const b of el('suppDetail').querySelectorAll('[data-review]')) on(b,()=>choices('人工确认附件分类',
      ['results','mixed','non_result'].map(k=>[k,kinds[k]]),classification=>post('classify/override',{source_id:sid,sha256:b.dataset.review,classification})));
  }
  await refresh();
  return refresh;
}

