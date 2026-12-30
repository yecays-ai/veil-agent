'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {projectEvents}=require('../ui/src/liveChat.ts');
const time='2026-12-24T10:00:00Z';
const event=(id,kind,fields={})=>({id,kind,time,text:'',...fields});

test('reaction and favorite updates are applied to the original message, not a synthetic message',()=>{
  const initial=projectEvents([], [event(1,'assistant',{message_id:'m',text:'hello'})]);
  const updated=projectEvents(initial,[event(2,'message_updated',{message_id:'m',reactions:{user:'❤️',peter:'❤️'},favorite:true,character_favorite:true,character_favorite_note:'memory'})]);
  assert.equal(updated.length,1);assert.deepEqual(updated[0].reactions,['❤️','❤️']);assert.equal(updated[0].userReaction,'❤️');assert.equal(updated[0].peterBookmarkNote,'memory');assert.equal(updated[0].bookmarkedByUser,true);
  const removed=projectEvents(updated,[event(3,'message_updated',{message_id:'m',reactions:{},favorite:false,character_favorite:false})]);
  assert.deepEqual(removed[0].reactions,[]);assert.equal(removed[0].userReaction,undefined);assert.equal(removed[0].bookmarkedByPeter,false);
});
test('interaction notification retains the actual timeline id and remains separate from the message',()=>{
  const rows=projectEvents([], [event(1,'user',{message_id:'v',text:'[voice message]',media:{id:'voice1',kind:'voice'}}),event(2,'interaction_activity',{message_id:'v',text:'Ghost replayed your voice'}),event(3,'interaction_activity',{message_id:'v',text:'Ghost saved your voice'})]);
  assert.deepEqual(rows.map(r=>[r.id,r.sender,r.timelineId]),[['v','user',1],['event-2','system',2],['event-3','system',3]]);assert.equal(rows[0].content,'[voice message]');assert.equal(rows[0].media.id,'voice1');
});

test('retired sources leave readable notices without a dead link', () => {
  const notice = event(2, 'interaction_activity', {message_id: 'm', text: 'Saved'});
  const initial = projectEvents([], [notice]);
  assert.equal(initial[0].interactionTarget, 'm');
  for (const kind of ['message_removed', 'message_recalled']) {
    const [row] = projectEvents(initial, [event(3, kind, {message_id: 'm'})]);
    assert.equal(row.interactionTarget, undefined);
    assert.equal(row.content, 'Saved');
  }
});
