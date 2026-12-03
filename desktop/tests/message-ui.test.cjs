'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'chat.js'), 'utf8');
function functionSource(start, end) {
  return source.slice(source.indexOf(start), source.indexOf(end));
}
const sandbox = {};
vm.runInNewContext(functionSource('function esc(s)', 'function formatVoiceTime(') +
  functionSource('function formatVoiceTime(', 'function updateVoiceMessage(') +
  functionSource('function memoryDisplay(raw)', 'async function showMessageMemory(') +
  '\nthis.render=render; this.memoryDisplay=memoryDisplay; this.formatVoiceTime=formatVoiceTime;', sandbox);

test('quote displays the referenced text as a bubble and keeps the answer separate', () => {
  const html = sandbox.render('> Peter：\n> First line\n> Second <line>\n\nmy reply');
  assert.match(html, /chat-quote-preview/);
  assert.match(html, /First line\nSecond &lt;line&gt;/);
  assert.match(html, /<\/span><\/span>my reply$/);
});

test('memory cards use content, creation time and at most three tags, not raw metadata', () => {
  const result = sandbox.memoryDisplay('---\ncreated: 2026-10-26T12:30:00+08:00\ntags:\n- one\n- two\n- three\n- four\nimportance: 5\n---\nFictional memory body');
  assert.equal(result.body, 'Fictional memory body');
  assert.equal(result.tags.join(','), 'one,two,three');
  assert.ok(result.date);
  assert.equal(sandbox.memoryDisplay('Plain memory').body, 'Plain memory');
});

test('unknown audio metadata never displays a zero-duration clip', () => {
  for (const unknown of [undefined, 0, NaN, Infinity, -1]) {
    assert.equal(sandbox.formatVoiceTime(unknown), '--:--');
  }
  assert.equal(sandbox.formatVoiceTime(0.38), '0:01');
  assert.equal(sandbox.formatVoiceTime(125.2), '2:05');
  const document = { createElement: tag => ({
    tag, parts: [], append(...items) { this.parts.push(...items); },
    appendChild(item) { this.parts.push(item); }, setAttribute() {},
  }) };
  const local = {
    document, window: { veilIcon: () => '' },
    formatVoiceTime: sandbox.formatVoiceTime,
  };
  vm.runInNewContext(functionSource('function createVoiceBubble(', 'function formatAttachmentSize(') +
    '\nthis.createVoiceBubble=createVoiceBubble;', local);
  const bubble = local.createVoiceBubble('assistant', 'test', { localUrl: 'fixture.wav' });
  const clock = bubble.parts[0].parts[2];
  const audio = bubble.parts[1];
  assert.equal(clock.textContent, '--:--');
  audio.duration = 12.4;
  audio.onloadedmetadata();
  assert.equal(clock.textContent, '0:12');
});
