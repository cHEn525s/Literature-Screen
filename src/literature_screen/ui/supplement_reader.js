import {el, native, pageImage, toast} from './client.js';
import {esc, fmt, on} from './project_ui.js';

const recommendations = {
  results:['ok','AI 建议保留 · 实验结果'],
  mixed:['ok','AI 建议保留 · 混合材料'],
  non_result:['neutral','AI 建议跳过 · 非结果'],
  unclear:['warn','AI 判读待核']
};

const imageFile = file => /\.(png|jpe?g|tiff?)$/i.test(file.filename);
const retained = file => ['results','mixed'].includes(file.classification);
const reviewed = file => file.classification_origin === 'manual' && (retained(file) || file.classification === 'non_result');
const technicalPrefix = /^(?:校验待核|(?:word|ppt|xl|.*\/media)\/[^:：]+|page\s+\d+(?: chars [\d-]+)?|sheet\s+[^:：]+|text|image\s+\d+(?: \(OCR\))?)\s*[:：]\s*/i;
const caption = /^(?:(?:Supplementary|Supplemental|Extended Data|Additional)\s+)?(?:Table|Fig(?:ure)?\.?)\s+[A-Z]?\d+\b|^(?:补充附?[表图]|附[表图])\s*[A-Z]?\d+/i;
const genericLabel = /^https?:|^(?:supplement(?:ary|al)?(?: material| data| appendix| file)?|data supplement|download|appendix|补充材料)$/i;

function reasonText(review) {
  const evidence = review?.classification_evidence?.split(/\r?\n/).map(line=>line.trim()).filter(Boolean) || [];
  const reasons = evidence.filter(line=>!technicalPrefix.test(line));
  return [...new Set(reasons.length ? reasons : evidence.map(line=>line.replace(technicalPrefix,'')))].join(' ');
}

function filePresentation(file) {
  const auto = (file.reviews || []).findLast(r=>['automatic','external_multimodal'].includes(r.classification_origin)) ||
    (file.classification_origin==='automatic' && file.classification!=='pending' ? file : null);
  const reason = reasonText(auto);
  const label = (file.reference_label || '').trim();
  const reference = label!==file.filename && !genericLabel.test(label) ? label : '';
  const quote = (auto?.chunks || []).flatMap(chunk=>chunk.classification_quote_spans || [])
    .map(span=>span.quote?.trim().split(/\r?\n/)[0] || '').find(line=>caption.test(line));
  const stem = file.filename.replace(/\.[^.]+$/,'');
  const opaque = /^(?:mmc\d+$|nihms\d+[-_]|\d{8})/i.test(stem);
  const topic = reference || quote || (opaque && reason.split(/[。！？；，;]|\.(?:\s|$)/)[0]) || stem;
  const title = topic.length>100 ? topic.slice(0,99).trimEnd()+'…' : topic;
  let advice = auto && recommendations[auto.classification];
  if (auto && file.classification==='pending') advice = ['warn','历史 AI 建议 · 待重判'];
  else if (advice && auto.classification_origin==='external_multimodal') advice = [advice[0], '外部 '+advice[1]];
  else if (advice && !file.high_confidence && !reviewed(file)) advice = recommendations.unclear;
  const citations = auto?.classification_origin==='external_multimodal' ? auto.external_evidence || [] : [];
  return {title, reason, advice, citations};
}

function fileMeta(file) {
  const bytes = file.size;
  const size = bytes==null ? '' : bytes<1024 ? fmt(bytes)+' B' :
    (bytes<1024*1024 ? (bytes/1024).toFixed(1)+' KB' : (bytes/(1024*1024)).toFixed(1)+' MB');
  return file.filename + (size ? ' · '+size : '');
}

function decisionButtons(file, busy) {
  const decision = (value, label, pressed) =>
    `<button type="button" class="btn btn-sm decision-${value}" data-choice="${value}" aria-pressed="${pressed}" ${busy?'disabled':''}>${label}</button>`;
  return decision('results','1 保留',reviewed(file) && retained(file)) +
         decision('non_result','2 跳过',reviewed(file) && file.classification==='non_result');
}

export function inventoryRow(file, busy) {
  const {title, reason, advice, citations} = filePresentation(file);
  const meta = fileMeta(file);
  const format = file.filename.split('.').at(-1).toUpperCase();
  const openLabel = imageFile(file) ? '查看大图' : '打开原件';
  return `<article class="supp-file" data-file="${esc(file.sha256)}">
    <div class="supp-file-main">
      <div class="supp-file-identity">
        <span class="supp-file-format">${esc(format)}</span>
        <div class="supp-file-copy">
          <div class="supp-file-heading"><button type="button" class="file-select" data-select aria-pressed="false" title="${esc(title)}">${esc(title)}</button>
            ${advice ? `<span class="pill pill-${advice[0]}">${advice[1]}</span>` : ''}</div>
          <div class="supp-file-meta" title="${esc(meta)}">${esc(meta)}</div>
        </div>
      </div>
      <div class="file-decisions">
        <button type="button" class="btn btn-sm" data-original title="Space 看原件">${openLabel}</button>${decisionButtons(file,busy)}
      </div>
    </div>
    ${reason ? `<p class="supp-file-reason" title="${esc(reason)}">${esc(reason)}</p>` : ''}
    ${citations.length ? `<details class="supp-file-evidence"><summary>原件证据（${citations.length}）</summary>${citations.map(c=>
      `<p><strong>${c.pdf_page ? '第 '+esc(c.pdf_page)+' 页 · ' : ''}${esc(c.location)}</strong>　“${esc(c.quote)}”</p>`).join('')}</details>` : ''}
  </article>`;
}

export function reader(ctx, state, refresh) {
  let active, lightbox, working = false, opening = false;
  const current = () => active?.files.find(file=>file.sha256===state.sha);

  function select(file, focus = false) {
    state.sha = file.sha256;
    const list = el('suppInventory');
    for (const card of list.querySelectorAll('[data-file]')) {
      const selected = card.dataset.file===state.sha;
      card.classList.toggle('selected',selected);
      const button = card.querySelector('[data-select]');
      button.setAttribute('aria-pressed',String(selected));
      if (selected && focus) {
        button.focus({preventScroll:true});
        const visible = list.getBoundingClientRect(), rect = card.getBoundingClientRect();
        if (rect.top < visible.top) list.scrollTop -= visible.top - rect.top + 12;
        else if (rect.bottom > visible.bottom) list.scrollTop += rect.bottom - visible.bottom + 12;
      }
    }
  }

  function closeLightbox() {
    lightbox?.dialog.close();
  }

  async function openOriginal(file) {
    if (opening || lightbox?.dialog.open || active?.source_id!==state.sid) return;
    const sid = active.source_id;
    select(file);
    const query = new URLSearchParams({source_id:sid,sha256:file.sha256});
    if (!imageFile(file)) {
      opening = true;
      try {
        const {path} = await ctx.call('supplements/file/path?'+query);
        if (ctx.alive() && active?.source_id===sid && current()?.sha256===file.sha256) await native('open_external_file',path);
      } finally { opening = false; }
      return;
    }

    const {title, reason} = filePresentation(file);
    const dialog = document.createElement('dialog');
    const view = {dialog, sid, sha:file.sha256, url:null};
    lightbox = view;
    dialog.id = 'suppLightbox';
    dialog.setAttribute('aria-labelledby','suppLightboxTitle');
    dialog.innerHTML = `<header class="supp-lightbox-head"><div><strong id="suppLightboxTitle">${esc(title)}</strong>
      <div class="supp-file-meta">${esc(fileMeta(file))}</div></div></header>
      <div class="supp-image-frame" role="status">正在读取原图…</div>
      <footer class="supp-lightbox-foot">${reason ? '<p>'+esc(reason)+'</p>' : ''}
      <div class="file-decisions">${decisionButtons(file,active.busy)}
        <button type="button" class="btn btn-sm" id="closeSuppLightbox" autofocus>Esc 关闭</button></div></footer>`;
    document.body.append(dialog);
    dialog.addEventListener('close',()=>{
      if (view.url) URL.revokeObjectURL(view.url);
      if (lightbox===view) lightbox = null;
      dialog.remove();
    },{once:true});
    dialog.onclick = event => { if (event.target===dialog) dialog.close(); };
    el('closeSuppLightbox').onclick = closeLightbox;
    for (const button of dialog.querySelectorAll('[data-choice]')) {
      on(button,()=>decide(file,button.dataset.choice));
    }
    dialog.showModal();
    const frame = dialog.querySelector('.supp-image-frame');
    try {
      const {url} = await pageImage(ctx.base+'supplements/file/page?'+query);
      if (!ctx.alive() || lightbox!==view || !dialog.open) { URL.revokeObjectURL(url); return; }
      view.url = url;
      const image = document.createElement('img');
      image.src = url;
      image.alt = file.filename;
      frame.replaceChildren(image);
    } catch (error) {
      if (dialog.open) frame.textContent = error.message;
    }
  }

  async function commit(route, payload, file) {
    if (working || !active || active.busy || active.source_id!==state.sid) return;
    working = true;
    const row = active;
    try {
      const result = await ctx.call('supplements/'+route,'POST',{source_id:row.source_id,...payload});
      if (!ctx.alive() || state.sid!==row.source_id) return;
      closeLightbox();
      const saved = new Set(file ? [file.sha256] : result.adopted);
      if (!file) toast(`已采纳 ${saved.size} 份 AI 建议`);
      const index = row.files.indexOf(file);
      const following = [...row.files.slice(index+1), ...row.files.slice(0,Math.max(index,0))];
      const next = following.find(item=>!saved.has(item.sha256) && !reviewed(item));
      state.sha = next?.sha256 || file?.sha256 || state.sha;
      await refresh({after:row.review_count && !next ? row.source_id : '', focus:true});
    } catch (error) { toast(error.message); }
    finally { working = false; }
  }

  function decide(file, value) {
    if (!file) return;
    const classification = value==='results' && file.classification==='mixed' ? 'mixed' : value;
    return commit('classify/override',{sha256:file.sha256,classification},file);
  }

  function keyboard(event) {
    if (!ctx.alive() || active?.source_id!==state.sid || !current() || event.isComposing || event.altKey || event.ctrlKey ||
        event.metaKey || event.shiftKey || !el('modalBackdrop').classList.contains('hidden')) return;
    const editing = node => node?.closest?.('input,textarea,select,[role=textbox]') || node?.isContentEditable;
    if (editing(event.target) || editing(document.activeElement)) return;
    const key = event.key;
    const space = key===' ' || event.code==='Space';
    const enlarged = lightbox?.dialog.open;
    if (enlarged && (space || key==='Escape')) {
      event.preventDefault();
      if (!event.repeat) closeLightbox();
    } else if (key==='1' || key==='2') {
      event.preventDefault();
      if (!event.repeat) decide(current(),key==='1'?'results':'non_result');
    } else if (!enlarged && space && !event.target.closest?.('button:not([data-select])')) {
      event.preventDefault();
      if (!event.repeat) openOriginal(current()).catch(error=>toast(error.message));
    } else if (!enlarged && ['ArrowUp','ArrowDown'].includes(key)) {
      event.preventDefault();
      const index = active.files.indexOf(current()) + (key==='ArrowDown' ? 1 : -1);
      if (active.files[index]) select(active.files[index],true);
    }
  }

  document.addEventListener('keydown',keyboard);
  ctx.cleanup(()=>{
    active = null;
    closeLightbox();
    document.removeEventListener('keydown',keyboard);
  });
  return {
    bind(row,busy,focus) {
      if (lightbox && lightbox.sid!==row?.source_id) closeLightbox();
      active = row ? {...row,busy} : null;
      if (!row?.files.length) return;
      for (const [index, card] of [...el('suppInventory').querySelectorAll('[data-file]')].entries()) {
        const file = row.files[index];
        card.onclick = event => {
          if (!event.target.closest('button') || event.target.closest('[data-select]')) select(file);
        };
        on(card.querySelector('[data-original]'),()=>openOriginal(file));
        for (const button of card.querySelectorAll('[data-choice]')) on(button,()=>decide(file,button.dataset.choice));
      }
      select(current() || row.files.find(file=>!reviewed(file)) || row.files[0],focus);
    },
    adopt:()=>commit('classify/adopt',{})
  };
}
