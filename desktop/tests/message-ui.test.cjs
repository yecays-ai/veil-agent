'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {projectEvents,decorateChatMessage,previewChatText}=require('../ui/src/liveChat.ts');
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
  assert.equal(rows[1].gift.status, 'accepted');
  assert.equal(rows[1].gift.direction, 'to-peter');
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
  const tag='[表情包：pack/sticker]', m={id:'m',content:tag}, current={id:'s',label:'sticker',sendText:tag,file:'current.png'};
  assert.equal(decorateChatMessage(m,[current],{[tag]:'historical.png'}).sticker.file,'historical.png');
  assert.equal(decorateChatMessage(m,[current],{[tag]:'current.png'}).sticker.file,'current.png');
  assert.equal(decorateChatMessage(m,[current],{}).sticker.file,'current.png');
  assert.equal(decorateChatMessage(m,[],{[tag]:'historical.png'}).sticker.file,'historical.png');
});

test('all whisper preview paths seal quoted and sticker-wrapped text, including legal JSON whitespace',()=>{
  const whisper='[悄悄话] \n {"secret":"private fixture","hint":"paper hint"}';
  const inline='> Test：\n> '+whisper.replaceAll('\n','\n> ')+'\n\nReply';
  const sticker='[表情包：pack/sticker]\n'+whisper;
  const rows=projectEvents([], [
    event(1,'assistant',{message_id:'one',text:whisper}),
    event(2,'assistant',{message_id:'two',reply_to:'unloaded',quote_text:inline,text:'answer'}),
    event(3,'assistant',{message_id:'three',text:sticker}),
  ]);
  assert.equal(decorateChatMessage(rows[0],[],{}).whisper.secret,'private fixture');
  assert.equal(previewChatText(rows[0].content),'paper hint');
  assert.match(rows[1].quote.preview,/paper hint/);
  assert.ok(!rows[1].quote.preview.includes('private fixture'));
  assert.equal(decorateChatMessage(rows[2],[],{}).sticker.caption,'paper hint');
  assert.equal(previewChatText(rows[2].content),'[表情包：pack/sticker]\npaper hint');
});

test('receipts keep the original direction and hide internal text in previews and quotes', () => {
  const id = 'a'.repeat(32);
  const raw = `[VEIL转账结果 ${id}] internal receipt`;
  const [transfer, gift, reply] = projectEvents([], [
    event(1, 'assistant', {
      message_id: 'receipt', text: raw,
      virtual_card_event: {type: 'transfer', actor: 'character', action: 'receive', amount: '1.00'},
    }),
    event(2, 'user', {
      message_id: 'return', text: `[VEIL礼物结果 ${id}] private note`,
      virtual_card_event: {type: 'gift', actor: 'user', action: 'decline', content: 'private note'},
    }),
    event(3, 'assistant', {reply_to: 'return', text: 'ok'}),
  ]);
  assert.equal(transfer.transfer.direction, 'to-peter');
  assert.equal(transfer.transfer.status, 'received');
  assert.equal(transfer.transfer.receipt, true);
  assert.equal(transfer.content, '[转账回执] ¥1.00');
  assert.equal(gift.gift.direction, 'from-peter');
  assert.equal(gift.gift.status, 'declined');
  assert.equal(reply.quote.preview, '[礼物回执]');
  assert.equal(previewChatText(raw), '[转账回执]');
  assert.equal(previewChatText(`[VEIL虚拟礼物 ${id}] private note`), '[礼物]');
  assert.equal(previewChatText(`ordinary text ${id}`), `ordinary text ${id}`);
});

test('sparse archived gifts remain read-only and receipts retain their recorded action', () => {
  const [gift, receipt] = projectEvents([], [
    event(1, 'assistant', {virtual_card: {type: 'gift'}}),
    event(2, 'user', {virtual_card_event: {type: 'gift', actor: 'user', action: 'accept'}}),
  ]);
  assert.equal(gift.gift.note, '');
  assert.equal(gift.gift.status, 'unknown');
  assert.equal(receipt.gift.note, '');
  assert.equal(receipt.gift.status, 'accepted');
});

test('a phone screenshot is displayed once without its synthetic upload caption',()=>{
  const media={id:'image1',kind:'image',filename:'screen.jpg'};
  const rows=projectEvents([], [event(1,'user',{message_id:'phone-screen-example',text:'Notice',media}),event(2,'user',{message_id:'regular-photo',text:'My caption',media})]);
  assert.equal(rows[0].content,'');assert.equal(rows[0].media.id,'image1');
  assert.equal(rows[1].content,'My caption');
});
