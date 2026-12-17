'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');

const read = file => fs.readFile(path.join(__dirname, '..', file), 'utf8');

test('the activity list distinguishes refusals, failed tools and successful calls', async () => {
  const ctx = {};
  require('node:vm').runInNewContext(await read('chat-tool-activity.js'), ctx);
  assert.equal(ctx.activityStatus('被拒绝', '未授权').text, '被拒绝');
  assert.equal(ctx.activityStatus('失败', '工具内部故障：读取失败').text, '工具内部故障');
  assert.equal(ctx.activityStatus('成功').className, 'success');
});
