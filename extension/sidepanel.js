'use strict';

const $ = (sel) => document.querySelector(sel);
const DEFAULT_SERVER = 'http://127.0.0.1:8756';
const BUILD = (chrome.runtime && chrome.runtime.getManifest && chrome.runtime.getManifest().version) || '?';

let cfg = { server: DEFAULT_SERVER, token: '' };
let visionOn = false;

function bg(msg) {
  return new Promise((resolve) => {
    try {
      chrome.runtime.sendMessage(msg, (res) => {
        if (chrome.runtime.lastError) return resolve({ ok: false, error: chrome.runtime.lastError.message });
        resolve(res || { ok: false, error: 'background did not answer' });
      });
    } catch (e) {
      resolve({ ok: false, error: String((e && e.message) || e) });
    }
  });
}

function logLine(text, kind = '') {
  const box = $('#sp-log');
  if (!box) return;
  const div = document.createElement('div');
  div.className = 'log-item' + (kind ? ' ' + kind : '');
  const now = new Date();
  const stamp = now.toTimeString().slice(0, 5);
  div.textContent = `[${stamp}] ${text}`;
  box.appendChild(div);
  while (box.children.length > 60) box.removeChild(box.firstChild);
  box.scrollTop = box.scrollHeight;
}

async function api(path, opts = {}) {
  return bg({ type: 'api', server: cfg.server, token: cfg.token, path, ...opts });
}

async function activeTab() {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  return tabs && tabs[0];
}

async function sendToPage(msg) {
  const tab = await activeTab();
  if (!tab || tab.id == null) return { ok: false, error: 'no active tab' };
  return bg({ type: 'broadcast', msg, tabId: tab.id });
}

async function refreshVision() {
  const btn = $('#sp-vision');
  if (!btn || !chrome.permissions || !chrome.permissions.contains) return false;
  try {
    const hasAll = await chrome.permissions.contains({ origins: ['https://*/*'] });
    let hasSite = false;
    const tab = await activeTab();
    if (!hasAll && tab && /^https?:\/\//.test(tab.url || '')) {
      try {
        const origin = new URL(tab.url).origin + '/*';
        hasSite = await chrome.permissions.contains({ origins: [origin] });
      } catch (e) {}
    }
    visionOn = !!(hasAll || hasSite);
    btn.classList.toggle('on', visionOn);
    btn.textContent = visionOn ? '👁 Vision ON' : '👁 Vision OFF';
    btn.title = visionOn
      ? 'Vision AI screenshots are enabled — click to turn off'
      : 'Click to grant Chrome permission for Vision AI screenshots';
    return visionOn;
  } catch (e) {
    return false;
  }
}

async function refreshActiveTab() {
  const hostEl = $('#sp-host');
  const infoEl = $('#sp-pageinfo');
  const tab = await activeTab();
  if (!tab || !/^https?:/.test(tab.url || '')) {
    if (hostEl) hostEl.textContent = 'No web page active';
    if (infoEl) infoEl.textContent = 'Switch to a job posting or application tab';
    return;
  }
  let host = tab.url;
  try { host = new URL(tab.url).hostname; } catch (e) {}
  if (hostEl) hostEl.textContent = host;

  const page = await bg({ type: 'broadcast', msg: { type: 'status' }, tabId: tab.id });
  const frames = (page.results || []).filter(Boolean);
  if (!frames.length) {
    if (infoEl) infoEl.textContent = page.ok ? 'No FillDesk content script in tab' : (page.error || 'Reload tab to connect');
    return;
  }
  const fields = frames.reduce((n, r) => n + (r.fields || 0), 0);
  const appLike = frames.some((r) => r.appLike);
  if (infoEl) {
    infoEl.textContent = `${fields} field${fields === 1 ? '' : 's'} across ${frames.length} frame${frames.length === 1 ? '' : 's'}${appLike ? ' · application detected' : ''}`;
  }
}

async function refreshServerAndSources() {
  const c = await bg({ type: 'get-config' });
  cfg = { server: (c && c.server) || DEFAULT_SERVER, token: (c && c.token) || '' };
  const verEl = $('#sp-ver');
  if (verEl) verEl.textContent = 'v' + BUILD;

  const st = await api('/api/status');
  const dot = $('#sp-dot');
  const srv = $('#sp-server-status');
  const stats = $('#sp-stats');
  if (!st.ok) {
    if (dot) dot.classList.remove('on');
    if (srv) srv.textContent = st.error || 'Cannot reach local FillDesk server';
    return;
  }
  const s = st.data || {};
  if (dot) dot.classList.add('on');
  const modelLabel = s.llm && s.llm.provider !== 'none' ? (s.llm.model || s.llm.provider) : 'rule-based';
  if (srv) srv.textContent = `Connected · ${modelLabel} · profile ${(s.profile && s.profile.score) || 0}%`;
  if (stats && s.stats) stats.textContent = `${s.stats.filled || 0} filled · ${s.jobs || 0} jobs`;

  const list = await api('/api/autofill/latest');
  const sel = $('#sp-source');
  if (sel) {
    const saved = await bg({ type: 'get-packet' });
    const prev = sel.value;
    sel.innerHTML = '<option value="profile">Master Profile</option>';
    ((list.data && list.data.packets) || []).forEach((p) => {
      const opt = document.createElement('option');
      opt.value = 'packet:' + p.id;
      opt.textContent = `${p.company || '?'} — ${p.title || 'packet'}${p.answers_needs_input ? ` (${p.answers_needs_input} open)` : ''}`;
      sel.appendChild(opt);
    });
    const wanted = (saved && saved.packet_id) ? ('packet:' + saved.packet_id) : prev;
    if (wanted && Array.from(sel.options).some((o) => o.value === wanted)) {
      sel.value = wanted;
    }
  }
}

async function refreshAll() {
  await Promise.all([refreshVision(), refreshServerAndSources(), refreshActiveTab()]);
}

async function runPageAction(type, button, label, extra = {}) {
  if (!button) return;
  const orig = button.textContent;
  button.disabled = true;
  button.textContent = 'Working…';
  logLine(`${label}…`);
  const res = await sendToPage({ type, ...extra });
  button.disabled = false;
  button.textContent = orig;
  if (!res.ok) {
    logLine(res.error || 'Action failed', 'err');
    return;
  }
  const results = (res.results || []).filter((r) => r && r.ok);
  if (type === 'scan' && results[0] && results[0].counts) {
    const cnt = results[0].counts;
    logLine(`Preview: ${cnt.fill || 0} to fill, ${cnt.upload || 0} upload, ${cnt.block || 0} manual`, 'ok');
  } else {
    logLine(`${label} finished (${results.length || 1} frame${results.length === 1 ? '' : 's'})`, 'ok');
  }
  refreshActiveTab();
}

$('#sp-vision').onclick = async () => {
  if (!chrome.permissions) return;
  try {
    if (visionOn) {
      await chrome.permissions.remove({ origins: ['https://*/*', 'http://*/*'] });
      await bg({ type: 'notify-vision-changed' });
      await refreshVision();
      logLine('Vision turned OFF', 'warn');
    } else {
      const granted = await chrome.permissions.request({ origins: ['https://*/*', 'http://*/*'] });
      await bg({ type: 'notify-vision-changed' });
      await refreshVision();
      logLine(granted ? 'Vision enabled — AI will see screenshots of forms' : 'Vision permission was not granted', granted ? 'ok' : 'warn');
    }
  } catch (e) {
    logLine('Vision toggle error: ' + ((e && e.message) || e), 'err');
  }
};

$('#sp-dash').onclick = () => bg({ type: 'open-dashboard' });
$('#sp-refresh').onclick = () => { logLine('Refreshed status'); refreshAll(); };
$('#sp-clear').onclick = () => { const box = $('#sp-log'); if (box) box.innerHTML = ''; };

$('#sp-source').onchange = async () => {
  const val = $('#sp-source').value;
  if (val.startsWith('packet:')) {
    await bg({ type: 'save-packet', packet_id: val.slice(7) });
  } else {
    await bg({ type: 'save-packet', packet_id: '' });
  }
  await sendToPage({ type: 'set-source', source: val });
  logLine(`Source switched to ${$('#sp-source').selectedOptions[0]?.textContent || val}`, 'ok');
};

$('#sp-view').onclick = () => {
  const val = $('#sp-source').value;
  if (val.startsWith('packet:')) {
    chrome.tabs.create({ url: `${cfg.server}/#packet=${val.slice(7)}` });
  } else {
    bg({ type: 'open-dashboard' });
  }
};

$('#sp-tailor').onclick = (e) => runPageAction('tailor', e.target, 'Tailor this job');
$('#sp-fill').onclick = (e) => runPageAction('fill-page', e.target, 'Fill this page', { source: $('#sp-source').value });
$('#sp-preview').onclick = (e) => runPageAction('scan', e.target, 'Preview page');
$('#sp-next').onclick = (e) => runPageAction('next', e.target, 'Next page');
$('#sp-learn').onclick = (e) => runPageAction('learn', e.target, 'Learn Q&A');
$('#sp-savejob').onclick = (e) => runPageAction('save-job', e.target, 'Save job');
$('#sp-toggle').onclick = () => sendToPage({ type: 'toggle' });

if (chrome.tabs && chrome.tabs.onActivated) {
  chrome.tabs.onActivated.addListener(() => { refreshVision(); refreshActiveTab(); });
}
if (chrome.tabs && chrome.tabs.onUpdated) {
  chrome.tabs.onUpdated.addListener((_id, info) => {
    if (info.status === 'complete' || info.url) {
      refreshVision();
      refreshActiveTab();
    }
  });
}
if (chrome.permissions && chrome.permissions.onAdded) {
  chrome.permissions.onAdded.addListener(() => { refreshVision(); });
}
if (chrome.permissions && chrome.permissions.onRemoved) {
  chrome.permissions.onRemoved.addListener(() => { refreshVision(); });
}

refreshAll();
