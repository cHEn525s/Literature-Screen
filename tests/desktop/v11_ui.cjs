const assert = require('node:assert/strict');
const {test} = require('node:test');

globalThis.location = new URL('http://127.0.0.1/');

test('rule details show the article-specific outcome first and fold the rule wording', async () => {
  const {ruleDetails} = await import('../../src/literature_screen/ui/screening.js');
  const rule = {rule_id:'X09', type:'exclusion', label:'仅非抗癌治疗干预', target_clause:'<规则原文>'};
  const evaluation = {validated:true, status:'not_met', explanation:'干预为术后抗癌治疗。'};
  const html = ruleDetails(rule, evaluation);
  assert.match(html, /本篇 · 未命中排除条件[^]*AI 依据[^]*干预为术后抗癌治疗。[^]*<details class="rule-detail-clause">/);
  assert.match(html, /<summary>查看规则原文<\/summary><p>&lt;规则原文&gt;<\/p>/);
  assert.match(ruleDetails(rule, {...evaluation, validated:false}), /本篇 · 待核实/);
  assert.match(ruleDetails(rule), /本篇 · 暂无 AI 判断/);
  assert.match(ruleDetails({...rule, type:'inclusion'}, {...evaluation, status:'met'}), /本篇 · 符合纳入条件/);
});

test('AI failure details render the finish reason, usage and escaped validation detail', async () => {
  const {aiFailureDetails} = await import('../../src/literature_screen/ui/screening.js');
  const html = aiFailureDetails({diagnostics:{finish_reason:'stop', prompt_tokens:13222, completion_tokens:4096},
    final_validation_errors:['X02：<未知编号>']});
  assert.match(html, /<details.*?>/);
  assert.match(html, /结束原因 stop.*13,222.*4,096/);
  assert.match(html, /X02：&lt;未知编号&gt;/);
});

test('body notices offer the review beside the finding and keep machine details collapsed', async () => {
  const {bodyDetails, bodyNotices} = await import('../../src/literature_screen/ui/body_health.js');
  const font = 'font_encoding_artifacts_review';
  const health = {remaining:[font], confirmed:[], history:[], issues:[{
    code:font, title:'提取文字含异常字体编码', impact:'暂停 AI 初筛。', next_step:'请对照受影响页。', actions:['confirm','replace']}]};
  const warning = bodyNotices(health);
  assert.match(warning, /暂停 AI 初筛。.*请对照受影响页。/);
  assert.match(warning, />确认可用于 AI 初筛</);
  assert.doesNotMatch(warning, new RegExp('>' + font + '<'));
  const detail = bodyDetails({record:{title:'Title'}, body_health:health, page_count:3,
    diagnosis:{issues:[font],quality_evidence:[{pdf_page:2,text:'<test> /H12345'}]}}, true);
  assert.match(detail, /<details class="body-health-details">/);
  assert.match(detail, new RegExp(font));
  assert.match(detail, /data-health-page="2"/);
  assert.match(detail, /&lt;test&gt; \/H12345/);
});

test('body review saves only on a second click of the same confirmation button', async () => {
  const {bindHealth} = await import('../../src/literature_screen/ui/body_health.js');
  function confirmButton(issue, label) {
    return {
      dataset:{bodyAction:'confirm', bodyIssue:issue}, textContent:label, pressed:'false',
      classList:{add() {}, remove() {}},
      setAttribute(name, value) { this.pressed = value; },
      addEventListener(name, callback) { this.cancel = callback; }
    };
  }
  const doi = confirmButton('own_doi_conflict', '人工核对确认');
  const font = confirmButton('font_encoding_artifacts_review', '确认可用于 AI 初筛');
  const root = {querySelectorAll: selector => selector === '[data-body-action]' ? [doi,font] : []};
  const calls = [];
  bindHealth(root, (...args) => calls.push(args));
  await doi.onclick();
  assert.equal(doi.textContent, '再点一次确认');
  assert.equal(doi.pressed, 'true');
  await font.onclick();
  assert.equal(doi.textContent, '人工核对确认');
  font.cancel({key:'Escape'});
  await doi.onclick();
  assert.deepEqual(calls, []);
  await doi.onclick();
  assert.deepEqual(calls, [['confirm','own_doi_conflict']]);
  assert.equal(doi.pressed, 'false');
});

test('supplement upload offers either the generic button or a specific reference', async () => {
  const {supplementDetails} = await import('../../src/literature_screen/ui/supplements.js');
  const row = {number:1, status:'needs_verification', decision_status:'include', verdict:'附件待核实', links:{},
    channels:[{state:'unknown', name:'Europe PMC', detail:'元数据请求超时'}], files:[], gaps:[], archives:[],
    checked_at:'2026-11-30', probes:[{stage:'metadata',status:'unavailable',exception_type:'TimeoutError',elapsed_ms:22000}]};
  const unknown = supplementDetails(row, false);
  assert.match(unknown, /id="suppAddFileBtn"/);
  assert.match(unknown, /Europe PMC 探测明细/);
  assert.match(unknown, /元数据查询 · 请求未完成/);
  assert.match(unknown, /TimeoutError/);
  assert.match(unknown, /22,000 ms/);
  assert.doesNotMatch(unknown, /data-fill=|data-missing=|本篇待补附件/);
  const known = supplementDetails({...row, status:'detected', gaps:[{key:'gap-one',name:'supplement.pdf'}]}, false);
  assert.match(known, /data-fill="gap-one"[^>]*>补传此项/);
  assert.doesNotMatch(known, /id="suppAddFileBtn"/);
});

test('body notices render main-article confirm and protocol confirm actions with clarity summary', async () => {
  const {bodyNotices} = await import('../../src/literature_screen/ui/body_health.js');
  const html = bodyNotices({
    remaining:['not_main_article'], confirmed:[], history:[], report_type:'',
    summary:{file_type:'疑似研究方案', text_readability:'文字可完整提取', ai_eligibility:'暂不可进入 AI 初筛'},
    issues:[{code:'not_main_article', kind:'protocol', title:'当前文件疑似研究方案', impact:'暂停批量 AI 初筛。',
      next_step:'请核对。', actions:['confirm','confirm_protocol','replace']}]
  });
  assert.match(html, />确认当前文件为正文</);
  assert.match(html, />确认为研究方案</);
  assert.match(html, /文件类型：疑似研究方案.*文字：文字可完整提取.*AI：暂不可进入 AI 初筛/);
});

test('body shortcuts show their keys and reuse the two-step confirmation', async () => {
  const {bindHealth, bodyNotices, bodyShortcut} = await import('../../src/literature_screen/ui/body_health.js');
  const html = bodyNotices({issues:[{code:'protocol', actions:['confirm','confirm_protocol','replace','recheck','manual']}],
    confirmed:[], history:[]}, true);
  for (const key of ['C','P','R','D','M']) assert.match(html, new RegExp('aria-keyshortcuts="' + key + '"'));
  const button = {
    dataset:{bodyAction:'confirm', bodyIssue:'protocol', bodyKey:'C'},
    classList:{add() {}, remove() {}}, setAttribute() {}, addEventListener() {},
    focus() { this.focused = true; }, click() { this.completion = this.onclick(); }
  };
  const root = {querySelectorAll: sel => sel === '[data-body-action]' || sel.includes('"C"') ? [button] : []};
  const calls = [];
  bindHealth(root, (...args) => calls.push(args));
  assert.equal(bodyShortcut(root, {key:'c'}), true);
  await button.completion;
  assert.equal(button.focused, true);
  assert.match(button.innerHTML, /再按一次确认/);
  assert.equal(bodyShortcut(root, {key:'c', repeat:true}), false);
  assert.deepEqual(calls, []);
  assert.equal(bodyShortcut(root, {key:'C', target:button}), true);
  await button.completion;
  assert.deepEqual(calls, [['confirm','protocol']]);
});

test('after a queue move the next document is found by source ID before using its old index', async () => {
  const {ReviewQueue} = await import('../../src/literature_screen/ui/review_queue.js');
  const queue = Object.create(ReviewQueue.prototype);
  let position = 2;
  const refreshed = [];
  queue.filter = 'ready_to_decide';
  queue.query = 'study';
  queue.index = 5;
  queue.epoch = 1;
  queue.reset = async (...args) => refreshed.push(args);
  queue.ctx = {alive: () => true, call: async route => {
    assert.match(route, /filter=ready_to_decide&q=study&anchor=paper-b&limit=1/);
    return {position};
  }};
  await queue.reload('paper-b');
  position = -1;
  await queue.reload('paper-b', 4);
  assert.deepEqual(refreshed, [[2, false], [4, false]]);
});
