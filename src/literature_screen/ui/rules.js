import {el, native, saveExport, toast} from './client.js';
import {dropArea, esc, modal, on} from './project_ui.js';

function differenceText(value) {
  return typeof value === 'string' ? value : value.label + ' · ' + value.target_clause;
}
export async function renderRules(ctx) {
  const data = await ctx.call('rules');
  if (!ctx.alive()) return;
  const pack = data.pack;
  ctx.title('项目规则', `<span class="pill pill-brand">${esc(pack.name)}</span>`,
    '<button class="btn btn-sm" id="exportYamlBtn">↓ 导出规则 (.yaml)</button>');
  ctx.content(`<div class="import-hero">
    <div class="dropzone primary-dz" id="ruleDrop"><strong>导入 Word 规则文档 (.docx / .md)</strong>
      <p>导入课题组筛选说明，自动解析为 16 条结构化规则供核对应用。</p>
      <div><button class="btn btn-primary btn-sm" id="wordDropBtn">选择规则文档…</button></div></div>
    <div class="dropzone"><strong>模板与规则包</strong><p>切换内置模板，或导入已有 <code>.yaml</code> 规则文件。</p>
      <div class="project-actions"><button class="btn btn-sm" id="tplLung">肺癌 RCT 模板</button><button class="btn btn-sm" id="tplMulti">泛肿瘤多癌种 v1</button>
      <button class="btn btn-sm" id="importYamlBtn">导入 .yaml</button></div></div></div>
    <div class="card"><div class="card-head"><h3>生效条款</h3><span class="hint">共 16 项 · 点击条款可编辑</span></div>
      <table class="data-table"><thead><tr><th style="width:74px">编号</th><th style="width:84px">类型</th><th style="width:170px">条款名称</th><th>筛选标准</th></tr></thead>
      <tbody>${pack.rules.map(r => `<tr><td><strong>${r.rule_id}</strong></td><td><span class="status-dot ${r.type === 'inclusion' ? 'ok' : 'danger'}">${r.type === 'inclusion' ? '纳入' : '排除'}</span></td>
      <td><strong>${esc(r.label)}</strong></td><td><button class="rule-cell" data-edit="${r.rule_id}" title="编辑条款">${esc(r.target_clause)}</button></td></tr>`).join('')}</tbody></table></div>
    <div class="card"><div class="card-head"><h3>附件保留口径</h3><button class="btn btn-sm" id="editPolicy">编辑</button></div>
    <div class="card-body">${esc(pack.attachment_policy)}</div></div>`);

  const showDiff = draft => {
    if (!ctx.alive()) return;
    const diff = draft.diff.map(d => `<div class="diff-item"><strong>${esc(d.id)}</strong>
      <p class="hint">原：${esc(differenceText(d.before))}</p><p class="diff-new">新：${esc(differenceText(d.after))}</p></div>`).join('');
    modal('核对项目规则变更', `<strong>16 条规则 · ${draft.diff.length} 项差异</strong>${diff || '<p>与当前项目规则一致。</p>'}`,
      draft.diff.length ? '确认应用为本项目规则' : '', async () => {
        await ctx.call('rules', 'PUT', {preview_id: draft.preview_id, confirmed: true});
        toast('项目规则已应用');
        await ctx.refreshProjects();
      });
  };
  async function preview(payload) { showDiff(await ctx.call('rules/preview', 'POST', {base_sha256:data.sha256, ...payload})); }
  async function parseFile(file, path) {
    if (file && !/\.(docx|md)$/i.test(file.name)) throw new Error('请拖入 .docx 或 .md 规则文档。');
    const name = file?.name || path.split(/[\\/]/).at(-1);
    modal('解析规则文档', `<p>将「${esc(name)}」发送给当前配置的 ${esc(ctx.model)}，解析为 16 条规则和附件保留口径。</p>`,
      '开始解析', async () => {
        el('dialogConfirm').textContent = '正在解析…';
        try {
          const draft = file ? await ctx.call('rules/parse-word/drop?name=' + encodeURIComponent(file.name), 'POST', file)
            : await ctx.call('rules/parse-word', 'POST', {path});
          showDiff(draft);
        } finally { if (el('dialogConfirm')?.textContent === '正在解析…') el('dialogConfirm').textContent = '开始解析'; }
      });
  }
  on(el('wordDropBtn'), async () => { const [path] = await native('pick_files', false); if (path) await parseFile(null, path); });
  dropArea(el('ruleDrop'), async files => {
    if (files.length !== 1) throw new Error('请每次拖入一份规则文档。');
    await parseFile(files[0]);
  });
  on(el('tplLung'), () => preview({template:'lung-rct-v1'}));
  on(el('tplMulti'), () => preview({template:'multi-rct-v1'}));
  on(el('importYamlBtn'), async () => { const [path] = await native('pick_files', false); if (path) await preview({path}); });
  on(el('exportYamlBtn'), () => saveExport(ctx.base + 'rules/export.yaml', '项目规则.yaml'));
  function edit(rid) {
    const candidate = structuredClone(pack);
    const row = candidate.rules.find(r => r.rule_id === rid);
    const label = row ? `<label class="field">条款名称<input class="input" id="clauseLabel" value="${esc(row.label)}"></label>` : '';
    modal(row ? '编辑条款 ' + rid : '编辑附件保留口径',
      `${label}<label class="field">${row ? '筛选标准' : '附件保留口径'}<textarea class="input" id="clauseText">${esc(row?.target_clause || pack.attachment_policy)}</textarea></label>`,
      '预览差异', async () => {
        if (row) { row.label = el('clauseLabel').value; row.target_clause = el('clauseText').value; }
        else candidate.attachment_policy = el('clauseText').value;
        await preview({pack:candidate});
      });
  }
  document.querySelectorAll('[data-edit]').forEach(b => on(b, () => edit(b.dataset.edit)));
  on(el('editPolicy'), () => edit(null));
}
