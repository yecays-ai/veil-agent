'use strict';
const { app, BrowserWindow } = require('electron');
const assert = require('node:assert/strict');

const origin = process.env.VEIL_RUNTIME_ORIGIN;
const token = process.env.VEIL_RUNTIME_TOKEN;
const userData = process.env.VEIL_RUNTIME_USER_DATA;
const failSafe = setTimeout(() => app.exit(1), 30000);
const wait = async (predicate, message) => {
  const end = Date.now() + 15000;
  while (Date.now() < end) {
    if (await predicate()) return;
    await new Promise(resolve => setTimeout(resolve, 80));
  }
  const detail = typeof message === 'function' ? await message() : message;
  throw new Error(detail);
};

(async () => {
  assert.ok(origin && token && userData, 'runtime fixture environment is incomplete');
  process.env.VEIL_DESKTOP_TEST='1';
  process.env.VEIL_DESKTOP_DATA=userData;
  app.setPath('userData', userData);
  const backend = require('../backend.cjs');
  backend.validRoot = async () => true;
  backend.connect = async () => ({ url: origin + '/?t=' + encodeURIComponent(token), origin });

  await app.whenReady();
  require('../main.cjs');
  await app.whenReady();

  let chat;
  await wait(() => {
    chat = BrowserWindow.getAllWindows().find(window => /ui\/dist\/index\.html$/.test(window.webContents.getURL()));
    return chat && chat.isVisible();
  }, 'real Web Agent chat window did not open');
  await wait(() => chat.webContents.executeJavaScript(
    '!!document.querySelector("textarea") && !document.querySelector("textarea").disabled'),
    'chat page did not become ready');

  const stateForFixture = () => fetch(origin + '/api/events?after=0', {headers: {'X-Token': token}}).then(r => r.json());
  const shownCanonical = async text => {
    const row = (await stateForFixture()).events.find(e => e.kind === 'user' && e.text === text);
    return row?.message_id && chat.webContents.executeJavaScript(`!!document.querySelector('[data-message-id=\"'+CSS.escape(${JSON.stringify(row.message_id)})+'\"]')`);
  };
  const send = async value => {
    await chat.webContents.executeJavaScript('document.querySelector("textarea").focus()');
    await chat.webContents.insertText(value);
    await wait(() => chat.webContents.executeJavaScript('!document.querySelector("button[aria-label=\\"\u53d1\u9001\u6d88\u606f\\"]").disabled'), 'send did not enable');
    await chat.webContents.executeJavaScript('document.querySelector("button[aria-label=\\"\u53d1\u9001\u6d88\u606f\\"]").click()');
  };
  await send('temporary provider failure');
  await wait(() => shownCanonical('temporary provider failure'),
    'user send did not receive a canonical message id');
  await chat.webContents.executeJavaScript('document.querySelector("textarea").blur()');
  await wait(() => chat.webContents.executeJavaScript(
    'Array.from(document.querySelectorAll("[data-message-id]")).some(node => node.textContent.includes("未自动重试"))'),
    async () => 'provider failure was not shown; DOM=' + await chat.webContents.executeJavaScript('document.querySelector("[data-chat-scroll]").innerText') + '; events=' + JSON.stringify(await fetch(origin + '/api/events?after=0', {headers: {'X-Token': token}}).then(r => r.json())));

  let state = await fetch(origin + '/api/events?after=0', {
    headers: { 'X-Token': token }
  }).then(response => response.json());
  assert.equal(state.ready, true);
  assert.equal(state.stopped, false);
  assert.equal(state.events.filter(event => event.kind === 'error').length, 1);

  await wait(() => chat.webContents.executeJavaScript(
    '!!document.querySelector("textarea") && !document.querySelector("textarea").disabled'),
    'chat did not recover after the provider failure');
  await send('continue after recovery');
  await wait(() => shownCanonical('continue after recovery'),
    'recovery send did not receive a canonical message id');
  await chat.webContents.executeJavaScript('document.querySelector("textarea").blur()');
  await wait(() => chat.webContents.executeJavaScript(
    'Array.from(document.querySelectorAll("[data-message-id]")).some(node => node.textContent.includes("Fictional recovery reply."))'),
    async () => 'recovered reply did not reach Electron; DOM=' + await chat.webContents.executeJavaScript('document.querySelector(\"[data-chat-scroll]\").innerText') + '; events=' + JSON.stringify(await fetch(origin + '/api/events?after=0', {headers: {'X-Token': token}}).then(response => response.json())));

  state = await fetch(origin + '/api/events?after=0', {
    headers: { 'X-Token': token }
  }).then(response => response.json());
  assert.equal(state.ready, true);
  assert.equal(state.stopped, false);
  console.log('RUNTIME CLOSEOUT PASS: Electron used the live Python Web Agent; one fictional provider failure was not retried and the next request succeeded.');
  clearTimeout(failSafe);
  app.exit(0);
})().catch(error => {
  console.error(error);
  clearTimeout(failSafe);
  app.exit(1);
});
