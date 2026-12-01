import {api, el, native, optionsFor, status, toast} from './client.js';

const introduction = [
  '选择用于保存文献项目、PDF 与交付包的工作区目录（与程序文件分离）。',
  '填写 API Key 后可点击「测试连通并拉取模型」获取该接口可用模型。',
  '可选加速环境自检：不配置 ScanSci 也可完整使用导入、筛查与导出功能。'
];

const stepBodies = [
  '<label class="field wizard-dir">工作区文件夹<div class="input-row"><input class="input" id="obDir"><button type="button" class="btn btn-sm" id="obBrowse">浏览…</button></div></label>',
  '<label class="field">服务商<input class="input" id="obProvider" readonly></label>' +
    '<label class="field">API Key<input class="input" id="obKey" type="password" autocomplete="off" spellcheck="false"></label>' +
    '<div class="row-actions"><button class="btn btn-sm" id="obTestApi">测试连通并拉取模型</button><span class="status-dot neutral" id="obTestState">尚未测试</span></div>',
  '<div class="diag-row"><div><strong>PDF 渲染与文本引擎</strong><div class="hint" id="obPdfDetail"></div></div><span id="obPdf"></span></div>' +
    '<div class="diag-row"><div><strong>ScanSci 插件（可选）</strong><div class="hint" id="obScanDetail"></div></div><span id="obScan"></span></div>'
];

export function openWizard(page, apply, selectedPath) {
  const prior = document.activeElement;
  const modal = el('modalBox');
  const draft = {...page.cfg, ...page.connection()};
  let folder = selectedPath || page.state.workspace_dir || page.state.suggested_dir;
  let tested = false;
  let revision = 0;
  let step = 1;
  let saving = false;
  const currentFolder = () => folder === page.state.workspace_dir;

  function close() {
    if (saving) return;
    ++revision;
    delete draft.api_key;
    el('shell').inert = false;
    el('modalBackdrop').classList.add('hidden');
    el('modalBackdrop').onclick = null;
    document.removeEventListener('keydown', keyboard);
    modal.replaceChildren();
    if (prior instanceof HTMLElement) prior.focus();
  }

  function keyboard(event) {
    if (event.key === 'Escape') { event.preventDefault(); close(); }
    if (event.key !== 'Tab') return;
    const items = modal.querySelectorAll('button:not(:disabled), input:not(:disabled):not([readonly])');
    const first = items[0], last = items[items.length - 1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
    if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  }

  async function probe() {
    const attempt = ++revision;
    const body = {...draft, workspace_dir: folder};
    el('obTestApi').disabled = true;
    status(el('obTestState'), 'brand', '测试中…');
    try {
      const list = await api('settings/models', 'POST', body);
      if (attempt !== revision) return;
      if (!list.models.includes(body.model)) {
        body.model = list.models[0];
        const choices = optionsFor(page.state.providers[body.provider], body.model);
        if (!choices.some(([id]) => id === body.effort)) body.effort = choices[0][0];
      }
      await api('settings/test-api', 'POST', body);
      if (attempt !== revision) return;
      draft.model = body.model;
      draft.effort = body.effort;
      tested = true;
      status(el('obTestState'), 'ok', '连接正常');
      toast('已连通 ' + body.model + '，获取到 ' + list.models.length + ' 个可用模型。');
    } catch (error) {
      if (attempt !== revision) return;
      status(el('obTestState'), 'warn', '尚未连通');
      toast(error.message);
    } finally {
      if (attempt === revision) el('obTestApi').disabled = false;
    }
  }

  async function finish() {
    saving = true;
    for (const button of modal.querySelectorAll('button')) button.disabled = true;
    try {
      await page.pending;
      const state = await api('app/onboarding', 'POST', {...draft, workspace_dir: folder});
      saving = false;
      close();
      apply(state);
      if (tested && state.settings_applied && state.settings.provider === draft.provider && state.settings.model === draft.model
          && state.settings.base_url === draft.base_url && state.settings.effort === draft.effort) {
        status(el('apiState'), 'ok', '已连通');
      }
      toast('初始配置已保存');
    } catch (error) {
      saving = false;
      toast(error.message);
      step = 1;
      render();
    }
  }

  function setFolder(value) {
    if (folder !== value) {
      tested = false;
      delete draft.api_key;
    }
    folder = value;
  }

  function render() {
    ++revision;
    modal.innerHTML = '<div class="modal-head"><h3 id="modalTitle"></h3><button class="btn btn-ghost btn-sm" id="modalCloseBtn" aria-label="关闭">✕</button></div>' +
      '<div class="modal-body"><div class="step-dots"></div><div class="wizard-intro"></div>' + stepBodies[step - 1] + '</div>' +
      '<div class="modal-foot"><button class="btn" id="obBack"></button><button class="btn btn-primary" id="obForward"></button></div>';
    el('modalTitle').textContent = '初始向导（' + step + '/3）';
    modal.querySelector('.wizard-intro').textContent = introduction[step - 1];
    for (let n = 1; n <= 3; n++) {
      const dot = document.createElement('div');
      dot.className = 'step-dot' + (n <= step ? ' done' : '');
      modal.querySelector('.step-dots').append(dot);
    }
    el('modalCloseBtn').onclick = close;
    el('obBack').textContent = step === 3 ? '上一步' : '稍后再说';
    el('obBack').onclick = step === 3 ? () => { step--; render(); } : close;
    el('obForward').textContent = step === 3 ? '完成配置' : '下一步 (' + step + '/3)';
    el('obForward').onclick = step === 3 ? finish : () => {
      if (step === 1 && !folder.trim()) { toast('请选择工作区文件夹。'); el('obDir').focus(); return; }
      step++;
      render();
    };
    if (step === 1) {
      el('obDir').value = folder;
      el('obDir').oninput = e => setFolder(e.target.value.trim());
      el('obBrowse').onclick = async () => {
        try {
          const path = await native('pick_directory');
          if (path && el('obDir')) { setFolder(path); el('obDir').value = path; }
        } catch (error) { toast(error.message); }
      };
      el('obDir').focus();
    } else if (step === 2) {
      el('obProvider').value = draft.provider === 'deepseek'
        ? 'DeepSeek 官方（可在设置中切换其他 OpenAI 兼容接口）' : page.state.providers[draft.provider].name;
      el('obKey').value = draft.api_key || '';
      el('obKey').placeholder = currentFolder() && draft.has_api_key ? '已保存 · 输入可更新' : '可稍后在设置中填写';
      el('obKey').oninput = event => {
        draft.api_key = event.target.value;
        tested = false;
        ++revision;
        el('obTestApi').disabled = false;
        status(el('obTestState'), 'neutral', '尚未测试');
      };
      el('obTestApi').onclick = probe;
      if (tested) status(el('obTestState'), 'ok', '连接正常');
      el('obKey').focus();
    } else {
      const diag = page.state.diagnostics;
      const scan = diag.scansci;
      el('obPdfDetail').textContent = diag.pdf.detail;
      status(el('obPdf'), diag.pdf.ok ? 'ok' : 'warn', diag.pdf.ok ? '正常' : '待配置');
      el('obScanDetail').textContent = draft.scansci_path || '未检测到，可稍后在设置中开启';
      status(el('obScan'), scan === 'configured' ? 'ok' : 'neutral',
        {configured: '路径可用', unconfigured: '未配置', missing: '路径失效'}[scan]);
      el('obForward').focus();
    }
  }

  el('shell').inert = true;
  el('modalBackdrop').classList.remove('hidden');
  el('modalBackdrop').onclick = e => { if (e.target === el('modalBackdrop')) close(); };
  document.addEventListener('keydown', keyboard);
  render();
}
