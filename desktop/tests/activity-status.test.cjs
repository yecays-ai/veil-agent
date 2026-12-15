'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');

const read = file => fs.readFile(path.join(__dirname, '..', file), 'utf8');

test('a refused tool call shows 被拒绝 with its real reason, never 权限拒绝 (ticket 415)', async () => {
  const js = await read('chat.js');
  const helpers = await read('chat-tool-activity.js');
  // 拒绝的原因各不相同：状态只报「被拒绝」，真实原因在展开的执行结果里。
  assert.doesNotMatch(helpers, /权限拒绝/);
  assert.match(helpers, /if\(state==='被拒绝'\)return \{text:'被拒绝',className:'failure'\}/);
  assert.match(helpers, /function activityStatus\(state,detail\)/);
  assert.match(js, /activityStatus\(item\.state,item\.detail\)/);
  // 程序内部故障与普通失败分开显示，活动页不再把它说成他的参数错。
  assert.match(helpers, /工具内部故障/);
});

test('retired desktop tidy and legacy file approval UI routes are gone', async () => {
  const js = await read('chat.js');
  const helpers = await read('chat-tool-activity.js');
  const main = await read('main.cjs');
  for (const content of [js, helpers, main]) {
    assert.doesNotMatch(content, /desktop-tidy|desktop_tidy|windows_files|desktop_files|desktop_list|desktop_find_file/);
  }
});
