import {el, toast} from './client.js';
import {esc, fmt} from './project_ui.js';

const PAGE = 50, HEIGHT = 84;
const groups = [
  ['all', '全部', []],
  ['prepare', '正文与初筛', [['missing_body','缺正文'], ['confirm_body','待确认正文'], ['external','待外部判读'],
    ['needs_ai','待 AI 初筛'], ['retry_ai','AI 需重跑'], ['manual_body','人工全文审核']]],
  ['review', '待人工裁决', [['ready_to_decide','有 AI 建议'], ['manual_pending','人工待核'], ['suggest_include','建议纳入'],
    ['suggest_exclude','建议排除'], ['suggest_pending','建议待核']]],
  ['decided', '已裁决', [['include','已纳入'], ['exclude','已排除'], ['decided_stale','证据需复查']]]
];

function badge(row) {
  if (row.category === 'ready_to_decide') {
    return {include:['ok','AI 建议纳入'],exclude:['danger','AI 建议排除'],pending:['warn','AI 建议待核']}[row.ai_status];
  }
  return {
    include:['ok','已纳入'], exclude:['danger','已排除'], manual_pending:['warn','人工待核'],
    missing_body:['warn','缺正文'], confirm_body:['warn','待确认正文'], external:['warn','待外部判读'],
    needs_ai:['neutral','待 AI 初筛'], retry_ai:['warn','AI 需重跑'], manual_body:['neutral','人工全文审核']
  }[row.category] || ['neutral','待处理'];
}

function contextBadge(row) {
  if (row.category !== 'manual_pending' && row.decision_status === 'pending') return '人工待核';
  if (row.ai_needs_review && ['include','exclude'].includes(row.category)) return '证据需复查';
  if (!row.ai_needs_review && row.ai_source === 'external_multimodal') return '外部 AI';
  return '';
}

export class ReviewQueue {
  constructor(ctx, select, progress) {
    this.ctx = ctx;
    this.select = select;
    this.progress = progress;
    this.filter = 'review';
    this.query = '';
    this.index = 0;
    this.epoch = 0;
    this.count = 0;
    this.pages = new Map();
    this.list = el('reviewQueue');
    this.canvas = el('queueCanvas');
    this.list.onscroll = () => this.schedule();
    this.resize = new ResizeObserver(() => this.schedule());
    this.resize.observe(this.list);
    const chip = ([key, text]) => `<button type="button" class="chip" data-filter="${key}" aria-pressed="false">${text}<span class="queue-chip-count">—</span></button>`;
    el('queueChips').innerHTML = `<div class="queue-filter-groups">${groups.map(chip).join('')}</div>${groups.filter(g => g[2].length)
      .map(([key, , filters]) => {
        const secondary = id => id.startsWith('suggest_') || id === 'decided_stale';
        const main = filters.filter(([id]) => !secondary(id)).map(chip).join('');
        const detail = filters.filter(([id]) => secondary(id)).map(chip).join('');
        return `<div class="queue-filter-options" data-queue-group="${key}" hidden>${main}
          ${detail ? `<div class="queue-filter-detail">${detail}</div>` : ''}</div>`;
      }).join('')}`;
    el('queueChips').onclick = event => {
      const value = event.target.closest('[data-filter]')?.dataset.filter;
      if (value) { this.filter = value; this.reset().catch(e => toast(e.message)); }
    };
    this.list.onclick = event => {
      const row = event.target.closest('[data-index]');
      if (row) {
        el('screenGrid').classList.remove('queue-drawer');
        this.choose(Number(row.dataset.index)).catch(e => toast(e.message));
      }
    };
    el('qSearch').oninput = event => {
      this.query = event.target.value;
      clearTimeout(this.searchTimer);
      this.searchTimer = setTimeout(() => this.reset().catch(e => toast(e.message)), 160);
    };
  }

  dispose() {
    this.epoch++;
    clearTimeout(this.searchTimer);
    cancelAnimationFrame(this.frame);
    this.resize.disconnect();
  }
  showFilters() {
    const group = groups.find(([key, , filters]) => key === this.filter || filters.some(([id]) => id === this.filter));
    const root = el('queueChips');
    for (const button of root.querySelectorAll('[data-filter]')) {
      const id = button.dataset.filter;
      button.classList.toggle('active', id === this.filter);
      button.classList.toggle('current-group', id === group?.[0]);
      button.setAttribute('aria-pressed', String(id === this.filter));
    }
    for (const options of root.querySelectorAll('[data-queue-group]')) options.hidden = options.dataset.queueGroup !== group?.[0];
  }
  updateCounts(data) {
    for (const button of el('queueChips').querySelectorAll('[data-filter]')) {
      button.querySelector('.queue-chip-count').textContent = fmt(data.counts[button.dataset.filter]);
    }
    const matches = el('queueMatches');
    matches.hidden = !this.query.trim();
    matches.textContent = `命中 ${fmt(data.count)} 篇 / 本类共 ${fmt(data.counts[this.filter])} 篇`;
    this.progress(data);
  }
  async refreshCounts() {
    const epoch = this.epoch;
    const data = await this.ctx.call('records?' + new URLSearchParams({filter:this.filter,q:this.query,limit:1}));
    if (this.ctx.alive() && epoch === this.epoch) this.updateCounts(data);
  }
  async reload(anchor, fallback = this.index, keepPanel = false) {
    if (!anchor) return this.reset(fallback, keepPanel);
    const epoch = this.epoch;
    const data = await this.ctx.call('records?' + new URLSearchParams({filter:this.filter,q:this.query,anchor,limit:1}));
    if (this.ctx.alive() && epoch === this.epoch) await this.reset(data.position < 0 ? fallback : data.position, keepPanel);
  }
  async fetch(index) {
    const offset = Math.floor(index / PAGE) * PAGE;
    const epoch = this.epoch;
    if (!this.pages.has(offset)) {
      const params = new URLSearchParams({filter:this.filter, q:this.query, offset, limit:PAGE});
      const promise = this.ctx.call('records?' + params).then(data => {
        if (this.ctx.alive() && epoch === this.epoch) {
          this.count = data.count;
          this.canvas.style.height = this.count * HEIGHT + 'px';
          this.updateCounts(data);
        }
        return data.rows;
      }).catch(error => {
        if (epoch === this.epoch) this.pages.delete(offset);
        throw error;
      });
      this.pages.set(offset, promise);
    }
    return this.pages.get(offset);
  }
  async at(index) {
    if (index < 0 || index >= this.count) return null;
    return (await this.fetch(index))[index % PAGE];
  }
  async reset(index = 0, keepPanel = false) {
    const epoch = ++this.epoch;
    this.pages.clear();
    this.index = -1;
    this.list.querySelectorAll('.q-item').forEach(e => e.remove());
    this.showFilters();
    await this.fetch(0);
    if (!this.ctx.alive() || this.epoch !== epoch) return;
    const empty = el('queueEmpty');
    empty.hidden = Boolean(this.count);
    empty.textContent = this.query.trim() ? '本分类没有匹配的文献。' : '本分类暂无文献。';
    if (!this.count) { await this.select(null, null); return; }
    await this.choose(Math.max(0, Math.min(index, this.count - 1)), keepPanel);
  }
  async choose(index, keepPanel = false) {
    const epoch = this.epoch, ticket = this.ticket = (this.ticket || 0) + 1;
    if (index < 0 || index >= this.count) return;
    const [row,next] = await Promise.all([this.at(index), this.at(index+1)]);
    if (!row || !this.ctx.alive() || epoch !== this.epoch || this.ticket !== ticket) return;
    this.index = index;
    const first = this.list.scrollTop, last = first + this.list.clientHeight;
    if (index * HEIGHT < first) this.list.scrollTop = index * HEIGHT;
    else if ((index+1)*HEIGHT > last) this.list.scrollTop = (index+1)*HEIGHT - this.list.clientHeight;
    this.schedule();
    await this.select(row, next, keepPanel);
  }
  schedule() {
    if (!this.ctx.alive()) return;
    cancelAnimationFrame(this.frame);
    this.frame = requestAnimationFrame(() => this.draw().catch(e => toast(e.message)));
  }
  async draw() {
    const epoch = this.epoch, scroll = this.list.scrollTop;
    const first = Math.max(0, Math.floor(scroll / HEIGHT) - 4);
    const end = Math.min(this.count, Math.ceil((scroll + this.list.clientHeight)/HEIGHT) + 4);
    const rows = await Promise.all(Array.from({length:Math.max(0,end-first)}, (_,i) => this.at(first+i)));
    if (!this.ctx.alive() || epoch !== this.epoch || this.list.scrollTop !== scroll) return;
    this.canvas.innerHTML = rows.map((r,i) => {
      if (!r) return '';
      const index = first+i, [tone,status] = badge(r);
      const context = contextBadge(r);
      return `<button class="q-item ${index === this.index ? 'selected' : ''}" data-index="${index}" data-sid="${esc(r.source_id)}" style="top:${index*HEIGHT}px">
        <span class="q-item-top"><span class="q-num">#${esc(r.number)} · ${esc(r.pmid || '—')}</span><span class="q-item-badges"><span class="status-dot ${tone}">${status}</span>${context ? `<span class="q-item-context">${context}</span>` : ''}</span></span>
        <span class="q-title">${esc(r.title || r.doi || r.source_id)}</span></button>`;
    }).join('');
    this.list.setAttribute('aria-label','文献队列，共 ' + fmt(this.count) + ' 篇');
  }
}
