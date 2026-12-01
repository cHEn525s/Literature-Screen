export const el = id => document.getElementById(id);
const session = new URLSearchParams(location.hash.slice(1));

async function request(path, method, body) {
  const headers = {'X-App-Token': session.get('token') || ''};
  const file = body instanceof File;
  if (body !== undefined) headers['Content-Type'] = file ? 'application/octet-stream' : 'application/json';
  const response = await fetch('/api/v1/' + path, {
    method, headers, body: body === undefined || file ? body : JSON.stringify(body),
    cache: 'no-store', credentials: 'omit', redirect: 'error'
  });
  if (!response.ok) throw new Error((await response.json()).error || '本机请求失败。');
  return response;
}

export async function api(path, method = 'GET', body) {
  return (await request(path, method, body)).json();
}

export async function pageImage(path) {
  const response = await request(path, 'GET');
  const anchor = response.headers.get('X-Quote-Y');
  return {url:URL.createObjectURL(await response.blob()), top:anchor === null ? null : Number(anchor)};
}

export async function saveExport(path, name) {
  const bytes = new Uint8Array(await (await request(path, 'GET')).arrayBuffer());
  let raw = '';
  for (let i = 0; i < bytes.length; i += 8192) raw += String.fromCharCode(...bytes.subarray(i, i + 8192));
  const saved = await native('save_export', name, btoa(raw));
  if (saved) toast('已导出至 ' + saved);
}

export function toast(message) {
  const stack = el('toastStack');
  const transient = [...stack.querySelectorAll('.toast:not(.light)')];
  while (transient.length >= 2) transient.shift().remove();
  const node = document.createElement('div');
  node.className = 'toast';
  node.textContent = message;
  stack.append(node);
  setTimeout(() => node.remove(), 4200);
}

export function status(node, tone, label) {
  node.className = 'status-dot ' + tone;
  node.textContent = label;
}

export async function native(action, ...args) {
  if (!window.pywebview?.api) throw new Error('原生对话框尚未就绪，请在桌面窗口中重试。');
  return window.pywebview.api[action](...args);
}

export function optionsFor(spec, model) {
  return spec.rules.find(([pattern]) => new RegExp(pattern, 'i').test(model))[1];
}

if (session.get('dev') === '1') {
  document.addEventListener('keydown', event => {
    if (event.key === 'F5') { event.preventDefault(); location.reload(); }
  });
}
