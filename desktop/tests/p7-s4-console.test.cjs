'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const mainSource = fs.readFileSync(path.join(__dirname, '..', 'main.cjs'), 'utf8');
function chatRequestGate() {
  const start = mainSource.indexOf('const MEMORY_POSTS');
  const end = mainSource.indexOf("ipcMain.handle('chat:request'", start);
  assert.ok(start >= 0 && end > start);
  const context = { URL };
  vm.createContext(context);
  return vm.runInContext(mainSource.slice(start, end) + '; allowedChatRequest', context);
}

test('Retired P7 routes are rejected', () => {
  const allowed = chatRequestGate();
  assert.equal(allowed('/api/brain/experience-injection', 'GET'), false);
  assert.equal(allowed('/api/brain/experience-injection?x=1', 'GET'), false);
  assert.equal(allowed('/api/brain/experience-injection', 'POST'), false);
  assert.equal(allowed('/api/brain/experience-detail?id=exp-1', 'GET'), false);
  assert.equal(allowed('/api/brain/experience-feedback?exp_id=exp-1&limit=200', 'GET'), false);
  assert.equal(allowed('/api/brain/experience-feedback', 'POST'), false);
  assert.equal(allowed('/api/brain/p7-recall?limit=30', 'GET'), false);
});
