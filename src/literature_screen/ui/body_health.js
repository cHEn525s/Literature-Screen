import {el, toast} from './client.js';
import {esc, modal, on} from './project_ui.js';

const actions = {confirm:'人工核对确认', confirm_protocol:'确认为研究方案', replace:'替换正文', recheck:'重新检测',
  manual:'转人工全文审核', reassign:'纠正正文归属', attachment:'改为本篇附件', resume_ai:'恢复 AI 初筛资格'};
const font = 'font_encoding_artifacts_review';
const shortcuts = {confirm:'C', confirm_protocol:'P', attachment:'A', replace:'R',
  recheck:'D', manual:'M', reassign:'G', resume_ai:'U'};
const typeIssues = new Set(['not_main_article', 'supplement_or_appendix', 'protocol', 'abstract_or_poster']);
const isConfirm = action => action === 'confirm' || action === 'confirm_protocol';
const confirmsReadability = (action, issue) => action === 'confirm' && issue === font;
const requiresSecondPress = (action, issue) => isConfirm(action) && !confirmsReadability(action, issue);
const actionLabel = (action, issue, kind = '') => {
  if (confirmsReadability(action, issue)) return '确认可用于 AI 初筛';
  if (action === 'confirm' && (typeIssues.has(kind) || typeIssues.has(issue))) return '确认当前文件为正文';
  if (action === 'replace' && ['body_missing','body_unobtainable','pdf_not_found'].includes(issue)) return '补传正文';
  return actions[action];
};
const buttonText = (label, key) => esc(label) + (key ? ` <span class="kbd" aria-hidden="true">${esc(key)}</span>` : '');
const button = (action, issue = '', kind = '', showShortcuts = false) => {
  const key = showShortcuts ? shortcuts[action] : '';
  return `<button class="btn btn-sm" data-body-action="${action}" data-body-issue="${esc(issue)}"${kind ? ` data-body-kind="${esc(kind)}"` : ''}${key ? ` data-body-key="${key}" aria-keyshortcuts="${key}"` : ''}${requiresSecondPress(action, issue) ? ' aria-pressed="false"' : ''}>${buttonText(actionLabel(action, issue, kind), key)}</button>`;
};
const date = value => value ? new Date(value).toLocaleString('zh-CN', {hour12:false}) : '—';

export function bodyNotices(health, showShortcuts = false) {
  if (!health) return '';
  const summary = health.summary ? `<p class="hint">文件类型：${esc(health.summary.file_type)} · 文字：${esc(health.summary.text_readability)} · AI：${esc(health.summary.ai_eligibility)}</p>` : '';
  const status = health.manual ? '已转人工全文审核' :
    health.report_type === 'protocol' ? '<span class="pill pill-warn">研究方案</span> 已确认报告类型，可按需显式发起单篇 AI 辅助核实' :
    health.confirmed.length ? (health.ai_eligible ? '正文已复核，可用于 AI 初筛' : '已保存部分复核，仍有问题待处理') : '';
  const showSummary = summary && (health.issues.length || health.confirmed.length || health.report_type === 'protocol' || health.manual);
  return `${status ? `<p class="hint">${status} ${health.can_resume_ai ? button('resume_ai', '', '', showShortcuts) : ''}</p>` : ''}${showSummary ? summary : ''}
    ${health.issues.map(i => `<div class="body-health-notice"><strong>${esc(i.title)}</strong>
      <p class="review-copy">${esc(i.impact)} ${esc(i.next_step)}</p>
      <div class="project-actions">${i.actions.filter(a => a !== 'manual' || !health.manual).map(a => button(a,i.code,i.kind,showShortcuts)).join('')}</div></div>`).join('')}`;
}

export function bodyShortcut(root, event) {
  if (event.repeat || !/^[a-z]$/i.test(event.key)) return false;
  const buttons = [...root.querySelectorAll(`[data-body-key="${event.key.toUpperCase()}"]:not(:disabled)`)];
  if (!buttons.length) return false;
  const readability = buttons.find(b => confirmsReadability(b.dataset.bodyAction, b.dataset.bodyIssue));
  const target = buttons.includes(event.target) ? event.target : readability || buttons[0];
  target.focus({preventScroll:true});
  if (buttons.length === 1 || target === event.target || target === readability) target.click();
  return true;
}

export function bodyDetails(d, canOpenPage) {
  const h = d.body_health, f = d.diagnosis || {}, r = d.record;
  if (!h || (!h.issues.length && !h.history.length && !h.confirmed.length)) return '';
  const codes = [...new Set([...(f.issues || []), ...h.remaining, ...h.confirmed, f.technical_error, f.version].filter(Boolean))];
  const ranges = f.pagination?.candidate_ranges || [];
  const samples = f.quality_evidence || [];
  const pageLink = (number, label) => canOpenPage && d.page_count >= number ?
    `<button class="btn btn-ghost btn-sm" data-health-page="${Number(number)}">${label}</button>` : '';
  return `<details class="body-health-details"><summary>正文体检详情与处理记录</summary>
    <p class="hint">异常代码 ${codes.map(esc).join('、') || '—'}</p>
    <p>清单题名 ${esc(r.title || '—')}</p>
    <p>清单 DOI ${esc(r.doi || '—')} · PMID ${esc(r.pmid || '—')}</p>
    ${f.frontmatter ? `<p>PDF 首页提取文字 ${esc(f.frontmatter.slice(0,700))}</p>` : ''}
    ${f.found_dois?.length || f.found_pmids?.length ? `<p>PDF 检出 DOI ${esc(f.found_dois.join('、') || '—')} · PMID ${esc(f.found_pmids.join('、') || '—')}</p>` : ''}
    ${pageLink(1,'查看 PDF 首页')}
    ${d.page_count ? `<p>PDF 实际页数 ${d.page_count} ${pageLink(d.page_count,'查看末页')}</p>` : ''}
    ${ranges.map(p => `<p>印刷页码 ${esc(p.start)}–${esc(p.end)}，预期 ${esc(p.expected_count)} 页，实际 ${esc(p.actual_count)} 页</p>`).join('')}
    ${f.type_evidence?.length ? `<p>文档类型依据 ${f.type_evidence.map(esc).join('、')}</p>` : ''}
    ${samples.map(s => `<div class="rule-detail"><strong>第 ${esc(s.pdf_page)} 页</strong> ${pageLink(s.pdf_page,'查看原页')}
      <p>${esc(s.text || '该页未提取到文字')}</p></div>`).join('')}
    ${d.page_count && h.remaining.includes(font) && !samples.length ? '<p class="hint">重新检测可显示受影响页和提取文字片段。</p>' : ''}
    ${h.history.map(e => `<p class="hint">${esc(date(e.confirmed_at))} · ${esc(actions[e.action] || e.action)}
      ${e.issues.length ? ' · ' + e.issues.map(esc).join('、') : ''} ${esc(e.note)}${e.target_source_id ? ' · ' + esc(e.target_source_id) : ''}</p>
      ${e.pdf_sha256 ? `<p class="hint body-health-hash">PDF 指纹 ${esc(e.pdf_sha256)}</p>` : ''}`).join('')}
    </details>`;
}

export function bindHealth(root, act, openPage) {
  let selected = null;
  function clearSelection() {
    if (!selected) return;
    selected.classList.remove('btn-primary');
    selected.setAttribute('aria-pressed', 'false');
    const label = actionLabel(selected.dataset.bodyAction, selected.dataset.bodyIssue, selected.dataset.bodyKind);
    if (selected.dataset.bodyKey) selected.innerHTML = buttonText(label, selected.dataset.bodyKey);
    else selected.textContent = label;
    selected = null;
  }
  for (const b of root.querySelectorAll('[data-body-action]')) {
    const {bodyAction: action, bodyIssue: issue} = b.dataset;
    const twoStep = requiresSecondPress(action, issue);
    on(b, () => {
      if (twoStep && selected !== b) {
        clearSelection();
        selected = b;
        b.classList.add('btn-primary');
        b.setAttribute('aria-pressed', 'true');
        if (b.dataset.bodyKey) b.innerHTML = buttonText('再按一次确认', b.dataset.bodyKey);
        else b.textContent = '再点一次确认';
        return;
      }
      clearSelection();
      return act(action, issue);
    });
    if (twoStep) b.addEventListener('keydown', event => {
      if (event.key === 'Escape' && selected === b) clearSelection();
    });
  }
  for (const b of root.querySelectorAll('[data-health-page]')) on(b, () => openPage(Number(b.dataset.healthPage)));
}

export async function handleHealth(ctx, row, action, issue, replace, refreshed) {
  if (action === 'replace') return replace();
  async function submit(extra = {}) {
    if (!ctx.alive()) return;
    const result = await ctx.call('records/'+row.source_id+'/body-health','POST',{
      action, issue, expected_pdf_sha256:row.pdf_sha256 || '', expected_check_id:row.check_id || '', confirmed:true, ...extra});
    if (!ctx.alive()) return;
    toast(result.body_health.ai_eligible ? '正文可用于 AI 初筛。' :
      result.body_health.single_ai_eligible ? '已确认研究方案，可显式发起单篇 AI 辅助核实。' :
      action === 'recheck' ? '正文已重新检测。' : '正文处理已保存。');
    await refreshed(action);
  }
  if (isConfirm(action) || action === 'recheck' || action === 'resume_ai') return submit();
  const instruction = ({
    manual:'保存后可在裁决台阅读 PDF，并记录人工纳入、排除或待核实决定。',
    attachment:'请确认 PDF 属于本篇附件。保存后可在本篇附件列表找到文件，同时可补传论文正文。',
    reassign:'查找应接收这份 PDF 的文献，并核对其题名和标识。系统会对新关联重新体检。'})[action];
  modal(actionLabel(action, issue), `<p>${esc(instruction)}</p>
    ${action === 'reassign' ? '<div class="project-actions"><input id="bodyTargetQuery" class="input" placeholder="编号、PMID 或题名"><button id="bodyTargetSearch" class="btn btn-sm">查询</button></div><select id="bodyTarget" class="input" aria-label="PDF 应归属的文献"><option value="">请选择文献</option></select>' : ''}
    ${action === 'manual' ? '<label class="field">选填备注<textarea id="bodyReviewNote" class="input" maxlength="500"></textarea></label>' : ''}`,
    actionLabel(action, issue), async () => {
      const note = el('bodyReviewNote')?.value || '';
      const target_source_id = el('bodyTarget')?.value || '';
      if (action === 'reassign' && !target_source_id) throw new Error('请选择 PDF 应归属的文献。');
      await submit({note, target_source_id});
    });
  if (action === 'reassign') on(el('bodyTargetSearch'), async () => {
    const q = el('bodyTargetQuery').value.trim();
    if (!q) throw new Error('请输入编号、PMID 或题名。');
    const data = await ctx.call('records?' + new URLSearchParams({filter:'all',q,limit:30}));
    if (!el('bodyTarget')) return;
    const usable = data.rows.filter(r => r.source_id !== row.source_id && (!r.pdf_sha256 || r.pdf_sha256 === row.pdf_sha256));
    el('bodyTarget').replaceChildren(new Option(usable.length ? '请选择文献' : '没有可接收的匹配文献',''),
      ...usable.map(r => new Option(`#${r.number} ${r.pmid || ''} ${r.title}`,r.source_id)));
  });
}
