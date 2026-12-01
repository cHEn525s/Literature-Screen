/* Project-specific rule selection never invokes a model or edits article records. */
window.projectRulePanel = (() => {
  const node = id => document.getElementById(id);
  const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  let pid = null, generation = 0, saved = null, busy = false;
  const path = (project, suffix) => '/api/projects/' + encodeURIComponent(project) + '/project-rules' + suffix;
  async function api(project, suffix, data) {
    const response = await fetch(path(project, suffix), data === undefined ? {} : {
      method:'POST', headers:{'Content-Type':'application/json','X-Workbench-Token':INTAKE_TOKEN}, body:JSON.stringify(data)
    });
    const value = await response.json();
    if (!response.ok) throw Error(value.error || '规则操作失败');
    return value;
  }
  function message(text, error = false) {
    node('rulesMessage').textContent = text;
    node('rulesMessage').className = error ? 'delete-error' : 'small';
  }
  function reset() {
    saved = null;
    node('rulesImpact').hidden = true;
    node('confirmRules').checked = false;
    controls();
  }
  function controls() {
    node('applyRules').disabled = busy || !saved || !node('confirmRules').checked;
    node('previewRules').disabled = busy;
    node('ruleTemplate').disabled = busy;
    node('confirmRules').disabled = busy;
    node('cancelRules').disabled = busy;
  }
  async function load(project) {
    const seq = ++generation;
    pid = project;
    reset();
    node('ruleEditor').hidden = true;
    node('currentRules').textContent = '正在读取规则…';
    node('retryRules').hidden = true;
    node('rulesNotice').textContent = '';
    message('');
    try {
      const value = await api(project, '');
      if (seq !== generation) return;
      node('currentRules').textContent = `当前使用：${value.current.name}（版本 ${value.current.version}）`;
      node('rulesNotice').textContent = value.editable ? value.notice : '第一批已完成项目的规则保持只读，不受其他项目切换影响。';
      node('ruleTemplate').innerHTML = value.templates.map(t => `<option value="${escape(t.id)}">${escape(t.name)}</option>`).join('');
      if (value.current.id) node('ruleTemplate').value = value.current.id;
      node('ruleEditor').hidden = !value.editable;
    } catch (error) {
      if (seq === generation) {
        node('currentRules').textContent = '规则读取未完成';
        node('retryRules').hidden = false;
        message(error.message, true);
      }
    }
  }
  node('retryRules').onclick = () => load(pid);
  node('ruleTemplate').onchange = () => { reset(); message(''); };
  node('confirmRules').onchange = controls;
  node('cancelRules').onclick = () => { reset(); message('已取消，当前规则未改变。'); };
  node('previewRules').onclick = async () => {
    if (busy) return;
    const selectedProject = pid, seq = generation, target = node('ruleTemplate').value;
    reset(); busy = true; controls(); message('正在核对变更影响…');
    try {
      const value = await api(selectedProject, '/preview', {template_id:target});
      if (seq !== generation) return;
      if (value.unchanged) { message('所选规则就是当前版本，无需切换。'); return; }
      saved = value;
      const impact = value.impact;
      node('rulesImpactSummary').textContent = `将改用“${value.target_name}”。保留 ${impact.records} 条文献、${impact.registered_records} 条资料登记和 ${impact.supplementary_records} 条附件记录。已有筛选或审阅结果 ${impact.saved_assessments} 篇（含API结果 ${impact.api_assessments} 篇）、人工审核 ${impact.human_reviews} 条、最终决定 ${impact.final_decision_events} 条需按新规则核对；${impact.frozen_collections} 个旧冻结集合保留作历史记录，后续请重新冻结。`;
      node('ruleChanges').innerHTML = value.rule_changes.map(r => `<details><summary>${escape(r.rule_id)} ${escape(r.label)}</summary><p>原条款：${escape(r.before)}</p><p>新条款：${escape(r.after)}</p><p>原操作解释：${escape(r.explanation_before)}</p><p>新操作解释：${escape(r.explanation_after)}</p></details>`).join('');
      node('rulesImpact').hidden = false;
      message('预览已完成，尚未切换规则。');
    } catch (error) { if (seq === generation) message(error.message, true); }
    finally { busy = false; controls(); }
  };
  node('applyRules').onclick = async () => {
    if (busy || !saved || !node('confirmRules').checked) return;
    const selectedProject = pid, seq = generation, plan = saved;
    busy = true; controls(); message('正在保存规则…');
    try {
      const value = await api(selectedProject, '/change', {template_id:plan.target_id, preview_token:plan.preview_token, confirmed:true});
      if (seq !== generation) return;
      await load(selectedProject);
      if (seq + 1 === generation) message(value.notice || '当前规则未变化。');
    } catch (error) {
      if (seq === generation) { reset(); message(error.message + '；请重新预览后保存。', true); }
    } finally { busy = false; controls(); }
  };
  return {load, sync:controls};
})();
