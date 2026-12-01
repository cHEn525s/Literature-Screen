import {el, native, toast} from './client.js';
import {esc, fmt, modal, on} from './project_ui.js';

const formatTime = value => String(value || '').slice(0, 19).replace('T', ' ');

function directoryTree(paths) {
  const root = new Map();
  for (const path of paths) {
    let folder = root;
    for (const part of path.split('/')) {
      if (!folder.has(part)) folder.set(part, new Map());
      folder = folder.get(part);
    }
  }
  const lines = ['package.zip'];
  function visit(folder, prefix) {
    let index = 0;
    for (const [name, children] of folder) {
      const last = ++index === folder.size;
      lines.push(prefix + (last ? '└─ ' : '├─ ') + name + (children.size ? '/' : ''));
      visit(children, prefix + (last ? '   ' : '│  '));
    }
  }
  visit(root, '');
  return lines.join('\n');
}

export async function renderDelivery(ctx) {
  let options = {}, ticket = 0;
  async function refresh() {
    const seq = ++ticket;
    const p = await ctx.call('delivery/preview?'+new URLSearchParams(options));
    if (!ctx.alive() || seq !== ticket) return;
    const c = p.counts, current = p.releases.find(r=>r.token===p.token);
    const releaseLabel = !p.ok ? '待处理' : current ? (current.status==='submitted'?'已实际提交':'已打包待提交') : '可打包';
    const hints = {records:'逐条核对入库清单、回填行与当前裁决版本', bodies:fmt(c.bodies)+' 份正文进入交付包',
      attachments:fmt(c.attachments)+' 份实际结果或混合结果附件进入交付包', missing:fmt(c.disclosed)+' 篇纳入记录已标注缺件'};
    ctx.title('交付与导出','',`<button class="btn btn-sm" id="recheckBtn">重新对账</button><button class="btn btn-primary btn-sm" id="exportZipBtn" ${p.ok?'':'disabled'}>导出交付 ZIP</button>`);
    const stat = (label,num,sub)=>`<div class="stat-card"><span class="stat-label">${label}</span><span class="stat-val">${num}</span><span class="stat-sub">${sub}</span></div>`;
    ctx.content(`<div class="stat-grid">${stat('最终纳入',fmt(c.include),fmt(c.bodies)+' 份正文')}${stat('最终排除',fmt(c.exclude),'保留排除短因')}
      ${stat('待核实',fmt(c.pending),fmt(c.unreviewed)+' 篇尚未裁决')}${stat('交付状态','<span style="font-size:18px">'+releaseLabel+'</span>',fmt(c.attachments)+' 份保留类附件')}</div>
      <section class="card"><div class="card-head"><h3>导出前检查</h3><span class="status-dot ${p.ok?'ok':'warn'}">${p.ok?'全部通过':fmt(p.errors.length)+' 项待处理'}</span></div>
      <div class="card-body">${p.checks.map(k=>`<div class="check-row"><div><strong>${esc(k.name)}</strong><div class="hint">${esc(hints[k.key])}</div></div>
        <span class="status-dot ${k.issues?'warn':'ok'}">${k.issues ? fmt(k.issues)+' 项待处理' : '通过'}</span></div>`).join('')}
      ${p.errors.length ? `<details><summary>查看待处理记录（${fmt(p.errors.length)}）</summary><div class="delivery-issues">${p.errors.map(e=>`<div class="check-row"><span>${esc(e.source_id || '项目')}</span><span>${esc(e.problem)}</span></div>`).join('')}</div></details>` : ''}
      <div class="project-actions"><button class="btn btn-sm" id="deliveryCols">选择回填位置</button>${p.handoff ? '<button class="btn btn-sm" id="deliveryOriginal">绑定全量原始 Excel 工作簿</button>' : ''}
      <span class="hint">${p.targets.map(t=>esc(t.sheet)+' · '+esc(t.column)+' 列').join('，')}</span></div></div></section>
      <div class="import-hero"><section class="card"><div class="card-head"><h3>交付包目录预览</h3></div><div class="card-body"><div class="tree-box delivery-tree">${p.tree.length ? esc(directoryTree(p.tree)) : '暂无文件'}</div></div></section>
      <section class="card"><div class="card-head"><h3>Excel 回填抽样预览</h3><span class="hint">在副本中回填</span></div><div class="delivery-sample"><table class="data-table"><thead><tr><th>编号与位置</th><th>回填内容</th></tr></thead><tbody>
      ${p.rows.map(r=>`<tr><td>#${esc(r.number)}<div class="hint">${esc(r.cell || '待绑定')}</div></td><td>${esc(r.text)}<div class="hint">${r.paths.map(esc).join('<br>')}</div></td></tr>`).join('')}</tbody></table></div></section></div>
      ${p.releases.length ? `<section class="card"><div class="card-head"><h3>交付版本</h3></div><div class="card-body">${p.releases.map((r,i)=>`<div class="check-row"><div><strong>${esc(formatTime(r.created_at))}</strong>
      <div class="hint">${r.token===p.token?'当前结果':'历史快照'} · ${r.status==='submitted'?'已实际提交':'已打包待提交'} · ${esc(r.release_id.slice(0,8))}</div></div><div class="project-actions">
      <button class="btn btn-sm" data-open="${i}">打开 ZIP</button>${r.status==='prepared'?`<button class="btn btn-sm" data-submit="${i}">登记已实际提交</button>`:''}</div></div>`).join('')}</div></section>`:''}`);
    on(el('recheckBtn'),refresh);
    on(el('exportZipBtn'),async()=>{
      const r=await ctx.call('delivery/export','POST',{...options,token:p.token});
      if (ctx.alive()) { await refresh(); toast('已校验交付 ZIP · '+r.release_id.slice(0,8)); }
    });
    on(el('deliveryCols'),()=>modal('选择回填位置',`<label class="field">工作表（留空沿用原表登记）<input class="input" id="deliverySheet" value="${esc(options.sheet || '')}"></label>
      <label class="field">结果列（留空自动定位「是否纳入」）<input class="input" id="deliveryCol" maxlength="5" placeholder="例如 I" value="${esc(options.result_col || '')}"></label>`,'查看预览',async()=>{
      options={sheet:el('deliverySheet').value.trim(),result_col:el('deliveryCol').value.trim()};await refresh();
    }));
    if (el('deliveryOriginal')) on(el('deliveryOriginal'),async()=>{
      const [path]=await native('pick_files',false);
      if(path && ctx.alive()) {
        const binding = await ctx.call('delivery/source','POST',{path,sheet:options.sheet || ''});
        await refresh();
        toast(`已按${binding.method==='sha256'?'原表指纹':'来源记录号'}绑定 ${fmt(binding.matched)} 条记录`);
      }
    });
    document.querySelectorAll('[data-open]').forEach(b=>on(b,()=>native('open_external_file',p.releases[Number(b.dataset.open)].zip_path)));
    document.querySelectorAll('[data-submit]').forEach(b=>on(b,()=>{
      const r=p.releases[Number(b.dataset.submit)];
      modal('登记已实际提交',`<p>确认已经对外提交 ${esc(formatTime(r.created_at))} 生成的交付包？</p><span class="hint">版本 ${esc(r.release_id)} · ZIP 指纹 ${esc(r.zip_sha256.slice(0,16))}…</span>`,'确认已实际提交',async()=>{
        await ctx.call('delivery/submitted','POST',{release_id:r.release_id,zip_sha256:r.zip_sha256,confirmed:true});await refresh();
      });
    }));
  }
  await refresh();
}

