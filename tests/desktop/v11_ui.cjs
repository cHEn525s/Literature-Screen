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

test('PDF identity review saves on a second click of the same confirmation button', async () => {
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
  const pmid = confirmButton('own_pmid_conflict', '人工核对确认');
  const root = {querySelectorAll: selector => selector === '[data-body-action]' ? [doi,pmid] : []};
  const calls = [];
  bindHealth(root, (...args) => calls.push(args));
  await doi.onclick();
  assert.equal(doi.textContent, '再点一次确认');
  assert.equal(doi.pressed, 'true');
  await pmid.onclick();
  assert.equal(doi.textContent, '人工核对确认');
  pmid.cancel({key:'Escape'});
  await doi.onclick();
  assert.deepEqual(calls, []);
  await doi.onclick();
  assert.deepEqual(calls, [['confirm','own_doi_conflict']]);
  assert.equal(doi.pressed, 'false');
});

test('supplement review keeps manual upload and puts the missing-item action beside the article', async () => {
  const {supplementDetails} = await import('../../src/literature_screen/ui/supplements.js');
  const row = {number:1, bucket:'incomplete', review_count:0, decision_status:'include', verdict:'附件待核实', links:{},
    channels:[{key:'epmc', state:'unknown', name:'Europe PMC', detail:'元数据请求超时'}], files:[], gaps:[], archives:[],
    checked_at:'2026-11-30', probes:[{stage:'metadata',status:'unavailable',exception_type:'TimeoutError',elapsed_ms:22000}]};
  const unknown = supplementDetails(row, false);
  assert.match(unknown, /id="suppAddFileBtn"/);
  assert.match(unknown, /核查明细 ▸/);
  assert.match(unknown, /id="probeLog" hidden/);
  assert.match(unknown, /EPMC <span/);
  assert.match(unknown, /元数据查询 · 请求未完成/);
  assert.match(unknown, /TimeoutError/);
  assert.match(unknown, /22,000 ms/);
  assert.doesNotMatch(unknown, /data-fill=|suppIgnoreGaps|suppPreview|ScanSci|抓取本篇/);
  const known = supplementDetails({...row, gaps:[{key:'gap-one',name:'supplement.pdf'}]}, false);
  assert.match(known, /data-fill="gap-one"[^>]*>补传此项/);
  assert.match(known, /data-missing="gap-one"[^>]*>登记无法取得/);
  assert.match(known, /id="suppAddFileBtn"/);
  assert.match(known, /忽略剩余 1 项缺件/);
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

test('one C press saves the font review, including when an identity issue also uses C', async () => {
  const {bindHealth, bodyNotices, bodyShortcut} = await import('../../src/literature_screen/ui/body_health.js');
  const html = bodyNotices({issues:[{code:'protocol', actions:['confirm','confirm_protocol','replace','recheck','manual']}],
    confirmed:[], history:[]}, true);
  for (const key of ['C','P','R','D','M']) assert.match(html, new RegExp('aria-keyshortcuts="' + key + '"'));
  const button = {
    dataset:{bodyAction:'confirm', bodyIssue:'font_encoding_artifacts_review', bodyKey:'C'},
    focus() { this.focused = true; }, click() { this.completion = this.onclick(); }
  };
  const other = {dataset:{bodyAction:'confirm',bodyIssue:'own_doi_conflict',bodyKey:'C'}, addEventListener() {}};
  const root = {querySelectorAll: sel => sel === '[data-body-action]' || sel.includes('"C"') ? [other,button] : []};
  const calls = [];
  bindHealth(root, (...args) => calls.push(args));
  assert.equal(bodyShortcut(root, {key:'c', repeat:true}), false);
  assert.deepEqual(calls, []);
  assert.equal(bodyShortcut(root, {key:'c'}), true);
  await button.completion;
  assert.equal(button.focused, true);
  assert.deepEqual(calls, [['confirm','font_encoding_artifacts_review']]);
  calls.length = 0;
  button.click();
  await button.completion;
  assert.deepEqual(calls, [['confirm','font_encoding_artifacts_review']]);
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

test('attachment cards display cited topics and clean AI reasons above manual choices', async () => {
  const {inventoryRow} = await import('../../src/literature_screen/ui/supplement_reader.js');
  const suggestion = {classification:'mixed',classification_origin:'automatic',
    classification_evidence:'校验待核：引文位置变化\n完整呈现分层结果与方法。\nword/document.xml: Table S1: details'};
  const file = {sha256:'abcd',filename:'A&B.pdf',size:2048,reference_label:'Table S1 · 疗效结果',...suggestion};
  const pending = inventoryRow(file,false);
  assert.match(pending,/Table S1 · 疗效结果/);
  assert.match(pending,/A&amp;B.pdf · 2.0 KB/);
  assert.match(pending,/AI 判读待核/);
  assert.match(pending,/完整呈现分层结果与方法。/);
  assert.doesNotMatch(pending,/校验待核：|word\/document.xml|aria-pressed="true"/);
  const html = inventoryRow({...file,classification_origin:'manual',reviews:[suggestion]}, false);
  assert.match(html,/A&amp;B.pdf/);
  assert.match(html,/data-choice="results" aria-pressed="true"/);
  assert.match(html,/data-choice="non_result" aria-pressed="false"/);
});

test('external attachment suggestions show a definite decision, reason and located evidence before manual review', async () => {
  const {inventoryRow} = await import('../../src/literature_screen/ui/supplement_reader.js');
  for (const [kind, expected] of [['mixed','保留'], ['non_result','跳过']]) {
    const suggestion = {classification:kind, classification_origin:'external_multimodal',
      classification_evidence:'根据附件内容判断。', external_evidence:[{location:'Table S1',pdf_page:2,quote:'Arm B < 15%'}]};
    const html = inventoryRow({...suggestion, reviews:[suggestion], filename:'material.pdf', sha256:'x'},false);
    assert.ok(html.includes('外部 AI 建议'+expected));
    assert.match(html,/根据附件内容判断。/);
    assert.match(html,/第 2 页 · Table S1[^]*Arm B &lt; 15%/);
    assert.doesNotMatch(html,/AI 判读待核|aria-pressed="true"/);
  }
});
