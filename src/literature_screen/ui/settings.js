import {api, el, native, optionsFor, status, toast} from './client.js';
import {esc, modal} from './project_ui.js';

const rateInputs = {defaultCapInp: 'budget_cny', inRateInp: 'input_rate', outRateInp: 'output_rate'};

export class SettingsPage {
  constructor(openWizard, switchWorkspace) {
    this.pending = Promise.resolve();
    this.version = 0;
    this.openWizard = openWizard;
    this.switchWorkspace = switchWorkspace;
    try { this.applyTheme(localStorage.getItem('ls_theme') || 'light'); } catch {}
    this.bind();
  }

  applyTheme(theme) {
    const mode = theme === 'dark' ? 'dark' : 'light';
    document.documentElement.dataset.theme = mode;
    const btn = el('themeToggleBtn'), label = el('themeToggleText');
    if (btn) btn.setAttribute('aria-pressed', String(mode === 'dark'));
    if (label) label.textContent = mode === 'dark' ? '☀ 浅色模式' : '🌙 夜间模式';
    try { localStorage.setItem('ls_theme', mode); } catch {}
  }

  load(state) {
    this.state = state;
    this.cfg = {...state.settings};
    this.applyTheme(this.cfg.theme || 'light');
    this.draftKey = null;
    this.resetModels();
    this.invalidateTest();
    el('providerSel').replaceChildren(...Object.entries(state.providers).map(([id, spec]) => new Option(spec.name, id)));
    el('providerSel').value = this.cfg.provider;
    el('workspaceInp').value = state.workspace_dir;
    el('apiKeyInp').value = '';
    this.updateProvider();
    this.updateDiagnostics(state.diagnostics);
    this.updateLedger(state.ledger);
    this.updateVersionInfo();
  }

  updateVersionInfo() {
    const ver = this.state.app_version;
    if (el('appVersionBadge')) el('appVersionBadge').textContent = '文献筛查台 · v' + ver;
    if (el('updateDetail')) {
      const feed = this.cfg?.update_feed_url || this.state.update_channel?.feed_url;
      el('updateDetail').textContent = '当前版本 v' + ver + (feed ? ' · 发布源：' + feed : ' · 尚未配置 HTTPS 发布地址');
    }
  }

  async checkUpdates() {
    const btn = el('checkUpdateBtn');
    btn.disabled = true;
    status(el('updateState'), 'brand', '检查中…');
    try {
      const info = await api('app/update/check', 'POST', {feed_url: this.cfg?.update_feed_url || ''});
      if (info.status === 'up_to_date') {
        status(el('updateState'), 'ok', '已是最新');
        toast('当前已是最新版本 v' + info.current_version);
        return;
      }
      status(el('updateState'), 'warn', '有新版 v' + info.latest_version);
      const pub = info.published_at ? info.published_at.slice(0, 19).replace('T', ' ') : '—';
      const title = '发现新版本 v' + info.latest_version;
      const details = `<p><strong>当前版本 v${esc(info.current_version)} → 新版本 v${esc(info.latest_version)}</strong></p>
        <p class="hint">发布时间：${esc(pub)} · 安装包：${esc(info.installer.filename)}</p>
        <div class="rule-detail">${esc(info.notes || '包含问题修复与体验改进。').replace(/\n/g, '<br>')}</div>`;
      if (info.install_mode === 'manual') {
        modal(title, details +
          '<p class="hint">在 GitHub 的 Assets 中下载安装包。等后台任务结束后关闭应用，覆盖安装后继续使用原工作区。</p>',
          '打开 GitHub 下载页', async () => {
            if (!await native('open_url', info.release_url)) {
              throw new Error('无法打开默认浏览器，请在浏览器中访问 GitHub Releases。');
            }
          });
        return;
      }
      modal(title, details +
        '<p class="hint">请先结束后台任务。安装包通过 SHA-256 和发布者签名校验后，应用会退出、安装并自动打开新版。</p>',
        '下载并安装更新', async () => {
          status(el('updateState'), 'brand', '下载校验中…');
          let res;
          try {
            res = await api('app/update/install', 'POST', {
              confirmed: true, version: info.latest_version,
              feed_url: this.cfg?.update_feed_url || '', publisher: this.cfg?.update_publisher || ''
            });
          } catch (error) {
            status(el('updateState'), 'danger', '安装失败');
            throw error;
          }
          status(el('updateState'), 'ok', '即将重启升级');
          toast('安装包校验通过，正在启动 v' + res.version + ' 安装程序…');
        });
    } catch (error) {
      status(el('updateState'), 'danger', '检查失败');
      toast(error.message);
    } finally {
      btn.disabled = false;
    }
  }

  get spec() { return this.state.providers[this.cfg.provider]; }

  connection() {
    const {provider, base_url, model, effort} = this.cfg;
    const data = {provider, base_url, model, effort, workspace_dir: this.state.workspace_dir};
    if (this.draftKey !== null) data.api_key = this.draftKey;
    return data;
  }

  save() {
    if (!this.state.initialized) return;
    const data = {...this.cfg, ...this.connection()};
    delete data.has_api_key;
    const current = this.cfg;
    this.pending = this.pending.then(async () => {
      const result = await api('settings', 'PUT', data);
      if (current !== this.cfg || data.provider !== current.provider || data.base_url !== current.base_url) return;
      current.has_api_key = result.settings.has_api_key;
      if ('api_key' in data && this.draftKey === data.api_key) {
        this.draftKey = null;
        el('apiKeyInp').value = '';
      }
      this.updateKey();
      if (data.scansci_path === current.scansci_path) {
        this.state.diagnostics = result.diagnostics;
        this.updateDiagnostics(result.diagnostics);
      }
    }).catch(error => toast('配置未保存。' + error.message));
  }

  invalidateTest() {
    ++this.version;
    status(el('apiState'), 'neutral', '尚未测试');
    el('testApiBtn').disabled = false;
    el('fetchModelsBtn').disabled = false;
  }

  resetModels() {
    el('modelDatalist').replaceChildren();
    el('modelCount').textContent = '支持 GET /models 动态拉取';
  }

  updateKey() {
    el('apiKeyInp').placeholder = this.cfg.has_api_key ? '已保存 · 输入可更新' : '输入 API Key';
    el('clearKey').hidden = !this.cfg.has_api_key;
  }

  updateProvider() {
    const cfg = this.cfg;
    el('baseUrlInp').value = cfg.base_url;
    el('baseUrlInp').readOnly = cfg.provider !== 'custom';
    el('protocol').textContent = this.spec.protocol;
    el('modelCombo').value = cfg.model;
    for (const [id, key] of Object.entries(rateInputs)) el(id).value = cfg[key];
    el('concurrencyInp').value = cfg.request_concurrency ?? 1;
    el('dlWatchToggle').checked = cfg.downloads_watch;
    this.updateWatch();
    this.updateKey();
    this.updateEfforts();
  }

  updateEfforts() {
    const choices = optionsFor(this.spec, this.cfg.model);
    if (!choices.some(([id]) => id === this.cfg.effort)) this.cfg.effort = choices[0][0];
    const buttons = choices.map(([id, label]) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.dataset.eff = id;
      button.textContent = label;
      const active = id === this.cfg.effort;
      button.classList.toggle('active', active);
      button.setAttribute('aria-pressed', String(active));
      button.onclick = () => {
        this.cfg.effort = id;
        this.invalidateTest();
        this.updateEfforts();
        this.save();
      };
      return button;
    });
    el('effortTabs').replaceChildren(...buttons);
    const label = choices.find(([id]) => id === this.cfg.effort)[1];
    el('apiDetail').textContent = this.spec.name + ' · 模型：' + (this.cfg.model || '未填写') + ' · ' + label;
  }

  updateWatch() {
    el('dlWatchLabel').textContent = this.cfg.downloads_watch ? '已开启' : '已暂停';
    el('watchDirHint').textContent = this.cfg.downloads_dir || '系统 Downloads 目录 · 确认后归入当前项目';
    el('bgTaskText').textContent = this.cfg.downloads_watch ? 'Downloads 等待项目' : 'Downloads 监听已暂停';
  }

  updateDiagnostics(diag) {
    status(el('coreState'), diag.pdf.ok ? 'ok' : 'warn', diag.pdf.ok ? '核心功能就绪' : 'PDF 引擎待配置');
    el('coreState').title = diag.pdf.detail;
    const labels = {unconfigured: ['neutral', '未配置'], configured: ['ok', '路径可用'], missing: ['warn', '路径失效']};
    status(el('scansciState'), ...labels[diag.scansci]);
    el('scansciDetail').textContent = this.cfg.scansci_path || '用于机构渠道自动补缺，未配置时不影响其余功能';
    el('toggleScansciBtn').textContent = this.cfg.scansci_path ? '断开' : '配置路径';
  }

  updateLedger(ledger) {
    const money = micro => micro > 0 && micro < 10000 ? '<¥0.01' : '¥' + (micro / 1000000).toFixed(2);
    const row = values => {
      const tr = document.createElement('tr');
      for (const value of values) tr.insertCell().textContent = value;
      return tr;
    };
    const rows = ledger.recent.map(r => row([r.name + ' · ' + r.task, r.count + ' 次',
      r.unknown === r.count ? '费用待核' : money(r.known_micro) + (r.unknown ? ' + 待核' : '')]));
    if (!rows.length || ledger.warning) {
      const empty = row([ledger.warning || '暂无项目消费记录']);
      empty.cells[0].colSpan = 3;
      empty.cells[0].className = 'hint';
      rows.push(empty);
    }
    el('ledgerRows').replaceChildren(...rows);
    const total = ledger.known_count ? '已知累计 ' + money(ledger.known_micro) : '';
    el('ledgerTotal').textContent = [total, ledger.unknown ? ledger.unknown + ' 笔待核' : ''].filter(Boolean).join(' · ');
  }

  async probe(modelsOnly) {
    const button = el(modelsOnly ? 'fetchModelsBtn' : 'testApiBtn');
    const version = this.version;
    const request = this.connection();
    button.disabled = true;
    if (!modelsOnly) status(el('apiState'), 'brand', '测试中…');
    try {
      const data = await api(modelsOnly ? 'settings/models' : 'settings/test-api', 'POST', request);
      if (version !== this.version) return;
      if (modelsOnly) {
        el('modelDatalist').replaceChildren(...data.models.map(id => new Option(id, id)));
        el('modelCount').textContent = '已拉取 ' + data.models.length + ' 项';
        if (!this.cfg.model) {
          this.cfg.model = el('modelCombo').value = data.models[0];
          this.updateEfforts();
          this.save();
        }
        toast('已通过 GET /models 拉取 ' + data.models.length + ' 个可用模型，也可直接手填模型 ID。');
      } else {
        status(el('apiState'), 'ok', '已连通');
        toast(this.spec.name + ' · ' + this.cfg.model + ' 连通正常');
      }
    } catch (error) {
      if (version !== this.version) return;
      if (!modelsOnly) status(el('apiState'), 'danger', '连接失败');
      toast(error.message);
    } finally {
      if (version === this.version) button.disabled = false;
    }
  }

  bind() {
    el('previewOnboardingBtn').onclick = () => this.openWizard();
    el('browseWsBtn').onclick = async () => {
      try {
        const path = await native('pick_directory');
        if (path) await this.switchWorkspace(path);
      } catch (error) { toast(error.message); }
    };
    el('providerSel').onchange = event => {
      this.cfg.provider = event.target.value;
      Object.assign(this.cfg, {base_url: this.spec.base_url, model: this.spec.model, effort: 'default',
        input_rate: this.spec.rates[0], output_rate: this.spec.rates[1], has_api_key: false});
      this.draftKey = null;
      el('apiKeyInp').value = '';
      this.resetModels();
      this.invalidateTest();
      this.updateProvider();
      this.save();
    };
    el('baseUrlInp').oninput = event => {
      this.cfg.base_url = event.target.value.trim();
      this.cfg.has_api_key = false;
      this.draftKey = null;
      el('apiKeyInp').value = '';
      this.updateKey();
      this.resetModels();
      this.invalidateTest();
    };
    el('baseUrlInp').onchange = () => this.save();
    el('modelCombo').oninput = event => {
      this.cfg.model = event.target.value.trim();
      this.invalidateTest();
      this.updateEfforts();
    };
    el('modelCombo').onchange = () => this.save();
    el('apiKeyInp').oninput = event => { this.draftKey = event.target.value; this.invalidateTest(); };
    el('apiKeyInp').onchange = () => this.save();
    el('clearKey').onclick = () => {
      this.draftKey = '';
      el('apiKeyInp').value = '';
      this.invalidateTest();
      this.save();
    };
    for (const [id, key] of Object.entries(rateInputs)) {
      el(id).onchange = event => {
        if (!event.target.value || !event.target.validity.valid) {
          event.target.value = this.cfg[key];
          toast('请输入非负数值。');
          return;
        }
        this.cfg[key] = event.target.valueAsNumber;
        this.save();
      };
    }
    el('concurrencyInp').onchange = event => {
      const input = event.target;
      if (!input.validity.valid || !Number.isInteger(input.valueAsNumber)) {
        input.value = this.cfg.request_concurrency ?? 1;
        toast('并发数请输入 1 到 8 的整数。');
        return;
      }
      this.cfg.request_concurrency = input.valueAsNumber;
      this.save();
    };
    el('dlWatchToggle').onchange = event => {
      this.cfg.downloads_watch = event.target.checked;
      this.updateWatch();
      this.save();
    };
    el('watchDirBtn').onclick = async () => {
      try {
        const dir = await native('pick_directory');
        if (dir) { this.cfg.downloads_dir = dir; this.updateWatch(); this.save(); }
      } catch (error) { toast(error.message); }
    };
    el('toggleScansciBtn').onclick = async () => {
      try {
        const files = this.cfg.scansci_path ? [''] : await native('pick_files', false);
        if (!files.length) return;
        this.cfg.scansci_path = files[0];
        if (!this.state.initialized) toast('完成工作区引导后将保存路径。');
        else this.save();
        el('scansciDetail').textContent = this.cfg.scansci_path || '未配置';
      } catch (error) { toast(error.message); }
    };
    el('testApiBtn').onclick = () => this.probe(false);
    el('fetchModelsBtn').onclick = () => this.probe(true);
    if (el('checkUpdateBtn')) el('checkUpdateBtn').onclick = () => this.checkUpdates();
    if (el('configUpdateBtn')) el('configUpdateBtn').onclick = () => {
      const channel = this.state?.update_channel || {};
      modal('配置更新发布源',
      `<label class="field">HTTPS 发布清单地址（latest.json）<input class="input" id="updateFeedInp" placeholder="${esc(channel.feed_url || 'https://example.org/literature-screen/latest.json')}" value="${esc(this.cfg?.update_feed_url || '')}" spellcheck="false"></label>
      <label class="field">发布者证书完整主题或指纹<input class="input" id="updatePubInp" value="${esc(channel.publisher || this.cfg?.update_publisher || '')}" ${channel.publisher ? 'readonly' : ''} spellcheck="false"></label>`,
      '保存发布源', async () => {
        if (!this.cfg) return;
        this.cfg.update_feed_url = el('updateFeedInp').value.trim();
        if (!channel.publisher) this.cfg.update_publisher = el('updatePubInp').value.trim();
        this.updateVersionInfo();
        if (this.state?.initialized) { this.save(); await this.pending; }
        toast('已保存更新发布配置。');
      });
    };
    if (el('themeToggleBtn')) el('themeToggleBtn').onclick = () => {
      const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
      if (this.cfg) this.cfg.theme = next;
      this.applyTheme(next);
      if (this.state?.initialized) this.save();
    };
  }
}
