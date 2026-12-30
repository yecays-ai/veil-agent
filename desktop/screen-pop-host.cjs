'use strict';

const path = require('node:path');
const { pathToFileURL } = require('node:url');
const defaultBackend = require('./backend.cjs');

const screenPopURL = pathToFileURL(path.join(__dirname, 'screen-pop.html')).href;
const screenPopPreloadPath = path.join(__dirname, 'screen-pop-preload.cjs');

function createScreenPopHost({
  getEndpoint,
  onEndpointDiscovered,
  getAgentRoot,
  isQuitting,
  getCharacterName,
  endpointRequest,
  safeContents,
  backend = defaultBackend,
  electron = null,
}) {
  const windows = new Map();
  const inFlight = new Set();
  let pollTimer = null;
  let polling = false;
  let generation = 0;
  let lastEndpointRetry = 0;

  const getElectron = () => electron || require('electron');

  function createWindow(bounds, type, name) {
    const { BrowserWindow } = getElectron();
    const win = new BrowserWindow({
      ...bounds,
      frame: false,
      transparent: true,
      backgroundColor: '#00000000',
      resizable: false,
      movable: false,
      minimizable: false,
      maximizable: false,
      hasShadow: false,
      alwaysOnTop: true,
      skipTaskbar: true,
      focusable: type === 'popup',
      fullscreenable: false,
      show: false,
      title: name || getCharacterName(),
      webPreferences: {
        preload: screenPopPreloadPath,
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    });
    safeContents(win, url => url === screenPopURL);
    win.setAlwaysOnTop(true, 'screen-saver');
    win.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
    if (type === 'danmaku') win.setIgnoreMouseEvents(true, { forward: true });
    return win;
  }

  async function postEvent(record, event, item, total) {
    const body = { id: record.id, event };
    if (event === 'shown') Object.assign(body, { style: record.type, total });
    else body.item = item;
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        await endpointRequest('/api/screen-pop/event', 'POST', body, false, record.endpoint);
        return true;
      } catch (error) {
        // The agent no longer knows this pop (for example after a restart): stop retrying.
        if (error?.status === 400 || error?.status === 409) return 'rejected';
        if (attempt < 2) await new Promise(resolve => setTimeout(resolve, 150 * (2 ** attempt)));
      }
    }
    return false;
  }

  function forget(record) {
    if (windows.get(record.id) === record) windows.delete(record.id);
  }

  function suppressAndClose(record) {
    record.suppress = true;
    for (const item of record.windows) {
      if (!item.window.isDestroyed()) item.window.destroy();
    }
    forget(record);
  }

  function onWindowClosed(record, index) {
    if (record.suppress || !record.acknowledged || record.type !== 'popup' || record.dismissed.has(index)) return;
    if (record.dismissalInFlight.has(index)) return;
    record.dismissalInFlight.add(index);
    void postEvent(record, 'dismissed', index).then(ok => {
      if (ok) {
        record.dismissed.add(index);
        if (record.dismissed.size >= record.total) forget(record);
      } else if (!record.suppress && !isQuitting()) {
        setTimeout(() => onWindowClosed(record, index), 1000);
      }
    }).finally(() => record.dismissalInFlight.delete(index));
  }

  async function prepareWindow(record, win, payload, index) {
    const item = { window: win, index, readyResolve: null };
    item.ready = new Promise((resolve, reject) => {
      const timeout = setTimeout(() => reject(new Error('screen-pop renderer did not become ready')), 5000);
      item.readyResolve = () => { clearTimeout(timeout); resolve(); };
      win.once('closed', () => { clearTimeout(timeout); reject(new Error('screen-pop window closed before rendering')); });
    });
    // Observe rejections upfront so a loadURL failure followed by suppressAndClose cannot raise unhandledRejection.
    item.ready.catch(() => {});
    record.windows.push(item);
    win.on('closed', () => onWindowClosed(record, index));
    await win.loadURL(screenPopURL);
    win.webContents.send('screen-pop:payload', { ...payload, type: record.type });
    await item.ready;
  }

  async function launchPrepared(record, wins, command) {
    await Promise.all(wins.map(item => prepareWindow(record, item.window, command, item.index)));
    if (record.generation !== generation || record.endpoint.url !== getEndpoint()?.url) {
      suppressAndClose(record);
      return;
    }
    for (const item of record.windows) item.window.showInactive();
    if (await postEvent(record, 'shown', undefined, record.total) !== true) {
      suppressAndClose(record);
      return;
    }
    if (record.suppress) return;
    record.acknowledged = true;
    for (const item of record.windows) item.window.webContents.send('screen-pop:start');
  }

  async function show(popId) {
    const endpoint = getEndpoint(), requestedGeneration = generation;
    if (!endpoint || inFlight.has(popId)) return;
    inFlight.add(popId);
    let record;
    try {
      const claimed = await endpointRequest('/api/screen-pop/claim', 'POST', { id: popId }, false, endpoint);
      if (requestedGeneration !== generation || endpoint.url !== getEndpoint()?.url) return;
      const command = claimed?.command;
      if (!command || command.id !== popId || typeof command.text !== 'string'
        || command.text.length < 1 || command.text.length > 500 || Buffer.byteLength(command.text, 'utf8') > 2000
        || !['popup', 'danmaku'].includes(command.style)
        || typeof command.name !== 'string' || command.name.length > 100
        || !/^#[0-9a-f]{6}$/i.test(command.color || '')
        || !['scroll', 'fade', 'bounce'].includes(command.animation)
        || !['top', 'center', 'bottom'].includes(command.position)
        || !Number.isInteger(command.duration) || command.duration < 1 || command.duration > 20) return;
      if (command.style === 'popup' && (!Number.isInteger(command.count) || command.count < 1 || command.count > 10)) return;
      if (process.platform !== 'win32') return;

      const { screen } = getElectron();
      record = {
        id: popId,
        endpoint, generation: requestedGeneration,
        type: command.style,
        total: command.style === 'popup' ? command.count : 0,
        windows: [],
        dismissed: new Set(),
        dismissalInFlight: new Set(),
        finished: new Set(),
        finishedInFlight: new Set(),
        acknowledged: false,
        suppress: false,
      };
      windows.set(popId, record);

      if (command.style === 'popup') {
        const area = screen.getPrimaryDisplay().workArea;
        const width = Math.min(520, area.width);
        const height = Math.min(270, area.height);
        const step = 24;
        const firstX = area.x + Math.floor((area.width - width - step * (command.count - 1)) / 2);
        const firstY = area.y + Math.floor((area.height - height - step * (command.count - 1)) / 2);
        const wins = Array.from({ length: command.count }, (_, index) => {
          const x = Math.max(area.x, Math.min(firstX + step * index, area.x + area.width - width));
          const y = Math.max(area.y, Math.min(firstY + step * index, area.y + area.height - height));
          return { index: index + 1, window: createWindow({ x, y, width, height }, 'popup', command.name) };
        });
        await launchPrepared(record, wins, command);
        return;
      }

      const displays = screen.getAllDisplays();
      if (!displays.length || displays.length > 32) {
        suppressAndClose(record);
        return;
      }
      record.total = displays.length;
      const wins = displays.map((display, index) => ({
        index: index + 1,
        window: createWindow(display.bounds, 'danmaku', command.name),
      }));
      await launchPrepared(record, wins, command);
    } catch {
      if (record) suppressAndClose(record);
    } finally {
      inFlight.delete(popId);
    }
  }

  function recordFor(event) {
    for (const record of windows.values()) {
      for (const item of record.windows) {
        if (item.window && !item.window.isDestroyed() && item.window.webContents === event.sender
          && event.senderFrame?.url === screenPopURL) {
          return { record, item };
        }
      }
    }
    return null;
  }

  function recordFinished(record, item) {
    if (record.suppress || record.finished.has(item.index) || record.finishedInFlight.has(item.index)) return;
    record.finishedInFlight.add(item.index);
    void postEvent(record, 'finished', item.index).then(ok => {
      if (ok) {
        record.finished.add(item.index);
        if (!item.window.isDestroyed()) item.window.close();
        if (record.finished.size >= record.total) forget(record);
      } else if (!record.suppress && !isQuitting()) {
        setTimeout(() => recordFinished(record, item), 1000);
      }
    }).finally(() => record.finishedInFlight.delete(item.index));
  }

  function registerIpc() {
    const { ipcMain } = getElectron();
    ipcMain.on('screen-pop:dismiss', event => {
      const found = recordFor(event);
      if (found?.record.type === 'popup' && found.record.acknowledged) found.item.window.close();
    });
    ipcMain.on('screen-pop:ready', event => {
      const found = recordFor(event);
      if (found?.item.readyResolve) {
        const resolve = found.item.readyResolve;
        found.item.readyResolve = null;
        resolve();
      }
    });
    ipcMain.on('screen-pop:finished', event => {
      const found = recordFor(event);
      if (!found || found.record.type !== 'danmaku' || !found.record.acknowledged
        || found.record.finished.has(found.item.index)) return;
      recordFinished(found.record, found.item);
    });
  }

  async function discoverRunningAgent(replace = false) {
    const previous = getEndpoint(), requestedGeneration = generation;
    if (isQuitting() || (previous && !replace)) return false;
    const root = getAgentRoot();
    if (!await backend.validRoot(root)) return false;
    const endpoint = await backend.readEndpoint(root, { requireReady: false });
    if (!endpoint || endpoint.stopping || requestedGeneration !== generation || isQuitting() || previous !== getEndpoint() || endpoint.url === previous?.url) return false;
    // 服务重启后端口/token 会更新；必须重读文件，不能继续用旧地址。
    onEndpointDiscovered(endpoint);
    return true;
  }

  async function poll() {
    if (polling || isQuitting()) return;
    polling = true;
    const requestedGeneration = generation;
    try {
      if (!getEndpoint()) {
        if (Date.now() - lastEndpointRetry < 3000) return;
        lastEndpointRetry = Date.now();
        await discoverRunningAgent();
      }
      const endpoint = getEndpoint();
      if (!endpoint || requestedGeneration !== generation) return;
      const result = await endpointRequest('/api/screen-pop/next', 'GET', undefined, false, endpoint);
      if (requestedGeneration !== generation || endpoint.url !== getEndpoint()?.url) return;
      for (const command of Array.isArray(result.commands) ? result.commands : []) {
        if (command && typeof command.id === 'string') void show(command.id);
      }
    } catch (error) {
      if (requestedGeneration === generation && getEndpoint() && [undefined, 401, 403].includes(error?.status) && Date.now() - lastEndpointRetry > 3000) {
        lastEndpointRetry = Date.now();
        await discoverRunningAgent(true);
      }
    } finally {
      polling = false;
    }
  }

  function startPolling() {
    stopPolling();
    pollTimer = setInterval(() => { void poll(); }, 500);
    void poll();
  }

  function stopPolling() {
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  async function flush() {
    generation += 1;
    const records = [...windows.values()];
    await Promise.all(records.map(async record => {
      if (record.type === 'popup' && record.acknowledged) {
        await Promise.all(record.windows.filter(item => !record.dismissed.has(item.index)).map(async item => {
          if (await postEvent(record, 'dismissed', item.index)) record.dismissed.add(item.index);
        }));
      }
      suppressAndClose(record);
    }));
  }

  return {
    registerIpc,
    startPolling,
    stopPolling,
    flush,
    hasActiveWindows: () => windows.size > 0,
    show,
    discoverRunningAgent,
  };
}

module.exports = { createScreenPopHost, screenPopURL };
