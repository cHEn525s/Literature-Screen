import {el, native, pageImage, toast} from './client.js';
import {dropArea, esc, on} from './project_ui.js';

export class ReviewReader {
  constructor(ctx, replace) {
    this.ctx = ctx;
    this.replace = replace;
    this.serial = 0;
    this.page = 1;
    this.zoom = 1.25;
    this.tab = 'body';
    el('pgPrev').onclick = () => this.show(this.page - 1).catch(e => toast(e.message));
    el('pgNext').onclick = () => this.show(this.page + 1).catch(e => toast(e.message));
    el('pdfZoom').onchange = e => { this.zoom = Number(e.target.value); this.show(this.page, this.quote).catch(err => toast(err.message)); };
    document.querySelectorAll('[data-rtab]').forEach(b => b.onclick = () => {
      this.tab = b.dataset.rtab;
      this.show(this.page).catch(e => toast(e.message));
    });
    dropArea(el('pdfStage'), async files => {
      if (files.length === 1 && this.data) await this.replace(files[0]);
    });
  }
  dispose() {
    this.serial++;
    if (this.url) URL.revokeObjectURL(this.url);
    this.url = '';
  }
  bind(data, next, page = 1) {
    this.data = data;
    this.next = next;
    this.tab = 'body';
    this.show(page).catch(e => { if (this.ctx.alive()) toast(e.message); });
  }
  openBodyPage(page) {
    this.tab = 'body';
    return this.show(page);
  }
  async show(page, quote = null) {
    const d = this.data, ticket = ++this.serial;
    const stage = el('pdfStage');
    const total = d?.page_count || 0;
    this.page = Math.max(1, Math.min(page, total));
    this.quote = quote;
    if (quote) this.tab = 'body';
    stage.scrollTop = 0;
    const tabs = document.querySelectorAll('[data-rtab]');
    for (const tab of tabs) tab.classList.toggle('active', tab.dataset.rtab === this.tab);
    tabs[1].textContent = '本篇附件 (' + (d?.attachments.length || 0) + ')';
    el('pageTools').hidden = this.tab !== 'body' || !total;
    el('pgPrev').disabled = this.page <= 1;
    el('pgNext').disabled = this.page >= total;
    el('pageNum').textContent = this.page + ' / ' + total;
    if (!d) { stage.innerHTML = ''; return; }
    if (this.tab === 'attachments') {
      stage.innerHTML = `<div class="reader-attachments">${d.attachments.map(a => `<div class="quote-card"><strong>${esc(a.filename)}</strong><div class="hint">${esc(a.status_label || '待判读附件')}</div></div>`).join('') || '<p>当前文献暂未关联补充材料。</p>'}<button class="btn btn-sm" id="addArticleAttachment">+ 原地添加本篇附件</button></div>`;
      on(el('addArticleAttachment'), async () => {
        const [path] = await native('pick_files',false);
        if (!path || !this.ctx.alive() || d !== this.data) return;
        await this.ctx.call('records/' + d.record.source_id + '/attachments','POST',{path});
        const refreshed = await this.ctx.call('records/' + d.record.source_id);
        if (this.ctx.alive() && d === this.data) { this.data = refreshed; await this.show(this.page); }
      });
      return;
    }
    if (!d.record.pdf_sha256 || !total) {
      stage.innerHTML = '<div class="reader-blank"><strong>暂无可阅读的正文</strong><p>拖入正文 PDF，或从本机选择文件。</p><button class="btn btn-sm" id="readerUpload">选择正文 PDF</button></div>';
      on(el('readerUpload'), () => this.replace());
      if (this.next?.pdf_sha256) {
        const {url} = await pageImage(this.ctx.base+'files/'+this.next.pdf_sha256+'/page?p=1');
        URL.revokeObjectURL(url);
      }
      return;
    }
    stage.innerHTML = '<div class="reader-blank" role="status">正在载入 PDF…</div>';
    const args = new URLSearchParams({p:this.page, zoom:this.zoom});
    if (this.next?.pdf_sha256) args.set('next', this.next.pdf_sha256);
    if (quote && !quote.page_only) {
      args.set('source_id',d.record.source_id);
      args.set('snippet_id',quote.snippet_id);
      args.set('rule_id',quote.rule_id);
    }
    try {
      const {url,top} = await pageImage(this.ctx.base+'files/'+d.record.pdf_sha256+'/page?'+args);
      if (ticket !== this.serial || !this.ctx.alive()) { URL.revokeObjectURL(url); return; }
      if (this.url) URL.revokeObjectURL(this.url);
      this.url = url;
      const loc = quote?.locations.find(l => l.pdf_page === this.page);
      const position = loc ? (quote.page_only ? `外部引文 · 第 ${loc.pdf_page} 页 · 原句待核` :
        `已定位第 ${loc.pdf_page} 页 · 字符 ${loc.start}–${loc.end}`) : '';
      stage.innerHTML = `${loc ? `<details class="reader-quote"><summary>${position}</summary><mark>${esc(quote.quote_original)}</mark></details>` : ''}
        <img class="physical-page" data-page="${this.page}" alt="PDF 第 ${this.page} 页">`;
      const img = stage.querySelector('img');
      img.dataset.sourceId = d.record.source_id;
      if (loc && top === null) stage.querySelector('details').open = true;
      if (loc && top !== null) img.onload = () => {
        if (ticket !== this.serial || !this.ctx.alive()) return;
        const offset = img.getBoundingClientRect().top - stage.getBoundingClientRect().top + img.clientHeight*top;
        if (offset > stage.clientHeight * .8) stage.scrollTop += offset - stage.clientHeight * .28;
      };
      img.style.width = (100*this.zoom/1.25)+'%';
      img.src = url;
    } catch (error) {
      if (ticket === this.serial && this.ctx.alive()) stage.innerHTML = '<div class="reader-blank">'+esc(error.message)+'</div>';
    }
  }
}
