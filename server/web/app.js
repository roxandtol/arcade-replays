/**
 * NDI Recorder Dashboard — Frontend Logic
 */
const API = '/api';
let ws = null;
let state = { clients: [], recorders: {}, obs: {}, system: {} };
let selectedClientId = null;

// ── WebSocket ────────────────────────────────
function connectWS() {
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  ws = new WebSocket(`${proto}://${location.host}/ws/dashboard`);
  ws.onopen = () => {
    setServerStatus('connected');
  };
  ws.onmessage = (e) => {
    const msg = JSON.parse(e.data);
    if (msg.type === 'full_state' || msg.type === 'status_update') {
      state.clients = msg.clients || state.clients;
      state.recorders = msg.recorders || state.recorders;
      state.obs = msg.obs || state.obs;
      if (msg.system) state.system = msg.system;
      renderAll();
    } else if (msg.type === 'clip_saved') {
      toast(msg.data.success ? 'success' : 'error',
        msg.data.success ? `Clip saved for ${msg.client_id}` : `Clip failed: ${msg.data.error}`);
      if (selectedClientId === msg.client_id) loadClips(msg.client_id);
    } else if (msg.type === 'client_connected') {
      toast('info', `Client connected: ${msg.client_id}`);
    } else if (msg.type === 'client_disconnected') {
      toast('info', `Client disconnected: ${msg.client_id}`);
    }
  };
  ws.onclose = () => {
    setServerStatus('disconnected');
    setTimeout(connectWS, 3000);
  };
  ws.onerror = () => ws.close();
}

function setServerStatus(s) {
  const el = document.getElementById('server-status');
  const dot = el.querySelector('.status-dot');
  const text = el.querySelector('.status-text');
  dot.className = 'status-dot ' + (s === 'connected' ? 'active pulse' : '');
  text.textContent = s === 'connected' ? 'Connected' : 'Reconnecting…';
}

function sendCmd(cmd, clientId, extra = {}) {
  if (ws && ws.readyState === 1)
    ws.send(JSON.stringify({ command: cmd, client_id: clientId, ...extra }));
}

// ── Rendering ────────────────────────────────
function renderAll() {
  renderSystemBar();
  renderClientGrid();
  if (selectedClientId) renderModalStatus();
}

function renderSystemBar() {
  const s = state.system;
  setText('stat-cpu', s.cpu_percent != null ? s.cpu_percent + '%' : '—');
  setText('stat-ram', s.memory_percent != null ? s.memory_percent + '%' : '—');
  setText('stat-disk', s.disk_free_gb != null ? s.disk_free_gb + ' GB free' : '—');
  setText('stat-clients', s.active_clients ?? state.clients.filter(c => c.state !== 'disconnected').length);
  setText('stat-recording', s.active_recordings ?? Object.keys(state.recorders).length);
  setText('stat-obs', s.active_obs_instances ?? Object.keys(state.obs).length);
  setText('client-count', state.clients.length);
}

function renderClientGrid() {
  const grid = document.getElementById('client-grid');
  const empty = document.getElementById('empty-state');
  if (!state.clients.length) { empty.style.display = ''; return; }
  empty.style.display = 'none';
  // Remove old cards not in state
  const ids = new Set(state.clients.map(c => c.client_id));
  grid.querySelectorAll('.client-card').forEach(el => {
    if (!ids.has(el.dataset.clientId)) el.remove();
  });
  state.clients.forEach(c => {
    let card = grid.querySelector(`[data-client-id="${c.client_id}"]`);
    if (!card) {
      card = document.createElement('div');
      card.className = 'client-card';
      card.dataset.clientId = c.client_id;
      card.addEventListener('click', () => openModal(c.client_id));
      grid.appendChild(card);
    }
    card.className = 'client-card' + (c.state === 'disconnected' ? ' disconnected' : '');
    const streams = (c.streams || []).filter(s => s.active);
    const rec = Object.entries(state.recorders).filter(([k]) => k.includes(c.client_id));
    const bufDur = rec.reduce((a, [, v]) => Math.max(a, v.buffer_duration || 0), 0);
    const uptime = c.uptime_seconds > 0 ? formatDuration(c.uptime_seconds) : '—';
    card.innerHTML = `
      <div class="card-header">
        <div class="card-title"><span class="status-dot ${c.state === 'streaming' ? 'active' : c.state === 'error' ? 'error' : ''}"></span>
          <h3>${c.display_name || c.client_id}</h3></div>
        <span class="card-state ${c.state}">${c.state}</span>
      </div>
      <div class="card-meta">
        <div class="meta-item"><strong>${streams.length}</strong>Streams</div>
        <div class="meta-item"><strong>${uptime}</strong>Uptime</div>
        <div class="meta-item"><strong>${formatDuration(bufDur)}</strong>Buffer</div>
        <div class="meta-item"><strong>${c.obs_state || 'stopped'}</strong>OBS</div>
      </div>
      <div class="card-actions">
        <button class="btn btn-sm btn-primary" onclick="event.stopPropagation();triggerClip('${c.client_id}')">💾 Save Clip</button>
        <button class="btn btn-sm" onclick="event.stopPropagation();openModal('${c.client_id}')">Details →</button>
      </div>`;
  });
}

// ── Modal ────────────────────────────────────
function openModal(clientId) {
  selectedClientId = clientId;
  const modal = document.getElementById('detail-modal');
  const client = state.clients.find(c => c.client_id === clientId);
  if (!client) return;
  document.getElementById('modal-title').textContent = client.display_name || clientId;
  renderModalStatus();
  loadClips(clientId);
  loadConfig(clientId);
  modal.hidden = false;
}

function closeModal() {
  document.getElementById('detail-modal').hidden = true;
  selectedClientId = null;
}

function renderModalStatus() {
  const c = state.clients.find(cl => cl.client_id === selectedClientId);
  if (!c) return;
  const grid = document.getElementById('detail-status-grid');
  const uptime = c.uptime_seconds > 0 ? formatDuration(c.uptime_seconds) : '—';
  grid.innerHTML = `
    <div class="detail-item"><label>State</label><div class="value">${c.state}</div></div>
    <div class="detail-item"><label>Uptime</label><div class="value">${uptime}</div></div>
    <div class="detail-item"><label>Recording</label><div class="value">${c.recording_state}</div></div>
    <div class="detail-item"><label>Buffer</label><div class="value">${formatDuration(c.buffer_duration_seconds || 0)}</div></div>
    <div class="detail-item"><label>Disk Usage</label><div class="value">${(c.disk_usage_mb || 0).toFixed(1)} MB</div></div>
    <div class="detail-item"><label>OBS</label><div class="value">${c.obs_state || 'stopped'}</div></div>`;
  const sl = document.getElementById('detail-streams');
  const streams = c.streams || [];
  sl.innerHTML = streams.length ? '<h4>Active Streams</h4>' + streams.map(s =>
    `<div class="stream-item"><span class="stream-name">${s.name}</span>
     <span class="stream-meta">${s.width}×${s.height} @ ${s.fps.toFixed(1)} fps</span></div>`
  ).join('') : '<p class="text-muted">No active streams</p>';
  // OBS tab
  const obsDetail = document.getElementById('obs-status-detail');
  const obsState = c.obs_state || 'stopped';
  obsDetail.innerHTML = `<span class="status-dot ${obsState === 'running' ? 'active' : ''}"></span><span>${obsState.charAt(0).toUpperCase() + obsState.slice(1)}</span>`;
}

async function loadClips(clientId) {
  try {
    const res = await fetch(`${API}/clients/${clientId}/clips`);
    const data = await res.json();
    const list = document.getElementById('clips-list');
    if (!data.clips || !data.clips.length) { list.innerHTML = '<p class="text-muted">No saved clips</p>'; return; }
    list.innerHTML = data.clips.map(c => `
      <div class="clip-item">
        <div class="clip-info"><div class="clip-name">${c.filename}</div>
          <div class="clip-meta">${c.size_mb} MB · ${new Date(c.created * 1000).toLocaleString()}</div></div>
        <div class="clip-actions">
          <a href="${API}/clients/${clientId}/clips/${c.filename}/download" class="btn btn-sm">⬇ Download</a>
          <button class="btn btn-sm btn-danger" onclick="deleteClip('${clientId}','${c.filename}')">✕</button></div>
      </div>`).join('');
  } catch { document.getElementById('clips-list').innerHTML = '<p class="text-muted">Failed to load clips</p>'; }
}

async function loadConfig(clientId) {
  try {
    const res = await fetch(`${API}/clients/${clientId}`);
    const data = await res.json();
    const cfg = data.config || {};
    setVal('cfg-display-name', cfg.display_name || '');
    setVal('cfg-clip-duration', cfg.clip_duration_seconds || 300);
    setVal('cfg-save-path', cfg.save_path || './clips');
    setVal('cfg-codec', cfg.recording_codec || 'libx265');
    setVal('cfg-preset', cfg.recording_preset || 'fast');
    setVal('cfg-enabled-streams', (cfg.enabled_streams || []).join(', '));
    setVal('cfg-obs-profile', cfg.obs_profile_name || '');
    setVal('cfg-obs-collection', cfg.obs_scene_collection || '');
  } catch {}
}

// ── Actions ──────────────────────────────────
async function triggerClip(clientId) {
  await fetch(`${API}/clients/${clientId}/clip`, { method: 'POST' });
  toast('info', `Saving clip for ${clientId}…`);
}

async function deleteClip(clientId, filename) {
  await fetch(`${API}/clients/${clientId}/clips/${filename}`, { method: 'DELETE' });
  toast('success', 'Clip deleted');
  loadClips(clientId);
}

// ── Toast ────────────────────────────────────
function toast(type, message) {
  const c = document.getElementById('toast-container');
  const t = document.createElement('div');
  t.className = `toast ${type}`;
  t.textContent = message;
  c.appendChild(t);
  setTimeout(() => { t.style.animation = 'toastOut 0.3s forwards'; setTimeout(() => t.remove(), 300); }, 4000);
}

// ── Helpers ──────────────────────────────────
function setText(id, val) { const el = document.getElementById(id); if (el) el.textContent = val; }
function setVal(id, val) { const el = document.getElementById(id); if (el) el.value = val; }
function formatDuration(s) {
  if (!s || s <= 0) return '0s';
  const m = Math.floor(s / 60), sec = Math.floor(s % 60);
  return m > 0 ? `${m}m ${sec}s` : `${sec}s`;
}

// ── Events ───────────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
  connectWS();
  document.getElementById('modal-close').addEventListener('click', closeModal);
  document.getElementById('detail-modal').addEventListener('click', e => { if (e.target === e.currentTarget) closeModal(); });
  document.getElementById('btn-refresh').addEventListener('click', () => sendCmd('refresh'));

  // Tabs
  document.querySelectorAll('.tab').forEach(tab => {
    tab.addEventListener('click', () => {
      document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
      document.querySelectorAll('.tab-content').forEach(t => t.classList.remove('active'));
      tab.classList.add('active');
      document.getElementById('tab-' + tab.dataset.tab).classList.add('active');
    });
  });

  // Config form
  document.getElementById('config-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const cfg = Object.fromEntries(fd);
    cfg.clip_duration_seconds = parseInt(cfg.clip_duration_seconds) || 300;
    // Convert comma-separated enabled_streams to array
    const streams = cfg.enabled_streams ? cfg.enabled_streams.split(',').map(s => s.trim()).filter(Boolean) : [];
    cfg.enabled_streams = streams;
    await fetch(`${API}/clients/${selectedClientId}/config`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(cfg)
    });
    toast('success', 'Configuration saved');
  });

  // OBS buttons
  document.getElementById('btn-obs-start').addEventListener('click', () => {
    fetch(`${API}/obs/${selectedClientId}/start`, { method: 'POST' });
    toast('info', 'Starting OBS…');
  });
  document.getElementById('btn-obs-stop').addEventListener('click', () => {
    fetch(`${API}/obs/${selectedClientId}/stop`, { method: 'POST' });
    toast('info', 'Stopping OBS…');
  });
});
