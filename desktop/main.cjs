'use strict';
const { app, BrowserWindow, ipcMain, dialog, screen, shell, clipboard, Notification, Tray, Menu, nativeImage } = require('electron');
const path = require('node:path');
const fs = require('node:fs/promises');
const { randomUUID } = require('node:crypto');
const { pathToFileURL } = require('node:url');
const { connect, validRoot, readEndpoint, availableRoles, waitForEndpointRemoval } = require('./backend.cjs');
const { allowedChatRequest } = require('./api-allowlist.cjs');
const { createScreenPopHost } = require('./screen-pop-host.cjs');
const { createVoiceWake } = require('./voice-wake.cjs');

function characterName(){return agentEndpoint?.character_name||agentEndpoint?.name||'角色'}
function publishIdentity(){
  if (!tray) return;
  tray.setToolTip(agentEndpoint ? 'VEIL · '+characterName() : 'VEIL · 未连接');
  const icon = agentEndpoint?.role_id === 'peter' ? 'pep.png' : 'veil.png';
  if (trayIcon !== icon) {
    tray.setImage(nativeImage.createFromPath(path.join(__dirname, 'assets', icon)).resize({ width: 16, height: 16 }));
    trayIcon = icon;
  }
}
let chat, tray, trayIcon, connecting = false, roleSwitching = false, quitting = false, agentEndpoint, saveTimer, saveChain = Promise.resolve();
const detachedWindows = new Map(), mergingViews = new Set();
let quitFlushStarted = false;
const VIEW_NAMES = new Set([
  'chat', 'peter', 'activity', 'context', 'memory', 'life', 'mcp', 'more', 'bookkeeping', 'me', 'my-profile',
  'brain-home', 'brain-health', 'brain-recall', 'brain-cognition', 'workspace-events',
  'diagnostics', 'instructions',
]);
const settings = { theme: 'light', visualTheme: 'rose' };
const chatURL = pathToFileURL(path.join(__dirname, 'ui/dist/index.html')).href;
const bookkeepingURL = pathToFileURL(path.join(__dirname, 'bookkeeping/dist/index.html')).href;
const viewURL = view => `${chatURL}?view=${view}&detached=1`;
function isChatMediaAllowed(contents, permission, details, currentChat = chat) {
  const detached = detachedWindows.get('chat');
  const match = (win, url) => win && !win.isDestroyed() && contents === win.webContents && details?.requestingUrl === url;
  return Boolean(permission === 'media' && (match(currentChat, chatURL) || match(detached, viewURL('chat'))));
}
function canRequestChatMedia(contents, permission, details, currentChat = chat) {
  return isChatMediaAllowed(contents, permission, details, currentChat) &&
    Array.isArray(details?.mediaTypes) && details.mediaTypes.length === 1 && details.mediaTypes[0] === 'audio';
}
function canCheckChatMedia(contents, permission, details, currentChat = chat) {
  return isChatMediaAllowed(contents, permission, details, currentChat) &&
    details?.mediaType === 'audio' && details?.isMainFrame === true;
}
const runtimeDataPath = process.env.VEIL_DESKTOP_DATA || (app.isPackaged
  ? path.join(app.getPath('appData'), 'VEIL Desktop')
  : path.join(__dirname, '.runtime-data'));
app.setPath('userData', runtimeDataPath);
app.setPath('sessionData', path.join(runtimeDataPath, 'session-data'));
const settingsPath = () => path.join(app.getPath('userData'), 'desktop.json');
function agentRoot() { return settings.root || process.env.VEIL_AGENT_ROOT || ''; }

async function save() {
  const write = saveChain.then(async () => {
    await fs.mkdir(app.getPath('userData'), { recursive: true });
    await fs.writeFile(settingsPath(), JSON.stringify(settings), 'utf8');
  });
  saveChain = write.catch(() => {});
  return write;
}
function saveSoon() {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => save().catch(() => {}), 180);
}
function safeContents(win, allowed) {
  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  win.webContents.on('will-navigate', (event, url) => { if (!allowed(url)) event.preventDefault(); });
  win.webContents.on('will-redirect', (event, url) => { if (!allowed(url)) event.preventDefault(); });
  win.webContents.on('will-attach-webview', event => event.preventDefault());
}
function secureChatWindow(win, entry, bookkeeping) {
  safeContents(win, url => url === entry);
  win.webContents.on('will-frame-navigate', event => {
    try {
      const target = new URL(event.url);
      if (event.isMainFrame ? target.href !== entry : !bookkeeping || target.origin !== 'null' || target.href.split('?')[0] !== bookkeepingURL) event.preventDefault();
    } catch { event.preventDefault(); }
  });
  for (const event of ['maximize', 'unmaximize', 'restore']) win.on(event, () => {
    if (!win.isDestroyed()) win.webContents.send('window:maximized', win.isMaximized());
  });
}
function workAreaAt(x, y) { return screen.getDisplayNearestPoint({ x, y }).workArea; }
function clampPosition(x, y, width, height, area) {
  return { x: Math.round(Math.max(area.x, Math.min(x, area.x + area.width - width))),
    y: Math.round(Math.max(area.y, Math.min(y, area.y + area.height - height))) };
}
function restoredWindowBounds(saved, fallback, minimum) {
  const restored = saved && ['x', 'y', 'width', 'height'].every(key => Number.isFinite(saved[key]));
  const bounds = restored ? { ...saved, width: Math.max(minimum.width, Math.round(saved.width)),
    height: Math.max(minimum.height, Math.round(saved.height)) } : { ...fallback };
  const area = workAreaAt(bounds.x || 0, bounds.y || 0);
  bounds.width = Math.min(bounds.width, area.width); bounds.height = Math.min(bounds.height, area.height);
  return { restored, bounds: { ...clampPosition(bounds.x ?? area.x, bounds.y ?? area.y, bounds.width, bounds.height, area),
    width: bounds.width, height: bounds.height } };
}
async function createDetachedWindow(view, point) {
  if (!VIEW_NAMES.has(view)) return false;
  const existing = detachedWindows.get(view);
  if (existing && !existing.isDestroyed()) { existing.showInactive(); return true; }
  if (!agentEndpoint) return false;
  const fallbackSize = view === 'chat' ? { width: 420, height: 680 } : view === 'life' ? { width: 980, height: 700 } : { width: 460, height: 680 };
  const fallback = { x: Number.isFinite(point?.x) ? Math.round(point.x - 170) : 80,
    y: Number.isFinite(point?.y) ? Math.round(point.y - 35) : 80, ...fallbackSize };
  const saved = settings.detachedBounds?.[view];
  const restored = restoredWindowBounds(saved, fallback, { width: 340, height: 420 });
  const pinned = settings.detachedPinned?.[view] !== false;
  const current = new BrowserWindow({ ...restored.bounds, minWidth: view === 'life' ? 520 : 340, minHeight: 420, frame: false,
    transparent: true, backgroundColor: '#00000000', resizable: true, hasShadow: true,
    alwaysOnTop: pinned, skipTaskbar: true, title: `${characterName()} · ${view}`, show: false,
    webPreferences: { preload: path.join(__dirname, 'desktop-preload.cjs'), contextIsolation: true,
      nodeIntegration: false, sandbox: true } });
  detachedWindows.set(view, current); secureChatWindow(current, viewURL(view), ['bookkeeping', 'me'].includes(view));
  const rememberBounds = () => { settings.detachedBounds ||= {}; settings.detachedBounds[view] = current.getBounds(); saveSoon(); };
  current.on('move', rememberBounds); current.on('resize', rememberBounds);
  current.on('closed', () => {
    if (detachedWindows.get(view) === current) detachedWindows.delete(view);
    if (!quitting && !connecting && !mergingViews.has(view)) {
      settings.detachedViews = (settings.detachedViews || []).filter(item => item !== view); saveSoon();
    }
  });
  await current.loadURL(viewURL(view)); settings.detachedViews = [...new Set([...(settings.detachedViews || []), view])];
  rememberBounds(); current.showInactive(); return true;
}
async function mergeDetachedWindow(view) {
  if (!VIEW_NAMES.has(view)) return false;
  settings.detachedViews = (settings.detachedViews || []).filter(item => item !== view); mergingViews.add(view);
  try { const win = detachedWindows.get(view); if (win && !win.isDestroyed()) win.destroy(); }
  finally { mergingViews.delete(view); await save().catch(() => {}); }
  if (chat && !chat.isDestroyed()) {
    chat.show(); chat.webContents.send(view === 'activity' ? 'desktop:show-activity' : view === 'more' ? 'desktop:show-settings' : 'desktop:show-view', view);
  }
  return true;
}
async function selectRoot() {
  const choice = await dialog.showOpenDialog({ title: '选择已有的 VEIL Agent 文件夹（包含 veil/ 和 .venv）', properties: ['openDirectory'] });
  if (choice.canceled) return null;
  if (!await validRoot(choice.filePaths[0])) throw new Error('此文件夹尚未安装 Agent。请先在原 Agent 文件夹运行 setup.bat。');
  if (settings.root !== choice.filePaths[0]) delete settings.roleId;
  settings.root = choice.filePaths[0]; await save().catch(() => {}); return settings.root;
}
async function pickRole(roles, currentRole) {
  if (!roles.length) throw new Error('没有找到已配置的角色。请先创建 characters/<角色编号>/character.toml。');
  const result = await dialog.showMessageBox({
    type: 'question', title: 'VEIL · 选择角色', message: '选择要连接的角色',
    detail: '切换角色会正常结束当前角色的服务，未完成的聊天、自主活动或未发送草稿可能中断。手机旧连接仍绑定原角色，需要重新连接对应角色。',
    buttons: ['取消', ...roles.map(id => id === currentRole ? `${id}（当前）` : id)],
    cancelId: 0, defaultId: 0, noLink: true,
  });
  return roles[result.response - 1] || null;
}
async function chooseCharacter() {
  if (connecting || quitting) return false;
  connecting = true;
  let selected = null;
  try {
    const root = agentRoot() || await selectRoot();
    if (!root) return false;
    const live = await readEndpoint(root, { requireReady: false });
    selected = await pickRole(await availableRoles(root), live?.role_id || settings.roleId);
    if (!selected) return false;
    if (live?.role_id === selected && agentEndpoint?.url === live.url && chat && !chat.isDestroyed()) return true;
    roleSwitching = true;
    refreshTrayMenu();
    voiceWake.stop(); screenPop.stopPolling();
    await screenPop.flush();
    if (live && live.role_id !== selected) {
      await endpointRequest('/api/exit', 'POST', {}, false, live);
      await waitForEndpointRemoval(root, live);
    }
  } catch (error) {
    dialog.showErrorBox('VEIL · 无法切换角色', error.message);
    selected = null;
  } finally {
    if (roleSwitching) {
      // A lost exit response or a timeout can still be followed by the old service stopping.
      agentEndpoint = null;
      publishIdentity();
      for (const win of detachedWindows.values()) if (!win.isDestroyed()) win.destroy();
      if (chat && !chat.isDestroyed()) chat.destroy();
      roleSwitching = connecting = false;
      refreshTrayMenu();
      if (selected && !quitting) await showChat(selected);
      if (!quitting) screenPop.startPolling();
    } else connecting = false;
  }
  return Boolean(selected && agentEndpoint?.role_id === selected && chat && !chat.isDestroyed());
}
async function showChat(selectedRole) {
  if (chat && !chat.isDestroyed()) { if (chat.isMinimized()) chat.restore(); chat.show(); chat.focus(); return; }
  if (connecting) return; connecting = true;
  try {
    let root = agentRoot();
    const adjacent = adjacentAgentRoot();
    if (!root && await validRoot(adjacent)) { root = adjacent; settings.root = root; await save().catch(() => {}); }
    if (!root) root = await selectRoot(); if (!root) return;
    let selected = selectedRole || settings.roleId;
    if (!selected && !await readEndpoint(root, { requireReady: false })) {
      const roles = await availableRoles(root);
      if (roles.length && !roles.includes('peter')) {
        selected = roles.length === 1 ? roles[0] : await pickRole(roles);
        if (!selected) return;
      }
    }
    const endpoint = await connect(root, undefined, selected); if (quitting) return;
    agentEndpoint = endpoint;
    if (endpoint.role_id && settings.roleId !== endpoint.role_id) { settings.roleId = endpoint.role_id; await save(); }
    publishIdentity(); refreshTrayMenu();
    const restored = settings.chatBounds && ['x', 'y', 'width', 'height'].every(key => Number.isFinite(settings.chatBounds[key]));
    const anchor = restored ? settings.chatBounds : screen.getCursorScreenPoint();
    const area = workAreaAt(anchor.x ?? 0, anchor.y ?? 0);
    const minimum = { width: Math.min(1180, area.width), height: Math.min(760, area.height) };
    const requested = restored ? settings.chatBounds : { x: area.x, y: area.y, width: 1440, height: 900 };
    const chatWidth = Math.min(area.width, Math.max(minimum.width, Math.round(requested.width)));
    const chatHeight = Math.min(area.height, Math.max(minimum.height, Math.round(requested.height)));
    const chatBounds = { ...clampPosition(requested.x ?? area.x, requested.y ?? area.y, chatWidth, chatHeight, area), width: chatWidth, height: chatHeight };
    chat = new BrowserWindow({ ...chatBounds, minWidth: minimum.width, minHeight: minimum.height,
      frame: false, backgroundColor: '#f5f0e8', resizable: true,
      hasShadow: true, alwaysOnTop: false, skipTaskbar: false,
      title: ('VEIL · '+characterName()), show: false,
      webPreferences: { preload: path.join(__dirname, 'desktop-preload.cjs'),
        contextIsolation: true, nodeIntegration: false, sandbox: true } });
    const current = chat; secureChatWindow(current, chatURL, true);
    current.on('close', event => { if (!quitting) { event.preventDefault(); current.minimize(); } });
    current.on('closed', () => { if (chat === current) chat = null; });
    await current.loadURL(chatURL);
    settings.chatBounds = current.getBounds(); saveSoon();
    const rememberBounds = () => { if (!current.isMinimized()) { settings.chatBounds = current.getNormalBounds(); saveSoon(); } };
    current.on('move', rememberBounds);
    current.on('resize', rememberBounds);
    if (!quitting) { current.show(); current.focus(); }
    for (const view of (Array.isArray(settings.detachedViews) ? settings.detachedViews : []).filter(view => VIEW_NAMES.has(view)))
      await createDetachedWindow(view);
  } catch (error) {
    if (chat && !chat.isDestroyed()) chat.destroy();
    dialog.showErrorBox('VEIL · 暂时无法聊天', error.message);
  } finally { connecting = false; }
}
async function showDesktopView(view, channel) {
  const detached = detachedWindows.get(view);
  if (detached && !detached.isDestroyed()) { detached.show(); detached.focus(); return; }
  await showChat();
  const restored = detachedWindows.get(view);
  if (restored && !restored.isDestroyed()) { restored.show(); restored.focus(); return; }
  if (chat && !chat.isDestroyed()) chat.webContents.send(channel);
}
const showActivity = () => showDesktopView('activity', 'desktop:show-activity');
async function openApprovals() {
  if (!chat || chat.isDestroyed()) await showChat();
  const detached = detachedWindows.get('chat');
  const win = detached && !detached.isDestroyed() ? detached : chat;
  if (!win || win.isDestroyed()) return false;
  if (win.isMinimized()) win.restore();
  win.show(); win.focus();
  win.webContents.send('desktop:open-approvals');
  return true;
}
function notifyApproval(item) {
  // Only when the user is not already looking at this window: never steal her current window.
  if (!chat || chat.isDestroyed() || chat.isFocused() || !Notification.isSupported()) return false;
  const body = item && item.amount_cny
    ? '预算申请 ¥' + String(item.amount_cny)
    : String((item && item.prompt) || (characterName()+' 想请你决定一件事'));
  const note = new Notification({ title: (characterName()+' 想请你决定'), body: body.slice(0, 160), silent: true });
  note.on('click', openApprovals);
  note.show();
  return true;
}
const showAppearance = () => showDesktopView('more', 'desktop:show-settings');
async function endpointRequest(pathname, method = 'GET', body, voiceWake = false, endpoint = agentEndpoint) {
  if (!endpoint) throw new Error('Agent 尚未连接。');
  const token = new URL(endpoint.url).searchParams.get('t');
  const response = await fetch(`${endpoint.origin}${pathname}`, { method, headers: {
    'X-Token': token, ...(body ? { 'Content-Type': 'application/json' } : {}),
    ...(voiceWake ? { 'Origin': endpoint.origin, 'X-Veil-Voice-Wake': '1' } : {})
  }, body: body ? JSON.stringify(body) : undefined, redirect: 'error', signal: AbortSignal.timeout(5000) });
  const data = await response.json().catch(() => ({})); if (!response.ok) { const error = new Error(data.error || '请求失败'); error.status = response.status; throw error; } return data;
}
function adjacentAgentRoot() {
  return app.isPackaged
    ? path.resolve(path.dirname(process.execPath), '..', '..', '..', 'veil-agent')
    : path.resolve(__dirname, '..', 'veil-agent');
}
const screenPop = createScreenPopHost({
  getEndpoint: () => agentEndpoint,
  onEndpointDiscovered: endpoint => {
    if (connecting || (settings.roleId && endpoint.role_id !== settings.roleId)) return;
    const changed = agentEndpoint?.role_id !== endpoint.role_id;
    agentEndpoint = endpoint;
    publishIdentity();
    if (changed) void readAvatar().then(avatar => {
      if (agentEndpoint?.role_id === endpoint.role_id) broadcastChannel('avatar:changed', avatar);
    });
  },
  getAgentRoot: () => agentRoot() || adjacentAgentRoot(),
  isQuitting: () => quitting,
  getCharacterName: characterName,
  endpointRequest,
  safeContents,
});
screenPop.registerIpc();
const fromChat = event => chat && !chat.isDestroyed() && event.sender === chat.webContents && event.senderFrame === chat.webContents.mainFrame && event.senderFrame?.url === chatURL;
function detachedViewFromEvent(event) {
  for (const [view, win] of detachedWindows) if (win && !win.isDestroyed() && event.sender === win.webContents && event.senderFrame === win.webContents.mainFrame && event.senderFrame?.url === viewURL(view)) return view;
  return null;
}
const fromChatPage = event => fromChat(event) || detachedViewFromEvent(event) !== null;
ipcMain.handle('chat:choose-character', event => fromChatPage(event) ? chooseCharacter() : false);
ipcMain.handle('chat:request', async (event, pathname, body, timeoutMs) => {
  const detachedView = detachedViewFromEvent(event);
  if (!fromChatPage(event) || typeof pathname !== 'string' || !allowedChatRequest(pathname, body ? 'POST' : 'GET', detachedView, body))
    return { ok: false, status: 403, data: { error: '请求未允许。' } };
  if (body && (typeof body !== 'object' || Array.isArray(body)))
    return { ok: false, status: 400, data: { error: '无效请求。' } };
  const endpoint = agentEndpoint;
  if (roleSwitching || !endpoint) return { ok: false, status: roleSwitching ? 409 : 503, data: { error: '角色切换中或尚未连接。' } };
  try {
    const token = new URL(endpoint.url).searchParams.get('t');
    const response = await fetch(`${endpoint.origin}${pathname}`, {
      method: body ? 'POST' : 'GET', redirect: 'error',
      headers: { 'X-Token': token, ...(body ? { 'Content-Type': 'application/json', ...(['/api/send','/api/composing'].includes(pathname) ? { Origin: endpoint.origin } : {}) } : {}) },
      body: body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(Math.max(1000, Math.min(120000, Number(timeoutMs) || 30000)))
    });
    const data = await response.json().catch(() => ({}));
    if (roleSwitching || agentEndpoint?.url !== endpoint.url || agentEndpoint?.role_id !== endpoint.role_id || !fromChatPage(event))
      return { ok: false, status: 409, data: { error: '角色已切换，请重新操作。' } };
    return { ok: response.ok, status: response.status, data };
  } catch (error) { return { ok: false, status: 0, data: { error: error.message || 'Agent 连接中断。' } }; }
});
ipcMain.handle('chat:copy-text', (event, text) => {
  if (!fromChatPage(event)) throw new Error('请求未允许。');
  if (typeof text !== 'string' || !text || text.length > 200000) throw new Error('没有可复制的内容。');
  clipboard.writeText(text);
  return true;
});
ipcMain.handle('chat:media-url', (event, filename) => {
  if (!(fromChat(event) || detachedViewFromEvent(event) === 'chat') || !agentEndpoint) throw new Error('请求未允许。');
  if (typeof filename !== 'string' || filename.length > 180 || !/^[A-Za-z0-9_.-]+$/.test(filename) || filename.includes('..'))
    throw new Error('无效的媒体文件名。');
  const token = new URL(agentEndpoint.url).searchParams.get('t');
  return `${agentEndpoint.origin}/media/${encodeURIComponent(filename)}?t=${encodeURIComponent(token)}`;
});
ipcMain.handle('chat:sticker-url', (event, filename) => {
  if (!(fromChat(event) || detachedViewFromEvent(event) === 'chat') || !agentEndpoint) throw new Error('请求未允许。');
  if (typeof filename !== 'string' || !/^[0-9a-f]{32}\.(png|jpg|gif|webp|svg)$/.test(filename)) throw new Error('无效的表情包文件名。');
  const token = new URL(agentEndpoint.url).searchParams.get('t');
  return `${agentEndpoint.origin}/sticker/${encodeURIComponent(filename)}?t=${encodeURIComponent(token)}`;
});
ipcMain.handle('chat:attachment-text', async (event, id) => {
  if (!(fromChat(event) || detachedViewFromEvent(event) === 'chat') || !/^[0-9a-f]{32}$/.test(id || ''))
    throw new Error('请求未允许。');
  const result = await endpointRequest(`/api/attachment-text?id=${encodeURIComponent(id)}`);
  if (typeof result.text !== 'string') throw new Error('无法读取这个文本附件。');
  return result.text;
});
ipcMain.handle('chat:open-attachment', async (event, id) => {
  if (!(fromChat(event) || detachedViewFromEvent(event) === 'chat') || !/^[0-9a-f]{32}$/.test(id || ''))
    throw new Error('请求未允许。');
  const endpoint = agentEndpoint;
  if (!endpoint || !/^[a-z0-9][a-z0-9_-]*$/.test(endpoint.role_id || '')) return false;
  const current = () => !connecting && (fromChat(event) || detachedViewFromEvent(event) === 'chat') &&
    agentEndpoint?.role_id === endpoint.role_id && agentEndpoint?.url === endpoint.url;
  const result = await endpointRequest(`/api/attachment?id=${encodeURIComponent(id)}`, 'GET', undefined, false, endpoint);
  if (!current()) return false;
  const attachment = result.attachment;
  if (!attachment || attachment.id !== id || attachment.kind !== 'attachment' ||
      attachment.view !== 'html' || attachment.mime !== 'text/html' ||
      typeof attachment.filename !== 'string' || !/^[0-9a-f]{32}\.[a-z0-9]{1,12}$/.test(attachment.filename) ||
      typeof attachment.name !== 'string' || attachment.name.length > 120 ||
      path.basename(attachment.name) !== attachment.name || attachment.name.includes('\\') ||
      attachment.name.includes('\0') || /[\x00-\x1f\x7f]/.test(attachment.name) ||
      !Number.isSafeInteger(attachment.size) || attachment.size < 1 || attachment.size > 5 * 1024 * 1024)
    throw new Error('附件信息无效。');
  const extension = path.extname(attachment.filename).toLowerCase();
  if (!['.html', '.htm'].includes(extension) || attachment.filename !== `${id}${extension}` ||
      path.extname(attachment.name).toLowerCase() !== extension)
    throw new Error('附件文件名无效。');
  const token = new URL(endpoint.url).searchParams.get('t');
  const mediaUrl = `${endpoint.origin}/media/${encodeURIComponent(id)}?t=${encodeURIComponent(token)}`;
  const response = await fetch(mediaUrl, { redirect: 'error', signal: AbortSignal.timeout(30000) });
  if (!response.ok) throw new Error('附件读取失败。');
  if (!response.body || typeof response.body[Symbol.asyncIterator] !== 'function')
    throw new Error('附件读取失败。');
  const chunks = [];
  let byteCount = 0;
  for await (const chunk of response.body) {
    const bytes = Buffer.from(chunk);
    byteCount += bytes.length;
    if (byteCount > 5 * 1024 * 1024) throw new Error('附件大小超过限制。');
    chunks.push(bytes);
  }
  if (byteCount !== attachment.size)
    throw new Error('附件大小与记录不一致。');
  if (!current()) return false;
  const bytes = Buffer.concat(chunks, byteCount);
  const attachmentRoot = path.join(app.getPath('userData'), endpoint.role_id === 'peter' ? 'attachments' : `attachments-${endpoint.role_id}`);
  await fs.mkdir(attachmentRoot, { recursive: true });
  const rootStat = await fs.lstat(attachmentRoot);
  if (!rootStat.isDirectory() || rootStat.isSymbolicLink()) throw new Error('附件缓存目录不可用。');
  const attachmentDir = path.join(attachmentRoot, id);
  await fs.mkdir(attachmentDir, { recursive: true });
  const dirStat = await fs.lstat(attachmentDir);
  if (!dirStat.isDirectory() || dirStat.isSymbolicLink()) throw new Error('附件缓存目录不可用。');
  const destination = path.join(attachmentDir, attachment.name);
  const temporary = path.join(attachmentDir, `.${id}.${randomUUID()}.tmp`);
  try {
    await fs.writeFile(temporary, bytes, { flag: 'wx', mode: 0o600 });
    try {
      const existing = await fs.lstat(destination);
      if (!existing.isFile() || existing.isSymbolicLink()) throw new Error('附件缓存文件不可用。');
      await fs.rm(destination);
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
    await fs.rename(temporary, destination);
    const saved = await fs.stat(destination);
    if (!saved.isFile() || saved.size !== bytes.length) throw new Error('附件缓存校验失败。');
    if (!current()) return false;
    const openError = await shell.openPath(destination);
    if (openError) throw new Error(openError);
    return true;
  } finally {
    await fs.rm(temporary, { force: true }).catch(() => {});
  }
});
function broadcastChannel(channel, payload) {
  for (const win of [chat, ...detachedWindows.values()]) {
    if (win && !win.isDestroyed() && !win.webContents.isLoading()) {
      win.webContents.send(channel, payload);
    }
  }
}

const avatarMime = { '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp', '.gif': 'image/gif' };
function avatarSlot() {
  const roleId = agentEndpoint?.role_id;
  if (typeof roleId !== 'string' || !/^[a-z0-9][a-z0-9_-]*$/.test(roleId)) return null;
  // The old unscoped avatar belonged to the original default role. Keep its bytes in place.
  const key = roleId === 'peter' ? 'avatarExt' : `avatarExt:${roleId}`;
  const prefix = roleId === 'peter' ? 'avatar' : `avatar-${roleId}`;
  const ext = typeof settings[key] === 'string' ? settings[key].toLowerCase() : '';
  return { roleId, key, ext, file: ext => path.join(app.getPath('userData'), `${prefix}${ext}`) };
}

async function readAvatar() {
  const stored = avatarSlot();
  if (!stored || !avatarMime[stored.ext]) return null;
  try {
    const buf = await fs.readFile(stored.file(stored.ext));
    return `data:${avatarMime[stored.ext]};base64,${buf.toString('base64')}`;
  } catch { return null; }
}
ipcMain.handle('chat:get-avatar', event => fromChatPage(event) ? readAvatar() : null);
ipcMain.handle('chat:save-avatar', async (event, dataUrl) => {
  if (!fromChatPage(event) || typeof dataUrl !== 'string') throw new Error('请求未允许。');
  const slot = avatarSlot();
  if (!slot) throw new Error('角色尚未就绪。');
  const match = dataUrl.match(/^data:(image\/(?:png|jpeg|webp|gif));base64,([A-Za-z0-9+/=]+)$/);
  if (!match) throw new Error('仅支持 PNG/JPG/WebP/GIF 头像图片。');
  const mime = match[1];
  const buf = Buffer.from(match[2], 'base64');
  if (!buf.length || buf.length > 8 * 1024 * 1024) throw new Error('头像超过 8MB');
  const ext = mime === 'image/jpeg' ? '.jpg' : `.${mime.split('/')[1]}`;
  await fs.mkdir(app.getPath('userData'), { recursive: true });
  // Write and switch the reference before deleting the old format: a failed write must not
  // leave the role's avatar setting pointing at a file that no longer exists.
  const target = slot.file(ext);
  const staging = `${target}.tmp`;
  await fs.writeFile(staging, buf);
  await fs.rename(staging, target);
  settings[slot.key] = ext;
  await save();
  for (const oldExt of Object.keys(avatarMime)) {
    if (oldExt !== ext) await fs.rm(slot.file(oldExt), { force: true });
  }
  const savedUrl = `data:${mime};base64,${buf.toString('base64')}`;
  if (agentEndpoint?.role_id === slot.roleId) broadcastChannel('avatar:changed', savedUrl);
  return savedUrl;
});
ipcMain.handle('chat:clear-avatar', async event => {
  const slot = avatarSlot();
  if (!fromChatPage(event) || !slot) return false;
  for (const ext of Object.keys(avatarMime)) {
    await fs.rm(slot.file(ext), { force: true });
  }
  settings[slot.key] = null;
  await save();
  if (agentEndpoint?.role_id === slot.roleId) broadcastChannel('avatar:changed', null);
  return true;
});

ipcMain.handle('chat:save-theme', (event, theme) => {
  if (!fromChatPage(event) || !['light', 'dark', 'rose', 'gold', 'blue', 'night'].includes(theme)) return false;
  if (['rose', 'gold', 'blue', 'night'].includes(theme)) {
    settings.visualTheme = theme;
    settings.theme = theme === 'night' ? 'dark' : 'light';
  } else {
    settings.theme = theme;
    settings.visualTheme = theme === 'dark' ? 'night' : (settings.visualTheme === 'night' ? 'rose' : (settings.visualTheme || 'rose'));
  }
  saveSoon();
  broadcastChannel('theme:changed', { theme: settings.theme, visualTheme: settings.visualTheme });
  return true;
});
ipcMain.handle('chat:get-visual-theme', event => fromChatPage(event) ? { theme: settings.theme || 'light', visualTheme: settings.visualTheme || 'rose' } : null);
ipcMain.handle('chat:open-mcp-page', async (event, address) => {
  if (!(fromChat(event) || detachedViewFromEvent(event) === 'mcp') || typeof address !== 'string') return false;
  let url;
  try { url = new URL(address); } catch { return false; }
  const garden = url.href === 'https://galatea.abysslumina.com/';
  if (!garden && (url.protocol !== 'http:' || url.hostname !== '127.0.0.1' || url.username || url.password || url.pathname !== '/')) return false;
  const state = await endpointRequest('/api/mcp');
  if (garden) { if (!state.services?.some(item => item.id === 'galatea_garden')) return false; await shell.openExternal(url.href); return true; }
  const service = state.services?.find(item => item.managed === 'nowhere' && typeof item.observer_url === 'string'
    && new URL(item.observer_url).origin === url.origin);
  if (!service) return false;
  await shell.openExternal(url.href); return true;
});
ipcMain.handle('view:detach', async (event, view, point) => {
  if (!fromChatPage(event) || !VIEW_NAMES.has(view) || !point || !Number.isFinite(point.x) || !Number.isFinite(point.y)) return false;
  return createDetachedWindow(view, point);
});
ipcMain.handle('view:merge', (event, view) => detachedViewFromEvent(event) === view ? mergeDetachedWindow(view) : false);
ipcMain.handle('approval:notify', (event, item) => fromChatPage(event) ? notifyApproval(item) : false);
ipcMain.handle('view:focus', (event, view, target) => {
  if (!fromChatPage(event) || !VIEW_NAMES.has(view)) return false;
  if (target !== undefined && (typeof target !== 'string' || !target || target.length > 200 ||
      (view === 'bookkeeping' ? target !== 'api_budget' : view === 'chat' ? target !== 'favorites' && (target.length !== 15 || !/^date:\d{4}-\d{2}-\d{2}$/.test(target)) :
        !['memory', 'workspace-events', 'brain-recall', 'instructions'].includes(view)))) return false;
  const detached = detachedWindows.get(view);
  const win = detached && !detached.isDestroyed() ? detached : chat;
  if (!win || win.isDestroyed()) return false;
  win.show(); win.focus();
  win.webContents.send('desktop:show-view', view, target);
  return true;
});
ipcMain.handle('view:get-pinned', (event, view) => {
  if (!fromChatPage(event) || !VIEW_NAMES.has(view)) return true;
  return settings.detachedPinned?.[view] !== false;
});
ipcMain.handle('view:set-pinned', (event, view, pinned) => {
  const win = detachedWindows.get(view);
  if (!fromChatPage(event) || !VIEW_NAMES.has(view) || !win || win.isDestroyed()) return false;
  const val = Boolean(pinned);
  settings.detachedPinned ||= {};
  settings.detachedPinned[view] = val;
  win.setAlwaysOnTop(val);
  saveSoon();
  return val;
});
// a notice about a calendar record opens it in whichever window shows the life page.
ipcMain.handle('life:open-record', (event, id) => {
  if (!fromChatPage(event) || typeof id !== 'string' || !/^[\w:.-]{1,120}$/.test(id)) return false;
  const life = detachedWindows.get('life');
  const target = life && !life.isDestroyed() ? life : chat && !chat.isDestroyed() ? chat : null;
  if (!target) return false;
  target.show(); target.focus(); target.webContents.send('desktop:open-life-record', id); return true;
});
ipcMain.handle('view:open-instruction', (event, id) => {
  if (!fromChatPage(event) || typeof id !== 'string' || !/^[\w:.-]{1,160}$/.test(id)) return false;
  const detached = detachedWindows.get('instructions');
  const target = detached && !detached.isDestroyed() ? detached : chat && !chat.isDestroyed() ? chat : null;
  if (!target) return false;
  target.show(); target.focus(); target.webContents.send('desktop:open-instruction', id); return true;
});
ipcMain.handle('window:control', (event, action) => {
  const source = detachedViewFromEvent(event);
  const win = fromChat(event) ? chat : detachedWindows.get(source);
  if (!win || win.isDestroyed()) return false;
  if (action === 'close' && source) { setTimeout(() => { if (!win.isDestroyed()) win.close(); }, 30); return false; }
  if (action === 'minimize' || action === 'close') win.minimize();
  else if (action === 'toggle-maximize') { if (win.isMaximized()) win.unmaximize(); else win.maximize(); }
  else if (action !== 'state') return false;
  return win.isMaximized();
});
const voiceWake = createVoiceWake({
  getEndpoint: () => roleSwitching ? null : agentEndpoint,
  getAgentRoot: agentRoot,
  getCharacterName: characterName,
  isQuitting: () => quitting,
  runtimeDataPath,
  endpointRequest,
  onStateChange: refreshTrayMenu,
});
async function quitAgent() {
  if (quitting) return;
  quitting = true;
  voiceWake.stop();
  try {
    await screenPop.flush();
    if (!agentEndpoint) {
      const root = agentRoot() || adjacentAgentRoot();
      const endpoint = await readEndpoint(root);
      if (!settings.roleId || endpoint?.role_id === settings.roleId) agentEndpoint = endpoint;
    }
    if (agentEndpoint) await endpointRequest('/api/exit', 'POST', {});
  } catch (error) {
    // The Agent may already have stopped, or its exit response may be lost.
    // Never trap the user in the desktop shell when they explicitly chose exit.
    console.warn('VEIL Agent exit request failed; closing desktop shell:', error?.name || 'Error', error?.message || 'unknown error');
  } finally {
    app.quit();
  }
}
function refreshTrayMenu() {
  if (!tray || tray.isDestroyed()) return;
  const voice = voiceWake.getState();
  const canStart = Boolean(agentEndpoint) && !roleSwitching && !voice.running && !voice.pending;
  const voiceItems = voice.disabled ? [] : [
    { label: voice.status, enabled: false },
    { label: '录入/更新唤醒声纹', enabled: canStart, click: () => void voiceWake.start('enroll') },
    { label: '开启语音唤醒', enabled: canStart, click: () => void voiceWake.start('listen') },
    { label: '停止语音唤醒', enabled: voice.running, click: () => voiceWake.stop() },
    { label: '删除本机声纹', enabled: !voice.running && !voice.pending, click: () => void voiceWake.forget() },
    { type: 'separator' },
  ];
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: '打开聊天', click: () => void showChat() },
    { label: '切换角色', click: () => void chooseCharacter() },
    { label: '查看自主活动', click: showActivity },
    { label: '外观设置', click: showAppearance },
    { type: 'separator' }, ...voiceItems,
    { label: '完全退出（含后台 Agent）', click: quitAgent },
  ]));
}
function createTray() {
  trayIcon = 'veil.png';
  tray = new Tray(nativeImage.createFromPath(path.join(__dirname, 'assets', trayIcon)).resize({ width: 16, height: 16 }));
  refreshTrayMenu();
  tray.on('click', () => void showChat());
  publishIdentity();
}


if (!process.env.VEIL_DESKTOP_TEST && !app.requestSingleInstanceLock()) app.quit();
else {
  app.on('second-instance', () => { if (app.isReady()) void showChat(); });
  app.whenReady().then(async () => {
    let needsSave = false;
    try { Object.assign(settings, JSON.parse(await fs.readFile(settingsPath(), 'utf8'))); }
    catch {
      if (app.isPackaged) {
        try {
          const legacy = path.join(path.dirname(process.execPath), 'data', 'desktop.json');
          Object.assign(settings, JSON.parse(await fs.readFile(legacy, 'utf8')));
          needsSave = true;
        } catch {}
      }
    }
    if (needsSave) await save().catch(() => {});
    const { session } = require('electron');
    session.defaultSession.setPermissionRequestHandler((contents, permission, callback, details) =>
      callback(canRequestChatMedia(contents, permission, details)));
    session.defaultSession.setPermissionCheckHandler((contents, permission, _origin, details) =>
      canCheckChatMedia(contents, permission, details));
    createTray();
    await showChat();
    screenPop.startPolling();
  });
  app.on('before-quit', event => {
    quitting = true;
    voiceWake.stop();
    screenPop.stopPolling();
    if (quitFlushStarted || !screenPop.hasActiveWindows()) return;
    event.preventDefault();
    quitFlushStarted = true;
    void screenPop.flush().finally(() => app.quit());
  });
  app.on('window-all-closed', () => { if (!connecting) app.quit(); });
}
module.exports = { canRequestChatMedia, canCheckChatMedia };
