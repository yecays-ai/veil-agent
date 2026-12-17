'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const mainSrc = readFileSync(path.join(__dirname, '../main.cjs'), 'utf8');

test('a detached button opens the correct target in its own window or in the main window', () => {
  const vm = require('node:vm');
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
