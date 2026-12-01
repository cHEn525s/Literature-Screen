import {api, el, toast} from './client.js';

export const esc = value => String(value ?? '').replace(/[&<>"']/g, c => (
  {'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
export const fmt = n => Number(n || 0).toLocaleString('en-US');
export const on = (node, fn) => {
  node.onclick = async event => {
    if (node.disabled) return;
    node.disabled = true;
    try { await fn(event); } catch (error) { toast(error.message); }
    finally { node.disabled = false; }
  };
};

let releaseModal;
export function closeModal() { releaseModal?.(); }
export function modal(title, body, label, confirm, danger = false) {
  closeModal();
  const previous = document.activeElement;
  const box = el('modalBox'), backdrop = el('modalBackdrop');
  box.innerHTML = `<div class="modal-head"><h3 id="modalTitle">${esc(title)}</h3><button class="btn btn-ghost btn-sm" id="modalCloseBtn" aria-label="关闭">✕</button></div>
    <div class="modal-body">${body}<div class="status-dot danger" id="modalError" role="alert" hidden></div></div>
    <div class="modal-foot"><button class="btn" id="dialogCancel">${label ? '取消' : '关闭'}</button>${label ? `<button class="btn ${danger ? 'btn-danger' : 'btn-primary'}" id="dialogConfirm">${esc(label)}</button>` : ''}</div>`;
  backdrop.classList.remove('hidden');
  el('shell').inert = true;
  let pending = false;
  const dismiss = () => { if (!pending) closeModal(); };
  const keyboard = e => {
    if (e.key === 'Escape') dismiss();
    if (e.key !== 'Tab') return;
    const focusable = [...box.querySelectorAll('input,select,button,textarea')].filter(x => !x.disabled && !x.hidden);
    if (focusable.length && e.shiftKey && document.activeElement === focusable[0]) {
      e.preventDefault(); focusable.at(-1).focus();
    } else if (focusable.length && !e.shiftKey && document.activeElement === focusable.at(-1)) {
      e.preventDefault(); focusable[0].focus();
    }
  };
  document.addEventListener('keydown', keyboard);
  backdrop.onclick = e => { if (e.target === backdrop) dismiss(); };
  el('dialogCancel').onclick = el('modalCloseBtn').onclick = dismiss;
  const close = () => {
    releaseModal = null;
    document.removeEventListener('keydown', keyboard);
    backdrop.onclick = null;
    backdrop.classList.add('hidden');
    box.replaceChildren();
    el('shell').inert = false;
    previous?.focus();
  };
  releaseModal = close;
  if (label) el('dialogConfirm').onclick = async () => {
    if (pending) return;
    const button = el('dialogConfirm');
    pending = button.disabled = true;
    el('modalError').hidden = true;
    try {
      await confirm();
      if (releaseModal === close) close();
    } catch (error) {
      if (releaseModal === close) { el('modalError').textContent = error.message; el('modalError').hidden = false; }
    } finally { pending = button.disabled = false; }
  };
  (box.querySelector('input,textarea,select') || el('dialogCancel')).focus();
}

export function dropArea(node, handle) {
  node.ondragover = event => { event.preventDefault(); event.dataTransfer.dropEffect = 'copy'; node.classList.add('dragging'); };
  node.ondragleave = () => node.classList.remove('dragging');
  node.ondrop = async event => {
    event.preventDefault();
    node.classList.remove('dragging');
    try { await handle([...event.dataTransfer.files]); } catch (error) { toast(error.message); }
  };
}

export function manage(desk) {
  const p = desk.current();
  const panel = `<div class="project-actions"><button class="btn btn-primary" id="newProject">新建项目</button>${p ?
    '<button class="btn" id="renameProject">重命名</button><button class="btn" id="deleteProject">删除项目</button>' : ''}</div>`;
  modal('管理项目', `${p ? `<strong>${esc(p.name)}</strong><span class="hint">${esc(p.project_id)}</span>` : '<p>创建批次项目后即可导入文献。</p>'}${panel}`);
  el('newProject').onclick = () => modal('新建项目', `<label class="field">项目名称<input class="input" id="projectName" maxlength="100"></label>
    <label class="field">项目规则<select class="input" id="initialRules"><option value="multi-rct-v1">泛肿瘤多癌种 RCT 规则 v1</option><option value="lung-rct-v1">肺癌 RCT 标准版</option></select></label>`,
    '创建项目', async () => {
      const result = await api('projects', 'POST', {name: el('projectName').value, template: el('initialRules').value});
      await desk.projectsChanged(result, 'intake');
    });
  if (!p) return;
  el('renameProject').onclick = () => modal('重命名项目', `<label class="field">项目名称<input class="input" id="projectName" maxlength="100" value="${esc(p.name)}"></label>`,
    '保存名称', async () => desk.projectsChanged(await api('projects/' + p.project_id, 'PATCH', {name: el('projectName').value})));
  el('deleteProject').onclick = () => modal('删除项目', `<p>确定将「${esc(p.name)}」从工作区项目列表移除？</p>`, '继续删除',
    () => modal('再次确认删除', `<label class="field">输入项目全名「${esc(p.name)}」<input class="input" id="confirmName" autocomplete="off"></label>`,
      '确认删除项目', async () => desk.projectsChanged(await api('projects/' + p.project_id, 'DELETE', {
        confirmed: true, name: el('confirmName').value})), true), true);
}
