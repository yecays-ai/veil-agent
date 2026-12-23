// Desktop IPC sends authenticated requests through the existing local Agent.
const $=id=>document.getElementById(id), col=$('col'), log=$('log'), box=$('box'), sendBtn=$('send');
const imageFile=$('image-file'),imageButton=$('image-button'),imagePreview=$('image-preview'),composer=$('composer');
const voiceHold=$('voice-hold');
let after=0, busy=true, transcribingVoice=false, stopping=false, stopped=false, typing=null, sending=false;
let revealQueue=[], revealTimer=null, roundStartedAt=0, roundHasReply=false, previousMessage=null;
let pendingApproval=null,activityEnabled=false,exiting=false;
let pollFailures=0,serverStartedAt=0;
const displayedErrorRequests=new Set();
const displayedEventIds=new Set();
// Ticket P3-3: browse by memory lifecycle, not by legacy tags/domains.
let pendingQuote=null;
let activityFilter='all',toolActivity=[],autonomyActivity=[],glanceActivity=[],detachedViews=new Set();
const activityRowNodes=new Map();
const pageQuery=new URLSearchParams(location.search),detachedView=pageQuery.get('detached')==='1'?pageQuery.get('view'):null;
const canLoadChatMedia=!detachedView||detachedView==='chat';
const newMessageId=()=>crypto.randomUUID?.()||Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join('');
let selectedImages=[];
const MAX_IMAGES=6;
let imageUploading=false,choosingImage=false,pickerOpen=false,composerFollowingBottom=true;
let voiceRecorder=null,voiceStream=null,voiceChunks=[],voiceStarted=0,voiceTimer=null,voiceCancelled=false,voiceSending=false,voicePermissionPending=false;
const unsentVoiceBlobs=new Map();
let imageChoice=0;
const draftRequests=new Map();
const IMAGE_TYPES=new Set(['image/png','image/jpeg','image/gif','image/webp']);
const GROUP_GAP=15*60*1000;
const TOAST_LIMIT=3,TOAST_REPEAT_MS=30000;
function notify(text,kind='notice',eventId){
  const box=$('toasts'),now=Date.now(),last=box.lastElementChild;
  // 连续同类提示仍聚合，但把次数显示出来；不同来源/事件不会被静默吞掉。
  if(last&&last.dataset.text===text&&last.dataset.kind===kind&&now-Number(last.dataset.at||0)<TOAST_REPEAT_MS){
    if(eventId)last.dataset.pushEvent=eventId;
    last.dataset.count=String(Number(last.dataset.count||1)+1);last.dataset.at=String(now);
    last.textContent=last.dataset.base+'（×'+last.dataset.count+'）';expireToast(last,text);return;
  }
  const node=document.createElement('div');node.className=kind==='error'?'toast error':'toast';
  if(eventId)node.dataset.pushEvent=eventId;
  node.dataset.text=text;node.dataset.kind=kind;node.dataset.at=String(now);node.dataset.base=text;node.dataset.count='1';node.textContent=text;
  while(box.children.length>=TOAST_LIMIT)box.firstElementChild.remove();
  box.appendChild(node);
  expireToast(node,text);
}
function expireToast(node,text){
  clearTimeout(node.expiryTimer);
  node.expiryTimer=setTimeout(()=>node.remove(),Math.min(15000,Math.max(2000,text.length*80)));
}
function resizeBox(){box.style.height='auto';box.style.height=Math.min(box.scrollHeight,200)+'px'}
function scrollIfFollowing(action){
  const stick=log.scrollHeight-log.scrollTop-log.clientHeight<80;
  const result=action();if(stick)log.scrollTop=log.scrollHeight;return result;
}
const pendingTextBubbles=new Map();
function timelineEnd(){return pendingTextBubbles.values().next().value||typing}
function takePendingText(id){
  const node=pendingTextBubbles.get(id);
  pendingTextBubbles.delete(id);
  node?.releasePhotoPreview?.();
  if(node)delete node.releasePhotoPreview;
  return node;
}
function showEvent(e,motion=false){
  if(e.kind!=='error'&&e.id)displayedEventIds.add(e.id);
  if(e.kind==='message_read'||e.kind==='message_processing'){
    const owner=findMessageBubble(e.message_id);
    if(owner?.classList.contains('user')){
      if(e.kind==='message_read')owner.dataset.readAt=e.time||'true';
      else owner.dataset.processing='true';
      setBusy(busy);
    }
    return;
  }
  if(e.kind==='message_removed'){
    const pending=takePendingText(e.message_id);
    if(pending){pending.remove();refreshPhotoStack(pending.dataset.photoGroup)}
    removeMessageBubble(e.message_id);refreshMessageQuotes(e.message_id,null);
    return;
  }
  if(e.kind==='message_recalled'){
    const node=findMessageBubble(e.message_id);
    if(node){
      discardBubbleTranslation(node);
      closeMessageActions();
      moveAssistantHeadToNext(node);
      node.classList.remove('has-heart');
      node.classList.add('recalled');
      node.replaceChildren();
      node.textContent='已撤回这条消息';
      node.dataset.messageText='[Message recalled]';
      node.removeAttribute('data-media-id');
      detachPhotoBubble(node);
      scrollIfFollowing(syncMessageReceipt)
    }
    refreshMessageQuotes(e.message_id,null);
    return;
  }
  if(e.kind==='interaction_activity'||e.kind==='interaction_notice'){scrollIfFollowing(()=>col.insertBefore(window.veilInteractions.activityLine(e),timelineEnd()));return}
  if(e.kind==='message_updated'){
    if(typeof e.has_heart==='boolean'){
      const bubble=findMessageBubble(e.message_id);
      if(bubble?.matches('.assistant:not(.recalled)'))bubble.classList.toggle('has-heart',e.has_heart);
    }
    window.veilInteractions?.applyMessageUpdate(e,{findMessageBubble,stickerBubble:drawSticker,render,updateFavoriteBadge,drawMessageQuote,queueBubbleTranslation,refreshMessageQuotes,renderVirtualCard});
    return;
  }
  if(e.kind==='voice_status'&&e.media?.id){
    let node=findVoiceBubble(e.media.id);
    if(e.request_id&&!node)node=scrollIfFollowing(()=>add('user','[voice message]',e,true));
    else if(node)updateVoiceMessage(node.querySelector('.msg-voice'),e.media);
    if(node){
      if(e.request_id&&!node.dataset.messageId){node.dataset.requestId=e.request_id;pendingTextBubbles.set(e.request_id,node)}
      else if(!e.media.transcription_pending&&(e.media.delivery_error||e.media.transcription_error))takePendingText(node.dataset.requestId);
    }
    return;
  }
  if(e.kind==='reset'){
    resetChatTimeline();
    scrollIfFollowing(()=>add('notice',e.text,e));
    return;
  }
  if(e.kind==='user'&&e.media?.kind==='voice'){
    const draft=findVoiceBubble(e.media.id);
    if(draft&&draft!==pendingTextBubbles.get(e.request_id||e.message_id))discardVoiceDraft(draft);
  }
  if(e.kind==='trace'){scrollIfFollowing(()=>addTrace(e));return}
  if(e.kind==='notice'&&typeof e.life_id==='string'){
    scrollIfFollowing(()=>{const line=add('notice',e.text,e);if(!line)return;line.classList.add('life-notice');
      if(e.calendar_undo_id){const open=document.createElement('button');open.textContent='打开';open.onclick=()=>openLifeRecord(e.life_id);
        const undo=document.createElement('button');
        undo.textContent='撤销';
        undo.onclick=async()=>{
          undo.disabled=true;
          try{
            const r=await api('/api/life',{undo_auto:e.calendar_undo_id});
            const d=await r.json();
            if(!r.ok)throw Error(d.error||'撤销失败');
            undo.textContent='已撤销';
            await loadLife()
          }catch(err){
            undo.disabled=false;
            notify(err.message,'error')
          }
        };
        line.append(open,undo);
        if(e.calendar_can_remind){
          const choice=document.createElement('select');
          for(const [minutes,label] of [[0,'准点'],[15,'提前 15 分钟'],[30,'提前 30 分钟']]){
            const option=document.createElement('option');
            option.value=String(minutes);
            option.textContent=label;
            choice.append(option)
          }
          const remind=document.createElement('button');
          remind.textContent='提醒我';
          remind.onclick=async()=>{
            remind.disabled=true;
            try{
              const r=await api('/api/life',{id:e.life_id,remind:true,remind_before:Number(choice.value)});
              const d=await r.json();
              if(!r.ok)throw Error(d.error||'设置失败');
              remind.textContent='已提醒 · 改';
              remind.disabled=false;
              await loadLife()
            }catch(err){
              remind.disabled=false;
              notify(err.message,'error')
            }
          };
          line.append(choice,remind)
        }
      }
      else{
        line.setAttribute('role','button');
        line.tabIndex=0;
        line.title='打开这条记录';
        line.onclick=()=>openLifeRecord(e.life_id);
        line.onkeydown=event=>{
          if(event.key==='Enter'||event.key===' '){
            event.preventDefault();
            openLifeRecord(e.life_id)
          }
        }
      }
    });
    return;
  }
  const pending=e.kind==='user'&&takePendingText(e.request_id||e.message_id);
  const paint=()=>scrollIfFollowing(()=>add(e.kind,e.text,e,pending,!pending&&motion&&(e.kind==='user'||e.kind==='assistant')));
  if(pending)paint();
  else renderBubbleWithMotion(e,paint,motion);
  if(e.kind==='approval'&&e.id!==pendingApproval)finishApproval(e.id);
  else if(e.kind==='approval')window.veilApprovalsNotify?.focusRequested();
}
function pendingCard(id=pendingApproval){
  return id==null?null:col.querySelector(`.approval:not(.done)[data-id="${id}"]`);
}
function finishApproval(id){
  const card=pendingCard(id);
  if(card){card.classList.add('done');card.querySelector('.status').textContent='审批已结束'}
}
function applyRevealedEvent(e){
  if(e.kind==='user'){roundStartedAt=Date.parse(e.time)||Date.now();roundHasReply=false}
  const firstReply=e.kind==='assistant'&&!roundHasReply;if(e.kind==='assistant')roundHasReply=true;
  try{showEvent(e,firstReply?'first-reply':true)}catch(err){
    console.error('event render failed',e&&e.id,err);
    try{add('error','有一条消息显示不了（编号 '+(e&&e.id)+'），其余消息照常')}catch(_){}
  }
}
function flushRevealQueue(){
  if(revealTimer!==null){clearTimeout(revealTimer);revealTimer=null}
  while(revealQueue.length)applyRevealedEvent(revealQueue.shift());
}
function receiveEvent(e,initial){
  if(e.id&&displayedEventIds.has(e.id))return;
  if(e.kind==='error'&&e.request_id&&displayedErrorRequests.has(e.request_id))return;
  if(e.kind==='voice_status'){if(e.request_id)flushRevealQueue();showEvent(e);return}
  if(e.kind==='message_read'||e.kind==='message_processing'||
     (e.kind==='message_updated'&&e.edited&&findMessageBubble(e.message_id))){showEvent(e);return}
  if(initial||e.history){
    if(e.kind==='user'){roundStartedAt=Date.parse(e.time)||Date.now();roundHasReply=false}
    if(e.kind==='assistant')roundHasReply=true;
    showEvent(e);
  }else if(e.kind==='user'){
    flushRevealQueue();
    roundStartedAt=Date.parse(e.time)||Date.now();roundHasReply=false;
    showEvent(e,true);
    setBusy(busy);
  }else{prefetchLiveBubble(e);revealQueue.push(e);revealNext()}
}
function add(kind,text,event={},pending=null,liveMessage=false){
  const {id,time,media,message_id:messageId,request_id:requestId,favorite,attachments,
    virtual_card:virtualCard,virtual_card_event:virtualCardEvent}=event;
  if(kind==='error'){
    // 只按事件身份去重：同一请求/同一事件重复送达只显示一次；不同请求相同文案都必须显示。
    if(requestId&&displayedErrorRequests.has(requestId))return;
    if(id&&displayedEventIds.has(id))return;
    if(requestId)displayedErrorRequests.add(requestId);
    if(id)displayedEventIds.add(id);
  }
  const preview=pending===true;
  const d=preview||!pending?document.createElement('div'):pending;
  if(window.veilMobile&&id&&!preview&&kind!=='user')d.dataset.pushEvent=id;
  const end=preview||liveMessage?typing:timelineEnd();
  if(kind==='user'||kind==='assistant'){
    const stamp=Date.parse(time)||Date.now();
    const photoGroup=kind==='user'&&media?.id&&(!media.kind||media.kind==='image')&&photoRequestGroup(messageId||requestId);
    if(!preview&&(!photoGroup||!photoBubbles(photoGroup).some(node=>node!==d&&node.dataset.messageId))&&(!previousMessage||stamp-previousMessage.time>=GROUP_GAP)){
      const label=document.createElement('div');label.className='timestamp';
      label.textContent=new Date(stamp).toLocaleString();
      col.insertBefore(label,d.parentNode===col?d:end);
    }
    const grouped=previousMessage&&previousMessage.kind===kind&&Math.abs(stamp-previousMessage.time)<GROUP_GAP;
    d.className='msg '+kind+(grouped?' grouped':'');
    if(!preview&&kind==='assistant'&&messageId&&event?.has_heart===true&&!event.recalled)d.classList.add('has-heart');
    d.dataset.messageText=text;
    d.dataset.time=time||'';
    if(!preview&&time&&Number.isFinite(Date.parse(time))){
      d.dataset.clock=new Date(time).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit',hour12:false});
      if(!window.veilMobile)d.title=new Date(time).toLocaleString();
    }
    d.dataset.favorite=String(favorite===true);
    if(messageId){
      d.dataset.messageId=messageId;
      d.tabIndex=-1;
      if(window.veilMobile)window.veilMobile.bindMessageActions(d,event=>{
        if(!multiSelect)showMessageActions(event,d)
      });else d.addEventListener('contextmenu',event=>showMessageActions(event,d))
    }
    if(requestId)d.dataset.requestId=requestId;
    if(media?.filename)d.dataset.mediaFilename=media.filename;
    if(media&&media.kind==='voice'){
      d.dataset.mediaId=media.id;
      const player=d.querySelector('.msg-voice');
      if(player&&kind==='user')updateVoiceMessage(player,media);
      else d.appendChild(createVoiceBubble(kind,text,media));
    }else if(media&&media.id&&media.mime?.startsWith('audio/')){
      d.appendChild(createVoiceBubble(kind,text,media));
    }else if(media?.kind==='video'){
      d.innerHTML=text==='[视频]'?'':render(text);
      const vid=document.createElement('video');vid.controls=true;vid.playsInline=true;vid.preload='metadata';
      vid.style.cssText='max-width:280px;max-height:240px;border-radius:10px;display:block;margin-top:4px';
      if(media.localUrl)vid.src=media.localUrl;
      else if(canLoadChatMedia&&media.filename)window.veilDesktop.mediaUrl(media.filename).then(url=>{vid.src=url}).catch(()=>{});
      d.appendChild(vid);
    }else if(media?.kind==='file'){
      d.innerHTML=text==='[PDF]'?'':render(text);
      const link=document.createElement('a');link.textContent='📄 '+(media.name||'document.pdf');link.download=media.name||'document.pdf';
      if(media.localUrl)link.href=media.localUrl;
      else if(canLoadChatMedia&&media.filename)window.veilDesktop.mediaUrl(media.filename).then(url=>{link.href=url}).catch(()=>{});
      d.appendChild(link);
    }else if(media&&media.id){
      renderChatAlbum(d,media,text,photoGroup);
    }else if(virtualCard)renderVirtualCard(d,virtualCard);
    else if(virtualCardEvent)renderVirtualCard(d,virtualCardEvent,true);
    else if(!pending||preview||d.dataset.previewText!==text){if(!drawSticker(d,text))d.innerHTML=render(text);}
    if(preview)d.dataset.previewText=text;else delete d.dataset.previewText;
    for(const attachment of Array.isArray(attachments)?attachments:[]){const card=createAttachmentCard(attachment);if(card)d.appendChild(card)}
    if(event?.recalled){d.classList.add('recalled');d.textContent='已撤回这条消息'}
    else if(event?.reply_to)setMessageQuote(d,event.reply_to,event.quote_text);
    updateFavoriteBadge(d,d.dataset.favorite==='true');if(event?.character_favorite)window.veilInteractions?.updateCharacterFavorite(d,true);if(event?.reactions)window.veilInteractions?.renderReactions(d,event.reactions);
    d.classList.toggle('is-selected',selectedMessageIds.has(messageId));
    if(!preview)previousMessage={kind,time:stamp};
    if(kind==='assistant'&&!media&&!virtualCard&&!virtualCardEvent)queueBubbleTranslation(d,text);
  }
  else if(kind==='approval'){
    d.className='approval';d.dataset.id=id;
    const p=document.createElement('p');p.textContent=text;d.appendChild(p);
    const status=document.createElement('div');status.className='status';status.setAttribute('aria-live','polite');d.appendChild(status);
    for(const [label,ans,cls,iconName] of [['同意','y','yes','check'],['拒绝','n','','x']]){
      const b=document.createElement('button');b.type='button';b.dataset.answer=ans;b.innerHTML=window.veilIcon(iconName,14)+' '+label;b.className=cls;d.appendChild(b);
    }
  } else if(kind==='error'){d.className='error';d.textContent=text}
  else{window.veilApprovalsNotify.renderTimeline(d,kind,text,time)}
  if(kind==='assistant'){
    if(!d.classList.contains('grouped')){
      const head=document.createElement('div');head.className='msg-assistant-head';
      const avatarBtn=document.createElement('button');avatarBtn.type='button';avatarBtn.className='msg-avatar-trigger';avatarBtn.title=('点击自定义 '+characterName()+' 头像');
      const avatarImg=document.createElement('img');avatarImg.className='peter-avatar';
      avatarImg.src=$('avatar-change')?.querySelector('img.peter-avatar')?.getAttribute('src')||'assets/pep.png';
      avatarImg.alt=(characterName());
      avatarBtn.appendChild(avatarImg);
      head.append(avatarBtn);
      d.prepend(head);
    }
  }
  // Confirm optimistic bubbles in place even when the server emits later text first.
  if(d.parentNode!==col)col.insertBefore(d,end);
  if(d.dataset.photoGroup)refreshPhotoStack(d.dataset.photoGroup);
  if(kind==='user')syncMessageReceipt();else if(kind==='assistant')observeReadBubble(d,preview);
  return d;
}
function traceBlock(requestId){
  // Approval cards and notices may sit between two steps of one reply; stop at a real chat bubble.
  for(let node=col.lastElementChild;node;node=node.previousElementSibling){
    if(node.classList.contains('think-block'))return (node.dataset.requestId||'')===(requestId||'')?node:null;
    if(node!==typing&&node.classList.contains('msg'))return null;
  }
  return null;
}
function traceTitle(block){
  const thought=Number(block.dataset.thoughts)>0,tools=Number(block.dataset.tools)||0,sec=Math.round(Number(block.dataset.elapsed)||0);
  if(thought)return '思考了 '+Math.max(1,sec)+' 秒';
  return tools?'用了 '+tools+' 个工具':'思考中';
}
function addTrace(e){
  let block=traceBlock(e.request_id);
  if(!block){
    block=document.createElement('details');block.className='think-block';block.dataset.requestId=e.request_id||'';
    block.dataset.tools='0';block.dataset.thoughts='0';block.dataset.elapsed='0';
    const summary=document.createElement('summary');const body=document.createElement('div');body.className='think-body';
    block.append(summary,body);
    col.insertBefore(block,timelineEnd());
  }
  const item=document.createElement('div');
  const isThought=e.trace==='thought';
  item.className='think-item '+(isThought?'think-thought':'think-tool');
  item.textContent=isThought?e.text:String(e.text).replace(/^🔧\s*/,'');
  block.querySelector('.think-body').append(item);
  const key=isThought?'thoughts':'tools';block.dataset[key]=String(Number(block.dataset[key])+1);
  if(Number.isFinite(e.elapsed))block.dataset.elapsed=String(Math.max(Number(block.dataset.elapsed)||0,e.elapsed));
  block.querySelector('summary').textContent=traceTitle(block);
}
$('quote-cancel').onclick=clearQuote;

async function api(path,body,timeoutMs=30000){
  const result=await window.veilDesktop.request(path,body,timeoutMs);
  return {ok:result.ok,status:result.status,json:async()=>result.data};
}
bindLife();
bindWallet();
async function approve(card,status,answer,id){
  if(card.dataset.sending==='true'||card.classList.contains('done'))return;
  card.dataset.sending='true';
  card.querySelectorAll('button').forEach(button=>button.disabled=true);
  status.textContent='正在提交…';
  try{
    const r=await api('/api/approve',{answer,id});
    if(!r.ok){
      if(r.status===409){card.classList.add('done');status.textContent='审批已失效，未执行'}
      else throw new Error(r.status);
      return;
    }
    card.classList.add('done');
    status.textContent=answer==='y'?'服务器已收到同意。':'服务器已收到拒绝。';
  }catch(e){
    card.querySelectorAll('button').forEach(button=>button.disabled=false);
    status.textContent='没收到确认，请核对后重试';
  }finally{card.dataset.sending='false'}
}
const approvalList=window.veilApprovalsNotify.createLoader({api,notify,onChange:syncDesktopRail});
function resetChatTimeline(keepUnsent=false){
  clearTimeout(revealTimer);revealTimer=null;revealQueue=[];
  closeMessageActions();multiSelect=false;selectedMessageIds.clear();updateSelectionBar();clearBubbleTranslations();
  const drafts=[...col.querySelectorAll('.msg[data-media-id]:not([data-message-id])')].filter(node=>node.querySelector('.msg-voice'));
  if(!keepUnsent)for(const draft of drafts)draft.releaseVoicePreview?.();
  const unsent=keepUnsent?drafts:[];
  for(const [id,node] of pendingTextBubbles){
    if(node.releasePhotoPreview||!keepUnsent)takePendingText(id);
    else unsent.push(node);
  }
  col.replaceChildren(...unsent);typing=null;previousMessage=null;roundStartedAt=0;roundHasReply=false;
  for(const group of new Set(unsent.map(node=>node.dataset.photoGroup)))refreshPhotoStack(group);
}
let polling=false,pollAgain=false,pollTimer,nextDashboard=0;
function dashboardContext(){
  const page=document.body.dataset.currentPage;
  if(page==='context')return 'full';
  return page==='more'&&window.veilMobile&&$('more-view').dataset.phoneSettings==='chat'?'voice':'none';
}
function refreshDashboard(){
  nextDashboard=0;
  if(!document.hidden)void poll();
}
document.addEventListener('visibilitychange',refreshDashboard);
async function poll(){
  clearTimeout(pollTimer);
  if(polling){pollAgain=true;return}
  if(document.hidden&&(detachedView||window.veilMobile))return;
  polling=true;
  const compact=document.hidden||Date.now()<nextDashboard;
  const context=dashboardContext();
  const projection=compact?'&compact=1':context==='full'?'':'&context='+context;
  let pollPhase='fetch';
  try{
    const r=await api('/api/events?after='+after+projection);
    if(!r.ok)throw new Error(r.status);
    const s=await r.json();
    if(serverStartedAt&&s.started_at&&s.started_at!==serverStartedAt){
      after=0;serverStartedAt=s.started_at;displayedEventIds.clear();displayedErrorRequests.clear();
      resetChatTimeline(true);pollAgain=true;return;
    }
    serverStartedAt=s.started_at||serverStartedAt;
    pollPhase='render';
    pollFailures=0;
    $('offline').style.display='none';
    if(detachedView==='mcp'){
      $('ended').style.display=s.stopped?'block':'none';
      if(s.events?.length)after=s.events[s.events.length-1].id;
      return;
    }
    stopping=s.stopping===true&&!s.stopped;stopped=s.stopped===true;
    if(!document.hidden&&(!detachedView||['activity','chat'].includes(detachedView)))void approvalList.load();
    backgroundCount=s.active_background_jobs+s.active_subagents||0;
    $('ended').style.display=stopped?'block':'none';
    $('service-status').textContent=stopped?'服务：已停止':stopping?'服务：正在退出':'服务：运行中';
    $('service-status-detail').textContent='服务运行状态：'+(stopped?'已停止':stopping?'已收到，保存并关闭中':'运行中');
    if(!compact){
      renderDashboard(s);
      if(context===dashboardContext())nextDashboard=Date.now()+5000;
    }
    const stick=log.scrollHeight-log.scrollTop-log.clientHeight<80;
    const initial=after===0;
    if(pendingApproval!==s.pending)finishApproval(pendingApproval);
    pendingApproval=s.pending;
    if(initial)syncComposing(false);
    for(const e of s.events){
      // One event that cannot be drawn must not look like a lost connection or stall the cursor.
      try{receiveEvent(e,initial)}catch(err){
        console.error('event render failed',e&&e.id,err);
        try{add('error','有一条消息显示不了（编号 '+(e&&e.id)+'），其余消息照常')}catch(_){}
      }
      after=e.id;
    }
    if(stopped)for(const [id,node] of pendingTextBubbles)if(node.releasePhotoPreview)showEvent({kind:'message_removed',message_id:id});
    syncDesktopRail();
    transcribingVoice=s.transcribing_voice===true;setBusy(s.busy);
    if(initial&&s.events.length&&stick)log.scrollTop=log.scrollHeight;
  }catch(e){
    if(pollPhase==='render')console.error('event update failed',e);
    else{
      pollFailures++;if(pollFailures===1||pollFailures===3)console.warn('event poll failed',pollFailures,e?.name||'Error',e?.message||String(e));
      if(pollFailures>=3){$('offline').style.display='block';$('service-status').textContent='服务：连接中断';$('service-status-detail').textContent='服务：连接中断';$('activity-toggle').disabled=true;$('exit-service').disabled=true}
    }
  }finally{
    polling=false;
    const delay=pollAgain?0:document.hidden?5000:canLoadChatMedia?600:3000;
    pollAgain=false;
    pollTimer=setTimeout(poll,delay);
  }
}
imageButton.onclick=()=>{pickerOpen=true;syncComposing(true);imageFile.click()};
imageFile.onchange=()=>{chooseImages(imageFile.files||[]);pickerOpen=false;setComposerPanel(null);syncComposing(true)};
['dragenter','dragover'].forEach(type=>composer.addEventListener(type,e=>{e.preventDefault();composer.classList.add('image-drop-active')}));
['dragleave','drop'].forEach(type=>composer.addEventListener(type,e=>{e.preventDefault();if(type==='drop')chooseImages(e.dataTransfer?.files||[]);composer.classList.remove('image-drop-active')}));
if(document.addEventListener)document.addEventListener('paste',e=>{
  const file=[...(e.clipboardData?.items||[])].map(item=>item.kind==='file'?item.getAsFile():null).find(Boolean);
  if(file){e.preventDefault();chooseImages([file])}
});
voiceHold.addEventListener('click',()=>voiceRecorder?stopVoice(false):startVoice());
$('voice-record-cancel').addEventListener('click',()=>stopVoice(true));
window.addEventListener('keydown',e=>{if(e.key==='Escape'&&(voiceRecorder||voicePermissionPending)){e.preventDefault();stopVoice(true)}});
window.addEventListener('pagehide',()=>{if(voiceRecorder||voicePermissionPending){stopVoice(true);stopVoiceTracks()}});
async function send(text,sticker=false){
  const fromBox=!text;
  text=(text||box.value).trim();
  const attached=sticker?[]:selectedImages.slice();
  if((!text&&!attached.length)||stopReplyInFlight||stopping||stopped||(sending&&!sticker)||choosingImage||voiceRecorder||voicePermissionPending||voiceSending)return;
  if(attached.length&&text.startsWith('/')){add('error','图片和命令不能一起发');return}
  const draftText=text,quote=fromBox?pendingQuote:null;
  if(quote)text=`> ${quote.who}：\n`+quote.text.split('\n').map(line=>'> '+line).join('\n')+'\n\n'+text;
  const requestId=!attached.length&&fromBox?(draftRequests.get(text)||newMessageId()):newMessageId();
  if(!attached.length&&fromBox){if(!draftRequests.has(text))draftRequests.set(text,requestId);if(!text.startsWith('/'))rememberBubbleOrigin(requestId)}
  const preview=fromBox&&!attached.length&&!text.startsWith('/');
  const clearDraft=()=>{chatComposer.forgetDraft();box.value='';resizeBox();syncComposing(false);if(quote&&pendingQuote===quote)clearQuote()};
  const restore=()=>{
    if(!preview)return false;
    if(findMessageBubble(requestId)){draftRequests.delete(text);return true}
    const node=takePendingText(requestId);
    if(!node)return false;
    scrollIfFollowing(()=>{node.remove();syncMessageReceipt()});
    box.value=box.value?draftText+'\n'+box.value:draftText;
    if(quote&&!pendingQuote){pendingQuote=quote;$('quote-bar').hidden=false}
    resizeBox();box.dispatchEvent(new Event("input"));
    return false;
  };
  if(!sticker){sending=true;setBusy(busy)}
  try{
    if(preview){
      flushRevealQueue();
      const event={kind:'user',request_id:requestId};
      renderBubbleWithMotion(event,()=>scrollIfFollowing(()=>{
        const node=add('user',text,{time:new Date().toISOString(),request_id:requestId},true);
        pendingTextBubbles.set(requestId,node);
        clearDraft();
        return node;
      }),true);
    }
    if(attached.length){await sendPhotoGroup(attached,text,quote,fromBox);return}
    const r=await api('/api/send',{text,request_id:requestId});
    let result={};try{result=await r.json()}catch(e){}
    if(!r.ok){
      if(restore())return;
      const errMsg=r.status===409&&result.error==='busy'?'正在处理上一条消息，没发送'
        :(result.error==='storage'&&result.message?'消息没存上，输入已保留'+result.message:'请求没成功，输入已保留');
      add('error',errMsg,{request_id:requestId});
      return;
    }
    if(fromBox){
      if(!preview&&box.value.trim()===draftText){
        clearDraft();
      }
      draftRequests.delete(text);
    }
    if(result.duplicate){
      if(preview&&findMessageBubble(requestId))takePendingText(requestId)?.remove();
      add('notice','已提交过，没有重复发送');
    }
  }catch(e){
    if(restore())return;
    if(attached.length)return;
    add('error','结果未确认，输入已保留',{request_id:requestId});
  }
  finally{if(!sticker){sending=false;setBusy(busy)}}
}
$('new-chat').onclick=()=>{
  if(busy||sending||stopping||stopped||revealQueue.length)return;
  if(confirm('开始新对话？旧聊天仍在本机'))send('/new');
};
$('capability-record').onclick=()=>{$('capability-details').open=!$('capability-details').open};
sendBtn.onclick=()=>voiceRecorder?stopVoice(false):sendBtn.dataset.mode==='stop'?stopTurn():send();
box.addEventListener('keydown',e=>{
  if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing&&e.keyCode!==229){e.preventDefault();if(sendBtn.dataset.mode!=='stop')send()}
});
box.addEventListener('input',()=>{
  photoDraftRevision++;
  resizeBox();setBusy(busy);
});
$('request-reply').onclick=requestReply;
document.querySelectorAll('[data-cmd]').forEach(b=>b.onclick=()=>{
  if(b.dataset.cmd==='/cost')window.veilWorkspace.go('chat');
  send(b.dataset.cmd);
});
function bindActivitySwitch(id,path,status,apply){
  const toggle=$(id);
  toggle.onchange=async()=>{
    const enabled=toggle.checked;
    toggle.disabled=true;
    try{
      const r=await api(path,{enabled});
      if(!r.ok)throw new Error(r.status);
      toggle.checked=enabled;apply?.(enabled);
    }catch(e){toggle.checked=!enabled;$(status).textContent='保存失败，检查连接';add('error','保存失败，检查连接')}
    finally{toggle.disabled=stopping||stopped||exiting}
  };
}
bindActivitySwitch('activity-toggle','/api/activity','activity-status',enabled=>{
  activityEnabled=enabled;$('activity-status').textContent=enabled?'已开启':'已暂停';
});
$('header-activity-toggle').onclick=()=>$('activity-toggle').click();
bindActivitySwitch('quiet-toggle','/api/quiet-hours','quiet-status');
bindActivitySwitch('glance-toggle','/api/glance','glance-status',enabled=>{$('glance-status').textContent=enabled?'已开启':'已暂停'});
$('exit-service').onclick=async()=>{
  if(exiting||stopped||!confirm(('确定退出 '+characterName()+' 网页服务吗？')))return;
  exiting=true;$('exit-service').disabled=true;$('activity-toggle').disabled=true;
  $('service-status').textContent='服务：退出中…';
  try{
    const r=await api('/api/exit',{});
    let result={};try{result=await r.json()}catch(e){}
    if(!r.ok||!result.ok)throw new Error(r.status);
    if(result.state==='stopped'){
      stopping=false;stopped=true;
      $('ended').style.display='block';$('service-status').textContent='服务：已停止';
      sendBtn.disabled=true;$('activity-toggle').disabled=true;$('exit-service').disabled=true;
    }else if(result.state==='accepted'||result.state==='stopping'){
      exiting=false;stopping=true;
      $('ended').style.display='none';
      $('service-status').textContent='服务：保存并退出中';
      sendBtn.disabled=true;$('activity-toggle').disabled=true;$('exit-service').disabled=true;
    }else throw new Error('invalid exit response');
  }catch(e){
    exiting=false;
    $('service-status').textContent='服务：退出未确认';
    add('error','没收到退出确认，别重复启动');
  }
};
$('reconnect').onclick=async()=>{
  const button=$('reconnect');button.disabled=true;button.textContent='重连中…';
  try{await window.veilDesktop.reconnect()}finally{button.disabled=false;button.textContent='重新连接'}
};
bindAppearance({$,notify});
let windowsAppsSeq=0,windowsAppsChanges=Promise.resolve();
function changeWindowsApp(change){
  windowsAppsChanges=windowsAppsChanges.then(async()=>{
    ++windowsAppsSeq;
    try{const r=await api('/api/windows-apps',change);const data=await r.json();if(!r.ok)throw new Error(data.error||'没保存成功');++windowsAppsSeq;renderWindowsApps(data)}catch(error){notify(error.message||'没保存成功','error')}
  });
  return windowsAppsChanges;
}
function windowsAppRow(app,text,handler){
  const row=document.createElement('div');row.className='wb-folder';
  const name=document.createElement('span');name.textContent=app.label;row.append(name);
  if(text){const button=document.createElement('button');button.type='button';button.textContent=text;button.onclick=handler;row.append(button)}
  return row;
}
function renderWindowsApps(data){
  $('windows-apps-error')?.remove();
  const list=$('windows-apps-list');list.textContent='';
  for(const app of data.builtin||[])list.append(windowsAppRow(app,'',null));
  for(const app of data.apps||[]){
    const row=windowsAppRow(app,'撤销',()=>changeWindowsApp({remove:app.app_id}));
    if(!app.text_input){const button=document.createElement('button');button.type='button';button.textContent='允许普通输入';button.onclick=()=>changeWindowsApp({add:app.app_id});row.insertBefore(button,row.lastChild)}
    list.append(row);
  }
  const found=$('windows-apps-candidates');found.textContent='';
  for(const app of data.candidates||[])found.append(windowsAppRow(app,'允许点击和普通输入',()=>changeWindowsApp({add:app.app_id})));
}
function windowsAppsNotice(){
  if($('windows-apps-error'))return;
  const error=document.createElement('div');error.id='windows-apps-error';error.textContent='暂时没读到可操作软件列表；';
  const retry=document.createElement('button');retry.type='button';retry.textContent='重试';retry.onclick=loadWindowsApps;
  error.append(retry);$('windows-apps-list').before(error);
}
async function loadWindowsApps(){
  const seq=++windowsAppsSeq;
  try{const r=await api('/api/windows-apps');if(!r.ok)throw r.status;const data=await r.json();if(seq===windowsAppsSeq)renderWindowsApps(data)}
  catch(error){if(seq===windowsAppsSeq)windowsAppsNotice()}
}
const inspection=window.createVeilChatInspection({$,api,notify,shortTime,detachedView});
bindLiveContextControls();
window.veilReadMemory=inspection.readRawMemory;
const sidebarToggle=$('sidebar-toggle');
function setSidebarCollapsed(collapsed){
  document.body.classList.toggle('sidebar-collapsed',collapsed);
  sidebarToggle.setAttribute('aria-label',collapsed?'展开侧栏':'收起侧栏');sidebarToggle.title=collapsed?'展开侧栏':'收起侧栏';
  sidebarToggle.firstElementChild.dataset.lucide=collapsed?'panel-left-open':'panel-left-close';window.veilIconify(sidebarToggle);
}
try{setSidebarCollapsed(localStorage.getItem('veil-sidebar-collapsed')==='1'||localStorage.getItem('veil-sidebar-collapsed')===null)}catch{setSidebarCollapsed(true)}
sidebarToggle.onclick=()=>{const collapsed=!document.body.classList.contains('sidebar-collapsed');setSidebarCollapsed(collapsed);try{localStorage.setItem('veil-sidebar-collapsed',collapsed?'1':'0')}catch{}};
const railToggle=$('rail-toggle');
function setRailVisible(visible){
  document.body.classList.toggle('rail-hidden',!visible);
  document.body.classList.toggle('rail-visible',visible);
  railToggle.setAttribute('aria-pressed',visible?'true':'false');
  railToggle.title=visible?('隐藏今日与 '+characterName()+' 的活动'):('显示今日与 '+characterName()+' 的活动');
  railToggle.setAttribute('aria-label',railToggle.title);
  railToggle.firstElementChild.dataset.lucide=visible?'panel-right-close':'panel-right-open';window.veilIconify(railToggle);
}
try{
  const savedRail=localStorage.getItem('veil-rail-visible');
  setRailVisible(savedRail==='1');
}catch{setRailVisible(false)}
railToggle.onclick=()=>{
  const visible=railToggle.getAttribute('aria-pressed')!=='true';
  setRailVisible(visible);
  try{localStorage.setItem('veil-rail-visible',visible?'1':'0')}catch{}
};
function syncDesktopRail(){
  const syncText=(id,value)=>{const el=$(id);if(el&&el.textContent!==value)el.textContent=value};
  syncText('sidebar-next-wake',$('header-next-wake').textContent);
  syncText('rail-next-wake',$('header-next-wake').textContent);
  syncText('rail-activity-status',$('activity-work-status').textContent);
  syncText('rail-activity-count',$('activity-count').textContent);
  syncText('rail-life-count',$('life-count').textContent);
  const dotClass='rail-dot '+$('activity-work-dot').className.replace('status-dot','').trim();if($('rail-activity-dot').className!==dotClass)$('rail-activity-dot').className=dotClass;
  const approval=pendingCard();
  const pending=approvalList.items.filter(x=>x.status==='pending');
  $('rail-approval').hidden=!approval&&!pending.length;
  const railB=$('rail-approval').querySelector('b'),railSmall=$('rail-approval').querySelector('small');
  const setRailText=(el,value)=>{if(el&&el.textContent!==value)el.textContent=value};
  if(pending.length){setRailText(railB,pending.length+' 件需要你决定');setRailText(railSmall,'在聊天里处理');}
  else {setRailText(railB,(characterName()+' 想运行一个操作'));setRailText(railSmall,'回聊天里确认');}
}
$('rail-approval-open').onclick=()=>window.veilApprovalsNotify.openChat(
  approvalList.items.some(item=>item.status==='pending')||pendingApproval==null?undefined:`live-${pendingApproval}`);

syncDesktopRail();
let railDateTimer;
function refreshRailDate(){
  const now=new Date();
  $('rail-date-label').textContent=`${now.getMonth()+1} 月 ${now.getDate()} 日`;
  $('rail-weekday').textContent='星期'+'日一二三四五六'[now.getDay()];
  clearTimeout(railDateTimer);
  railDateTimer=setTimeout(refreshRailDate,new Date(now.getFullYear(),now.getMonth(),now.getDate()+1).getTime()-now.getTime()+50)
}
refreshRailDate();
const stickerCatalog=window.createVeilStickerCatalog(api);
const drawSticker=(node,text)=>stickerBubble(node,text,stickerCatalog.load);
const virtualDialog=$('virtual-card-dialog'),virtualForm=$('virtual-card-form'),virtualError=$('virtual-card-error');
const chatComposer=window.createVeilComposer({
  $,input:box,root:composer,api,clientId:newMessageId(),enabled:canLoadChatMedia,stickers:stickerCatalog,
  readFile:fileAsDataUrl,stickerUrl:file=>window.veilDesktop.stickerUrl(file),
  mediaActive:()=>virtualDialog.open||selectedImages.length>0||imageUploading||choosingImage||pickerOpen
    ||!!voiceRecorder||voicePermissionPending||voiceSending,
  stickerBlockReason:()=>selectedImages.length?'先处理发送区里的图片'
    :(stopping||stopped||voiceSending)?'发送或录音中，稍后再点':'',
  onSticker:text=>send(text,true),onChange:()=>setBusy(busy),
});
const {sync:syncComposing,setPanel:setComposerPanel}=chatComposer;
imageFile.addEventListener('cancel',()=>{pickerOpen=false;setComposerPanel(null);syncComposing(true)});
log.addEventListener('scroll',()=>{composerFollowingBottom=log.scrollHeight-log.scrollTop-log.clientHeight<80});
new ResizeObserver(()=>{if(composerFollowingBottom)requestAnimationFrame(()=>{log.scrollTop=log.scrollHeight})}).observe($('composer-footer'));
virtualDialog.addEventListener('close',syncComposing);
let virtualCardKind='transfer',virtualClientId='';
function openVirtualCard(kind){
  virtualCardKind=kind;virtualError.textContent='';
  virtualClientId=newMessageId();
  const transfer=kind==='transfer';
  $('virtual-card-title').textContent=transfer?'发送转账':'送一份礼物';
  $('virtual-card-payment-note').hidden=!transfer;
  $('virtual-card-submit').textContent=transfer?'发送转账':'送出礼物';
  $('virtual-card-amount-label').hidden=!transfer;$('virtual-card-note-label').hidden=!transfer;
  $('virtual-card-icon-label').hidden=transfer;$('virtual-card-gift-label').hidden=transfer;
  $('virtual-card-amount').required=transfer;$('virtual-card-content').required=!transfer;
  $('virtual-card-amount').value='';$('virtual-card-note').value='';$('virtual-card-icon').value='🎁';$('virtual-card-content').value='';
  virtualDialog.showModal();setComposerPanel(null);(transfer?$('virtual-card-amount'):$('virtual-card-icon')).focus();
}
$('transfer-button').onclick=()=>openVirtualCard('transfer');
$('gift-button').onclick=()=>openVirtualCard('gift');
$('virtual-card-close').onclick=()=>virtualDialog.close();
virtualForm.onsubmit=async event=>{
  event.preventDefault();
  const transfer=virtualCardKind==='transfer';
  const card=transfer
    ?{amount:$('virtual-card-amount').value.trim(),note:$('virtual-card-note').value,client_id:virtualClientId}
    :{icon:$('virtual-card-icon').value.trim()||'🎁',content:$('virtual-card-content').value,client_id:virtualClientId};
  const submit=$('virtual-card-submit');submit.disabled=true;virtualError.textContent='';
  try{
    const r=await api('/api/message/action',{action:transfer?'create_transfer':'create_gift',card});
    const data=await r.json();
    if(!r.ok||!data||data.ok===false){virtualError.textContent=data?.message||'卡片没发出去。';return}
    virtualDialog.close();
  }catch(error){virtualError.textContent=error.message||'卡片没发出去。'}
  finally{submit.disabled=false}
};

col.addEventListener('click',event=>{
  if(multiSelect){
    const message=event.target.closest('.msg[data-message-id]');
    if(message&&(!event.target.closest('button,a,input')||event.target.closest('.msg-image-button'))){
      event.preventDefault();
      if(selectedMessageIds.has(message.dataset.messageId))selectedMessageIds.delete(message.dataset.messageId);
      else selectedMessageIds.add(message.dataset.messageId);
      updateSelectionBar();refreshMessageSelection();return;
    }
  }
  const button=event.target.closest('.approval button[data-answer]');
  if(!button)return;
  const card=button.closest('.approval');
  approve(card,card.querySelector('.status'),button.dataset.answer,Number(card.dataset.id));
});
$('selection-all').onclick=()=>{selectedMessageIds=new Set([...document.querySelectorAll('.msg[data-message-id]')].map(node=>node.dataset.messageId));updateSelectionBar();refreshMessageSelection()};
$('selection-delete').onclick=()=>showMessageDeleteConfirm(null,[...selectedMessageIds]);
$('selection-cancel').onclick=()=>{multiSelect=false;selectedMessageIds.clear();updateSelectionBar();refreshMessageSelection()};
document.querySelector('#collapse').onclick=()=>window.veilDesktop.collapse();
document.querySelector('#expand').onclick=()=>window.veilDesktop.expand();
$('merge-activity').onclick=()=>window.veilDesktop.mergeView('activity');
$('merge-view').onclick=()=>detachedView&&window.veilDesktop.mergeView(detachedView);
document.querySelectorAll('[data-activity-filter]').forEach(button=>button.onclick=()=>{
  activityFilter=button.dataset.activityFilter;
  document.querySelectorAll('[data-activity-filter]').forEach(item=>item.classList.toggle('active',item===button));
  renderActivityTimeline();
});
function applyDetachedViews(views){
  detachedViews=new Set(Array.isArray(views)?views:[]);document.body.dataset.detachedViews=[...detachedViews].join(' ');
  document.body.classList.toggle('activity-detached',detachedViews.has('activity')&&!detachedView);
  $('merge-activity').hidden=detachedView!=='activity';
}
window.veilDesktop.onDetachedViews(applyDetachedViews);
window.veilDesktop.detachedViews().then(applyDetachedViews).catch(()=>{});
let tabDrag=null;
document.querySelectorAll('[data-page]').forEach(tab=>tab.addEventListener('pointerdown',event=>{
  if(detachedView||detachedViews.has(tab.dataset.page)||event.button!==0)return;
  tabDrag={x:event.screenX,y:event.screenY,view:tab.dataset.page,tab};tab.setPointerCapture(event.pointerId);
}));
document.querySelectorAll('[data-page]').forEach(tab=>tab.addEventListener('pointermove',event=>{
  if(!tabDrag||tabDrag.tab!==tab)return;
  const moved=Math.hypot(event.screenX-tabDrag.x,event.screenY-tabDrag.y)>28;
  const outside=event.clientX<0||event.clientY<0||event.clientX>innerWidth||event.clientY>innerHeight;
  if(moved&&outside){const view=tabDrag.view;tabDrag=null;window.veilDesktop.detachView(view,{x:event.screenX,y:event.screenY})}
}));
document.querySelectorAll('[data-page]').forEach(tab=>{tab.addEventListener('pointerup',()=>{tabDrag=null});tab.addEventListener('pointercancel',()=>{tabDrag=null})});
if(!navigator.mediaDevices?.getUserMedia||typeof MediaRecorder==='undefined'){
  voiceHold.dataset.unavailable='true';
  voiceHold.disabled=true;
  voiceHold.title='当前环境无法录音';
}
setBusy(true);
setInterval(()=>{if(document.hidden)return;const page=document.body.dataset.currentPage;if(page==='life')loadLife();else if(page==='bookkeeping'||page==='me'||page==='workspace-budget')refreshBookkeeping()},15000);
const configOverviewRefresh=$('config-overview-refresh');
configOverviewRefresh.onclick=async()=>{
  const status=$('config-overview-status'), rows=$('config-overview-rows');
  const source={runtime:'运行时',startup:'启动时',saved:'用户选择',settings_default:'默认选择'};
  const timing={immediate:'立即',next_request:'下一轮',next_task:'下次任务',restart:'重启',unknown:'未核实'};
  const describe=value=>{
    if(value?.status==='known')return `${value.value}（${source[value.source]||'来源未核实'}）`;
    if(value?.status==='unset')return '未设置';
    if(value?.status==='redacted')return '不显示';
    return '无法核实';
  };
  configOverviewRefresh.disabled=true;rows.replaceChildren();status.textContent='读取中…';
  try{
    const response=await api('/api/config/overview');
    const view=await response.json();
    if(!response.ok||view?.schema_version!==1||!Array.isArray(view.entries))throw Error();
    for(const entry of view.entries){
      const li=document.createElement('li'), title=document.createElement('strong'), detail=document.createElement('p');
      title.textContent=entry.label;
      const ready=entry.readiness==='configured'?'凭据已配置（未探测）':entry.readiness==='missing'?'缺少凭据':'凭据未核实';
      detail.textContent=`配置：${describe(entry.configured)}；实际生效：${describe(entry.effective)}；生效时机：${timing[entry.apply_mode]||'未核实'}${entry.readiness?'；'+ready:''}${entry.pending_restart===true?'；待重启':''}`;
      li.append(title,detail);rows.append(li);
    }
    status.textContent=view.entries.length?`已读取 ${view.entries.length} 项。`:'没有可显示的配置项。';
  }catch{rows.replaceChildren();status.textContent='读不到配置总览，请检查连接后重试。';}
  finally{configOverviewRefresh.disabled=false;}
};
const syncVeilSelect=bindSelectControls();
const renderModels=window.createVeilModelSettings({$,api,add,syncVeilSelect,isStopping:()=>stopping||stopped});

(()=>{
  const KEY='veil-avatar';
  const applyAvatar=url=>document.querySelectorAll('img.peter-avatar').forEach(img=>{img.src=url||'assets/pep.png'});
  let currentAvatarUrl='';

  async function initAvatar(){
    let saved='';
    try{saved=(await window.veilDesktop?.getAvatar?.())||''}catch{}
    if(!saved){
      try{
        const legacy=localStorage.getItem(KEY)||'';
        if(legacy){saved=legacy;await window.veilDesktop?.saveAvatar?.(legacy).catch(()=>{})}
      }catch{}
    }
    currentAvatarUrl=saved;
    applyAvatar(saved);
  }
  initAvatar();
  window.veilDesktop?.onAvatarChanged?.(url=>{currentAvatarUrl=url||'';applyAvatar(currentAvatarUrl)});

  const input=document.getElementById('avatar-file');
  function pickAvatarFile(){input?.click()}
  function openAvatarModal(){
    openWorkspaceModal('自定义 '+characterName()+' 头像','',(body,close)=>{
      const frame=document.createElement('div');frame.className='avatar-preview-frame';
      const img=document.createElement('img');img.src=currentAvatarUrl||'assets/pep.png';img.alt=(characterName()+' 头像预览');
      frame.appendChild(img);
      const hint=document.createElement('p');hint.textContent='支持 PNG/JPG/WebP（不超过 8MB），自动居中裁剪并同步到所有独立窗口。';
      const actions=document.createElement('div');actions.className='workspace-links';
      const uploadBtn=document.createElement('button');uploadBtn.type='button';uploadBtn.className='veil-btn primary';uploadBtn.textContent='选择本地图片上传';
      uploadBtn.onclick=()=>{pickAvatarFile();close()};
      const resetBtn=document.createElement('button');resetBtn.type='button';resetBtn.className='veil-btn';resetBtn.textContent='恢复默认头像';
      resetBtn.onclick=async()=>{
        currentAvatarUrl='';
        try{localStorage.removeItem(KEY)}catch{}
        await window.veilDesktop?.clearAvatar?.().catch(()=>{});
        applyAvatar('');img.src='assets/pep.png';notify('已恢复默认头像');
      };
      actions.append(uploadBtn,resetBtn);
      body.append(frame,hint,actions);
    });
  }

  document.getElementById('avatar-change')?.addEventListener('click',openAvatarModal);
  document.getElementById('detached-avatar-trigger')?.addEventListener('click',openAvatarModal);
  document.getElementById('open-avatar-modal')?.addEventListener('click',openAvatarModal);
  document.getElementById('detached-css')?.addEventListener('click',async()=>{
    if(!await window.veilDesktop.focusView('more'))notify('外观设置暂时打不开','error');
  });
  col.addEventListener('click',e=>{if(e.target.closest('.msg-avatar-trigger'))openAvatarModal()});

  if(input){
    input.onchange=()=>{
      const file=input.files&&input.files[0];input.value='';if(!file)return;
      if(file.size>8*1024*1024){notify('头像超过 8MB');return}
      const image=new Image(),url=URL.createObjectURL(file);
      image.onload=async()=>{
        if(image.width*image.height>40e6){URL.revokeObjectURL(url);notify('头像像素太多，换小一点的');return}
        const size=256,side=Math.min(image.width,image.height),canvas=document.createElement('canvas');canvas.width=canvas.height=size;
        canvas.getContext('2d').drawImage(image,(image.width-side)/2,(image.height-side)/2,side,side,0,0,size,size);
        URL.revokeObjectURL(url);const data=canvas.toDataURL('image/png');
        currentAvatarUrl=data;
        try{localStorage.setItem(KEY,data)}catch{}
        await window.veilDesktop?.saveAvatar?.(data).catch(()=>{});
        applyAvatar(data);notify('头像已更新');
      };
      image.onerror=()=>URL.revokeObjectURL(url);image.src=url;
    };
  }
  window.addEventListener('storage',event=>{if(event.key===KEY){currentAvatarUrl=event.newValue||'';applyAvatar(currentAvatarUrl)}});

  // Detached window always-on-top pin control
  const pinBtn=document.getElementById('detached-pin');
  if(pinBtn&&detachedView){
    const syncPin=pinned=>{
      pinBtn.setAttribute('aria-pressed',String(Boolean(pinned)));
      pinBtn.textContent=pinned?'已置顶':'置顶';
    };
    // The IPC bridge returns and broadcasts a plain boolean; keep read, click and broadcast in sync.
    window.veilDesktop?.getPinned?.(detachedView).then(res=>syncPin(Boolean(res))).catch(()=>{});
    window.veilDesktop?.onPinnedState?.(pinned=>syncPin(Boolean(pinned)));
    pinBtn.onclick=async()=>{
      pinBtn.disabled=true;
      const next=pinBtn.getAttribute('aria-pressed')!=='true';
      try{
        const res=await window.veilDesktop?.setPinned?.(detachedView,next);
        syncPin(typeof res==='boolean'?res:next);
      }catch{syncPin(!next);}
      finally{pinBtn.disabled=false;}
    };
  }

})();

function openWorkspaceModal(title, subtitle, build) {
  const dialog=$('veil-modal-card'), body=$('veil-modal-body');
  const content=veilElement('div','stack-sm');
  const close=()=>{
    if(!content.isConnected)return;
    dialog.close();
    body.replaceChildren();
  };
  $('veil-modal-title').textContent=title;
  dialog.classList.toggle('wide',!!subtitle);
  body.replaceChildren(content);
  if(subtitle)content.append(veilElement('small','muted',subtitle));
  $('veil-modal-close').onclick=close;
  dialog.oncancel=event=>{event.preventDefault();close()};
  let outsideDown=false;
  dialog.onpointerdown=dialog.onclick=event=>{
    const rect=dialog.getBoundingClientRect();
    const outside=event.target===dialog&&(event.clientX<rect.left||event.clientX>rect.right||event.clientY<rect.top||event.clientY>rect.bottom);
    if(event.type==='pointerdown')outsideDown=outside;
    else if(outsideDown&&outside)close();
  };
  if(!dialog.open)dialog.showModal();
  $('veil-modal-close').focus();
  build(content,close);
  return close;
}
