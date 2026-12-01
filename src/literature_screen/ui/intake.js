import {el, native, saveExport, toast} from './client.js';
import {dropArea, esc, fmt, modal, on} from './project_ui.js';
import {bindHealth, bodyDetails, bodyNotices, handleHealth} from './body_health.js';

const labels = {ready:['ok','已就绪'], missing:['warn','待补正文'], anomaly:['danger','正文异常'], unobtainable:['neutral','无法取得']};
export function pdfResult(result) {
  const missed = result.files.filter(r => r.status === 'unmatched');
  const received = result.files.length - missed.length;
  if (missed.length) {
    modal('PDF 匹配结果', `<p>已归入 ${received} 份，${missed.length} 份待匹配。</p>${missed.map(r =>
      `<div class="diff-item"><strong>${esc(r.name)}</strong><p>${esc(r.reason)}</p></div>`).join('')}`);
  } else {
    const anomaly = result.files.filter(r => r.status === 'anomaly').length;
    toast(`已归入 ${received} 份 PDF，${received-anomaly} 份就绪，${anomaly} 份待核。`);
  }
}

export async function renderIntake(ctx, state) {
  const limit = 50;
  const query = new URLSearchParams({filter:state.filter, offset:state.offset, limit});
  const data = await ctx.call('intake/records?' + query);
  if (!ctx.alive()) return;
  const s = data.stats;
  ctx.count(s.total);
  ctx.title('文献库与入库', '', '<button class="btn btn-sm" id="exportMissingBtn">↓ 导出缺失清单 (.xlsx)</button>');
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
      <div class="dropzone" id="pdfDrop"><strong>导入清单与本地 PDF</strong><p>支持导入 Excel / DOI 清单，或批量拖入本地 PDF 自动匹配。</p>
      <div class="project-actions"><button class="btn btn-sm" id="importXlsxBtn">导入清单</button><button class="btn btn-sm" id="dropPdfBtn">批量添加 PDF</button>
      <button class="btn btn-ghost btn-sm" id="scansciBtn" title="配置 ScanSci">ScanSci 补缺</button></div></div></div>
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
  on(el('scansciBtn'), () => ctx.settings());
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
        ctx.watchJob(job); toast('已开始导入，侧栏显示体检进度。');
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
  async function upload(paths, row) {
    if (paths.length && ctx.alive()) {
      const r = row ? await ctx.call('records/'+row.source_id+'/replace-body','POST',
        {path:paths[0], expected_pdf_sha256:row.pdf_sha256 || ''}) : await ctx.call('import/pdfs', 'POST', {paths});
      if (ctx.alive()) { await ctx.refresh(); pdfResult(r); }
    }
  }
  on(el('dropPdfBtn'), async () => upload(await native('pick_files', true)));
  dropArea(el('pdfDrop'), async files => {
    const results = [];
    for (const file of files) {
      if (!/\.pdf$/i.test(file.name)) throw new Error('请拖入 PDF 文件。');
      const r = await ctx.call('import/pdfs/drop?name=' + encodeURIComponent(file.name), 'POST', file);
      results.push(...r.files);
    }
    if (ctx.alive()) { await ctx.refresh(); pdfResult({files:results}); }
  });
  async function replace(r) {
    const paths = await native('pick_files', false);
    if (!paths.length || !ctx.alive()) return;
    if (r.pdf_sha256) modal('替换当前正文', `<p>重新体检 #${esc(r.number)} 的新正文，旧版 AI 判断将标记为待复核。</p>`,
      '确认替换', () => upload(paths,r));
    else await upload(paths,r);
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
}
