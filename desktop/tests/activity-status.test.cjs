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


test('desktop tidy card posts the exact run ID and shows partial undo', async () => {
  const vm = require('node:vm');
  const element = () => ({children: [], appendChild(child) { this.children.push(child); },
    addEventListener(name, handler) { this[name] = handler; }});
  const calls = [];
  let rerenders = 0;
  const ctx = {document: {createElement: element},
    api: async (url, payload) => {
      calls.push([url, payload.tidy_id, Object.keys(payload)]);
      return {ok:true, json:async()=>({partial:true, ok:false, runs:[]})};
    },
    rerender: () => { rerenders++; }};
  vm.createContext(ctx);
  vm.runInContext(await read('chat-tool-activity.js'), ctx);
  const card = vm.runInContext(
    "renderDesktopTidyResult({tidy_id:'tidy-20261214-000000-abcd',status:'doing'},api,rerender)",ctx);
  await card.children.find(x=>x.className?.includes('desktop-tidy-revert-btn')).click();
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [
    ['/api/desktop-tidy/revert','tidy-20261214-000000-abcd',['tidy_id']],
  ]);
  assert.equal(rerenders,1);
});

test('background Python shows output as text and stops the displayed job only', async () => {
  const nodes={};
  const calls=[];
  const $=key=>nodes[key]??={dataset:{}};
  const source=await read('chat-tool-activity.js');
  const render=Function('$','api',source+';return renderLabJob')($,async (...args)=>{
    calls.push(args);
    return {ok:true};
  });
  render(null);
  assert.equal($('lab-job').hidden,true);
  const job={goal:'汇总',job_id:'a1',status:'running',tail:'<b>step 1</b>',seconds:2};
  render(job);
  assert.equal($('lab-job-output').textContent,job.tail);
  assert.equal($('lab-job-stop').hidden,false);
  await $('lab-job-stop').onclick();
  assert.deepEqual(calls,[['/api/lab/stop',{job_id:'a1'}]]);
  render({...job,status:'done',paths:['lab/job-a1/result.csv']});
  assert.equal($('lab-job-stop').hidden,true);
  assert.match($('lab-job-files').textContent,/result.csv/);
  render({...job,job_id:'a2',status:'done',can_retry:true});
  assert.equal($('lab-job-stop').textContent,'结束本次授权');
  await $('lab-job-stop').onclick();
  assert.deepEqual(calls[1],['/api/lab/stop',{job_id:'a2'}]);
});
