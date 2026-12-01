import {api, el, toast} from './client.js';
import {openWizard} from './onboarding.js';
import {SettingsPage} from './settings.js';
import {ProjectViews} from './project_views.js';

const apply = async state => { page.load(state); await views.load(state); };
const page = new SettingsPage(() => openWizard(page, apply), async path => {
  if (!page.state.initialized) { openWizard(page, apply, path); return; }
  await page.pending;
  await apply(await api('app/onboarding', 'POST', {workspace_dir: path}));
  toast('已打开工作区');
});
const views = new ProjectViews(page);

el('shell').inert = true;
try {
  const state = await api('app/bootstrap');
  await apply(state);
  el('shell').inert = false;
  if (!state.initialized) openWizard(page, apply);
  if (state.startup_issue) toast(state.startup_issue);
} catch (error) {
  const message = document.createElement('div');
  message.className = 'toast';
  message.textContent = '工作区加载失败。' + error.message;
  const retry = document.createElement('button');
  retry.className = 'btn btn-sm';
  retry.textContent = '重试';
  retry.onclick = () => location.reload();
  message.append(retry);
  el('toastStack').append(message);
}
