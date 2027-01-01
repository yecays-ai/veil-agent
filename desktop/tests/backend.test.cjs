'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const vm = require('node:vm');
const { readEndpoint, connect, validRoot, launchArgs, availableRoles, waitForEndpointRemoval } = require('../backend.cjs');
const { allowedChatRequest } = require('../api-allowlist.cjs');
const { createScreenPopHost, screenPopURL } = require('../screen-pop-host.cjs');
const { createVoiceWake } = require('../voice-wake.cjs');

test('a slow screen-pop discovery cannot erase a newer chat connection', async () => {
  let finish;
  let agentEndpoint = null;
  const host = createScreenPopHost({
    getEndpoint: () => agentEndpoint,
    onEndpointDiscovered: endpoint => { agentEndpoint = endpoint; },
    getAgentRoot: () => 'root',
    isQuitting: () => false,
    getCharacterName: () => 'Mira',
    endpointRequest: async () => ({}),
    safeContents: () => {},
    backend: {
      validRoot: async () => true,
      readEndpoint: () => new Promise(resolve => { finish = resolve; }),
    },
  });
  const pending = host.discoverRunningAgent();
  await new Promise(resolve => setImmediate(resolve));
  const connected = { origin: 'new-service' };
  agentEndpoint = connected;
  finish({ url: 'http://127.0.0.1:2222/?t=stale' });
  await pending;
  assert.equal(agentEndpoint, connected);
});

test('a stale agent endpoint is replaced after the service restarts with a new port or token', async () => {
  let published = 0;
  let agentEndpoint = { url: 'http://127.0.0.1:1111/?t=old' };
  const host = createScreenPopHost({
    getEndpoint: () => agentEndpoint,
    onEndpointDiscovered: endpoint => { agentEndpoint = endpoint; published += 1; },
    getAgentRoot: () => 'root',
    isQuitting: () => false,
    getCharacterName: () => 'Mira',
    endpointRequest: async () => ({}),
    safeContents: () => {},
    backend: {
      validRoot: async () => true,
      readEndpoint: async () => ({ url: 'http://127.0.0.1:2222/?t=new' }),
    },
  });
  assert.equal(await host.discoverRunningAgent(true), true);
  assert.equal(agentEndpoint.url, 'http://127.0.0.1:2222/?t=new');
  assert.equal(published, 1);
  assert.equal(await host.discoverRunningAgent(true), false, 'an unchanged endpoint must not reload windows');
  assert.equal(published, 1);
});

function createScreenPopFixture({ failLoad = false, beforeClaim } = {}) {
  const { EventEmitter } = require('node:events');
  const ipcHandlers = {};
  const createdWindows = [];
  const eventsPosted = [];
  class FakeWindow extends EventEmitter {
    constructor(opts) {
      super();
      this.opts = opts;
      this.destroyed = false;
      this.shown = false;
      this.sent = [];
      this.webContents = { send: (ch, payload) => this.sent.push([ch, payload]) };
      createdWindows.push(this);
    }
    setAlwaysOnTop() {}
    setVisibleOnAllWorkspaces() {}
    setIgnoreMouseEvents() {}
    isDestroyed() { return this.destroyed; }
    async loadURL(url) {
      if (failLoad) throw new Error('simulated loadURL failure');
      assert.equal(url, screenPopURL);
      setImmediate(() => ipcHandlers['screen-pop:ready']({ sender: this.webContents, senderFrame: { url: screenPopURL } }));
    }
    showInactive() { this.shown = true; }
    close() { this.destroy(); }
    destroy() { if (!this.destroyed) { this.destroyed = true; this.emit('closed'); } }
  }
  const host = createScreenPopHost({
    getEndpoint: () => ({ origin: 'http://127.0.0.1:9999', url: 'http://127.0.0.1:9999/?t=tok' }),
    onEndpointDiscovered: () => {},
    getAgentRoot: () => 'root',
    isQuitting: () => false,
    getCharacterName: () => 'Mira',
    safeContents: () => {},
    endpointRequest: async (route, _method, body) => {
      if (route === '/api/screen-pop/claim') {
        if (beforeClaim) await beforeClaim();
        const style = body.id.startsWith('popup') ? 'popup' : 'danmaku';
        return {
          command: {
            id: body.id, text: 'hello', style, name: 'Mira', color: '#ff8899',
            animation: 'scroll', position: 'top', duration: 3, ...(style === 'popup' ? { count: 1 } : {}),
          },
        };
      }
      if (route === '/api/screen-pop/event') { eventsPosted.push(body); return { ok: true }; }
      return { commands: [] };
    },
    electron: {
      BrowserWindow: FakeWindow,
      screen: {
        getPrimaryDisplay: () => ({ workArea: { x: 0, y: 0, width: 1280, height: 720 } }),
        getAllDisplays: () => [{ bounds: { x: 0, y: 0, width: 1280, height: 720 } }],
      },
      ipcMain: { on: (ch, fn) => { ipcHandlers[ch] = fn; } },
    },
  });
  return { host, ipcHandlers, createdWindows, eventsPosted };
}

test('screen-pop host manages popup/danmaku lifecycle, IPC events, and quit flush', async () => {
  const { host, ipcHandlers, createdWindows, eventsPosted } = createScreenPopFixture();
  host.registerIpc();
  await host.show('danmaku-1');
  if (process.platform === 'win32') {
    assert.equal(host.hasActiveWindows(), true);
    const danmakuWin = createdWindows[0];
    assert.equal(danmakuWin.shown, true);
    assert.ok(danmakuWin.sent.some(([ch]) => ch === 'screen-pop:start'));
    ipcHandlers['screen-pop:finished']({ sender: danmakuWin.webContents, senderFrame: { url: screenPopURL } });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(danmakuWin.isDestroyed(), true);
    assert.equal(host.hasActiveWindows(), false);

    await host.show('popup-1');
    assert.equal(host.hasActiveWindows(), true);
    await host.flush();
    assert.equal(host.hasActiveWindows(), false);
    assert.ok(eventsPosted.some(e => e.id === 'danmaku-1' && e.event === 'finished'));
    assert.ok(eventsPosted.some(e => e.id === 'popup-1' && e.event === 'dismissed'));
  }
});

test('flushing screen pops cancels a claim that returns after the switch', { skip: process.platform !== 'win32' }, async () => {
  let release;
  const { host, createdWindows, eventsPosted } = createScreenPopFixture({
    beforeClaim: () => new Promise(resolve => { release = resolve; }),
  });
  host.registerIpc();
  const claim = host.show('popup-old');
  await host.flush();
  release();
  await claim;
  assert.deepEqual(createdWindows, []);
  assert.deepEqual(eventsPosted, []);
});

test('screen-pop host cleans up loadURL failure without unhandled ready rejection', async () => {
  const unhandled = [];
  const onUnhandled = reason => unhandled.push(reason);
  process.on('unhandledRejection', onUnhandled);
  try {
    const { host, createdWindows } = createScreenPopFixture({ failLoad: true });
    await host.show('danmaku-load-fail');
    await new Promise(resolve => setImmediate(resolve));
    if (process.platform === 'win32') {
      assert.equal(createdWindows.length, 1);
      assert.equal(createdWindows[0].isDestroyed(), true);
    }
    assert.equal(host.hasActiveWindows(), false);
    assert.deepEqual(unhandled, []);
  } finally {
    process.off('unhandledRejection', onUnhandled);
  }
});

test('Windows launchers delegate to the hidden desktop entry', async () => {
  const root = path.join(__dirname, '..', '..');
  const [script, desktopBat, webBat] = await Promise.all([
    fs.readFile(path.join(root, 'start-desktop.vbs'), 'utf8'),
    fs.readFile(path.join(root, 'start-desktop.bat'), 'utf8'),
    fs.readFile(path.join(root, 'start-web.bat'), 'utf8')]);
  assert.match(script, /shell\.Run command, 0, False/);
  assert.match(desktopBat, /wscript\.exe "%~dp0start-desktop\.vbs"/);
  assert.match(webBat, /wscript\.exe "%~dp0start-desktop\.vbs"/);
});

test('detects the package layout and prefers the module launcher', async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'veil-package-layout-'));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  await fs.mkdir(path.join(root, 'veil/server'), { recursive: true });
  await fs.mkdir(path.join(root, '.venv/Scripts'), { recursive: true });
  for (const file of ['veil/server/web_launcher.py', 'veil/server/web_agent.py', '.venv/Scripts/python.exe'])
    await fs.writeFile(path.join(root, file), 'fake fixture');
  assert.equal(await validRoot(root), true);
  assert.deepEqual(await launchArgs(root), ['-m', 'veil.server.web_launcher']);
});

test('old flat layout is not a supported Agent installation', async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'veil-legacy-layout-'));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  await fs.mkdir(path.join(root, '.venv/Scripts'), { recursive: true });
  for (const file of ['web_launcher.py', 'web_agent.py', '.venv/Scripts/python.exe'])
    await fs.writeFile(path.join(root, file), 'fake fixture');
  assert.equal(await validRoot(root), false);
  await assert.rejects(connect(root, () => assert.fail('must not launch')), /setup.bat/);
});

test('reuses a ready authenticated service without launching or writing Agent data', async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'veil-shell-'));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  await fs.mkdir(path.join(root, 'data'));
  await fs.mkdir(path.join(root, '.venv/Scripts'), { recursive: true });
  await fs.mkdir(path.join(root, 'veil/server'), { recursive: true });
  for (const file of ['veil/server/web_launcher.py', 'veil/server/web_agent.py', '.venv/Scripts/python.exe'])
    await fs.writeFile(path.join(root, file), 'fake fixture');
  const token = 'fictional_token_123456789';
  let ready = true, stopped = false, stopping = false;
  const server = http.createServer((req, res) => {
    assert.equal(req.headers['x-token'], token);
    assert.equal(req.url, '/api/health');
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({ name: 'Fictional', role_id: 'other-role', ready, stopped, stopping }));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => server.close(resolve)));
  const endpointFile = path.join(root, 'data/web_service.json');
  const source = JSON.stringify({ port: server.address().port, token });
  await fs.writeFile(endpointFile, source);
  const history = path.join(root, 'data/fake-chat.jsonl');
  await fs.writeFile(history, 'fictional history bytes\n');
  let launches = 0;
  const launcher = async actualRoot => { assert.equal(actualRoot, root); launches++; ready = true; stopped = false; };
  const endpoint = await connect(root, launcher, 'other-role');
  assert.equal(launches, 0);
  await assert.rejects(connect(root, launcher, 'ghost'), /另一个角色/);
  assert.equal(launches, 0);
  assert.equal(endpoint.role_id, 'other-role');
  assert.equal(new URL(endpoint.url).hostname, '127.0.0.1');
  stopping = true;
  await assert.rejects(connect(root, launcher), /仍在退出/);
  assert.equal(launches, 0);
  stopping = false;
  ready = false;
  assert.equal(await readEndpoint(root), null);
  await connect(root, launcher);
  assert.equal(launches, 1);
  stopped = true;
  await connect(root, launcher);
  assert.equal(launches, 2);
  assert.equal(await fs.readFile(endpointFile, 'utf8'), source);
  assert.equal(await fs.readFile(history, 'utf8'), 'fictional history bytes\n');
  await fs.writeFile(endpointFile, JSON.stringify({ port: 123, token: '../unsafe' }));
  assert.equal(await readEndpoint(root), null);
  await fs.writeFile(endpointFile, '{broken');
  assert.equal(await readEndpoint(root), null);
});

test('explicit character choice persists as launch argument and a wrong role never becomes connected', async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'veil-role-launch-'));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  await fs.mkdir(path.join(root, 'data'));
  await fs.mkdir(path.join(root, '.venv/Scripts'), { recursive: true });
  await fs.mkdir(path.join(root, 'veil/server'), { recursive: true });
  for (const file of ['veil/server/web_launcher.py', 'veil/server/web_agent.py', '.venv/Scripts/python.exe'])
    await fs.writeFile(path.join(root, file), 'fake fixture');
  for (const role of ['ghost', 'nova', 'ignored']) await fs.mkdir(path.join(root, 'characters', role), {recursive:true});
  for (const role of ['ghost', 'nova']) await fs.writeFile(path.join(root, 'characters', role, 'character.toml'), 'name="fixture"');
  assert.deepEqual(await availableRoles(root), ['ghost','nova']);
  assert.deepEqual(await launchArgs(root, 'nova'), ['-m', 'veil.server.web_launcher', '--character', 'nova']);
  let role='ghost', running=true, launches=[];
  const endpointFile=path.join(root,'data/web_service.json'), token='fake_role_token_123456789';
  const server=http.createServer((req,res)=>{res.setHeader('Content-Type','application/json');res.end(JSON.stringify({ready:running,stopped:!running,role_id:role}));});
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));t.after(()=>new Promise(resolve=>server.close(resolve)));
  const write=()=>fs.writeFile(endpointFile,JSON.stringify({port:server.address().port,token,role_id:role}));
  await write();
  const old=await connect(root,()=>assert.fail('warm connection must not launch'),'ghost');
  await assert.rejects(connect(root,()=>assert.fail('wrong warm role must not launch'),'nova'),/另一个角色/);
  running=false;setTimeout(()=>void fs.unlink(endpointFile),20);await waitForEndpointRemoval(root,old,1000);
  const launcher=async(actualRoot,id)=>{assert.equal(actualRoot,root);launches.push(id);role=id==='nova'?'ghost':id;running=true;await write();};
  await assert.rejects(connect(root,launcher,'nova'),/另一个角色/); // Failed target startup returned the wrong role.
  assert.deepEqual(launches,['nova']);
  await fs.unlink(endpointFile);running=false;
  const nova=await connect(root,async(_root,id)=>{role=id;running=true;await write();},'nova');
  assert.equal(nova.role_id,'nova');
});

test('acceptance data override never falls back to a normal launcher', async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'veil-accept-'));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  await fs.mkdir(path.join(root, '.venv/Scripts'), { recursive: true });
  await fs.mkdir(path.join(root, 'veil/server'), { recursive: true });
  for (const file of ['veil/server/web_launcher.py', 'veil/server/web_agent.py', '.venv/Scripts/python.exe'])
    await fs.writeFile(path.join(root, file), 'fake fixture');
  const previous = process.env.VEIL_AGENT_DATA;
  process.env.VEIL_AGENT_DATA = path.join(root, 'test-data');
  t.after(() => { if (previous === undefined) delete process.env.VEIL_AGENT_DATA; else process.env.VEIL_AGENT_DATA = previous; });
  let launches = 0;
  await assert.rejects(connect(root, () => { launches++; }), /验收实例的后端未运行/);
  assert.equal(launches, 0);
});

test('missing Agent installation fails before invoking a launcher', async () => {
  await assert.rejects(connect('relative', () => { throw new Error('must not launch'); }), /setup.bat/);
});

test('Peter page API is allowed for the main and detached window', async () => {
  const allowed = allowedChatRequest;
  assert.equal(allowed('/api/peter-page', 'GET'), true);
  assert.equal(allowed('/api/peter-page', 'POST'), true);
  assert.equal(allowed('/api/peter-page?x=1', 'GET'), false);
  for (const view of ['peter', 'my-profile']) {
    assert.equal(allowed('/api/chat/together', 'GET', view), true);
    assert.equal(allowed('/api/chat/together', 'POST', view), false);
  }
  for (const action of ['relationship_state','block','remark','signature','pat_text','pat'])
    assert.equal(allowed('/api/message/action', 'POST', 'peter', { action }), true);
  for (const action of ['react','favorite','delete','recall','card_receive','create_transfer'])
    assert.equal(allowed('/api/message/action', 'POST', 'peter', { action }), false);
  assert.equal(allowed('/api/message/action', 'POST', 'activity', { action: 'pat' }), false);
  assert.equal(allowed('/api/pending-approvals', 'GET'), true);
  assert.equal(allowed('/api/pending-approvals', 'POST'), true);
  assert.equal(allowed('/api/instructions', 'GET'), true);
  assert.equal(allowed('/api/instructions', 'POST'), true);
  assert.equal(allowed('/api/instructions?x=1', 'GET'), false);
  assert.equal(allowed('/api/request-snapshots', 'GET'), true);
  assert.equal(allowed('/api/request-snapshots?limit=12', 'GET'), true);
  assert.equal(allowed('/api/request-snapshots?x=1', 'GET'), false);
  assert.equal(allowed('/api/request-snapshot?id=abc', 'GET'), true);
  assert.equal(allowed('/api/request-snapshot?message_id=abc', 'GET'), true);
  assert.equal(allowed('/api/request-snapshot?x=1', 'GET'), false);
  assert.equal(allowed('/api/not-peter', 'GET'), false);
  assert.equal(allowed('/api/memory/library?id=mem_fixture', 'GET', 'memory'), true);
  assert.equal(allowed('/api/memory/library?id=mem_fixture', 'GET', 'activity'), false);
  assert.equal(allowed('/api/memory/library?id=../invalid', 'GET', 'memory'), false);
  assert.equal(allowed('/api/health', 'GET'), true);
  assert.equal(allowed('/api/health', 'GET', 'chat'), false);
  assert.equal(allowed('/api/chat/search?kind=media&sender=assistant', 'GET'), true);
  assert.equal(allowed('/api/chat/search?kind=media&sender=assistant', 'GET', 'chat'), true);
  assert.equal(allowed('/api/chat/search?kind=media&sender=assistant', 'GET', 'memory'), false);
  assert.equal(allowed('/api/chat/search?kind=media&sender=assistant', 'GET', 'activity'), false);
  assert.equal(allowed('/api/chat/search?kind=invalid', 'GET'), false);
  assert.equal(allowed('/api/chat/search?sender=invalid', 'GET'), false);
  assert.equal(allowed('/api/events?after=0&context=none', 'GET', 'activity'), true);
  assert.equal(allowed('/api/events?after=0&context=voice', 'GET', 'context'), false);
  assert.equal(allowed('/api/events?context=voice&after=0', 'GET'), false);
  assert.equal(allowed('/api/events?after=0&context=full', 'GET'), false);
  assert.equal(allowed('/api/events?after=0&context=none&compact=1', 'GET'), false);
  assert.equal(allowed('/api/events?after=0', 'GET', 'unknown-window'), false);
  assert.equal(allowed('/api/mcp?retry=1', 'GET', 'mcp'), true);
  assert.equal(allowed('/api/mcp?retry=1', 'GET', 'more'), false);
  assert.equal(allowed('/api/diagnostics/memory-review', 'GET', 'diagnostics'), false);
  assert.equal(allowed('/api/diagnostics/memory-review', 'POST', 'brain-health'), false);
  assert.equal(allowed('/api/diagnostics/verify-tool', 'POST', 'brain-health'), false);
  assert.equal(allowed('/api/brain/health?format=markdown', 'GET', 'brain-health'), true);
  assert.equal(allowed('/api/brain/health?format=html', 'GET', 'brain-health'), false);
  assert.equal(allowed('/api/brain/health/scan', 'POST', 'brain-home'), true);
  assert.equal(allowed('/api/brain/health/scan', 'POST', 'activity'), false);
});
test('chat IPC scopes memory and maintenance actions to their supported windows', async () => {
  const source = await fs.readFile(path.join(__dirname, '..', 'main.cjs'), 'utf8');
  const start = source.indexOf("ipcMain.handle('chat:request'");
  const end = source.indexOf("ipcMain.handle('chat:copy-text'", start);
  assert.ok(start >= 0 && end > start);
  let handler;
  const forwarded = [];
  const context = {
    URL, AbortSignal, allowedChatRequest, roleSwitching: false,
    ipcMain: { handle: (_name, fn) => { handler = fn; } },
    detachedViewFromEvent: event => event.view,
    fromChatPage: event => event.trusted,
    agentEndpoint: { url: 'http://127.0.0.1:1234/?t=fixture-token', origin: 'http://127.0.0.1:1234' },
    fetch: async (url, options) => {
      forwarded.push({ url, options });
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    },
  };
  vm.createContext(context);
  vm.runInContext(source.slice(start, end), context);
  for (const view of [null, 'chat', 'memory', 'workspace-events']) {
    for (const [route, body] of [
      ['/api/memory/library?q=fictional&status=all', null],
      ['/api/memory/read?id=fictional&offset=0', null],
      ['/api/memory/events', null], ['/api/memory/event?id=fictional', null],
      ['/api/memory/event/split', { id: 'event', stage_ids: ['stage'] }],
      ['/api/memory/event/move', { id: 'stage', to: 'event' }],
      ['/api/memory/restore-version', { id: 'memory', index: 0 }],
      ['/api/memory/lock', { id: 'memory', locked: true }],
    ]) assert.equal((await handler({ view, trusted: true }, route, body)).status, 200);
  }
  assert.equal((await handler({ view: 'diagnostics', trusted: true }, '/api/diagnostics/overview', {})).status, 403);
  const diagnostics = { view: 'diagnostics', trusted: true };
  assert.equal((await handler(diagnostics, '/api/diagnostics/links')).status, 403);
  for (const retired of ['handoff', 'verify-tool', 'memory-review'])
    assert.equal((await handler(diagnostics, '/api/diagnostics/' + retired, {})).status, 403);
  for (const route of [
    '/api/diagnostics/overview?failures=1',
    '/api/diagnostics/overview?failures=1&hours=24',
    '/api/diagnostics/trace?request_id=r&run_id=w&call_id=c',
    '/api/diagnostics/trace?call_id=c',
    '/api/diagnostics/report?scope=issue&failures=1&id=known-fixture&hours=72',
    '/api/diagnostics/report?scope=overview&failures=1&hours=72',
  ]) assert.equal((await handler(diagnostics, route)).status, 200);
  for (const route of [
    '/api/diagnostics/overview?failures=0',
    '/api/diagnostics/overview?failures=1&hours=1000',
    '/api/diagnostics/overview?failures=1&failures=1',
    '/api/diagnostics/overview?hours=24',
    '/api/diagnostics/trace',
    '/api/diagnostics/trace?request_id=r&request_id=other',
    '/api/diagnostics/trace?request_id=r&run_id=',
    '/api/diagnostics/trace?request_id=r&call_id=%2F',
    '/api/diagnostics/trace?request_id=r&extra=x',
    '/api/diagnostics/issues?failures=1&hours=72',
    '/api/diagnostics/report?scope=overview&failures=0',
    '/api/diagnostics/report?scope=issue&failures=1&id=known-fixture&extra=x',
  ]) assert.equal((await handler(diagnostics, route)).status, 403);
  assert.equal(forwarded[0].options.headers['X-Token'], 'fixture-token');
  const count = forwarded.length;
  for (const view of [null, 'chat', 'memory', 'workspace-events', 'context']) {
    for (const [route, body] of [
      ['/api/memory/panel', null], ['/api/memory/catalog', null],
      ['/api/memory/archived', { id: '' }], ['/api/recall-judge', { enabled: true }],
    ]) assert.equal((await handler({ view, trusted: true }, route, body)).status, 403);
  }
  for (const route of ['/api/memory/not-a-route', '/api/memory/read?id=fixture&offset=bad',
    '/api/memory/library?limit=bad', '/api/memory/events?id=V01']) {
    assert.equal((await handler({ view: 'memory', trusted: true }, route)).status, 403);
  }
  assert.equal((await handler({ view: 'context', trusted: true }, '/api/memory/event/move', { id: 's', to: 'e' })).status, 403);
  assert.equal((await handler({ trusted: false }, '/api/memory/read?id=m')).status, 403);
  assert.equal(forwarded.length, count);
  context.roleSwitching = true;
  assert.equal((await handler({ trusted: true }, '/api/health')).status, 409);
  context.roleSwitching = false; context.agentEndpoint = null;
  assert.equal((await handler({ trusted: true }, '/api/health')).status, 503);
  assert.equal(forwarded.length, count);
});

test('a detached button opens the correct target in its own window or in the main window', () => {
  const vm = require('node:vm');
  const mainSrc = require('node:fs').readFileSync(path.join(__dirname, '../main.cjs'), 'utf8');
  const call = [];
  const handlers = {};
  const win = label => ({ isDestroyed: () => false, show() {}, focus() {},
    webContents: { send: (...args) => call.push([label, ...args]) } });
  const source = mainSrc.split("ipcMain.handle('view:focus',")[1].split("\nipcMain.handle('view:get-pinned'")[0];
  vm.runInNewContext("ipcMain.handle('view:focus'," + source, {
    ipcMain: { handle: (name, fn) => { handlers[name] = fn; } },
    VIEW_NAMES: new Set(['memory', 'workspace-events', 'instructions', 'more']),
    fromChatPage: event => event === 'trusted', chat: win('main'),
    detachedWindows: new Map([['memory', win('memory window')]]),
  });
  const focus = handlers['view:focus'];
  assert.equal(focus('trusted', 'memory', 'm-42'), true);
  assert.equal(focus('trusted', 'workspace-events', 'ev-9'), true);
  assert.equal(focus('trusted', 'instructions', 'request:r-5'), true);
  assert.equal(focus('trusted', 'more'), true);
  assert.equal(focus('trusted', 'more', 'wrong'), false);
  assert.equal(focus('untrusted', 'memory', 'm-42'), false);
  assert.deepEqual(call, [
    ['memory window', 'desktop:show-view', 'memory', 'm-42'],
    ['main', 'desktop:show-view', 'workspace-events', 'ev-9'],
    ['main', 'desktop:show-view', 'instructions', 'request:r-5'],
    ['main', 'desktop:show-view', 'more', undefined],
  ]);
});

test('desktop chat and composing requests carry the same authenticated origin', async () => {
  const vm = require('node:vm');
  const source = await fs.readFile(path.join(__dirname, '..', 'main.cjs'), 'utf8');
  const start = source.indexOf("ipcMain.handle('chat:request'");
  const end = source.indexOf("ipcMain.handle('chat:copy-text'", start);
  const origin = 'http://127.0.0.1:12345', headers = [];
  let handle;
  vm.runInNewContext(source.slice(start,end), {ipcMain:{handle:(_name,fn)=>{handle=fn}},
    detachedViewFromEvent:()=>null,fromChatPage:()=>true,allowedChatRequest:()=>true,
    agentEndpoint:{origin,url:origin+'/?t=fixture'},roleSwitching:false,URL,AbortSignal,
    fetch:async(_url,opts)=>{headers.push(opts.headers);return {ok:true,status:200,json:async()=>({})}}});
  for (const endpoint of ['/api/send','/api/composing']) await handle({},endpoint,{fixture:true});
  assert.deepEqual(headers.map(h=>h.Origin),[origin,origin]);
});

test('late backend discovery enables tray voice wake only for the selected role', async () => {
  const source = await fs.readFile(path.join(__dirname, '..', 'main.cjs'), 'utf8');
  const menu = source.slice(source.indexOf('function refreshTrayMenu()'), source.indexOf('function createTray()'));
  const start = source.indexOf('onEndpointDiscovered: endpoint');
  const discover = source.slice(start, source.indexOf('getAgentRoot:', start));
  const switching = source.slice(source.indexOf('async function pickRole('), source.indexOf('async function showDesktopView('));
  const attempts = [], errors = [];
  let items, choice = 0;
  const context = {
    tray: { isDestroyed: () => false, setContextMenu: value => { items = value; } },
    Menu: { buildFromTemplate: value => value }, voiceWake: { getState: () => ({}), stop() {} },
    agentEndpoint: null, settings: { roleId: 'mira' }, connecting: false, roleSwitching: false,
    chat: null, quitting: false, detachedWindows: new Map(), agentRoot: () => 'root', adjacentAgentRoot: () => '',
    availableRoles: async () => ['mira', 'nova'], readEndpoint: async () => context.agentEndpoint,
    dialog: { showMessageBox: async () => ({ response: choice }), showErrorBox: (_, error) => errors.push(error) },
    screenPop: { stopPolling() {}, startPolling() {}, async flush() {} },
    async endpointRequest() {}, async waitForEndpointRemoval() {}, async save() {},
    async connect(root, launcher, role) { attempts.push(role); throw new Error('timeout'); },
    publishIdentity() {}, readAvatar: async () => null, broadcastChannel() {},
    showActivity() {}, showAppearance() {}, quitAgent() {},
  };
  const accept = vm.runInNewContext(switching + menu + '\nrefreshTrayMenu(); ({' + discover + '}).onEndpointDiscovered', context);
  const canListen = () => items.find(item => item.label === '开启语音唤醒').enabled;
  assert.equal(canListen(), false);
  accept({ role_id: 'other' });
  assert.equal(canListen(), false);
  accept({ role_id: 'mira' });
  assert.equal(canListen(), true);

  await context.chooseCharacter(); // Cancel the picker.
  assert.deepEqual(attempts, []);
  assert.equal(context.agentEndpoint.role_id, 'mira');
  assert.equal(canListen(), true);

  choice = 2;
  await context.chooseCharacter();
  assert.deepEqual(attempts, ['nova']);
  assert.deepEqual(errors, ['timeout']);
  assert.equal(canListen(), false);
  accept({ role_id: 'mira' });
  assert.equal(context.agentEndpoint, null);
  assert.equal(canListen(), false);
  accept({ role_id: 'nova' });
  assert.equal(context.agentEndpoint.role_id, 'nova');
  assert.equal(canListen(), true);
  accept({ role_id: 'mira' });
  assert.equal(context.agentEndpoint.role_id, 'nova');
});

test('voice wake gates enrollment, serializes speech, and restores tray status', async () => {
  const { EventEmitter } = require('node:events');
  let child, stopped = 0, confirm, upload, failSend = true, sequence = 0;
  let endpoint = { origin: 'http://127.0.0.1:1' };
  const launches = [], requests = [], removed = [];
  const tick = () => new Promise(resolve => setImmediate(resolve));
  const voice = createVoiceWake({
    getEndpoint: () => endpoint,
    getAgentRoot: () => 'fixture-root',
    getCharacterName: () => 'Mira',
    isQuitting: () => false,
    runtimeDataPath: 'fixture-profile',
    onStateChange() {},
    fs: {
      access: async () => {},
      rm: async (target, opts) => { removed.push({ target, opts }); },
    },
    env: {},
    spawn: (_file, args, options) => {
      launches.push(args[2]);
      assert.ok(args.includes('--parent-pipe'));
      assert.deepEqual(Array.from(options.stdio), ['pipe', 'pipe', 'ignore']);
      child = new EventEmitter();
      child.stdin = new EventEmitter();
      child.stdin.end = () => {};
      child.stdout = new EventEmitter();
      child.kill = () => { stopped++; };
      return child;
    },
    createInterface: () => child.stdout,
    dialog: {
      showErrorBox: assert.fail,
      showMessageBox: options => (
        options.buttons && options.title === '录入声纹'
          ? new Promise(resolve => { confirm = resolve; })
          : Promise.resolve({ response: 0 })
      ),
    },
    randomUUID: () => String(++sequence),
    endpointRequest: async (url, method, body, voiceWake, target) => {
      requests.push({ url, method, body, voiceWake, target });
      if (url === '/api/voice' && upload) await upload;
      if (url === '/api/send' && failSend) { failSend = false; throw Error('fixture delivery error'); }
      return { ok: true, media: { id: 'fixture-media' + sequence } };
    },
  });
  const oldEnrollment = voice.start('enroll');
  await tick();
  endpoint = null;
  voice.stop();
  await voice.start('listen');
  endpoint = { origin: 'http://127.0.0.1:2' };
  confirm({ response: 0 });
  await oldEnrollment;
  assert.deepEqual(launches, []);

  const enrollment = voice.start('enroll');
  await tick();
  await voice.start('listen');
  await voice.forget();
  assert.equal(launches.length, 0);
  confirm({ response: 0 });
  await enrollment;
  const speech = JSON.stringify({ kind: 'voice', data: 'd2F2', duration: 3 });
  child.stdout.emit('line', speech);
  child.stdout.emit('line', JSON.stringify({ kind: 'enrolled' }));
  child.emit('exit', 0);
  assert.equal(requests.length, 0);
  assert.equal(voice.getState().status, '声纹已录入，点击开启');
  await voice.start('listen');
  await voice.start('listen');
  assert.deepEqual(launches, ['enroll', 'listen']);
  child.stdout.emit('line', speech);
  await tick();
  assert.deepEqual(requests.map(r => r.url), ['/api/composing', '/api/voice', '/api/send', '/api/composing']);
  assert.equal(voice.getState().status, '语音发送结果未确认，请先查看聊天记录');
  let release;
  upload = new Promise(resolve => { release = resolve; });
  child.stdout.emit('line', speech);
  child.stdout.emit('line', speech);
  await tick();
  assert.equal(requests.length, 6); // Second upload still in progress; third has not started.
  release();
  await tick();
  assert.deepEqual(requests.slice(4).map(r => r.url), [
    '/api/composing', '/api/voice', '/api/send', '/api/composing',
    '/api/composing', '/api/voice', '/api/send', '/api/composing',
  ]);
  assert.equal(voice.getState().status, '监听中 · Hey Mira（上次已提交，结果见聊天）');
  for (let i = 0; i < requests.length; i += 4) {
    assert.equal(requests[i].body.composing, true);
    assert.equal(requests[i + 1].body.data, 'd2F2');
    assert.equal(requests[i + 2].body.text, '[voice message]');
    assert.equal(requests[i + 2].voiceWake, true);
    assert.equal(requests[i + 3].body.composing, false);
    assert.equal(requests[i].body.client_id, requests[i + 3].body.client_id);
  }
  // Endpoint reconnect mid-upload must abort stale send without sending to the new endpoint,
  // and must surface the interrupted status instead of staying on "正在发送语音".
  let releaseReconnect;
  upload = new Promise(resolve => { releaseReconnect = resolve; });
  child.stdout.emit('line', speech);
  await tick();
  endpoint = { origin: 'http://127.0.0.1:2' };
  releaseReconnect();
  await tick();
  assert.equal(requests.length, 15);
  assert.equal(requests[14].url, '/api/message/action');
  assert.equal(requests[14].target, requests[13].target);
  assert.notEqual(requests[14].target, endpoint);
  assert.equal(voice.getState().status, '连接已断开，上次语音未发送');
  // Explicit stop mid-upload must cancel without replaying /api/send and keep stopped status.
  let releaseStop;
  upload = new Promise(resolve => { releaseStop = resolve; });
  child.stdout.emit('line', speech);
  await tick();
  voice.stop();
  releaseStop();
  await tick();
  assert.equal(requests.at(-2).url, '/api/message/action');
  assert.deepEqual(requests.at(-2).body, { action: 'delete', media_id: 'fixture-media' + sequence });
  assert.equal(requests.filter(r => r.url === '/api/send').length, 3);
  assert.equal(voice.getState().status, '语音唤醒已关闭');
  upload = null;
  child.stdout.emit('line', speech);
  await tick();
  assert.equal(requests.filter(r => r.url === '/api/send').length, 3);
  assert.equal(stopped, 1);
  child.emit('exit', 0);
  assert.equal(voice.getState().running, false);
  await voice.forget();
  assert.equal(removed.length, 1);
  assert.match(removed[0].target, /voice-wake-profile\.json$/);
  assert.equal(voice.getState().status, '声纹已删除');
});
