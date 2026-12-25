'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {projectEvents}=require('../ui/src/liveChat.ts');
const time='2026-12-24T10:00:00Z';
const event=(id,kind,fields={})=>({id,kind,time,text:'',...fields});

test('optimistic text is replaced exactly once by its canonical request',()=>{
  const pending={id:'draft',requestId:'req',sender:'user',content:'hello',timestamp:'10:00',pending:true};
  const canonical=event(1,'user',{message_id:'actual',request_id:'req',text:'hello'});
  assert.deepEqual(projectEvents(projectEvents([pending],[canonical]),[canonical]).map(m=>[m.id,m.pending,m.content,m.timelineId]),[['actual',false,'hello',1]]);
});
test('separate media requests are reconciled without merging distinct photo identities',()=>{
  const rows=[1,2].map(i=>({id:'local'+i,requestId:'photo-group_'+i,sender:'user',content:'[图片]',timestamp:'10:00',pending:true,media:{id:'local'+i,kind:'image',localUrl:'blob:'+i}}));
  const canonical=[1,2].map(i=>event(i,'user',{message_id:'photo-'+i,request_id:'photo-group_'+i,media:{id:'image'+i,kind:'image',filename:'fixture'+i+'.png'}}));
  assert.deepEqual(projectEvents(rows,canonical).map(m=>[m.id,m.requestId,m.media.filename,m.timelineId]),[['photo-1','photo-group_1','fixture1.png',1],['photo-2','photo-group_2','fixture2.png',2]]);
});
test('native voice preview appears before transcription and canonical message replaces draft',()=>{
  let rows=projectEvents([], [event(1,'voice_status',{request_id:'voice-req',media:{id:'v1',kind:'voice',filename:'voice.webm',duration:3,transcription_pending:true}})]);
  assert.equal(rows[0].pendingVoice,true);assert.equal(rows[0].media.transcription_pending,true);
  rows=projectEvents(rows,[event(2,'user',{message_id:'voice-final',request_id:'voice-req',media:{id:'v1',kind:'voice',filename:'voice.webm',duration:3,transcript:'hello'}})]);
  assert.equal(rows.length,1);assert.equal(rows[0].id,'voice-final');assert.equal(rows[0].media.transcript,'hello');assert.equal(rows[0].pending,false);assert.equal(rows[0].timelineId,2);
});
