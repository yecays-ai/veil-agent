'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const brain = ['workspace-memory-editors.js', 'workspace-brain-diagnostics.js', 'workspace-brain.js']
  .map(file => readFileSync(path.join(__dirname, '..', file), 'utf8')).join('\n');
const preload = readFileSync(path.join(__dirname, '../desktop-preload.cjs'), 'utf8');
const chat = readFileSync(path.join(__dirname, '../chat.js'), 'utf8');
const mainSrc = readFileSync(path.join(__dirname, '../main.cjs'), 'utf8');
const budget = readFileSync(path.join(__dirname, '../workspace-budget.js'), 'utf8');

test('memory library sends panel_edit changes, keeps drafts and archives through a write route', () => {
  assert.match(brain, /changes,/);
  assert.match(brain, /expected_sha256: item\.edit_revision/);
  assert.match(brain, /body_exact/);
  assert.match(brain, /drafts\.get\(item\.memory_id\)/);
  assert.match(brain, /\/api\/memory\/archive'/);
  assert.match(brain, /seq !== state\.listSeq/);
  assert.match(brain, /seq !== state\.detailSeq/);
  assert.match(brain, /seq !== detailSeq/);
});

test('recall and health pages never silently drop or mislabel data', () => {
  assert.doesNotMatch(brain, /_legacyRenderRecallUnused/);
  assert.match(brain, /recall_evidence_state === 'missing'/);
  assert.match(brain, /payload\.text/);
  assert.doesNotMatch(brain, /slice\(0, 6000\)/);
  assert.match(brain, /healthSettings = settings/);
  assert.match(brain, /report: res\.data\.report, settings: healthSettings/);
});

test('detached pin bridge returns booleans with names chat.js actually calls', () => {
  for (const name of ['getPinned', 'setPinned', 'onPinnedState']) {
    assert.match(preload, new RegExp(name + ':'));
    assert.match(chat, new RegExp(name));
  }
  assert.doesNotMatch(preload, /getDetachedPinned|setDetachedPinned|onDetachedPinnedChanged/);
  assert.match(chat, /typeof res\s*===\s*'boolean'\s*\?\s*res\s*:\s*next/);
});

test('default custom CSS passes the same validator that reads it back', () => {
  const match = mainSrc.match(/const DEFAULT_CUSTOM_CSS = `([\s\S]*?)`;/);
  assert.ok(match, 'default CSS template found');
  assert.doesNotMatch(match[1], /@import\b|url\s*\(|expression\s*\(|-moz-binding|behavior\s*:/i);
});

test('a new avatar is written before the old format file is deleted', () => {
  const writeAt = mainSrc.indexOf('await fs.writeFile(staging, buf)');
  const deleteAt = mainSrc.indexOf("fs.rm(path.join(app.getPath('userData'), `avatar${oldExt}`)");
  assert.ok(writeAt > 0 && deleteAt > 0);
  assert.ok(writeAt < deleteAt);
  assert.match(mainSrc, /'\/api\/memory\/archive'/);
});

test('draft, request-sequence and form-state races stay fixed', () => {
  assert.match(brain, /submittedDraft/);
  assert.match(brain, /drafts\.get\(item\.memory_id\) === submittedDraft/);
  assert.match(brain, /JSON\.stringify\(\{ enabled: enabledChk\.checked, schedule: schedSel\.value \}\)/);
  assert.match(brain, /listSeq/);
  assert.match(brain, /detailSeq/);
  assert.match(brain, /healthSaveSeq/);
  assert.match(brain, /healthControls = \{ enabledChk, schedSel \}/);
  assert.match(brain, /eventsRenderSeq/);
  assert.match(brain, /recallRenderSeq/);
  assert.match(brain, /renderSeq !== eventsRenderSeq/);
  assert.match(brain, /renderSeq !== recallRenderSeq/);
  assert.match(budget, /dailyInput\.step = 'any'/);
  assert.match(budget, /dailyInput\.min = '0\.01'/);
});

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
