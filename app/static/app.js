const state = {
  token: null,
  me: null,
  conversations: [],
  activeConversationId: null,
  ws: null,
  settings: { theme: 'light', language: 'en', notifications_enabled: true },
};

function qs(sel) { return document.querySelector(sel); }
function el(tag, props = {}, ...children) {
  const e = document.createElement(tag);
  Object.assign(e, props);
  for (const c of children) e.append(c);
  return e;
}

async function api(path, opts = {}) {
  const headers = opts.headers || {};
  if (!(opts.body instanceof FormData)) {
    headers['Content-Type'] = 'application/json';
  }
  if (state.token) headers['Authorization'] = `Bearer ${state.token}`;
  const res = await fetch(path, { ...opts, headers });
  if (!res.ok) throw new Error((await res.json()).detail || 'Request failed');
  return res.headers.get('content-type')?.includes('application/json') ? res.json() : res.text();
}

function showAuth() { qs('#auth').style.display = ''; qs('#chat').style.display = 'none'; }
function showChat() { qs('#auth').style.display = 'none'; qs('#chat').style.display = ''; }

function showPanel(panelId) {
  qs('#chat').style.display = 'none';
  qs('#panel-profile').style.display = 'none';
  qs('#panel-settings').style.display = 'none';
  qs(panelId).style.display = '';
}

function backToChat() {
  qs('#panel-profile').style.display = 'none';
  qs('#panel-settings').style.display = 'none';
  showChat();
}

async function register() {
  const username = qs('#reg-username').value.trim();
  const display_name = qs('#reg-display').value.trim();
  const password = qs('#reg-password').value;
  try {
    await api('/auth/register', { method: 'POST', body: JSON.stringify({ username, display_name, password }) });
    qs('#auth-error').textContent = 'Registered. Now login.';
  } catch (e) {
    qs('#auth-error').textContent = e.message;
  }
}

async function login() {
  const username = qs('#login-username').value.trim();
  const password = qs('#login-password').value;
  const form = new URLSearchParams();
  form.set('username', username);
  form.set('password', password);
  try {
    const tok = await fetch('/auth/login', { method: 'POST', headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body: form });
    const data = await tok.json();
    if (!tok.ok) throw new Error(data.detail || 'Login failed');
    state.token = data.access_token;
    await bootstrap();
  } catch (e) {
    qs('#auth-error').textContent = e.message;
  }
}

async function bootstrap() {
  showChat();
  state.me = await api('/me');
  qs('#me').textContent = `${state.me.display_name} (@${state.me.username})`;
  await loadProfileIntoForm();
  await loadSettingsIntoForm();
  await refreshUsers();
  await refreshConversations();
}

async function refreshUsers() {
  const users = await api('/users');
  const box = qs('#users');
  box.innerHTML = '';
  users.forEach(u => {
    const d = el('div', {}, `${u.display_name} (@${u.username})`);
    d.onclick = () => createDM(u.id);
    box.append(d);
  });
}

async function refreshConversations() {
  state.conversations = await api('/conversations');
  const box = qs('#conversations');
  box.innerHTML = '';
  state.conversations.forEach(c => {
    const d = el('div', { className: c.id === state.activeConversationId ? 'active' : '' }, c.name || (c.is_group ? 'Group' : 'Direct Message'));
    d.onclick = () => openConversation(c.id);
    box.append(d);
  });
}

async function createDM(otherUserId) {
  const conv = await api('/conversations', { method: 'POST', body: JSON.stringify({ participant_user_ids: [otherUserId] }) });
  await refreshConversations();
  openConversation(conv.id);
}

async function openConversation(id) {
  state.activeConversationId = id;
  await refreshConversations();
  qs('#messages').innerHTML = '';
  const msgs = await api(`/conversations/${id}/messages`);
  msgs.forEach(renderMessage);
  connectWS();
}

function renderMessage(m) {
  const me = m.sender_id === state.me.id;
  const wrap = el('div', { className: 'message' + (me ? ' me' : '') });
  if (m.content) wrap.append(el('div', {}, m.content));
  if (m.media_url) wrap.append(el('img', { src: m.media_url, className: 'attachment' }));
  qs('#messages').append(wrap);
  qs('#messages').scrollTop = qs('#messages').scrollHeight;
}

function connectWS() {
  if (state.ws) { state.ws.close(); state.ws = null; }
  const id = state.activeConversationId;
  const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/conversations/${id}?token=${state.token}`);
  state.ws = ws;
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    renderMessage(m);
  };
}

async function sendMessage() {
  const content = qs('#message-input').value.trim();
  const file = qs('#file-input').files[0];
  let media_url = null;
  if (file) {
    const fd = new FormData();
    fd.set('file', file);
    const res = await fetch('/upload', { method: 'POST', headers: { Authorization: `Bearer ${state.token}` }, body: fd });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || 'Upload failed');
    media_url = data.url;
    qs('#file-input').value = '';
  }
  if (!content && !media_url) return;
  state.ws?.send(JSON.stringify({ content, media_url }));
  qs('#message-input').value = '';
}

qs('#register-btn').onclick = register;
qs('#login-btn').onclick = login;
qs('#send-btn').onclick = sendMessage;
qs('#new-dm').onclick = async () => { await refreshUsers(); alert('Click a user to start a DM'); };

// Profile & Settings UI
qs('#nav-profile').onclick = async () => { await loadProfileIntoForm(); showPanel('#panel-profile'); };
qs('#nav-settings').onclick = async () => { await loadSettingsIntoForm(); showPanel('#panel-settings'); };
qs('#back-to-chat-1').onclick = backToChat;
qs('#back-to-chat-2').onclick = backToChat;
qs('#save-profile').onclick = saveProfile;
qs('#save-settings').onclick = saveSettings;

async function loadProfileIntoForm() {
  try {
    const p = await api('/me/profile');
    qs('#prof-display').value = p.display_name || '';
    qs('#prof-bio').value = p.bio || '';
    qs('#prof-avatar').value = p.avatar_url || '';
    qs('#profile-error').textContent = '';
  } catch (e) {
    qs('#profile-error').textContent = e.message;
  }
}

async function saveProfile() {
  const display_name = qs('#prof-display').value.trim();
  const bio = qs('#prof-bio').value.trim();
  const avatar_url = qs('#prof-avatar').value.trim();
  try {
    const p = await api('/me/profile', { method: 'PUT', body: JSON.stringify({ display_name, bio, avatar_url }) });
    state.me.display_name = p.display_name;
    qs('#me').textContent = `${state.me.display_name} (@${state.me.username})`;
    qs('#profile-error').textContent = 'Saved';
  } catch (e) {
    qs('#profile-error').textContent = e.message;
  }
}

async function loadSettingsIntoForm() {
  try {
    const s = await api('/me/settings');
    state.settings = s;
    qs('#set-theme').value = s.theme || 'light';
    qs('#set-language').value = s.language || 'en';
    qs('#set-notifs').value = String(!!s.notifications_enabled);
    applyTheme(s.theme);
    qs('#settings-error').textContent = '';
  } catch (e) {
    qs('#settings-error').textContent = e.message;
  }
}

async function saveSettings() {
  const theme = qs('#set-theme').value;
  const language = qs('#set-language').value.trim() || 'en';
  const notifications_enabled = qs('#set-notifs').value === 'true';
  try {
    const s = await api('/me/settings', { method: 'PUT', body: JSON.stringify({ theme, language, notifications_enabled }) });
    state.settings = s;
    applyTheme(s.theme);
    qs('#settings-error').textContent = 'Saved';
  } catch (e) {
    qs('#settings-error').textContent = e.message;
  }
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
}
