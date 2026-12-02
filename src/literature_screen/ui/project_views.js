import {api, el, toast} from './client.js';
import {esc, fmt, manage, modal, on} from './project_ui.js';
import {pdfResult, pdfSummary, renderIntake} from './intake.js';
import {renderRules} from './rules.js';
import {renderScreen} from './screening.js';
import {renderSupplements} from './supplements.js';
import {renderDelivery} from './delivery.js';

export class ProjectViews {
  constructor(settings) {
    this.settings = settings;
    this.view = 'settings';
    this.projects = [];
    this.pid = '';
    this.version = 0;
    this.state = {filter:'missing',offset:0};
    this.counts = new Map();
    this.captures = new Map();
    this.jobs = new Map();
    el('manageProjects').onclick = () => manage(this);
    el('projectSelect').onchange = async event => {
      try { await this.projectsChanged(await api('projects/' + event.target.value + '/select','POST',{}), 'intake'); }
      catch (error) { this.sidebar(); toast(error.message); }
    };
    for (const b of document.querySelectorAll('[data-view]')) {
      if (['settings','rules','intake','screen','supplements','delivery'].includes(b.dataset.view)) b.onclick = () => this.show(b.dataset.view).catch(e => toast(e.message));
    }
    this.timer = setInterval(() => this.poll(), 950);
  }

  current() { return this.projects.find(p => p.project_id === this.pid); }
  async load(data) {
    this.jobs.clear();
    this.counts.clear();
    await this.projectsChanged(data, data.active_project ? 'intake' : 'settings');
  }

  sidebar() {
    const p = this.current();
    const select = el('projectSelect');
    select.replaceChildren(...(this.projects.length ? this.projects.map(p => new Option(p.name, p.project_id)) : [new Option('暂无项目','')]));
    select.value = this.pid;
    select.disabled = !p;
    el('manageProjects').disabled = !this.settings.state.initialized;
    el('projectRule').textContent = '规则：' + (p?.rules_name || '—');
    el('projectRule').title = p?.rules_name || '';
    const total = this.counts.get(this.pid);
    el('projectCount').textContent = (total === undefined ? '—' : fmt(total)) + ' 篇';
    document.querySelector('[data-view=intake] .nav-count').textContent = total === undefined ? '—' : fmt(total);
    for (const name of ['intake','rules','screen','supplements','delivery']) {
      const node = document.querySelector('[data-view=' + name + ']');
      node.disabled = !this.settings.state.initialized;
    }
  }

  async projectsChanged(data, next = this.view) {
    if (this.pid !== data.active_project) {
      this.state = {filter:'missing',offset:0};
      this.suppState = null;
      this.clearCaptures();
    }
    this.projects = data.projects;
    this.pid = data.active_project || '';
    this.sidebar();
    await this.show(next);
    this.poll();
  }

  async show(view, screenTarget) {
    this.screenCleanup?.();
    this.screenCleanup = null;
    this.intakeUpdate = null;
    this.suppUpdate = null;
    const version = ++this.version;
    this.view = view;
    el('projectTopbar').classList.toggle('supp-workbar', view === 'supplements');
    const isSettings = view === 'settings';
    for (const id of ['topbar','viewHost']) el(id).hidden = !isSettings;
    for (const id of ['projectTopbar','projectView']) el(id).hidden = isSettings;
    document.querySelectorAll('[data-view]').forEach(b => {
      const active = b.dataset.view === view;
      b.classList.toggle('active', active);
      if (active) b.setAttribute('aria-current','page'); else b.removeAttribute('aria-current');
    });
    if (isSettings) return;
    const pid = this.pid;
    const ctx = {
      base:'projects/' + pid + '/', model:this.settings.cfg.model, budget:this.settings.cfg.budget_cny,
      cleanup:fn => { this.screenCleanup = fn; },
      alive:() => this.version === version && this.pid === pid,
      call:(path, method, data) => api('projects/' + pid + '/' + path, method, data),
      title:(name, info, actions) => { el('projectTopbar').innerHTML = `<div class="topbar-left"><span class="topbar-title">${esc(name)}</span>${info}</div><div class="topbar-right">${actions}</div>`; },
      content:html => { el('projectView').innerHTML = `<div class="page-scroll"><div class="page-container">${html}</div></div>`; },
      count:n => { this.counts.set(pid,n); this.sidebar(); },
      refresh:() => this.show(this.view),
      refreshProjects:async () => this.projectsChanged(await api('projects')),
      openScreen:(sid, page = 1) => this.show('screen', {sid, page}),
      intakeJob:() => this.jobs.get(pid),
      watchJob:job => {
        if (this.jobs.get(pid)?.id !== job.id) this.jobs.set(pid, job);
        if (this.pid === pid) this.intakeUpdate?.(this.jobs.get(pid));
      }
    };
    ctx.title(({screen:'筛查与裁决台',intake:'文献库与入库',supplements:'补充材料中心',delivery:'交付与导出',rules:'项目规则'})[view],'','');
    if (!pid) {
      ctx.content('<div class="card"><div class="card-body"><strong>尚未创建项目</strong><div><button class="btn btn-primary" id="createFirst">新建项目</button></div></div></div>');
      on(el('createFirst'), () => { manage(this); el('newProject').click(); });
      return;
    }
    await this.settings.pending;
    if (!ctx.alive()) return;
    try {
      if (view === 'screen') await renderScreen(ctx, screenTarget);
      else if (view === 'delivery') await renderDelivery(ctx);
      else if (view === 'supplements') {
        this.suppState ??= {filter:'all', offset:0, pending:false, sid:''};
        const refresh = await renderSupplements(ctx, this.suppState);
        if (ctx.alive()) this.suppUpdate = refresh;
      }
      else if (view === 'rules') await renderRules(ctx);
      else {
        const update = await renderIntake(ctx, this.state);
        if (ctx.alive()) {
          this.intakeUpdate = update;
          update(ctx.intakeJob());
        }
      }
    } catch (error) {
      if (ctx.alive()) {
        ctx.content(`<div class="card"><div class="card-body">${esc(error.message)}<div><button class="btn btn-sm" id="retryView">重新加载</button></div></div></div>`);
        on(el('retryView'),ctx.refresh);
      }
    }
  }

  clearCaptures() {
    for (const node of this.captures.values()) node.remove();
    this.captures.clear();
  }

  capture(pid, event) {
    if (this.captures.has(event.id)) return;
    const node = document.createElement('div');
    node.className = 'toast light capture-card';
    const pdf = event.filename.toLowerCase().endsWith('.pdf');
    node.innerHTML = `<div class="project-actions"><span class="pill pill-brand">Downloads 监听</span><strong>捕获到新下载${pdf ? ' PDF' : '附件'}</strong></div>
      <div class="hint">文件：<code>${esc(event.filename)}</code>${event.source_id ? `<br>归属：${esc(event.source_id)}` : ''}</div>
      <div class="toast-actions"><button class="btn btn-sm" data-act="ignore">忽略</button><button class="btn btn-sm" data-act="supplement">设为附件</button>
      ${pdf ? '<button class="btn btn-primary btn-sm" data-act="body">归入正文并体检</button>' : ''}</div>`;
    const remove = () => { node.remove(); this.captures.delete(event.id); };
    const apply = async (action,sid) => {
      const r = await api('projects/' + pid + '/intake/capture','POST',{event_id:event.id,action,source_id:sid});
      remove();
      if (action === 'body') {
        if (this.view === 'intake') await this.show('intake');
        pdfResult(r);
      }
      if (action === 'supplement') { toast('已归入待判读附件'); await this.suppUpdate?.(); }
      if (this.view === 'delivery') await this.show('delivery');
    };
    for (const b of node.querySelectorAll('[data-act]')) on(b, async () => {
      const action = b.dataset.act;
      if (action === 'ignore') return apply(action);
      const rows = await api('projects/' + pid + '/intake/records?limit=1&q=' + encodeURIComponent(event.source_id || ''));
      if (!rows.stats.total) throw new Error('请先导入本项目文献清单。');
      const selected = event.source_id || '';
      if (!selected && action === 'body') return apply(action);
      if (selected && action === 'supplement') return apply(action,selected);
      if (selected && action === 'body') return apply(action,selected);
      modal(action === 'body' ? '确认归入正文' : '选择附件归属', `<strong>${esc(event.filename)}</strong><label class="field">搜索题名、编号或 PMID<input class="input" id="captureSearch"></label>
        <select class="input" id="captureRecord" aria-label="归属文献"></select>`, '确认归档', () => apply(action,el('captureRecord').value));
      let turn = 0;
      const search = async q => {
        const n = ++turn;
        const data = await api('projects/' + pid + '/intake/records?limit=50&q=' + encodeURIComponent(q));
        if (n !== turn || !el('captureRecord')) return;
        el('captureRecord').replaceChildren(...data.rows.map(r => new Option('#' + r.number + ' · ' + (r.title || r.doi), r.source_id)));
        if (selected && data.rows.some(r => r.source_id === selected)) el('captureRecord').value = selected;
        el('dialogConfirm').disabled = !data.rows.length;
      };
      el('captureSearch').oninput = e => search(e.target.value).catch(err => toast(err.message));
      await search(selected);
    });
    el('toastStack').append(node);
    this.captures.set(event.id,node);
  }

  async poll() {
    if (!this.pid || this.polling) return;
    this.polling = true;
    const pid = this.pid, previousJob = this.jobs.get(pid);
    try {
      const data = await api('app/events');
      if (this.pid !== pid || pid !== data.project_id) return;
      const job = data.job || {};
      if (this.jobs.get(pid) === previousJob) {
        this.jobs.set(pid, job);
        this.intakeUpdate?.(job);
        if (job.id && (previousJob?.id !== job.id || previousJob.state !== job.state)) {
          if (job.state === 'done') {
            if (job.kind === 'pdfs') {
              toast(pdfSummary(job.result));
              this.state.offset = 0;
            } else toast(`入库完成：新增 ${fmt(job.result.added)} 条，复用 ${fmt(job.result.reused)} 条。`);
            if (this.view === 'intake') await this.show('intake');
          } else if (job.state === 'error') toast(job.error);
        }
      }
      if (this.pid !== pid) return;
      const sj = data.supplement_job || {};
      const stamp = JSON.stringify([this.pid, data.supplement_revision, sj.id, sj.state, sj.done, sj.verification]);
      if (this.suppStamp !== stamp) {
        this.suppStamp = stamp;
        await this.suppUpdate?.();
      }
      const ids = new Set(data.captures.map(e => e.id));
      for (const [id,node] of this.captures) if (!ids.has(id)) { node.remove(); this.captures.delete(id); }
      for (const e of data.captures.slice(0,2)) this.capture(this.pid,e);
    } catch {
      if (el('intakeJobStatus')) el('intakeJobStatus').textContent = '任务状态暂不可用';
    } finally { this.polling = false; }
  }
}
