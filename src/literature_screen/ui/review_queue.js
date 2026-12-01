import {el, toast} from './client.js';
import {esc, fmt} from './project_ui.js';

const PAGE = 50, HEIGHT = 84;
const chips = [['unreviewed','待审'],['ai_exclude','AI 排除'],['anomaly','异常/待核'],['include','已纳入'],['exclude','已排除'],['pending','待核实'],['all','全部']];

function badge(row) {
  const states = {include:['ok','已纳入'], exclude:['danger','已排除'], pending:['warn','待核实']};
  if (states[row.decision_status]) return states[row.decision_status];
  if (row.ai_needs_review) return ['warn','待重算'];
  if (row.body_status === 'anomaly' && !row.ai_eligible) return ['danger','正文异常'];
  return {include:['ok','AI 纳入'],exclude:['danger','AI 排除'],pending:['warn','AI 待核'],failed:['warn','AI 失败']}[row.ai_status] ||
    (row.body_status === 'anomaly' ? ['ok','正文已复核'] : ['neutral','待审']);
}

export class ReviewQueue {
  constructor(ctx, select, progress) {
    this.ctx = ctx;
    this.select = select;
    this.progress = progress;
    this.filter = 'unreviewed';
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
    el('queueChips').innerHTML = chips.map(([k,s]) => `<button class="chip" data-filter="${k}">${s}</button>`).join('');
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
  async fetch(index) {
    const offset = Math.floor(index / PAGE) * PAGE;
    const epoch = this.epoch;
    if (!this.pages.has(offset)) {
      const params = new URLSearchParams({filter:this.filter, q:this.query, offset, limit:PAGE});
      const promise = this.ctx.call('records?' + params).then(data => {
        if (this.ctx.alive() && epoch === this.epoch) {
          this.count = data.count;
          this.canvas.style.height = this.count * HEIGHT + 'px';
          this.progress(data);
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
  async reset(index = 0) {
    const epoch = ++this.epoch;
    this.pages.clear();
    this.index = -1;
    this.list.querySelectorAll('.q-item').forEach(e => e.remove());
    document.querySelectorAll('#queueChips .chip').forEach(b => b.classList.toggle('active', b.dataset.filter === this.filter));
    await this.fetch(0);
    if (!this.ctx.alive() || this.epoch !== epoch) return;
    el('queueEmpty').hidden = Boolean(this.count);
    if (!this.count) { await this.select(null, null); return; }
    await this.choose(Math.max(0, Math.min(index, this.count - 1)));
  }
  async choose(index) {
    const epoch = this.epoch, ticket = this.ticket = (this.ticket || 0) + 1;
    if (index < 0 || index >= this.count) return;
    const [row,next] = await Promise.all([this.at(index), this.at(index+1)]);
    if (!row || !this.ctx.alive() || epoch !== this.epoch || this.ticket !== ticket) return;
    this.index = index;
    const first = this.list.scrollTop, last = first + this.list.clientHeight;
    if (index * HEIGHT < first) this.list.scrollTop = index * HEIGHT;
    else if ((index+1)*HEIGHT > last) this.list.scrollTop = (index+1)*HEIGHT - this.list.clientHeight;
    this.schedule();
    await this.select(row, next);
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
      return `<button class="q-item ${index === this.index ? 'selected' : ''}" data-index="${index}" data-sid="${esc(r.source_id)}" style="top:${index*HEIGHT}px">
        <span class="q-item-top"><span class="q-num">#${esc(r.number)} · ${esc(r.pmid || '—')}</span><span class="status-dot ${tone}">${status}</span></span>
        <span class="q-title">${esc(r.title || r.doi || r.source_id)}</span></button>`;
    }).join('');
    this.list.setAttribute('aria-label','文献队列，共 ' + fmt(this.count) + ' 篇');
  }
}
