'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

test('processing dots do not mark read; confirmed read waits for the keyboard', () => {
  const receipt = {textContent: '', remove() {}};
  const message = id => ({
    dataset: {messageId: id},
    classList: {contains: () => false},
    after(node) { this.nextElementSibling = node; },
  });
  let composing = false;
  const first = message('one');
  const messages = [first];
  const context = {
    col: {querySelectorAll: () => messages},
    document: {createElement: () => receipt},
    typing: {children: [{}, {dataset: {kind: 'reply'}}]},
    phoneComposerOpen: () => composing,
    scrollIfFollowing: action => action(),
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../chat-receipts.js'), 'utf8'), context);
  first.dataset.processing = 'true';
  assert.ok(context.replyDotsReady());
  context.syncMessageReceipt();
  assert.equal(receipt.textContent, '\u5df2\u9001\u8fbe');

  composing = true;
  first.dataset.readAt = 'now';
  context.syncMessageReceipt();
  assert.equal(receipt.textContent, '\u5df2\u9001\u8fbe');
  composing = false;
  context.syncMessageReceipt();
  assert.equal(receipt.textContent, '\u5df2\u8bfb');

  const second = message('two');
  messages.push(second);
  second.dataset.processing = 'true';
  context.syncMessageReceipt();
  assert.equal(receipt.textContent, '\u5df2\u9001\u8fbe');
  assert.equal(second.nextElementSibling, receipt);
});
