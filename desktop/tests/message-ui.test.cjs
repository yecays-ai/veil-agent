'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {projectEvents,decorateChatMessage}=require('../ui/src/liveChat.ts');
const time='2026-12-24T10:00:00Z';
const event=(id,kind,fields={})=>({id,kind,time,text:'',...fields});

test('quote resolves historical content and preserves independent answer',()=>{
  const rows=projectEvents([], [event(1,'user',{message_id:'one',text:'question'}),event(2,'assistant',{message_id:'two',reply_to:'one',text:'answer'})]);
  assert.deepEqual(rows[1].quote,{id:'one',sender:'user',preview:'question'});assert.equal(rows[1].content,'answer');
});
test('card actions reflect server status rather than optimistically changing payment state',()=>{
  const card={type:'transfer',status:'pending',amount:'2.70',note:'allowance'};
  let rows=projectEvents([], [event(1,'assistant',{message_id:'transfer',virtual_card:card})]);
  assert.deepEqual(rows[0].transfer,{amount:2.7,note:'allowance',direction:'from-peter',status:'pending'});
  rows=projectEvents(rows,[event(2,'message_updated',{message_id:'transfer',virtual_card:{...card,status:'returned'}})]);
  assert.equal(rows[0].transfer.status,'returned');
  rows=projectEvents(rows,[event(3,'user',{message_id:'gift',virtual_card:{type:'gift',status:'accepted',icon:'🎁',content:'note'}})]);
  assert.equal(rows[1].gift.opened,true);assert.equal(rows[1].gift.direction,'to-peter');
});
test('archive attachments and original media retain their authorized metadata',()=>{
  const attachments=[{id:'a'.repeat(32),filename:'sample.html',mime:'text/html',view:'html',name:'Sample',size:40}];
  const album=[{id:'image2',kind:'image',filename:'2.png'}];
  const rows=projectEvents([], [event(1,'assistant',{message_id:'a',attachments,media:{id:'image1',kind:'image',filename:'1.png',album}})]);
  assert.deepEqual(rows[0].attachments,attachments);assert.deepEqual(rows[0].media.album,album);
});
test('recall removes media and attachment affordances rather than restoring stale files',()=>{
  const msg=event(1,'assistant',{message_id:'voice',media:{id:'v',kind:'voice',filename:'v.webm'},attachments:[{id:'a'}],favorite:true,character_favorite:true,character_favorite_note:'secret',reactions:{user:'❤️'},has_heart:true,reply_to:'older'});
  const rows=projectEvents([], [msg,event(2,'message_recalled',{message_id:'voice',recalled:true}),event(3,'message_updated',{message_id:'voice',favorite:true,has_heart:true,reactions:{character:'😂'}})]);
  const restored=projectEvents([], [{...msg,recalled:true}]);
  assert.deepEqual(rows, restored);
  assert.equal(rows[0].recalled,true);
  assert.equal(rows[0].content,'已撤回这条消息');
  for(const field of ['media','attachments','bookmarkedByUser','bookmarkedByPeter','peterBookmarkNote','reactions','userReaction','hasHeart','quote','transfer','gift'])
    assert.equal(rows[0][field],undefined,field);
});

test('historical sticker file wins over a current same-name replacement',()=>{
  const tag='[表情包：pack/sticker]', m={id:'m',content:tag}, current={id:'s',label:'sticker',sendText:tag,url:'current.png',file:'current.png'};
  assert.equal(decorateChatMessage(m,[current],{[tag]:'historical.png'}).sticker.file,'historical.png');
  assert.equal(decorateChatMessage(m,[current],{[tag]:'current.png'}).sticker.file,undefined);
  assert.equal(decorateChatMessage(m,[],{[tag]:'historical.png'}).sticker.file,'historical.png');
});
