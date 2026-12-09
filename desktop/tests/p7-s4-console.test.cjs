'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const mainSource = fs.readFileSync(path.join(__dirname, '..', 'main.cjs'), 'utf8');
const brainSource = ['workspace-memory-editors.js', 'workspace-brain-diagnostics.js', 'workspace-brain.js']
  .map(file => fs.readFileSync(path.join(__dirname, '..', file), 'utf8')).join('\n');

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

test('Brain cognition keeps historical experiences without retired feedback management', () => {
  for (const marker of ['历史情境经验', '加载更早经验', '已被', '锁定', '解锁']) {
    assert.ok(brainSource.includes(marker), marker);
  }
  for (const retired of ['来源、演化与反馈', '反馈账本', '删除并停止参与统计', '恢复参与统计', '永久删除']) {
    assert.ok(!brainSource.includes(retired), retired);
  }
});

test('Brain recall tab keeps current turn diagnostics without retired P7 cards', () => {
  assert.ok(brainSource.includes('/api/brain/recall-turns'));
  assert.ok(!brainSource.includes('/api/brain/p7-recall'));
});
