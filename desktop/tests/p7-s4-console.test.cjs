'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const mainSource = fs.readFileSync(path.join(__dirname, '..', 'main.cjs'), 'utf8');
const brainSource = fs.readFileSync(path.join(__dirname, '..', 'workspace-brain.js'), 'utf8');

function chatRequestGate() {
  const start = mainSource.indexOf('const MEMORY_POSTS');
  const end = mainSource.indexOf("ipcMain.handle('chat:request'", start);
  assert.ok(start >= 0 && end > start);
  const context = { URL };
  vm.createContext(context);
  return vm.runInContext(mainSource.slice(start, end) + '; allowedChatRequest', context);
}

test('P7-S4 Brain console routes are whitelisted', () => {
  const allowed = chatRequestGate();
  assert.equal(allowed('/api/brain/experience-injection', 'GET'), true);
  assert.equal(allowed('/api/brain/experience-injection?x=1', 'GET'), false);
  assert.equal(allowed('/api/brain/experience-injection', 'POST'), true);
  assert.equal(allowed('/api/brain/experience-detail?id=exp-1', 'GET'), true);
  assert.equal(allowed('/api/brain/experience-detail?id=../x', 'GET'), false);
  assert.equal(allowed('/api/brain/experience-detail?id=exp-1&x=1', 'GET'), false);
  assert.equal(allowed('/api/brain/experience-feedback?exp_id=exp-1&limit=200', 'GET'), true);
  assert.equal(allowed('/api/brain/experience-feedback?limit=abc', 'GET'), false);
  assert.equal(allowed('/api/brain/experience-feedback', 'POST'), true);
  assert.equal(allowed('/api/brain/p7-recall?limit=30', 'GET'), true);
  assert.equal(allowed('/api/brain/p7-recall?limit=9999', 'GET'), false);
});

test('Brain memory tab renders the P7 toggle group with revision 409 handling', () => {
  for (const marker of [
    '情境经验注入（P7）', '总开关（默认关闭）', '自主活动可注入',
    '客观实证晋升（≥2 次独立成功）', '承诺履约晋升（独立授权）',
    '配置已在其他窗口被更新，请刷新后再保存。',
    'expected_revision: data.settings_revision',
  ]) {
    assert.ok(brainSource.includes(marker), marker);
  }
});

test('Brain relationship tab renders provenance, diff, trial and feedback management', () => {
  for (const marker of [
    '来源、演化与反馈', '实践资格', 'diff_from_previous', '反馈账本',
    '删除并停止参与统计', '恢复参与统计', '永久删除', '加载更早经验', '已被', '锁定', '解锁',
  ]) {
    assert.ok(brainSource.includes(marker), marker);
  }
});

test('Brain recall and health tabs render real P7 diagnostics and nine probes', () => {
  for (const marker of [
    '/api/brain/p7-recall', 'P7 召回与注入诊断', '反馈链路', '候选召回', '历史注入', '当前状态',
    'p7_checks', 'P7 自动体检', '处理入口',
  ]) {
    assert.ok(brainSource.includes(marker), marker);
  }
});
