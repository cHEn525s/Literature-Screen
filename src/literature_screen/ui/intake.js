import {el, native, saveExport, toast} from './client.js';
import {closeModal, dropArea, esc, fmt, modal, on} from './project_ui.js';
import {bindHealth, bodyDetails, bodyNotices, handleHealth} from './body_health.js';

const labels = {ready:['ok','已就绪'], missing:['warn','待补正文'], anomaly:['danger','正文异常'], unobtainable:['neutral','无法取得']};
const pdfStates = {ready:'入库就绪', anomaly:'入库待核', reused:'已存在', unmatched:'未匹配',
  conflict:'已有不同版本', error:'未导入'};

export function pdfSummary(result) {
  const counts = {};
  for (const file of result.files) counts[file.status] = (counts[file.status] || 0) + 1;
  return Object.entries(pdfStates).filter(([key]) => counts[key]).map(([key, label]) =>
    `${label} ${fmt(counts[key])} 份`).join(' · ');
}

export function pdfResult(result, showDetails = false, openRecord) {
  const attention = result.files.filter(r => !['ready', 'reused'].includes(r.status));
  const summary = pdfSummary(result);
  if (!showDetails && !attention.length) { toast(summary); return; }
  const entry = r => {
    const candidate = r.candidate_source_id;
    const record = candidate || r.source_id;
    return `<div class="diff-item"><strong>${esc(r.name)}</strong><div class="hint">${esc(pdfStates[r.status])}</div>
      ${r.reason ? `<p>${esc(r.reason)}</p>` : ''}
      ${candidate ? `<p class="hint">文件名指向 ${esc(r.candidate_title || candidate)}，请人工核对。</p>` : ''}
      ${openRecord && record ? `<p><button class="btn btn-sm" data-pdf-record="${esc(record)}">${candidate ? '核对候选文献' : '定位文献'}</button></p>` : ''}</div>`;
  };
  const accepted = result.files.filter(r => ['ready', 'reused'].includes(r.status));
  modal('PDF 导入结果', `<p>${esc(summary)}</p>${attention.map(entry).join('')}
    ${accepted.length ? `<details><summary>已入库或已有原件 · ${fmt(accepted.length)} 份</summary>
      ${accepted.map(entry).join('')}</details>` : ''}`);
  for (const button of el('modalBox').querySelectorAll('[data-pdf-record]')) on(button, () => {
    closeModal();
    return openRecord(button.dataset.pdfRecord);
  });
}

export async function renderIntake(ctx, state) {
  const limit = 50;
  const query = new URLSearchParams({filter:state.filter, offset:state.offset, limit});
  const data = await ctx.call('intake/records?' + query);
  if (!ctx.alive()) return;
  const s = data.stats;
  ctx.count(s.total);
  ctx.title('文献库与入库', '<span class="hint" id="intakeJobStatus" role="status"></span>',
    '<button class="btn btn-sm" id="exportMissingBtn">↓ 导出缺失清单 (.xlsx)</button>');
  const stat = (name, value, sub, tone) => `<div class="stat-card"><span class="stat-label">${name}</span>
    <span class="stat-val" ${tone ? `style="color:var(--${tone})"` : ''}>${fmt(value)}</span><span class="stat-sub">${sub}</span></div>`;
  const filters = [['missing','待补正文'],['anomaly','正文异常'],['unobtainable','无法取得'],['all','全部']];
  const row = r => `<tr data-intake-record="${esc(r.source_id)}"><td><strong>#${esc(r.number)}</strong><div class="hint">${esc(r.pmid)}</div></td>
    <td><div class="paper-title-cell">${esc(r.title || r.doi || '待补题名')}</div><div class="hint">DOI: ${esc(r.doi || '—')}</div>
      ${bodyNotices(r.body_health)}</td>
    <td><span class="status-dot ${r.ai_eligible ? 'ok' : r.report_type === 'protocol' ? 'warn' : labels[r.body_status][0]}">${r.report_type === 'protocol' ? '研究方案' : r.ai_eligible && r.body_status === 'anomaly' ? '已复核' : labels[r.body_status][1]}</span></td><td><div class="project-actions">
      <button class="btn btn-sm" data-pub="${esc(r.source_id)}" ${r.doi || r.pmid ? '' : 'disabled'}>↗ 出版社</button>
      ${r.body_health?.issues.length || r.body_health?.confirmed.length || r.body_health?.manual ? '<button class="btn btn-sm" data-health-detail>体检详情</button>' : '<button class="btn btn-sm" data-fill>替换 PDF</button>'}</div></td></tr>`;
  ctx.content(`<div class="stat-grid">${stat('文献总数',s.total,'当前批次','')}${stat('正文就绪',s.ready,'自动校验通过','ok')}
    ${stat('正文异常',s.anomaly,'错配 · 缺页 · 扫描件','danger')}${stat('待补正文',s.missing,'缺失 PDF','warn')}</div>
    <div class="import-hero"><div class="dropzone primary-dz"><div class="field-head"><strong>导入 Literature-Desk 交付包</strong><span class="pill pill-brand">推荐</span></div>
      <p>选择交付目录，自动关联题录、正文 PDF 与状态校验。</p><div><button class="btn btn-primary btn-sm" id="importLitDeskBtn">选择交付文件夹…</button></div></div>
      <div class="dropzone" id="pdfDrop"><strong>导入清单与本地 PDF</strong>
      <p>${s.total ? '选择整个正文文件夹、选择多份文件，或拖入 PDF。按 DOI、PMID 或题名自动匹配。' : '先导入 Excel 或 DOI 清单，再添加对应的正文 PDF。'}</p>
      <div class="project-actions"><button class="btn btn-sm" id="importXlsxBtn">导入清单</button>
      <button class="btn btn-primary btn-sm" id="pdfFolderBtn">导入 PDF 文件夹…</button>
      <button class="btn btn-sm" id="dropPdfBtn">选择 PDF 文件…</button></div>
      <div class="project-actions" id="pdfImportFeedback" hidden><span class="hint" id="pdfImportStatus" role="status"></span>
      <button class="btn btn-sm" id="pdfImportResult" hidden>查看结果</button></div></div></div>
    <div class="card"><div class="card-head"><div class="filter-head"><h3>待处理文献</h3><div class="filter-chips">${filters.map(([k,t]) =>
      `<button class="chip ${state.filter === k ? 'active' : ''}" data-filter="${k}">${t}</button>`).join('')}</div></div>
      <button class="btn btn-sm" id="completeManualBtn" ${s.missing ? '' : 'disabled'}>标记剩余缺件为无法取得</button></div>
      <table class="data-table intake-table"><thead><tr><th style="width:96px">编号 / PMID</th><th>文献题名</th><th style="width:108px">状态</th><th class="action-col" style="width:205px">操作</th></tr></thead>
      <tbody>${data.rows.map(row).join('') || '<tr><td colspan="4" class="page-message">此队列暂无文献</td></tr>'}</tbody></table>
      <div class="intake-footer"><span class="hint">${data.count ? `${state.offset+1}–${state.offset+data.rows.length} / ${fmt(data.count)} 篇` : '0 篇'}</span>
      <div class="project-actions"><button class="btn btn-sm" id="prevRows" ${state.offset ? '' : 'disabled'}>上一页</button>
      <button class="btn btn-sm" id="nextRows" ${state.offset + limit < data.count ? '' : 'disabled'}>下一页</button></div></div></div>`);
  document.querySelectorAll('[data-filter]').forEach(b => on(b, () => { state.filter = b.dataset.filter; state.offset = 0; return ctx.refresh(); }));
  on(el('prevRows'), () => { state.offset -= limit; return ctx.refresh(); });
  on(el('nextRows'), () => { state.offset += limit; return ctx.refresh(); });
  on(el('exportMissingBtn'), () => saveExport(ctx.base + 'intake/missing-pdfs.xlsx','缺失PDF清单.xlsx'));

  on(el('importLitDeskBtn'), async () => {
    const folder = await native('pick_directory');
    if (!folder || !ctx.alive()) return;
    const p = await ctx.call('import/litdesk', 'POST', {folder_path:folder, preview:true});
    if (!ctx.alive()) return;
    const tree = `${p.name}/\n├─ 分组汇总.csv\n├─ 逐条结果.jsonl    ${fmt(p.records)} 条文献\n├─ 正文PDF/         ${fmt(p.obtained)} 条已取得\n└─ 未下载题录/`;
    modal('一键导入 Literature-Desk 交付包', `<div class="tree-box">${esc(tree)}</div>
      <span class="hint">交接记录含 ${fmt(p.review)} 条待核，其中 ${fmt(p.wrong_attachment)} 条标记为错件。确认后在后台核对原件指纹并体检。</span>`,
      '确认导入此交付包', async () => {
        const job = await ctx.call('import/litdesk', 'POST', {folder_path:folder, manifest_sha256:p.manifest_sha256});
        ctx.watchJob(job); toast('已开始导入，顶栏显示体检进度。');
      });
  });

  async function previewList(path, sheet) {
    const p = await ctx.call('import/list', 'POST', {path, sheet});
    if (!ctx.alive()) return;
    const options = p.sheets.map(name => `<option ${name === p.sheet ? 'selected' : ''}>${esc(name)}</option>`).join('');
    modal('核对导入清单', `<strong>${esc(p.name)}</strong>${options ? `<label class="field">工作表<select class="input" id="listSheet">${options}</select></label>` : ''}
      <div>${fmt(p.summary.records)} 条记录 · ${fmt(p.summary.unique_dois)} 个唯一 DOI · ${fmt(p.summary.pending_records)} 条元数据待核</div>
      ${p.sample.map(r => `<div class="hint">${esc(r.title || r.doi || r.source_id)}</div>`).join('')}`, '确认导入清单', async () => {
        const result = await ctx.call('import/list', 'POST', {preview_id:p.preview_id});
        toast(`新增 ${result.added} 条，复用 ${result.reused} 条。`);
        state.offset = 0;
        await ctx.refresh();
      });
    if (el('listSheet')) el('listSheet').onchange = async e => {
      el('dialogConfirm').disabled = true;
      try { await previewList(path,e.target.value); } catch (error) { toast(error.message); }
    };
  }
  on(el('importXlsxBtn'), async () => { const [path] = await native('pick_files', false); if (path) await previewList(path); });
  let picking = false;
  let job = ctx.intakeJob() || {};
  const pdfButtons = [el('pdfFolderBtn'), el('dropPdfBtn')];
  const resultBtn = el('pdfImportResult');
  const importing = () => picking || job.state === 'running' || state.pdfDropJob?.state === 'running';
  function showJob(update = job) {
    job = update;
    const running = job.state === 'running';
    el('intakeJobStatus').textContent = running && job.kind === 'litdesk' ?
      `交接包体检 ${fmt(job.done)} / ${fmt(job.total)}` : '';
    for (const button of pdfButtons) button.disabled = !s.total || importing();
    const pdf = state.pdfDropJob || (job.kind === 'pdfs' ? job : {});
    let status = '';
    if (pdf.state === 'running') status = !pdf.total ? '正在查找文件夹中的 PDF…' :
      pdf.done === pdf.total ? `已处理 ${fmt(pdf.total)} 份 PDF，正在保存结果…` :
        `正在处理 PDF · ${fmt(pdf.done)} / ${fmt(pdf.total)}`;
    if (pdf.state === 'done') status = `已处理 ${fmt(pdf.total)} 份 PDF · ${pdfSummary(pdf.result)}`;
    if (pdf.state === 'error') status = pdf.error;
    el('pdfImportStatus').textContent = status;
    el('pdfImportFeedback').hidden = !status;
    resultBtn.hidden = pdf.state !== 'done';
    resultBtn.onclick = () => pdfResult(pdf.result, true, ctx.openScreen);
  }
  async function choosePdf(folder) {
    if (importing() || !s.total) return;
    picking = true;
    showJob();
    try {
      const body = folder ? {folder_path:await native('pick_directory')} : {paths:await native('pick_files', true, 'pdf')};
      if (!ctx.alive() || (!body.folder_path && !body.paths?.length)) return;
      const next = await ctx.call('import/pdfs/batch', 'POST', body);
      state.pdfDropJob = null;
      ctx.watchJob(next);
    } catch (error) {
      toast(error.message);
    } finally {
      picking = false;
      if (ctx.alive()) showJob();
    }
  }
  pdfButtons[0].onclick = () => choosePdf(true);
  pdfButtons[1].onclick = () => choosePdf(false);
  dropArea(el('pdfDrop'), async files => {
    if (!s.total) throw new Error('请先导入本项目的文献清单。');
    if (importing()) throw new Error('正文导入正在进行，请稍后再试。');
    if (!files.some(file => /\.pdf$/i.test(file.name))) throw new Error('请拖入 PDF 文件，或点击「导入 PDF 文件夹」。');
    const results = [];
    state.pdfDropJob = {state:'running', done:0, total:files.length};
    showJob();
    for (const file of files) {
      try {
        if (!/\.pdf$/i.test(file.name)) throw new Error('请选择 PDF 文件。');
        const r = await ctx.call('import/pdfs/drop?name=' + encodeURIComponent(file.name), 'POST', file);
        results.push(...r.files);
      } catch (error) {
        results.push({name:file.name, status:'error', reason:error.message});
      }
      state.pdfDropJob.done += 1;
      if (ctx.alive()) showJob();
    }
    state.pdfDropJob = {state:'done', total:files.length, result:{files:results}};
    if (ctx.alive()) { state.offset = 0; showJob(); await ctx.refresh(); }
  });
  async function replace(r) {
    const paths = await native('pick_files', false, 'pdf');
    if (!paths.length || !ctx.alive()) return;
    const upload = async () => {
      const result = await ctx.call('records/'+r.source_id+'/replace-body','POST',
        {path:paths[0], expected_pdf_sha256:r.pdf_sha256 || ''});
      if (ctx.alive()) { await ctx.refresh(); pdfResult(result); }
    };
    if (r.pdf_sha256) modal('替换当前正文', `<p>重新体检 #${esc(r.number)} 的新正文，旧版 AI 判断将标记为待复核。</p>`,
      '确认替换', upload);
    else await upload();
  }
  for (const [index, node] of Array.from(document.querySelectorAll('[data-intake-record]')).entries()) {
    const row = data.rows[index];
    const refreshed = action => action === 'manual' ? ctx.openScreen(row.source_id) : ctx.refresh();
    const act = (action, issue) => handleHealth(ctx,row,action,issue,() => replace(row),refreshed);
    bindHealth(node,act);
    const fill = node.querySelector('[data-fill]');
    if (fill) on(fill, () => replace(row));
    const detail = node.querySelector('[data-health-detail]');
    if (detail) on(detail, async () => {
      const record = await ctx.call('records/'+row.source_id);
      if (!ctx.alive()) return;
      modal('正文体检', bodyDetails(record,true));
      const modalBody = el('modalBox');
      const details = modalBody.querySelector('details');
      if (details) details.open = true;
      bindHealth(modalBody,act,page => {
        el('dialogCancel').click();
        return ctx.openScreen(row.source_id,page);
      });
    });
  }
  document.querySelectorAll('[data-pub]').forEach(b => on(b, async () => {
    const r = data.rows.find(r => r.source_id === b.dataset.pub);
    await ctx.call('intake/watch','POST',{source_id:r.source_id});
    await native('open_url', r.doi ? 'https://doi.org/' + r.doi : 'https://pubmed.ncbi.nlm.nih.gov/' + encodeURIComponent(r.pmid) + '/');
  }));
  on(el('completeManualBtn'), () => modal('标记剩余缺件', `<p>将本项目 ${fmt(s.missing)} 篇待补正文标记为「无法取得」。</p>`,
    '确认标记', async () => {
      const r = await ctx.call('intake/manual-complete','POST',{confirmed:true});
      state.offset = 0; await ctx.refresh(); toast('已标记 ' + r.changed + ' 篇');
    }));
  return showJob;
}
