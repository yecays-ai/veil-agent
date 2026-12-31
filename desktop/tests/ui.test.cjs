'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {projectEvents}=require('../ui/src/liveChat.ts');
const time='2026-12-24T10:00:00Z';
const event=(id,kind,fields={})=>({id,kind,time,text:'',...fields});

test('identical error text from distinct timeline events stays visible, duplicate event is deduplicated',()=>{
  const errors=[event(1,'error',{text:'offline'}),event(2,'error',{text:'offline'})];
  const rows=projectEvents(projectEvents([],errors),errors);assert.equal(rows.length,2);assert.deepEqual(rows.map(m=>m.timelineId),[1,2]);
});
test('edit updates the same visible row and delete removes it permanently from the projection',()=>{
  let rows=projectEvents([], [event(1,'user',{message_id:'m',text:'before'}),event(2,'message_updated',{message_id:'m',text:'after',edited:true})]);
  assert.equal(rows.length,1);assert.equal(rows[0].content,'after');
  rows=projectEvents(rows,[event(3,'message_removed',{message_id:'m'})]);assert.equal(rows.length,0);
});
test('processing alone is not read; read receipt is shared by text, picture, and native voice',()=>{
  const messages=['text','image','voice'].map((kind,i)=>event(i+1,'user',{message_id:kind,text:kind,media:kind==='text'?undefined:{id:kind,kind}}));
  const pending=projectEvents([], [...messages,...messages.map((m,i)=>event(i+4,'message_processing',{message_id:m.message_id}))]);
  assert.ok(pending.every(m=>m.receipt==='processing'));
  const rows=projectEvents(pending,messages.map((m,i)=>event(i+7,'message_read',{message_id:m.message_id})));
  assert.deepEqual(rows.map(m=>[m.id,m.receipt]),[['text','read'],['image','read'],['voice','read']]);
});
test('blocked delivery is shown as rejected rather than read',()=>{
  const [m]=projectEvents([], [event(1,'user',{message_id:'blocked',text:'hi',delivery_rejected:'blocked'})]);
  assert.equal(m.deliveryRejected,'blocked');assert.equal(m.receipt,undefined);
});
test('API failures reach caller, successful app actions use the actual result',async()=>{
  const {api}=require('../ui/src/liveChat.ts');let call;global.window={veilDesktop:{request:async(...args)=>{call=args;return {ok:false,data:{error:'fixture refused'}}}}};
  await assert.rejects(api('/api/message/action',{action:'delete',message_id:'one'}),/fixture refused/);assert.equal(call[1].message_id,'one');
  window.veilDesktop.request=async()=>({ok:true,data:{ok:true}});assert.deepEqual(await api('/api/health'),{ok:true});
});
