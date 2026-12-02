import {el, native, toast} from './client.js';
import {esc, fmt, modal, on} from './project_ui.js';
import {ReviewQueue} from './review_queue.js';
import {ReviewReader} from './review_reader.js';
import {bindHealth, bodyDetails, bodyNotices, bodyShortcut, handleHealth} from './body_health.js';

const labels = {include:'纳入',exclude:'排除',pending:'待核实',unreviewed:'待审'};
const aiLabels = {include:'AI 建议纳入',exclude:'AI 建议排除',pending:'AI 建议待人工核实',failed:'AI 初筛失败',unscreened:'尚未执行 AI 初筛'};
const reasons = {completed:'所选队列已完成',record_limit:'达到篇数上限',budget_limit:'下一篇预留将超过预算',cost_overrun:'接口用量超出预留，已停机',
  paused:'已暂停',interrupted:'上次运行中断',error:'任务中断，请查看失败记录'};
const money = n => '¥' + (Number(n || 0)/1000000).toFixed(6).replace(/0{1,4}$/,'');
const supplementTasks = {detect:'附件核查',fetch:'附件抓取',classify:'附件内容判读'};

function blockerText(task) {
  return task ? `${supplementTasks[task.kind] || '补充材料任务'} ${fmt(task.done)} / ${fmt(task.total)} · ${task.state === 'pausing' ? '正在结束当前篇' : '运行中'}`
    : '补充材料任务已停止，可以开始 AI 初筛。';
}

export function aiFailureDetails(ai) {
  const d = ai.diagnostics;
  if (!d && !ai.final_validation_errors?.length) return '';
  const errors = [...new Set([...(d?.errors || []), ...(ai.final_validation_errors || [])])];
  const value = n => Number.isInteger(n) ? fmt(n) : '未返回';
  return `<details class="body-health-details"><summary>AI 失败详情</summary>
    <p class="hint">结束原因 ${esc(d?.finish_reason || '未返回')} · 输入 token ${value(d?.prompt_tokens)} · 输出 token ${value(d?.completion_tokens)}</p>
    ${d?.http_status || d?.exception_type ? `<p class="hint">${d.http_status ? 'HTTP ' + esc(d.http_status) : ''} ${esc(d.exception_type || '')}</p>` : ''}
    ${errors.length ? '<ul>' + errors.map(error => '<li>' + esc(error) + '</li>').join('') + '</ul>' : ''}
    </details>`;
}

export function ruleDetails(rule, evaluation) {
  const outcomes = rule.type === 'exclusion'
    ? {met:'命中排除条件', not_met:'未命中排除条件'}
    : {met:'符合纳入条件', not_met:'不符合纳入条件'};
  const status = evaluation?.validated ? evaluation.status : 'unclear';
  const outcome = outcomes[status] || {
    unclear: evaluation ? '待核实' : '暂无 AI 判断', not_applicable:'不适用'
  }[status] || '待核实';
  const explanation = evaluation?.explanation?.trim();
  return `<div class="rule-detail">
    <div class="rule-detail-heading"><strong>${esc(rule.rule_id)} · ${esc(rule.label)}</strong><span class="pill">本篇 · ${outcome}</span></div>
    ${explanation ? `<p><strong>AI 依据</strong> ${esc(explanation)}</p>` : ''}
    ${rule.target_clause ? `<details class="rule-detail-clause"><summary>查看规则原文</summary><p>${esc(rule.target_clause)}</p></details>` : ''}
  </div>`;
}

export async function renderScreen(ctx, target) {
  ctx.title('筛查与裁决台','<div class="progress-bar" title="人工裁决进度"><i id="reviewProgress"></i></div><span class="hint" id="reviewCount"></span>',
    '<button class="btn btn-sm" id="toggleQueueBtn">☰ 队列</button><button class="btn btn-sm" id="aiRunInfo" hidden></button><button class="btn btn-sm" id="externalReviewBtn">外部 AI 判读</button><button class="btn btn-primary btn-sm" id="aiBatchBtn">✦ AI 批量初筛</button>');
  el('projectView').innerHTML = `<div class="screen-grid" id="screenGrid">
    <section class="queue-pane"><div class="queue-controls"><input class="input" id="qSearch" aria-label="搜索当前分类文献" placeholder="搜编号、PMID、题名、癌种…"><div class="queue-filters" id="queueChips"></div><div class="hint" id="queueMatches" role="status" hidden></div></div>
    <div class="queue-list" id="reviewQueue"><div id="queueCanvas"></div><div class="hint" id="queueEmpty" hidden>当前队列已审完或没有匹配文献。</div></div></section>
    <section class="reader-pane"><div class="reader-bar"><div class="seg-tabs"><button class="active" data-rtab="body">正文 PDF</button><button data-rtab="attachments">本篇附件 (0)</button></div>
    <div id="pageTools" hidden><button class="btn btn-ghost btn-sm" id="pgPrev" aria-label="上一页">‹</button><span id="pageNum"></span><button class="btn btn-ghost btn-sm" id="pgNext" aria-label="下一页">›</button><select id="pdfZoom" aria-label="缩放"><option value="1">80%</option><option selected value="1.25">100%</option><option value="1.5">120%</option><option value="2">160%</option></select></div></div>
    <div class="pdf-stage" id="pdfStage"></div></section><aside class="evidence-pane"><div class="evidence-scroll" id="evidence"></div>
    <div class="decision-dock" id="decisionDock" hidden><div id="excludeHolder"></div><div class="decision-buttons">
    <button id="btnInclude" class="dec-btn inc">✓ 纳入 <span class="kbd">1</span></button><button id="btnExclude" class="dec-btn exc">× 排除 <span class="kbd">2</span></button><button id="btnPending" class="dec-btn pnd">? 待核实 <span class="kbd">3</span></button></div>
    <div class="decision-note"><input class="input" id="noteInput" maxlength="500" placeholder="选填备注（留空即可直接审阅）"><label><input type="checkbox" id="syncNoteChk"> 写交付表</label></div></div></aside></div>`;
  let data = null, nextRow = null, recordTicket = 0, selectedRule = '', tags = null, undo = null, chain = Promise.resolve();
  let job = {}, previousJob = '', timer, notice, lastTotal = -1, polling = false, externalCount = 0, retryCount = 0, pendingActions = 0;
  function action(fn) {
    pendingActions++;
    chain = chain.then(() => ctx.alive() && fn()).catch(e => { if (ctx.alive()) toast(e.message); })
      .finally(() => { pendingActions--; });
    return chain;
  }
  const queue = new ReviewQueue(ctx, choose, progress);
  const reader = new ReviewReader(ctx, replace);
  const retryLabel = () => `AI 需重跑（${fmt(retryCount)} 篇）`;
  function progress(list) {
    externalCount = list.counts.external || 0;
    retryCount = list.counts.retry_ai || 0;
    const retryOption = el('aiScope')?.querySelector('[value="retry_ai"]');
    if (retryOption) {
      retryOption.textContent = retryLabel();
      retryOption.disabled = !retryCount;
    }
    el('externalReviewBtn').textContent = '外部 AI 判读' + (externalCount ? ' · ' + fmt(externalCount) : '');
    if (lastTotal !== list.total) { ctx.count(list.total); lastTotal = list.total; }
    const done = list.counts.decided;
    document.querySelector('[data-view=screen] .nav-count').textContent = fmt(list.total - done);
    el('reviewCount').textContent = '已裁决 ' + fmt(done) + ' / ' + fmt(list.total) + ' 篇';
    el('reviewProgress').style.width = Math.round(100*done/Math.max(1,list.total))+'%';
  }
  async function choose(row, next, keepPanel = false) {
    nextRow = next;
    if (keepPanel && row?.source_id && data?.record.source_id === row.source_id) return;
    const ticket = ++recordTicket;
    const page = data?.record.source_id === row?.source_id ? reader.page : 1;
    tags = null; data = null; selectedRule = '';
    el('excludeHolder').replaceChildren();
    el('decisionDock').hidden = true;
    if (!row) { reader.bind(null,null); el('evidence').innerHTML = '<p class="hint">从左侧队列选择文献。</p>'; return; }
    const d = await ctx.call('records/'+row.source_id);
    if (ticket !== recordTicket || !ctx.alive()) return;
    data = d;
    el('noteInput').value = d.current.note;
    el('syncNoteChk').checked = d.current.sync_note;
    el('decisionDock').hidden = false;
    for (const [state,id] of [['include','btnInclude'],['exclude','btnExclude'],['pending','btnPending']]) el(id).classList.toggle('active',d.current.state === state);
    reader.bind(d, next, target?.sid === row.source_id ? target.page : page);
    target = null;
    el('evidence').scrollTop = 0;
    evidence();
  }
  function evidence() {
    if (!data) return;
    const d = data, r = d.record, stale = r.ai_needs_review;
    const awaitsExternal = r.external_review_eligible;
    const externalResult = !stale && !awaitsExternal && d.ai_meta.origin === 'external_multimodal';
    const showBodyNotices = !externalResult && (!awaitsExternal ||
      d.body_health?.remaining.includes('font_encoding_artifacts_review'));
    const evaluations = new Map((stale || awaitsExternal ? [] : d.ai.rule_evaluations || []).map(x => [x.rule_id,x]));
    const selected = d.rules.find(x => x.rule_id === selectedRule);
    const quotes = stale || awaitsExternal ? [] : d.ai.evidence || [];
    const tone = id => {
      const rule = evaluations.get(id);
      if (!rule) return '';
      if (!rule.validated || rule.status === 'unclear') return 'unclear';
      if (rule.type === 'inclusion') return rule.status === 'met' ? 'met-inc' : 'adverse';
      return rule.status === 'met' ? 'adverse' : 'clear-exc';
    };
    const priorityQuotes = [], routineQuotes = [];
    quotes.forEach((q,i) => {
      const highlighted = q.rule_id === selectedRule || q.effect === 'excludes' || q.effect === 'context' ||
        (tone(q.rule_id) === 'unclear' && !evaluations.get(q.rule_id)?.external_required);
      const card = `<button class="quote-card" data-quote="${i}"><span class="review-head"><span class="pill ${q.effect==='excludes' ? 'pill-danger' : 'pill-brand'}">${esc(q.rule_id)} · 第 ${q.locations[0].pdf_page} 页</span><span class="quote-jump">${q.page_only ? '查看原页' : '定位原文'} ↗</span></span><strong>${esc(q.explanation)}</strong>${q.quote_location_note ? `<span class="hint">${esc(q.quote_location_note)}</span>` : ''}<span class="quote-text">“${esc(q.quote_original)}”</span></button>`;
      (highlighted ? priorityQuotes : routineQuotes).push(card);
    });
    const identityBits = [`<span class="q-num">#${esc(r.number)}</span>`,
      r.pmid ? `<span>PMID ${esc(r.pmid)}</span>` : '', r.doi ? `<span>DOI ${esc(r.doi)}</span>` : '',
      r.report_type === 'protocol' ? '<span class="pill pill-warn">研究方案</span>' : ''].filter(Boolean).join('');
    const canSingleAi = r.single_ai_eligible ?? r.ai_eligible;
    const aiReason = stale ? '当前引文需按新正文与规则重新定位。' :
      d.ai.reason || '尚未执行 AI 初筛，可点击下方按钮初筛或直接人工裁决。';
    const runOneLabel = r.report_type === 'protocol' ? (d.ai_meta.model ? '重算辅助核实' : '单篇 AI 辅助核实') : (d.ai_meta.model ? '重算本篇' : '初筛本篇');
    el('evidence').innerHTML = `<header class="paper-identity"><div class="paper-identity-meta">${identityBits}</div>
      <h3 class="paper-identity-title">${esc(r.title || r.doi || r.source_id)}</h3></header>
      ${d.body_health && (d.body_health.issues.length || d.body_health.confirmed.length || d.body_health.history.length || d.body_health.report_type === 'protocol') ?
        `<section class="ai-summary-card ${d.body_health.issues.length ? 'pending' : ''}">${showBodyNotices ? bodyNotices(d.body_health,true) : ''}${bodyDetails(d,true)}</section>` : ''}
      ${awaitsExternal ? `<p class="hint">本篇已进入「待外部判读」。在顶部「外部 AI 判读」批量导出 PDF，判读后导入建议和原文证据。</p>` : `
      <div class="ai-summary-card ${stale ? 'pending' : ['include','exclude','pending'].includes(r.ai_status) ? r.ai_status : ''}"><div class="review-head"><strong>${stale ? '正文或规则已变化，AI 待重算' : esc(aiLabels[r.ai_status] || aiLabels.unscreened)}</strong><span class="hint">${esc(d.ai_meta.model || '')}</span></div>
      <p class="review-copy">${esc(aiReason)}</p>
      ${r.ai_status === 'failed' ? aiFailureDetails(d.ai) : ''}
      <div class="review-actions">${canSingleAi ? `<button class="btn btn-sm" id="runOne">${runOneLabel}</button>` : ''}
      ${d.body_health?.issues.length ? '' : '<button class="btn btn-ghost btn-sm" id="replacePdfBtn">替换正文</button>'}${r.doi||r.pmid ? '<button class="btn btn-ghost btn-sm" id="screenPublisher">出版社入口 ↗</button>' : ''}</div></div>`}
      <section><div class="review-head"><strong>16 项规则速览</strong><span class="hint">绿符合 · 红不利 · 黄待核</span></div><div class="rule-strip">${d.rules.map(k => `<button class="rule-cell ${tone(k.rule_id)} ${k.rule_id === selectedRule ? 'selected' : ''}" data-rule="${k.rule_id}" title="${esc(k.label)}">${k.rule_id}</button>`).join('')}</div>
      ${selected ? ruleDetails(selected, evaluations.get(selectedRule)) : ''}</section>
      <section><div class="review-head"><strong>可定位原文引文</strong><span class="hint">${quotes.length} 条</span></div>
      ${priorityQuotes.join('')}${routineQuotes.length ? `<details><summary>常规规则引文（${routineQuotes.length} 条）</summary>${routineQuotes.join('')}</details>` : ''}
      ${quotes.length ? '' : '<p class="hint">暂无 AI 原文引用。</p>'}</section>
      <details id="decisionHistory"><summary>裁决历史（${d.history.length}）</summary>${d.history.map(e => `<p class="hint">${esc(e.created_at.slice(0,19).replace('T',' '))} · ${e.action==='undo'?'撤销，恢复':'保存'}${esc(labels[e.after.state])} ${esc(e.after.note)}</p>`).join('')}${d.undo_event_id ? '<button class="btn btn-sm" id="undoHistory">撤销最近裁决</button>' : ''}</details>`;
    el('evidence').querySelectorAll('[data-rule]').forEach(b => b.onclick = () => { selectedRule = b.dataset.rule === selectedRule ? '' : b.dataset.rule; evidence(); });
    el('evidence').querySelectorAll('[data-quote]').forEach(b => on(b, () => {
      const q = quotes[Number(b.dataset.quote)]; return reader.show(q.locations[0].pdf_page,q);
    }));
    if (el('runOne')) el('runOne').onclick = () => budget([r.source_id]);
    if (el('replacePdfBtn')) on(el('replacePdfBtn'), () => replace());
    bindHealth(el('evidence'), (op, issue) => handleHealth(ctx, r, op, issue, () => replace(),
      () => data === d && queue.reset(queue.index)), page => reader.openBodyPage(page));
    if (el('screenPublisher')) on(el('screenPublisher'), async () => {
      await ctx.call('intake/watch','POST',{source_id:r.source_id});
      await native('open_url',r.doi ? 'https://doi.org/'+r.doi : 'https://pubmed.ncbi.nlm.nih.gov/'+r.pmid+'/');
    });
    if (el('undoHistory')) el('undoHistory').onclick = () => action(() => revert({sid:r.source_id,id:d.undo_event_id,revision:d.revision}));
  }
  function externalPanel() {
    modal('外部 AI 批量判读', `<p>待外部判读 ${fmt(externalCount)} 篇。收录所有待确认正文，包括题名、文件类型、页码和字体编码异常。</p>
      <p>导出的 ZIP 包含清单、原 PDF、提示词和答复模板。</p>
      <p>解压后可分批提交 PDF 给具备多模态能力的 AI，再将返回的 JSON 导入这里。</p>
      ${externalCount ? '<label class="field">导出编号区间<input class="input" id="externalRange" maxlength="250" placeholder="留空导出全部，或填写 1-50,72,82"></label>' : ''}
      <div class="project-actions"><button id="externalExport" class="btn" ${externalCount ? '' : 'disabled'}>导出判读包</button>
      <button id="externalImport" class="btn btn-primary">导入 JSON 答复</button></div>`);
    on(el('externalExport'), async () => {
      const range_expr = el('externalRange').value.trim();
      const path = await native('pick_external_review_export');
      if (!path || !ctx.alive()) return;
      const result = await ctx.call('external-review/export', 'POST', {path,range_expr});
      if (ctx.alive()) toast(`已导出 ${fmt(result.total)} 篇，其中 ${fmt(result.with_pdf)} 篇附 PDF。`);
    });
    on(el('externalImport'), async () => {
      const paths = await native('pick_files', true);
      if (!paths.length || !ctx.alive()) return;
      let imported = 0, unchanged = 0, first = '';
      const errors = [];
      for (const path of paths) {
        try {
          const result = await ctx.call('external-review/import', 'POST', {path});
          if (!ctx.alive()) return;
          imported += result.imported;
          unchanged += result.unchanged;
          first ||= result.first_source_id;
          errors.push(...result.errors.map(item => ({name:item.source_id, reason:item.reason})));
        } catch (error) {
          errors.push({name:path.split(/[\\/]/).at(-1), reason:error.message});
        }
      }
      if (!ctx.alive()) return;
      await queue.reset(queue.index);
      if (!ctx.alive()) return;
      modal('外部 AI 导入结果', `<p>已导入 ${fmt(imported)} 篇 · 已有相同结果 ${fmt(unchanged)} 篇 · 未导入 ${fmt(errors.length)} 项</p>
        ${errors.length ? '<ul>' + errors.map(e => `<li>${esc(e.name)} · ${esc(e.reason)}</li>`).join('') + '</ul>' : ''}`,
        first ? '查看第一篇' : '', async () => {
          const list = await ctx.call('records?' + new URLSearchParams({filter:'review', limit:1, anchor:first}));
          if (!ctx.alive()) return;
          queue.filter = 'review';
          queue.query = el('qSearch').value = '';
          await queue.reset(Math.max(0, list.position));
        });
    });
  }
  async function replace(file) {
    const d = data;
    if (!d) return;
    const path = file ? '' : (await native('pick_files',false))[0];
    if (!ctx.alive() || data !== d || (!path && !file)) return;
    const base = 'records/' + d.record.source_id + '/replace-body';
    const result = file ? await ctx.call(base+'/drop?'+new URLSearchParams({name:file.name,expected_pdf_sha256:d.record.pdf_sha256}),'POST',file)
      : await ctx.call(base,'POST',{path, expected_pdf_sha256:d.record.pdf_sha256});
    if (!ctx.alive() || data !== d) return;
    toast(result.files[0].status === 'ready' ? '正文已替换，体检通过。' : '正文已登记，请查看体检结果。');
    await queue.reset(queue.index);
  }
  function exclusion(open) {
    if (!data) return;
    if (!open) { tags = null; el('excludeHolder').replaceChildren(); return; }
    if (tags === null) {
      const saved = data.current.exclude_tags;
      tags = new Set(saved.length ? saved : data.record.ai_needs_review || data.record.ai_status !== 'exclude' ? [] : (data.ai.evidence||[]).filter(
        e => e.effect === 'excludes' && e.source_verified && (data.ai.rule_evaluations||[]).some(k =>
          k.rule_id === e.rule_id && k.validated && (!k.external_required || k.external_verified))).map(e => e.rule_id));
    }
    el('excludeHolder').innerHTML = `<div class="exclude-popover" id="excludePopover"><div class="review-head"><strong>确认排除理由</strong><span class="hint">Enter 确认 · Esc 取消</span></div><div class="tag-grid">${data.rules.map(k => `<button class="reason-tag ${tags.has(k.rule_id)?'selected':''}" data-tag="${k.rule_id}">${esc(k.rule_id)} ${esc(k.label)}</button>`).join('')}</div>
      <p class="review-copy" id="excludePreview">回填预览 · ${tags.size ? '否：'+data.rules.filter(k=>tags.has(k.rule_id)).map(k=>esc(k.label)).join('；') : '请选择至少一个排除标签。'}</p><div class="review-actions"><button class="btn btn-sm" id="cancelExcludeBtn">取消</button><button class="btn btn-danger btn-sm" id="confirmExcludeBtn" ${tags.size?'':'disabled'}>确认排除并跳篇</button></div></div>`;
    el('excludeHolder').querySelectorAll('[data-tag]').forEach(b => b.onclick = () => {
      if (tags.has(b.dataset.tag)) tags.delete(b.dataset.tag); else tags.add(b.dataset.tag);
      const scroll = b.parentElement.scrollTop, key = b.dataset.tag;
      exclusion(true);
      const button = el('excludePopover').querySelector('[data-tag="'+key+'"]');
      button.parentElement.scrollTop = scroll;
      button.focus({preventScroll:true});
    });
    el('cancelExcludeBtn').onclick = () => exclusion(false);
    el('confirmExcludeBtn').onclick = () => action(() => commit('exclude'));
  }
  function undoNotice(event, index) {
    const ref = undo = {sid:event.source_id,id:event.event_id,index};
    notice?.remove();
    notice = document.createElement('div');
    notice.className = 'toast';
    notice.innerHTML = `<span>已保存 · ${esc(labels[event.after.state])}</span> <button class="review-undo">Ctrl+Z 撤销</button>`;
    on(notice.querySelector('button'), () => action(() => revert(ref)));
    el('toastStack').append(notice);
    const node = notice; setTimeout(() => node.remove(),4000);
  }
  async function commit(state) {
    const d = data, index = queue.index, next = nextRow?.source_id, filter = queue.filter, query = queue.query;
    if (!d || (state === 'exclude' && !tags?.size)) return;
    const event = await ctx.call('records/'+d.record.source_id+'/decision','POST',{
      state, exclude_tags:state==='exclude' ? d.rules.filter(k=>tags.has(k.rule_id)).map(k=>k.rule_id) : [],
      note:el('noteInput').value, sync_note:el('syncNoteChk').checked, revision:d.revision, pdf_sha256:d.record.pdf_sha256,
      rules_sha256:d.rules_sha256, request_id:crypto.randomUUID()});
    if (!ctx.alive()) return;
    undoNotice(event,index);
    if (queue.filter === filter && queue.query === query && data === d) await queue.reload(next, index);
    else await queue.refreshCounts();
  }
  async function revert(ref = undo) {
    if (!ref) ref = await ctx.call('decisions/undo-target');
    if (!ref.id || !ctx.alive()) return;
    await ctx.call('records/'+ref.sid+'/decision/undo','POST',{event_id:ref.id,revision:ref.revision || ref.id,request_id:crypto.randomUUID()});
    if (!ctx.alive()) return;
    if (undo?.id === ref.id) undo = null;
    notice?.remove(); toast('已撤销，恢复上一裁决状态。');
    let located = await ctx.call('records?'+new URLSearchParams({filter:queue.filter,q:queue.query,anchor:ref.sid,limit:1}));
    if (!ctx.alive()) return;
    if (located.position < 0) {
      queue.filter = 'all'; queue.query = ''; el('qSearch').value = '';
      located = await ctx.call('records?'+new URLSearchParams({filter:'all',anchor:ref.sid,limit:1}));
    }
    if (ctx.alive()) await queue.reset(Math.max(0,located.position));
  }
  function keyboard(e) {
    if (!ctx.alive() || e.isComposing || e.defaultPrevented || !el('modalBackdrop').classList.contains('hidden')) return;
    if (e.target.closest?.('input,textarea,select,[contenteditable=true]')) return;
    const key = e.key.toLowerCase();
    if ((e.ctrlKey || e.metaKey) && key==='z') { e.preventDefault(); action(() => revert()); return; }
    if (e.ctrlKey || e.altKey || e.metaKey) return;
    if (data && tags === null && bodyShortcut(el('evidence'), e)) { e.preventDefault(); return; }
    if (!['1','2','3','enter','escape','j','k','arrowdown','arrowup'].includes(key)) return;
    if (key === 'enter' && tags === null && e.target.closest?.('button') && e.target !== document.body) return;
    e.preventDefault();
    action(async () => {
      if (tags !== null) {
        if (key==='escape') exclusion(false);
        else if (key==='enter') await commit('exclude');
        return;
      }
      if (key==='1') await commit('include');
      else if (key==='2') exclusion(true);
      else if (key==='3') await commit('pending');
      else if (['j','arrowdown','k','arrowup'].includes(key)) await queue.choose(queue.index + (key==='j'||key==='arrowdown' ? 1 : -1));
    });
  }
  async function poll() {
    if (polling || !ctx.alive()) return;
    polling = true;
    try {
      const value = await ctx.call('ai/status');
      if (!ctx.alive()) return;
      const last = job;
      job = value;
      const blocker = el('aiBlockerStatus');
      if (blocker) {
        blocker.textContent = blockerText(job.blocking_supplement);
        el('aiOpenBudget').hidden = Boolean(job.blocking_supplement);
        if (el('dialogConfirm')) el('dialogConfirm').hidden = !job.blocking_supplement;
      }
      const button = el('aiRunInfo');
      button.hidden = !job.id;
      button.textContent = job.state==='running' || job.state==='pausing' ? 'AI 初筛 '+job.processed+' / '+job.target : (reasons[job.reason] || '任务记录');
      if (previousJob === job.id+':running' && job.state==='stopped') {
        toast(button.textContent+' · 完成 '+job.success+' 篇，失败 '+job.failed_ids.length+' 篇。');
      }
      if (last.id && last.id === job.id && (last.processed !== job.processed || last.state !== job.state)) {
        const drafting = data && (el('noteInput').value !== data.current.note || el('syncNoteChk').checked !== data.current.sync_note);
        if (pendingActions || tags !== null || drafting) await queue.refreshCounts();
        else await queue.reload(data?.record.source_id, queue.index, job.state !== 'stopped');
      }
      previousJob = job.id+(job.state==='pausing' ? ':running' : ':'+job.state);
    } finally { polling = false; }
  }
  function jobInfo() {
    const running = ['running','pausing'].includes(job.state);
    const canRetry = Boolean(job.retryable_failed_ids?.length);
    const taskId = job.id;
    modal('AI 批量初筛',`<strong>${esc(running ? '正在运行' : reasons[job.reason] || '任务记录')}</strong>
      <p>已处理 ${job.processed} / ${job.target} 篇 · 已发请求 ${job.sent} 次 · 成功 ${job.success} 篇 · 失败 ${job.failed_ids?.length || 0} 篇</p>
      <p>已知用量估算 ${money(job.confirmed_micro_cny)} · 待核费用预留 ${money(job.unknown_micro_cny)}</p><p class="hint">篇数上限 ${job.limit} · 人民币上限 ${money(job.budget_micro_cny)} · ${esc(job.model)}</p>
      ${!running && canRetry ? '<button class="btn btn-sm" id="aiSkipFailed">跳过本轮失败篇</button>' : ''}`,
      running ? '已发出的请求结束后暂停' : canRetry ? '重试失败篇' : '',async () => {
        if (running) { await ctx.call('ai/pause','POST',{}); await poll(); } else budget(null,true);
      });
    if (!running && canRetry) on(el('aiSkipFailed'), async () => {
      job = await ctx.call('ai/dismiss-retry','POST',{task_id:taskId});
      if (!ctx.alive()) return;
      toast('已跳过本轮失败篇，失败记录仍可查看。');
      await poll();
      budget();
    });
  }
  function showBlocker(task, resume) {
    const canPause = task.kind === 'detect' && task.state === 'running';
    modal('初筛暂未开始',`<p id="aiBlockerStatus" role="status">${esc(blockerText(task))}</p>
      <p class="hint">${canPause ? '可让当前篇核查完成后暂停，本轮已完成的核查会保存。' : '补充材料任务结束后即可开始初筛。'}</p>
      <button class="btn btn-primary btn-sm" id="aiOpenBudget" hidden>设置 AI 初筛</button>`,
      canPause ? '当前篇核查结束后暂停' : '', async () => {
        const current = await ctx.call('supplements/detect/pause','POST',{task_id:task.id});
        if (!ctx.alive()) return;
        job = await ctx.call('ai/status');
        if (current.state === 'pausing' && job.blocking_supplement) showBlocker(job.blocking_supplement, resume);
        else resume();
      });
    on(el('aiOpenBudget'), resume);
  }
  function budget(ids=null,retry=false,draft=null) {
    if (['running','pausing'].includes(job.state)) return jobInfo();
    if (job.blocking_supplement) return showBlocker(job.blocking_supplement, () => budget(ids, retry, draft));
    if (retry && !job.retryable_failed_ids?.length) return jobInfo();
    const fixed = ids || retry;
    const initialScope = draft?.scope || '100';
    const scopes = [['50','先跑 50 篇'], ['100','先跑 100 篇'], ['200','先跑 200 篇'], ['all','全部未筛'],
      ['retry_ai',retryLabel()], ['range','指定原表编号区间']];
    const scopeInput = fixed ? '' : `<select class="input" id="aiScope" aria-label="运行范围">${scopes.map(([key,label]) =>
      `<option value="${key}"${key === initialScope ? ' selected' : ''}${key === 'retry_ai' && !retryCount ? ' disabled' : ''}>${esc(label)}</option>`).join('')}</select>
      <input class="input" id="aiRange" placeholder="例如 1-50,72" value="${esc(draft?.range_expr || '')}" ${initialScope === 'range' ? '' : 'hidden'}>`;
    const limit = draft?.max_records ?? (ids ? 1 : retry ? job.retryable_failed_ids.length : 100);
    modal(retry ? '重试失败篇' : ids ? '单篇 AI 初筛' : 'AI 批量初筛',
      `<div class="field"><strong>${fixed ? (ids ? '当前文献' : '上次失败文献') : '运行范围'}</strong>${scopeInput}</div>
      <label class="field">篇数上限<input class="input" id="aiLimit" type="number" min="1" step="1" value="${limit}"></label>
      <label class="field">人民币消费上限（元）<input class="input" id="aiBudget" type="number" min="0.000001" step="any" value="${esc(draft?.budget_cny ?? ctx.budget)}"></label>
      <p class="hint">按设置的模型单价在每次请求前预留费用，超时的请求保留预留额。模型为 ${esc(ctx.model)}。</p>`,
      retry || initialScope === 'retry_ai' ? '开始重跑' : '开始初筛', async () => {
        const scope = fixed ? 'all' : el('aiScope').value;
        const options = {scope, max_records:Number(el('aiLimit').value), budget_cny:el('aiBudget').value,
          range_expr:el('aiRange')?.value || '', ...(ids ? {source_ids:ids} : {})};
        try {
          job = await ctx.call('ai/'+(retry?'retry-failed':'start'),'POST',options);
        } catch (error) {
          const latest = await ctx.call('ai/status');
          if (ctx.alive() && latest.blocking_supplement) {
            job = latest;
            return showBlocker(latest.blocking_supplement, () => budget(ids, retry, options));
          }
          throw error;
        }
        previousJob = job.id+':running'; await poll();
      });
    if (!fixed) el('aiScope').onchange = e => {
      const s = e.target.value;
      el('aiRange').hidden = s !== 'range';
      el('aiLimit').value = s === 'retry_ai' ? Math.max(retryCount,1) :
        ['all','range'].includes(s) ? Math.max(lastTotal,1) : Number(s);
      el('dialogConfirm').textContent = s === 'retry_ai' ? '开始重跑' : '开始初筛';
    };
  }
  el('btnInclude').onclick = () => action(() => commit('include'));
  el('btnPending').onclick = () => action(() => commit('pending'));
  el('btnExclude').onclick = () => action(() => exclusion(true));
  el('toggleQueueBtn').onclick = () => {
    const narrow = window.matchMedia('(max-width:1000px)').matches;
    el('screenGrid').classList.toggle(narrow ? 'queue-drawer' : 'queue-collapsed');
  };
  el('aiBatchBtn').onclick = () => budget();
  el('externalReviewBtn').onclick = externalPanel;
  el('aiRunInfo').onclick = jobInfo;
  document.addEventListener('keydown',keyboard);
  ctx.cleanup(() => { clearInterval(timer); queue.dispose(); reader.dispose(); notice?.remove(); document.removeEventListener('keydown',keyboard); });
  let position = 0;
  if (target) {
    queue.filter = 'all';
    const list = await ctx.call('records?' + new URLSearchParams({filter:'all',limit:1,anchor:target.sid}));
    position = Math.max(0,list.position);
  }
  if (!ctx.alive()) return;
  await Promise.all([queue.reset(position), poll()]);
  if (ctx.alive()) timer = setInterval(() => poll().catch(e => { if (ctx.alive()) el('aiRunInfo').title=e.message; }),1200);
}
