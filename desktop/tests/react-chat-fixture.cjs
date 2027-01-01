'use strict';
// Local deterministic bridge. Every write stays in memory; no backend, credentials or real files.
const {contextBridge}=require('electron');
const now=()=>new Date().toISOString();
const png='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO9N4ioAAAAASUVORK5CYII=';
const silence=new Uint8Array(44+16000), header=new DataView(silence.buffer);
for(const [offset,value] of [[0,'RIFF'],[8,'WAVEfmt '],[36,'data']])silence.set(new TextEncoder().encode(value),offset);
for(const [offset,value] of [[4,silence.length-8],[16,16],[24,8000],[28,16000],[40,16000]])header.setUint32(offset,value,true);
for(const [offset,value] of [[20,1],[22,1],[32,2],[34,16]])header.setUint16(offset,value,true);
const voiceUrl=URL.createObjectURL(new Blob([silence],{type:'audio/wav'}));
let petAction, avatarChanged;
const fixtureRole=new URLSearchParams(location.search).get('role')==='peter'?'peter':'ghost';
contextBridge.exposeInMainWorld('fixtureAvatar', enabled=>avatarChanged?.(enabled?png:null));
contextBridge.exposeInMainWorld('fixturePetAction', action=>{petAction={action,at:Date.now()/1000}});
const calls=[], events=[], media=new Map();let busy=false, activeModel='fixture', failVoiceSend=false;
const models=[{id:'fixture',model:'fixture',label:'Fixture',endpoint:'first',endpoint_name:'First relay'},
  {id:'other-fixture',model:'other-fixture',label:'Other fixture',endpoint:'second',endpoint_name:'Second relay'}];
const modelView=()=>({use:{peter:activeModel},endpoints:[{id:'first',name:'First relay'},{id:'second',name:'Second relay'}],models});
const packs=[{id:"fixture",name:"Fixture",stickers:[{id:"first",name:"FirstSticker",file:"first.png"},{id:"second",name:"SecondSticker",file:"second.png"}]}], history={};let stickerSequence=0, interrupted=false;
const saveHistory=pack=>pack.stickers.forEach(sticker=>{history[`[表情包：${pack.name}/${sticker.name}]`]=sticker.file});
function event(kind,fields){const result={id:events.length+1,kind,time:now(),text:'',...fields};events.push(result);return result}
for(let i=0;i<3;i++)event('user',{message_id:'photo-'+i,request_id:'photo-group_'+i,text:i===2?'Group caption':'[图片]',media:{id:'image-'+i,kind:'image',filename:'image-'+i+'.png',name:'Fixture '+i}});
event('assistant',{message_id:'album',text:'Album',media:{id:'album-0',kind:'image',filename:'album-0.png',album:[{id:'album-1',kind:'image',filename:'album-1.png'}]}});
event('assistant',{message_id:'single-photo',text:'Single caption',media:{id:'single-image',kind:'image',filename:'single.png'}});
const transfer={type:'transfer',status:'pending',amount:'2.70',note:'fixture'};event('assistant',{message_id:'transfer',virtual_card:transfer,time:new Date(2025,0,15,12).toISOString()});
event('assistant',{message_id:'voice',text:'[voice message]',media:{id:'voice',kind:'voice',filename:'voice.wav',duration:1,transcript:'fixture transcript'}});
const oldRows=[{id:'archive-heart',sender:'assistant',time:now(),text:'Fictional archived note',has_heart:true,favorite:true},{id:'archive-whisper',sender:'assistant',time:now(),text:'[悄悄话]'+JSON.stringify({secret:'Fictional secret',hint:'Hint'}),favorite:true},{id:'archive-voice',sender:'assistant',time:now(),text:'[voice message]',favorite:true,media:{id:'v',kind:'voice',filename:'voice.wav',duration:1}}];
oldRows.push({id:'archive-file',sender:'assistant',time:now(),text:'Fictional file note',favorite:true,attachments:[{id:'a'.repeat(32),filename:'unique_saved_attachment.html',name:'Unique Attachment',view:'html',mime:'text/html',size:10}]});
const relationship={user:{blocked:false,remark:'',signature:'',pat_text:'揉了揉{name}的脑袋'},character:{blocked:false,remark:'',signature:'',pat_text:'拍了拍{name}的肩膀'}};
contextBridge.exposeInMainWorld('fixturePat',()=>event('interaction_activity',{pat_actor:'character',pat_body:'揉了揉Mira的脑袋',text:'Ghost 揉了揉Mira的脑袋'}));
contextBridge.exposeInMainWorld('fixtureRejected',()=>{event('user',{message_id:'rejected-u',text:'Fictional rejected user',delivery_rejected:'blocked'});event('assistant',{message_id:'rejected-c',text:'Fictional rejected character',delivery_rejected:'blocked'})});
event('assistant',{message_id:'voice-failed',text:'[voice message]',media:{id:'voice-failed',kind:'voice',filename:'voice.wav',duration:1,transcription_error:'fixture initial error'}});
contextBridge.exposeInMainWorld('fixtureLongBubble',()=>{
  event('assistant',{message_id:'wrap-code',text:'```python\nself.assertEqual(signal()[0], 409) # daily wake limit reached '+ 'long_identifier_'.repeat(20)+'\n    indented_line()\n```'});
  event('assistant',{message_id:'wrap-inline',text:'`'+ 'inline_identifier_'.repeat(20)+'`'});
  event('user',{message_id:'wrap-plain',text:'https://example.invalid/'+ 'verylongpath'.repeat(25)});
});
contextBridge.exposeInMainWorld('fixtureCalls',()=>calls);
contextBridge.exposeInMainWorld('fixtureFailVoiceSend',()=>{failVoiceSend=true});
contextBridge.exposeInMainWorld('fixtureChatActions',()=>{
  event('user',{message_id:'action-u',request_id:'client-action-req',text:'Fictional question'});
  for (let i=0;i<12;i++) event('trace',{trace:'tool',request_id:'model-action-req',text:'Fixture tool receipt '+i});
  event('interaction_activity',{message_id:'action-u',optional_interaction:true,text:'Fixture optional interaction'});
  event('assistant',{message_id:'action-a',request_id:'model-action-req',input_message_ids:['action-u'],reply_to:'action-u',quote_text:'Fictional question',text:'Fictional **reply**',favorite:true,character_favorite:true,reactions:{user:'❤️',character:'❤️'}});
});
function latestReceipt(kind) {
  const latest = events.findLast(e => e.kind === 'user');
  if (latest) event(kind, {message_id: latest.message_id});
}
let pending=null;
contextBridge.exposeInMainWorld('fixtureLiveApproval',text=>{
  pending=event('approval',{text}).id;
  return pending;
});
const pendingApprovals=[];
contextBridge.exposeInMainWorld('fixturePendingApproval',()=>{
  const base={status:'pending',kind:'action',created_at:now(),expires_at:new Date(Date.now()+600000).toISOString()};
  pendingApprovals.push({...base,id:'inline-action',prompt:'Fixture inline authorization'},
    {...base,id:'inline-deny',prompt:'Fixture authorization to deny'},
    {...base,id:'orphan-action',prompt:'Fixture older authorization'},
    {...base,id:'screen-action',prompt:'Fixture phone screen',target:{screen_share:true}});
  event('system',{message_id:'approval:inline-action:request',text:'Fixture inline authorization request'});
  event('system',{message_id:'approval:inline-deny:request',text:'Fixture authorization to deny'});
  event('assistant',{message_id:'approval-after',text:'Fixture later message',history:true});
});
contextBridge.exposeInMainWorld('fixtureProcessing', active => {
  busy = active;
  if (active) latestReceipt('message_processing');
});
contextBridge.exposeInMainWorld('fixtureRead', () => latestReceipt('message_read'));
contextBridge.exposeInMainWorld('veilDesktop',{
  request:async(url,body)=>{
    const path=new URL(url,'https://fixture.invalid').pathname;
    if(body!==undefined)calls.push({path,body});
    let data={ok:true};
    if(path==='/api/approve')pending=null;
    else if(path==='/api/events')data={pending,events:events.filter(e=>e.id>Number(new URL(url,'https://fixture.invalid').searchParams.get('after'))),ready:true,busy,started_at:1,pet_action:petAction,role_id:fixtureRole,character_name:'Ghost',name:'Ghost',user_name:'Mira',models:modelView()};
    else if(path==='/api/chat/search'){const q=new URL(url,'https://fixture.invalid').searchParams;data={items:q.has('id')?oldRows.filter(row=>row.id===q.get('id')):oldRows.filter(row=>row.favorite),more:false};}
    else if(path==='/api/models/use'){activeModel=body.model;data={models:modelView()};}
    else if(path==='/api/pending-approvals') {
      if(body){const row=pendingApprovals.find(item=>item.id===body.id); if(row){row.status=body.decision;event('system',{message_id:'approval:'+row.id+':decision',text:body.decision==='approved'?'Fixture approved, action not performed':'Fixture denied'})}}
      data={items:pendingApprovals};
    }
    else if(path==='/api/request-snapshot')data={request_id:'fixture-request',failure:'fixture request failed',steps:[
      {model:'fixture',sent:true,complete:true,estimated_tokens:12,tools:[{name:'fixture_tool',instruction_id:'tool.fixture',source:'fixture source',description:'fixture description',parameters:{type:'object'}}],blocks:[{role:'user',text:'fixture input',source:'fixture history'}]},
      {model:'fixture',sent:false,complete:false,truncated_blocks:1,redacted:2,tools_complete:false,blocks:[{role:'tool',text:'fixture partial result',truncated:true,original_chars:100}]}
    ]};
      else if(path==='/api/stickers'||path==='/api/stickers/upload'){
      if(body){const action=body.action;
        if(action==='add_pack'){const pack={id:'pack-'+(++stickerSequence),name:body.name,stickers:[]};packs.push(pack);data.pack={id:pack.id};}
        if(action==='rename_pack'){const pack=packs.find(p=>p.id===body.id);saveHistory(pack);pack.name=body.name;}
        if(action==='delete_pack'){const i=packs.findIndex(p=>p.id===body.id);saveHistory(packs[i]);packs.splice(i,1);}
        if(action==='rename'||action==='delete'){const pack=packs.find(p=>p.stickers.some(s=>s.id===body.id));const sticker=pack.stickers.find(s=>s.id===body.id);if(body.name==='Rejected')return {ok:false,status:400,data:{error:'fixture rename rejected'}};saveHistory(pack);if(action==='rename')sticker.name=body.name;else pack.stickers=pack.stickers.filter(s=>s.id!==body.id);}
        if(action==='parse'){data.rows=body.text.split('\n').filter(l=>l.includes('：')).map(l=>{const [name,url]=l.split('：');return {name,url}});data.skipped=body.text.split('\n').filter(l=>!l.includes('：'));}
        if(action==='add_links'){const pack=packs.find(p=>p.id===body.pack);const failed=body.rows.filter(r=>r.name==='Retry'&&!pack.stickers.some(s=>s.name==='Link0'));if(body.rows.some(r=>r.name==='Link10')&&!interrupted){interrupted=true;return {ok:false,status:503,data:{error:'fixture batch interrupted'}};}for(const r of body.rows.filter(r=>!failed.includes(r)))pack.stickers.push({id:'link-'+(++stickerSequence),name:r.name,file:'link.png'});data.added=body.rows.length-failed.length;data.failed=failed;}
        if(path==='/api/stickers/upload'){const pack=packs.find(p=>p.id===body.pack);pack.stickers.push({id:'upload-'+(++stickerSequence),name:body.name,file:'uploaded.png'});}
      }data={...data,packs,history};
    }
    else if(path==='/api/chat/together')data={days:1,streak:0,today:'2026-12-24',activity:{}};
    else if(path==='/api/media'||path==='/api/voice') {const id='fixture-media-'+(media.size+1),kind=path==='/api/voice'?'voice':'image'; const item={id,kind,name:body.name,filename:id+(kind==='voice'?'.wav':'.png'),duration:body.duration,mime:body.mime};media.set(id,item);data={media:item};}
    else if(path==='/api/voice/retry'){const m={id:body.media_id,kind:'voice',filename:'voice.wav',duration:1,transcript:'fixture retried transcript',transcription_pending:false,transcription_error:''};event('voice_status',{media:m});data={media:m,transcript:m.transcript};}
    else if(path==='/api/send'){if(failVoiceSend&&body.media){failVoiceSend=false;return {ok:false,status:500,data:{error:'media_storage',message:'fixture send failed'}}}event('user',{message_id:body.request_id,request_id:body.request_id,text:body.text,media:body.media&&media.get(body.media.id)});}
    else if(path==='/api/message/action'&&body?.action==='relationship_state')data={relationship};
    else if(path==='/api/message/action'&&body?.action==='pat'){event('interaction_activity',{pat_actor:'user',pat_body:'拍了拍Ghost的肩膀',text:'Mira 拍了拍Ghost的肩膀'});data={relationship};}
    else if(path==='/api/message/action'&&body?.action==='heart')data={ok:true,note:'Fictional private feeling'};
    else if(path==='/api/message/action'&&body?.action==='edit'){const row=oldRows.find(r=>r.id===body.message_id);if(row)row.text=body.content;event('message_updated',{message_id:body.message_id,text:body.content,edited:true});}
    else if(path==='/api/message/action'&&body?.action==='react'){const row=oldRows.find(r=>r.id===body.message_id);if(row)row.reactions={user:body.emoji};event('message_updated',{message_id:body.message_id,reactions:{user:body.emoji}});}
    else if(path==='/api/message/action'&&body?.action==='favorite'){const row=oldRows.find(r=>r.id===body.message_id);if(row)row.favorite=body.favorite;event('message_updated',{message_id:body.message_id,favorite:body.favorite});}
    else if(path==='/api/message/action'&&body?.action==='delete'){if(body.media_id)event('message_removed',{media_id:body.media_id});else for(const id of body.message_ids||[body.message_id])event('message_removed',{message_id:id});}
    else if(path==='/api/message/action'&&body?.action==='card_decline')event('message_updated',{message_id:body.message_id,virtual_card:{...transfer,status:'returned'}});
    else if(path==='/api/message/action'&&body?.action==='recall')event('message_recalled',{message_id:body.message_id});
    return {ok:true,status:200,data};
  },openInstruction:async id=>{calls.push({path:'open-instruction',body:{id}});return true;},mediaUrl:async name=>name.endsWith('.wav')?voiceUrl:png,stickerUrl:async()=>png,getAvatar:async()=>null,onAvatarChanged:fn=>{avatarChanged=fn;return()=>{avatarChanged=undefined}},windowControl:async()=>false,onWindowMaximized:()=>()=>{},
});
