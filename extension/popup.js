'use strict';

const $ = (sel) => document.querySelector(sel);
const DEFAULT_SERVER = 'http://127.0.0.1:8756';

function bg(msg) {
  return new Promise((resolve) => {
    try {
      chrome.runtime.sendMessage(msg, (res) => {
        if (chrome.runtime.lastError) return resolve({ ok: false, error: chrome.runtime.lastError.message });
        resolve(res || { ok: false, error: 'background did not answer' });
      });
    } catch (e) { resolve({ ok: false, error: String(e && e.message) }); }
  });
}

let cfg = { server: DEFAULT_SERVER, token: '' };

const BUILD = (chrome.runtime.getManifest && chrome.runtime.getManifest().version) || '?';

function setStatus(text, on) {
  // The version is printed everywhere the user looks, because "did my extension
  // actually reload?" must never again be answered by guessing from a stack line.
  $('#status').textContent = `${text} · v${BUILD}`;
  $('#dot').classList.toggle('on', !!on);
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
  if (!tab) return { ok: false, error: 'no active tab' };
  return bg({ type: 'broadcast', msg, tabId: tab.id });
}

const URL_PARAMS = new URLSearchParams(location.search || '');
const FOCUS_VISION = URL_PARAMS.get('enableVision') === '1';
const TARGET_ORIGIN = URL_PARAMS.get('origin') || '';

async function refreshVision() {
  const vBtn = $('#vision');
  const siteBtn = $('#vision-site');
  const revBtn = $('#vision-revoke');
  const info = $('#vision-info');
  if (!vBtn || !chrome.permissions || !chrome.permissions.contains) return false;
  try {
    const hasHttps = await chrome.permissions.contains({ origins: ['https://*/*'] });
    let hasSite = false;
    const tab = await activeTab();
    const checkOrigin = TARGET_ORIGIN || (tab && /^https?:\/\//.test(tab.url || '') ? (new URL(tab.url).origin + '/*') : '');
    if (!hasHttps && checkOrigin) {
      try {
        hasSite = await chrome.permissions.contains({ origins: [checkOrigin] });
      } catch (e) {}
    }
    const granted = !!(hasHttps || hasSite);
    vBtn.textContent = hasHttps ? 'Vision active ✓' : (hasSite ? 'Enable Vision (all sites)' : 'Enable Vision (all sites)');
    vBtn.classList.toggle('pri', !granted);
    vBtn.title = granted
      ? 'FillDesk can capture tab screenshots for your AI model'
      : 'Grant Chrome permission so FillDesk can capture tab screenshots for Vision AI';
    if (siteBtn) {
      const showSite = Boolean(!granted && checkOrigin && /^https?:\/\//.test(checkOrigin));
      siteBtn.classList.toggle('hidden', !showSite);
      if (showSite) siteBtn.textContent = `Allow ${new URL(checkOrigin.replace(/\*$/, '')).hostname}`;
    }
    if (revBtn) revBtn.classList.toggle('hidden', !granted);
    if (info) {
      info.textContent = granted
        ? 'Vision is ON — FillDesk sends a downscaled Set-of-Mark screenshot of the active job form to your local server for AI field matching and verification.'
        : 'Vision is OFF — click Enable Vision and approve the Chrome prompt so AI can see screenshots of custom widgets and unlabeled inputs.';
    }
    if (FOCUS_VISION && !granted) {
      const sec = $('#vision-sec');
      if (sec) sec.style.outline = '2px solid #5b8cff';
    }
    return granted;
  } catch (e) {
    return false;
  }
}

async function refresh() {
  const c = await bg({ type: 'get-config' });
  cfg = { server: (c && c.server) || DEFAULT_SERVER, token: (c && c.token) || '' };
  $('#server').value = cfg.server;
  $('#token').value = cfg.token;

  await refreshVision();

  const st = await api('/api/status');
  if (!st.ok) {
    setStatus(st.error, false);
    if (st.hint) setStatus(st.hint, false);
    return;
  }
  const s = st.data;
  setStatus(`connected · ${s.llm.provider === 'none' ? 'rule-based writing' : s.llm.model} · ${s.jobs} jobs · profile ${s.profile.score}%`, true);
  const c2 = s.stats || {};
  $('#counts').innerHTML = `autofill so far: <b>${c2.filled || 0}</b> fields filled · <b>${c2.unmatched || 0}</b> unrecognised · <b>${c2.blocked || 0}</b> refused (compliance)`;

  const list = await api('/api/autofill/latest');
  const sel = $('#packet');
  const current = await bg({ type: 'get-packet' });
  sel.innerHTML = '<option value="">most recently approved</option>';
  ((list.data && list.data.packets) || []).forEach((p) => {
    const opt = document.createElement('option');
    opt.value = p.id;
    opt.textContent = `${p.company || '?'} — ${p.title || 'packet'}${p.answers_needs_input ? ` (${p.answers_needs_input} open)` : ''}`;
    sel.appendChild(opt);
  });
  if (current && current.packet_id) sel.value = current.packet_id;

  const tab = await activeTab();
  if (tab && /^https?:/.test(tab.url || '')) {
    const page = await bg({ type: 'broadcast', msg: { type: 'status' }, tabId: tab.id });
    const frames = (page.results || []).filter(Boolean);
    const fields = frames.reduce((n, r) => n + (r.fields || 0), 0);
    const appLike = frames.some((r) => r.appLike);
    $('#page').classList.remove('hidden');
    $('#pageinfo').textContent = appLike || fields >= 2
      ? `${tab.url.replace(/^https?:\/\//, '').slice(0, 46)} · ${fields} input${fields === 1 ? '' : 's'} found across ${frames.length} frame${frames.length === 1 ? '' : 's'}`
      : 'not auto-detected as a job form — click Toggle panel below to open FillDesk';
  } else {
    $('#page').classList.add('hidden');
    $('#pageinfo').textContent = 'open a job application in a tab first';
  }
}

$('#save').onclick = async () => {
  await bg({ type: 'save-config', server: $('#server').value, token: $('#token').value });
  $('#save').textContent = 'Saved';
  refresh();
  setTimeout(() => ($('#save').textContent = 'Save connection'), 1400);
};

$('#dash').onclick = () => bg({ type: 'open-dashboard' });

const sidePanelBtn = $('#opensidepanel');
if (sidePanelBtn) {
  sidePanelBtn.onclick = async () => {
    if (!chrome.sidePanel || !chrome.sidePanel.open) {
      setStatus('Side Panel requires Chrome 116+', false);
      return;
    }
    try {
      const tab = await activeTab();
      if (tab && tab.windowId != null) {
        await chrome.sidePanel.open({ windowId: tab.windowId });
        window.close();
      }
    } catch (e) {
      setStatus('could not open side panel: ' + e.message, false);
    }
  };
}

$('#packet').onchange = async () => {
  await bg({ type: 'save-packet', packet_id: $('#packet').value });
  $('#packet').title = $('#packet').value ? 'this packet will be used' : 'latest approved packet will be used';
};

async function pageAction(type, button) {
  const original = button.textContent;
  button.disabled = true;
  button.textContent = 'working…';
  const res = await sendToPage({ type });
  const results = (res.results || []).filter((r) => r && r.ok);
  if (!res.ok) setStatus(res.error, false);
  else if (type === 'scan' && results[0] && results[0].counts) {
    const c = results[0].counts;
    setStatus(`preview: ${c.fill || 0} to fill, ${c.upload || 0} uploads, ${c.block || 0} you must answer`, true);
  } else if (type === 'run') setStatus(`filled in ${results.length} frame${results.length === 1 ? '' : 's'} — read the form, then submit it yourself`, true);
  button.disabled = false;
  button.textContent = original;
}

$('#fill').onclick = (e) => pageAction('run', e.target);
$('#preview').onclick = (e) => pageAction('scan', e.target);
$('#savejob').onclick = (e) => pageAction('save-job', e.target);
$('#next').onclick = (e) => pageAction('next', e.target);
const toggleBtn = $('#togglepanel');
if (toggleBtn) toggleBtn.onclick = () => sendToPage({ type: 'toggle' });
async function finishVisionGrant(granted) {
  await bg({ type: 'notify-vision-changed' });
  await refreshVision();
  setStatus(granted ? 'Vision enabled — all open job tabs updated live' : 'Vision permission not granted', granted);
  if (granted && FOCUS_VISION) {
    setTimeout(() => { try { window.close(); } catch (e) {} }, 650);
  }
}

const visionBtn = $('#vision');
if (visionBtn) {
  visionBtn.onclick = async () => {
    if (!chrome.permissions || !chrome.permissions.request) return;
    try {
      // Single clean call inside direct click gesture (never double-await request())
      const granted = await chrome.permissions.request({ origins: ['https://*/*', 'http://*/*'] });
      await finishVisionGrant(!!granted);
    } catch (e) {
      setStatus('could not request Vision permission: ' + e.message, false);
    }
  };
}
const visionSiteBtn = $('#vision-site');
if (visionSiteBtn) {
  visionSiteBtn.onclick = async () => {
    if (!chrome.permissions || !chrome.permissions.request) return;
    const origin = TARGET_ORIGIN;
    if (!origin) return;
    try {
      const granted = await chrome.permissions.request({ origins: [origin] });
      await finishVisionGrant(!!granted);
    } catch (e) {
      setStatus('could not request site Vision permission: ' + e.message, false);
    }
  };
}
const visionRevokeBtn = $('#vision-revoke');
if (visionRevokeBtn) {
  visionRevokeBtn.onclick = async () => {
    if (!chrome.permissions || !chrome.permissions.remove) return;
    try {
      await chrome.permissions.remove({ origins: ['https://*/*', 'http://*/*'] });
      await bg({ type: 'notify-vision-changed' });
      await refreshVision();
      setStatus('Vision turned off', true);
    } catch (e) {
      setStatus('could not revoke Vision permission: ' + e.message, false);
    }
  };
}

refresh();
