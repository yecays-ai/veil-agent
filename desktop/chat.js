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
const canSyncComposing=canLoadChatMedia;
const newMessageId=()=>crypto.randomUUID?.()||Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join(''),composingClientId=newMessageId();
let selectedImages=[];
const MAX_IMAGES=6;
let imageUploading=false,choosingImage=false,pickerOpen=false,composerPanel=null,composerFollowingBottom=true;
let draftActive=false,draftTimer;
let composingState=null,composingRetry=null,composingHeartbeat=null,composingFailures=0,lastComposingAt=0,composingSeq=0;
const COMPOSING_HEARTBEAT_MS=25000;
function syncComposing(){
  if(!canSyncComposing)return;
  reportComposing(draftActive||composerPanel==='stickers'||selectedImages.length>0||imageUploading||choosingImage
    ||pickerOpen||!!voiceRecorder||voicePermissionPending||voiceSending);
}
function reportComposing(value){
  // P2-1: the box, a recording, a sticker panel and photo picking/uploading are one composing state.
  // A failed sync is never remembered as delivered; the next change or one bounded retry sends it again.
  if(typeof canSyncComposing==='boolean'&&!canSyncComposing)return;
  const now=Date.now();
  if(value===composingState){
    if(!value||now-lastComposingAt<COMPOSING_HEARTBEAT_MS)return;
    lastComposingAt=now;
    pushComposing(true);
    scheduleComposingHeartbeat();
    return;
  }
  composingState=value;
  if(composingRetry&&typeof clearTimeout==='function'){clearTimeout(composingRetry);composingRetry=null}
  if(!value&&composingHeartbeat&&typeof clearTimeout==='function'){clearTimeout(composingHeartbeat);composingHeartbeat=null}
  lastComposingAt=now;
  pushComposing(value);
  if(value)scheduleComposingHeartbeat();
}
function scheduleComposingHeartbeat(){
  if(composingHeartbeat&&typeof clearTimeout==='function'){clearTimeout(composingHeartbeat);composingHeartbeat=null}
  if(composingState!==true)return;
  composingHeartbeat=setTimeout(()=>{
    composingHeartbeat=null;
    lastComposingAt=0;
    syncComposing();
  },COMPOSING_HEARTBEAT_MS);
  if(composingHeartbeat&&typeof composingHeartbeat.unref==='function')composingHeartbeat.unref();
}
function pushComposing(value){
  const seq=++composingSeq;
  const failed=()=>{
    if(composingState!==value||seq!==composingSeq)return;      // a newer state already replaced this one
    composingState=null;
    composingFailures+=1;
    if(composingFailures>=(value?2:5)||composingRetry)return;
    composingRetry=setTimeout(()=>{composingRetry=null;syncComposing()},1000);
  };
  const payload={composing:value,seq};
  if(typeof composingClientId==='string'&&composingClientId)payload.client_id=composingClientId;
  api('/api/composing',payload).then(result=>{
    if(result.ok){
      if(seq===composingSeq)composingFailures=0;
      if(value&&composingState===true&&seq===composingSeq)scheduleComposingHeartbeat();
      return;
    }
    failed();
  }).catch(failed);
}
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
function setPage(name){
  if(!['chat','activity','context','instructions','memory','mcp','more','life','peter','diagnostics','together'].includes(name)&&!window.veilWorkspace?.isCustom(name))return;
  if(detachedView&&name!==detachedView&&!(['memory','workspace-events'].includes(detachedView)&&['memory','workspace-events'].includes(name)))return;
  const previousPage=document.body.dataset.currentPage,previousContext=dashboardContext();
  document.body.dataset.currentPage=name;
  if(name==='more'&&!window.veilMobile){
    void loadWindowsApps();
    $('config-overview-refresh').click();
  }
  document.querySelectorAll('[data-page]').forEach(button=>{
    const active=button.dataset.page===name;button.classList.toggle('active',active);
    if(active)button.setAttribute('aria-current','page');else button.removeAttribute('aria-current');
  });
  document.querySelectorAll('[data-page-view]').forEach(page=>{page.hidden=page.dataset.pageView!==name});
  window.veilWorkspace?.onPage?.(name);
  if(previousContext!==dashboardContext()||(name==='activity'&&name!==previousPage))refreshDashboard();
  if(name==='instructions'){
    $('instructions-view').appendChild($('instructions-pane-snapshots'));
    return inspection.openInstructions();
  }
  if(name==='context'){
    $('context-snapshots').appendChild($('instructions-pane-snapshots'));
    $('instructions-pane-snapshots').hidden=false;
    inspection.loadSnapshots(true);
  }
  if(name==='diagnostics'&&window.diagnosticsLoad)window.diagnosticsLoad();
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
    removeMessageBubble(e.message_id);refreshMessageQuotes(e.message_id,null);
    return;
  }
  if(e.kind==='message_recalled'){
    const node=findMessageBubble(e.message_id);
    if(node){
      discardBubbleTranslation(node);
      closeMessageActions();
      moveAssistantHeadToNext(node);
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
  if(e.kind==='interaction_notice'){window.veilInteractions?.handleInteractionNotice(e);return}
  if(e.kind==='interaction_activity'){scrollIfFollowing(()=>col.insertBefore(window.veilInteractions.activityLine(e),timelineEnd()));return}
  if(e.kind==='message_updated'){
    window.veilInteractions?.applyMessageUpdate(e,{findMessageBubble,stickerBubble,render,updateFavoriteBadge,drawMessageQuote,queueBubbleTranslation,refreshMessageQuotes,renderVirtualCard});
    return;
  }
  if(e.kind==='voice_status'&&e.media?.id){
    const node=[...col.querySelectorAll('.msg')].find(item=>item.dataset.mediaId===e.media.id);
    if(node)updateVoiceMessage(node,e.media);
    return;
  }
  if(e.kind==='reset'){
    resetChatTimeline();
    scrollIfFollowing(()=>add('notice',e.text,e.id,e.time));
    return;
  }
  if(e.kind==='user'&&e.media?.kind==='voice'){
    const pending=[...col.querySelectorAll('.msg')].find(node=>node.dataset.mediaId===e.media.id);
    if(pending)pending.remove();
  }
  if(e.kind==='trace'){scrollIfFollowing(()=>addTrace(e));return}
  if(e.kind==='notice'&&typeof e.life_id==='string'){
    scrollIfFollowing(()=>{const line=add('notice',e.text,e.id,e.time);if(!line)return;line.classList.add('life-notice');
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
  if(pending){
    scrollIfFollowing(()=>add(e.kind,e.text,e.id,e.time,e.media,e.message_id,e.request_id,e.favorite,e.attachments,e.virtual_card,e.virtual_card_event,pending,e));
  }else{
    renderBubbleWithMotion(e,()=>scrollIfFollowing(()=>add(e.kind,e.text,e.id,e.time,e.media,e.message_id,e.request_id,e.favorite,e.attachments,e.virtual_card,e.virtual_card_event,null,e)),motion);
  }
  if(e.kind==='approval'&&e.id!==pendingApproval){
    const card=col.querySelector('.approval[data-id="'+e.id+'"]');
    card.classList.add('done');card.querySelector('.status').textContent='审批已结束';
  }else if(e.kind==='approval')window.veilApprovalsNotify?.focusRequested();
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
  if(e.kind==='message_read'||e.kind==='message_processing'){showEvent(e);return}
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
function esc(s){return s.replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))}
function render(text){
  const match=text.match(/^> ([^\n]{1,100})：\n((?:>[^\n]*(?:\n|$))+)(?:\n)?([\s\S]*)$/);
  if(match){const preview=match[2].split('\n').filter(line=>line.startsWith('>')).map(line=>line.slice(1).replace(/^ /,'')).join('\n');
    return '<span class="chat-quote-preview"><strong>'+esc(match[1])+'</strong><span>'+esc(preview)+'</span></span>'+render(match[3]);}
  // Escape first, then allow only code blocks, inline code and bold.
  const parts=esc(text).split(/```/);
  return parts.map((p,i)=>i%2?'<pre><code>'+p.replace(/^[^\n]*\n/,'').replace(/\n$/,'')+'</code></pre>'
    :p.replace(i>0?/^\n/:/^$/,'').replace(i<parts.length-1?/\n$/:/^$/,'').replace(/`([^`\n]+)`/g,'<code>$1</code>').replace(/\*\*([^*\n]+)\*\*/g,'<b>$1</b>')).join('');
}
function formatAttachmentSize(size){
  if(!Number.isFinite(size)||size<0)return '';
  if(size<1024)return `${size} B`;
  if(size<1024*1024)return `${(size/1024).toFixed(1)} KB`;
  return `${(size/(1024*1024)).toFixed(1)} MB`;
}
function createAttachmentCard(attachment){
  if(!attachment||typeof attachment.id!=='string'||!/^[0-9a-f]{32}$/.test(attachment.id))return null;
  if(attachment.view==='image'&&['image/png','image/jpeg','image/gif','image/webp'].includes(attachment.mime)){
    const wrap=document.createElement('div');wrap.className='msg-file-image-wrap';
    const button=document.createElement('button');button.type='button';button.className='msg-image-button';
    const image=document.createElement('img');image.className='msg-file-image';image.alt=attachment.name||'图片';button.title='点击查看大图';button.setAttribute('aria-label',`查看大图：${image.alt}`);image.loading='lazy';
    button.onclick=()=>{if(!multiSelect&&image.src)openImageLightbox(image.src,image.alt)};
    if(canLoadChatMedia)window.veilDesktop.mediaUrl(attachment.filename).then(url=>{image.src=url}).catch(()=>{image.alt='图片附件读不了'});
    button.appendChild(image);wrap.appendChild(button);
    return wrap;
  }
  const card=document.createElement('section');card.className='msg-file-card';
  const heading=document.createElement('div');heading.className='msg-file-heading';
  const name=document.createElement('span');name.className='msg-file-name';name.textContent=attachment.name||'附件';
  const size=document.createElement('span');size.className='msg-file-size';size.textContent=formatAttachmentSize(attachment.size);
  heading.append(name,size);card.appendChild(heading);
  if(attachment.view==='html'&&attachment.mime==='text/html'){
    const open=document.createElement('button');open.type='button';open.className='msg-file-open';open.textContent='在浏览器中打开';
    open.onclick=async()=>{open.disabled=true;try{await window.veilDesktop.openAttachment(attachment.id, attachment.filename)}catch(error){notify(error.message||'打不开这个网页附件','error')}finally{open.disabled=false}};
    card.appendChild(open);
  }else if(attachment.view==='text'&&attachment.mime==='text/plain'){
    const details=document.createElement('details');details.className='msg-file-text';
    const summary=document.createElement('summary');summary.textContent='在聊天里查看';
    const content=document.createElement('pre');details.append(summary,content);
    let loaded=false,loading=false;
    details.addEventListener('toggle',async()=>{
      if(!details.open||loaded||loading)return;
      loading=true;content.textContent='正在读取…';
      try{content.textContent=await window.veilDesktop.attachmentText(attachment.id);loaded=true}
      catch(error){content.textContent=error.message||'读不了这个文本附件'}
      finally{loading=false}
    });
    card.appendChild(details);
  }else{
    const unsupported=document.createElement('span');unsupported.className='msg-file-note';unsupported.textContent='这个文件不能预览';card.appendChild(unsupported);
  }
  return card;
}
function updateFavoriteBadge(node,favorite){
  node.dataset.favorite=String(favorite);
  node.classList.toggle('is-favorite',favorite);
  let badge=node.querySelector('.msg-favorite');
  if(favorite&&!badge){badge=document.createElement('span');badge.className='msg-favorite';badge.innerHTML=window.veilIcon('star',13);badge.title='已收藏';badge.setAttribute('aria-label','已收藏');node.appendChild(badge)}
  else if(!favorite&&badge)badge.remove();
}
function cardRelation(card){
  const name=characterName();
  if(card.type==='transfer')return semanticRole(card.sender)==='user'?`转给 ${name}`:`${name} 转来`;
  return semanticRole(card.sender)==='user'?`送给 ${name}`:`${name} 送来`;
}
function cardStatusText(card){
  const transfer={pending:'待接收',received:'已接收',declined:'已拒绝',returned:'已退回'};
  const gift={pending:'待收下',accepted:'已收下',declined:'已退回'};
  return (card.type==='transfer'?transfer:gift)[card.status]||'虚拟';
}
function virtualCardActions(card){
  if(semanticRole(card.recipient)!=='user')return [];
  if(card.type==='transfer'&&card.status==='pending')return [['收下','card_receive'],['拒绝','card_decline']];
  if(card.type==='gift'&&card.status==='pending')return [['收下','card_accept'],['婉拒','card_decline']];
  return [];
}
async function submitVirtualCardAction(button,action,messageId){
  const buttons=[...button.parentElement.querySelectorAll('button')];
  buttons.forEach(item=>item.disabled=true);
  try{
    const r=await api('/api/message/action',{action,message_id:messageId});
    const data=await r.json();
    if(!r.ok||!data||data.ok===false){
      buttons.forEach(item=>item.disabled=false);
      add('error',(data&&data.message)||'虚拟卡片操作失败，请重试。');
    }
  }catch(error){
    buttons.forEach(item=>item.disabled=false);
    add('error',error.message||'虚拟卡片操作失败，请重试。');
  }
}
function virtualCardHeading(label,detail,giftIcon){
  const head=document.createElement('header');head.className='virtual-card-head';
  const icon=document.createElement('span');icon.className='virtual-card-icon';icon.setAttribute('aria-hidden','true');
  if(giftIcon)icon.textContent=giftIcon;
  else{icon.dataset.lucide='wallet';icon.dataset.size='20'}
  const copy=document.createElement('span');copy.className='virtual-card-heading';
  const caption=document.createElement('small');caption.textContent=detail;
  const title=document.createElement('strong');title.textContent=label;
  copy.append(caption,title);head.append(icon,copy);window.veilIconify(head);return head;
}
function renderVirtualCard(node,card){
  if(!card||!['transfer','gift'].includes(card.type))return;
  node.classList.add('virtual-card-message');
  const cardNode=document.createElement('section');cardNode.className='virtual-card';
  const gift=card.type==='gift';
  cardNode.append(virtualCardHeading(gift?'虚拟礼物':'虚拟转账',cardRelation(card),gift?(card.icon||'🎁'):null));
  const value=document.createElement('strong');value.className='virtual-card-value';
  value.textContent=gift?'':'¥'+(card.amount||'0');
  if(!gift)cardNode.append(value);
  const note=document.createElement('p');note.className='virtual-card-note';
  note.textContent=gift?(card.content||''):(card.note||'仅聊天虚拟互动');
  if(note.textContent){note.tabIndex=0;cardNode.append(note)}
  const state=document.createElement('div');state.className='virtual-card-state';state.textContent=cardStatusText(card);
  cardNode.append(state);
  const choices=virtualCardActions(card);
  if(choices.length){
    const actions=document.createElement('div');actions.className='virtual-card-actions';
    for(const [label,action] of choices){
      const button=document.createElement('button');button.type='button';button.textContent=label;
      button.onclick=()=>submitVirtualCardAction(button,action,node.dataset.messageId);
      actions.append(button);
    }
    cardNode.append(actions);
  }
  const favorite=node.dataset.favorite==='true';
  const avatarHead=node.querySelector(':scope > .msg-assistant-head');
  node.replaceChildren(cardNode);
  if(avatarHead)node.prepend(avatarHead);
  updateFavoriteBadge(node,favorite);
}
function renderVirtualCardEvent(node,event){
  if(!event||!['transfer','gift'].includes(event.type))return;
  node.classList.add('virtual-card-message');
  const cardNode=document.createElement('section');cardNode.className='virtual-card virtual-card-event';
  const gift=event.type==='gift';
  const who=event.actor==='user'?'你':characterName();
  const verb=gift?(event.action==='accept'?'收下了':'退回了'):{receive:'收下了',decline:'拒绝了',return:'退回了'}[event.action]||'处理了';
  cardNode.append(virtualCardHeading(gift?'礼物结果':'转账结果',who+verb,gift?(event.icon||'🎁'):null));
  if(!gift){
    const value=document.createElement('strong');value.className='virtual-card-value';
    value.textContent='¥'+(event.amount||'');cardNode.append(value);
  }
  const note=document.createElement('p');note.className='virtual-card-note';
  note.textContent=gift?(event.content||''):(event.note||'');
  if(note.textContent){note.tabIndex=0;cardNode.append(note)}
  const state=document.createElement('div');state.className='virtual-card-state';state.textContent='仅改这张虚拟卡片';
  cardNode.append(state);
  const favorite=node.dataset.favorite==='true';
  const avatarHead=node.querySelector(':scope > .msg-assistant-head');
  node.replaceChildren(cardNode);
  if(avatarHead)node.prepend(avatarHead);
  updateFavoriteBadge(node,favorite);
}
function add(kind,text,id,time,media,messageId,requestId,favorite=false,attachments=[],virtualCard=null,virtualCardEvent=null,pending=null,event=null){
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
  const end=preview?typing:timelineEnd();
  if(kind==='user'||kind==='assistant'){
    const stamp=Date.parse(time)||Date.now();
    const photoGroup=kind==='user'&&media?.id&&media.kind!=='voice'&&photoRequestGroup(messageId||requestId);
    if(!preview&&(!photoGroup||!photoBubbles(photoGroup).some(node=>node!==d&&node.dataset.messageId))&&(!previousMessage||stamp-previousMessage.time>=GROUP_GAP)){
      const label=document.createElement('div');label.className='timestamp';
      label.textContent=new Date(stamp).toLocaleString();
      col.insertBefore(label,d.parentNode===col&&d.nextSibling===end?d:end);
    }
    const grouped=previousMessage&&previousMessage.kind===kind&&Math.abs(stamp-previousMessage.time)<GROUP_GAP;
    d.className='msg '+kind+(grouped?' grouped':'');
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
      d.appendChild(createVoiceBubble(kind,text,media));
    }else if(media&&media.id&&media.mime?.startsWith('audio/')){
      d.appendChild(createVoiceBubble(kind,text,media));
    }else if(media&&media.id){
      renderChatPhoto(d,media,text,photoGroup);
    }else if(virtualCard)renderVirtualCard(d,virtualCard);
    else if(virtualCardEvent)renderVirtualCardEvent(d,virtualCardEvent);
    else if(!pending||preview||d.dataset.previewText!==text){if(!stickerBubble(d,text))d.innerHTML=render(text);}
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
  if(d.parentNode!==col||d.nextSibling!==end)col.insertBefore(d,end);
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

{
  const favoritesButton=$('favorites-filter');
  if(favoritesButton)favoritesButton.onclick=()=>{
    const on=!col.classList.contains('only-favorites');
    col.classList.toggle('only-favorites',on);favoritesButton.setAttribute('aria-pressed',String(on));
    if(!on)log.scrollTop=log.scrollHeight;
  };
}

async function api(path,body,timeoutMs=30000){
  const result=await window.veilDesktop.request(path,body,timeoutMs);
  return {ok:result.ok,status:result.status,json:async()=>result.data};
}
bindLife();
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
let voiceStyleEnabled=false,voiceStyleSaved=null;
function renderVoiceStyle(v){
  // Lan's rules and sample exchanges for how he talks; never overwrite text she is editing.
  const block=$('voice-style-block');if(!block)return;
  if(!v||v.available!==true){block.hidden=true;return}
  block.hidden=false;voiceStyleEnabled=v.enabled===true;
  $('voice-style-summary').textContent=(voiceStyleEnabled?'开着':'已关闭')+` · ${v.samples||0} 段样例 · ${v.characters||0} / ${v.limit||0} 字`;
  $('voice-style-toggle').checked=voiceStyleEnabled;
  if(detachedView){$('voice-style-control').hidden=$('voice-style-save').hidden=true;$('voice-style-text').readOnly=true} // a detached context window only reads
  const box=$('voice-style-text'),text=typeof v.text==='string'?v.text:'';
  if(voiceStyleSaved===null||box.value===voiceStyleSaved)box.value=text;
  voiceStyleSaved=text;
}
async function postVoiceStyle(body,done){
  const note=$('voice-style-note');note.textContent='';
  try{const r=await api('/api/voice-style',body);const d=await r.json();
    if(!r.ok)throw new Error(d.error||'没保存成功');
    if(body.text!==undefined&&$('voice-style-text').value===body.text)voiceStyleSaved=null;
    renderVoiceStyle(d.voice_style);note.textContent=done}
  catch(e){note.textContent=e.message||'没保存成功'}
}
if($('voice-style-toggle')){
  $('voice-style-toggle').onchange=async event=>{
    const toggle=event.currentTarget;toggle.disabled=true;
    try{await postVoiceStyle({enabled:toggle.checked},toggle.checked?'已开启':'已关闭')}
    finally{toggle.checked=voiceStyleEnabled;toggle.disabled=false}
  };
  $('voice-style-save').onclick=()=>postVoiceStyle({text:$('voice-style-text').value},'已保存，旧版本留在 persona/versions 里。');
}
let workCheckpointClosing=false;
function renderWorkCheckpoint(cp){
  const block=$('work-checkpoint-block'),list=$('work-checkpoint'),summary=$('work-checkpoint-summary'),close=$('work-checkpoint-close');
  if(!block)return;
  if(!cp){block.hidden=true;return}
  block.hidden=false;
  const state={open:'进行中',closed:'已结束',expired:'已失效'}[cp.status]||cp.status||'';
  summary.textContent=state+(cp.status==='open'?'：结束后不再带入':'');
  list.replaceChildren();
  const rows=(items,label)=>Array.isArray(items)&&items.length?label+'：'+items.slice(0,4).map(r=>`${r.tool||'?'} ${r.path||''}${r.state?'（'+r.state+'）':''}`).join('；')+(items.length>4?`；另有 ${items.length-4} 条`:''):'';
  const lines=[
    ['meta',cp.goal?'目标：'+cp.goal:'目标：待确认'],
    ['meta',rows(cp.confirmed,'已确认')],
    ['meta',rows(cp.unconfirmed,'未确认（先核实）')],
    ['meta',rows(cp.failed,'失败或被拒绝')],
    ['meta','下一步：'+(cp.next_step||'待确认')],
    ['meta','记录于 '+(shortTime(cp.updated_at)||'未知')+(cp.closed_at?'，结束于 '+shortTime(cp.closed_at):'')]
  ];
  list.appendChild(contextRow({head:[['strong','','工作断点'],['meta','',cp.goal?'':'目标待确认']],lines}));
  if(close){
    close.hidden=cp.status!=='open'||!!detachedView||workCheckpointClosing;
    close.textContent=workCheckpointClosing?'正在结束…':'结束这个断点';
  }
}
if($('work-checkpoint-close')){
  $('work-checkpoint-close').onclick=async()=>{
    if(workCheckpointClosing)return;
    if(!confirm('结束这个断点？'))return;
    workCheckpointClosing=true;renderWorkCheckpoint(liveCheckpoint);
    try{const r=await api('/api/work-checkpoint',{action:'close',id:liveCheckpoint&&liveCheckpoint.id});const d=await r.json();
      if(!r.ok)throw new Error(d.error||'没有结束成功');
      liveCheckpoint=d.work_checkpoint||liveCheckpoint;
    }catch(e){alert(e.message||'没有结束成功')}
    finally{workCheckpointClosing=false;if(liveCheckpoint)renderWorkCheckpoint(liveCheckpoint)}
  };
}
const approvalList=window.veilApprovalsNotify.createLoader({api,notify,onChange:syncDesktopRail});
function resetChatTimeline(keepUnsent=false){
  clearTimeout(revealTimer);revealTimer=null;revealQueue=[];
  closeMessageActions();multiSelect=false;selectedMessageIds.clear();updateSelectionBar();clearBubbleTranslations();
  const unsent=keepUnsent?[...col.querySelectorAll('.msg')].filter(node=>unsentVoiceBlobs.has(node.dataset.mediaId)||node.querySelector('.voice-retry')):[];
  if(keepUnsent)unsent.push(...pendingTextBubbles.values());else pendingTextBubbles.clear();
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
    if(!detachedView||['activity','chat'].includes(detachedView))void approvalList.load();
    backgroundCount=s.active_background_jobs+s.active_subagents||0;
    $('ended').style.display=stopped?'block':'none';
    $('service-status').textContent=stopped?'服务：已停止':stopping?'服务：正在退出':'服务：运行中';
    $('service-status-detail').textContent='服务运行状态：'+(stopped?'已停止':stopping?'已收到，保存并关闭中':'运行中');
    if(!compact){
      renderDashboard(s);
      if(context===dashboardContext())nextDashboard=Date.now()+5000;
    }
    const stick=log.scrollHeight-log.scrollTop-log.clientHeight<80;
    const initial=after===0;pendingApproval=s.pending;
    if(initial)syncComposing();
    for(const e of s.events){
      // One event that cannot be drawn must not look like a lost connection or stall the cursor.
      try{receiveEvent(e,initial)}catch(err){
        console.error('event render failed',e&&e.id,err);
        try{add('error','有一条消息显示不了（编号 '+(e&&e.id)+'），其余消息照常')}catch(_){}
      }
      after=e.id;
    }
    // Only the approval being asked right now can be clicked; older cards are inert.
    document.querySelectorAll('.approval').forEach(c=>{
      if(Number(c.dataset.id)!==s.pending){
        c.classList.add('done');
        const status=c.querySelector('.status');
        if(status&&!status.textContent)status.textContent='审批已结束';
      }
    });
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
imageButton.onclick=()=>{pickerOpen=true;syncComposing();imageFile.click()};
imageFile.onchange=()=>{pickerOpen=false;setComposerPanel(null);chooseImages(imageFile.files||[])};
['dragenter','dragover'].forEach(type=>composer.addEventListener(type,e=>{e.preventDefault();composer.classList.add('image-drop-active')}));
['dragleave','drop'].forEach(type=>composer.addEventListener(type,e=>{e.preventDefault();if(type==='drop')chooseImages(e.dataTransfer?.files||[]);composer.classList.remove('image-drop-active')}));
if(document.addEventListener)document.addEventListener('paste',e=>{
  const file=[...(e.clipboardData?.items||[])].map(item=>item.kind==='file'?item.getAsFile():null).find(Boolean);
  if(file){e.preventDefault();chooseImages([file])}
});
voiceHold.addEventListener('click',()=>{if(voiceRecorder)stopVoice(false);else if(!voicePermissionPending)startVoice()});
$('voice-record-cancel').addEventListener('click',()=>stopVoice(true));
window.addEventListener('keydown',e=>{if(e.key==='Escape'&&(voiceRecorder||voicePermissionPending)){e.preventDefault();stopVoice(true)}});
window.addEventListener('pagehide',()=>{if(voiceRecorder||voicePermissionPending){stopVoice(true);stopVoiceTracks()}});
async function send(text){
  const fromBox=!text;
  text=(text||box.value).trim();
  const attached=selectedImages.slice();
  if((!text&&!attached.length)||stopReplyInFlight||stopping||stopped||sending||choosingImage||voiceSending)return;
  if(attached.length&&text.startsWith('/')){add('error','图片和命令不能一起发');return}
  const draftText=text,quote=fromBox?pendingQuote:null;
  if(quote)text=`> ${quote.who}：\n`+quote.text.split('\n').map(line=>'> '+line).join('\n')+'\n\n'+text;
  const payloadKey=text+'\0'+attached.map(item=>item.key).join(',');
  const requestId=!attached.length&&fromBox?(draftRequests.get(payloadKey)||newMessageId()):newMessageId();
  if(!attached.length&&fromBox){if(!draftRequests.has(payloadKey))draftRequests.set(payloadKey,requestId);if(!text.startsWith('/'))rememberBubbleOrigin(requestId)}
  const preview=fromBox&&!attached.length&&!text.startsWith('/');
  const restore=()=>{
    if(!preview)return false;
    if(findMessageBubble(requestId)){draftRequests.delete(payloadKey);return true}
    const node=takePendingText(requestId);
    if(!node)return false;
    scrollIfFollowing(()=>{node.remove();syncMessageReceipt()});
    box.value=box.value?draftText+'\n'+box.value:draftText;
    if(quote&&!pendingQuote){pendingQuote=quote;$('quote-bar').hidden=false}
    resizeBox();box.dispatchEvent(new Event("input"));
    return false;
  };
  sending=true;setBusy(busy);
  try{
    if(preview){
      flushRevealQueue();
      const event={kind:'user',request_id:requestId};
      renderBubbleWithMotion(event,()=>scrollIfFollowing(()=>{
        const node=add('user',text,null,new Date().toISOString(),null,null,requestId,false,[],null,null,true);
        pendingTextBubbles.set(requestId,node);
        window.veilInteractions?.markDraftSent();box.value='';resizeBox();draftActive=false;syncComposing();
        if(pendingQuote===quote)clearQuote();
        return node;
      }),true);
    }
    if(attached.length){await sendPhotoGroup(attached,text,draftText,quote,fromBox);return}
    const r=await api('/api/send',{text,request_id:requestId});
    let result={};try{result=await r.json()}catch(e){}
    if(!r.ok){
      if(restore())return;
      const errMsg = r.status===409&&result.error==='busy'
        ?'正在处理上一条消息，没发送'
        :((result.error==='storage')&&result.message
          ?'消息没存上，输入已保留'+result.message
          :'请求没成功，输入已保留');
      add('error',errMsg,null,null,null,null,requestId);
      return;
    }
    if(fromBox){
      if(!preview&&box.value.trim()===draftText){
        window.veilInteractions?.markDraftSent();box.value='';resizeBox();draftActive=false;syncComposing();
        if(pendingQuote===quote)clearQuote();
      }
      draftRequests.delete(payloadKey);
    }
    if(result.duplicate){
      if(preview&&findMessageBubble(requestId))takePendingText(requestId)?.remove();
      add('notice','已提交过，没有重复发送');
    }
  }catch(e){
    if(restore())return;
    const errMsg = attached.length
      ?(e.status===409&&e.result?.error==='busy'
        ?'正在处理上一条消息，没发送'
        :((e.result?.error==='storage'||e.result?.error==='media_storage')&&e.result?.message
          ?'消息没存上，输入已保留'+e.result.message
          :(e.result?.error==='invalid media'?'图片读不了，未发送':'网络未确认，图片仍在发送区')))
      :'结果未确认，输入已保留';
    add('error',errMsg,null,null,null,null,e.requestId||requestId);
  }
  finally{sending=false;setBusy(busy)}
}
$('new-chat').onclick=()=>{
  if(busy||sending||stopping||stopped||revealQueue.length)return;
  if(confirm('开始新对话？旧聊天仍在本机'))send('/new');
};
$('capability-record').onclick=()=>{$('capability-details').open=!$('capability-details').open};
sendBtn.onclick=()=>sendBtn.dataset.mode==='stop'?stopTurn():send();
box.addEventListener('keydown',e=>{
  if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing&&e.keyCode!==229){e.preventDefault();if(sendBtn.dataset.mode!=='stop')send()}
});
window.veilInteractions?.trackDraftInput(box);
if(window.veilMobile)window.addEventListener('veil:composer-visibility',()=>setBusy(busy));
box.addEventListener('input',()=>{
  resizeBox();setBusy(busy);
  clearTimeout(draftTimer);
  draftActive=!!box.value;
  syncComposing();
  if(draftActive)draftTimer=setTimeout(()=>{draftActive=false;syncComposing()},4000);
});
$('request-reply').onclick=requestReply;
document.querySelectorAll('[data-cmd]').forEach(b=>b.onclick=()=>{
  if(b.dataset.cmd==='/cost')setPage('chat');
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
  for(const app of data.apps||[])list.append(windowsAppRow(app,'撤销',()=>changeWindowsApp({remove:app.app_id})));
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
const inspection=window.createVeilChatInspection({$,api,notify,shortTime,setPage,detachedView});
window.veilReadMemory=inspection.readRawMemory;
document.querySelectorAll('[data-page], [data-rail-page]').forEach(button=>button.onclick=()=>
  window.veilWorkspace.go(button.dataset.page||button.dataset.railPage));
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
  const approval=[...document.querySelectorAll('.approval:not(.done)')].at(-1);
  const pending=approvalList.items.filter(x=>x.status==='pending');
  $('rail-approval').hidden=!approval&&!pending.length;
  const railB=$('rail-approval').querySelector('b'),railSmall=$('rail-approval').querySelector('small');
  const setRailText=(el,value)=>{if(el&&el.textContent!==value)el.textContent=value};
  if(pending.length){setRailText(railB,pending.length+' 件需要你决定');setRailText(railSmall,'在聊天里处理');}
  else {setRailText(railB,(characterName()+' 想运行一个操作'));setRailText(railSmall,'回聊天里确认');}
}
$('rail-approval-open').onclick=()=>{
  if(approvalList.items.some(x=>x.status==='pending')){
    window.veilApprovalsNotify.openChat();
    return
  }
  setPage('chat');
  [...document.querySelectorAll('.approval:not(.done)')].at(-1)?.scrollIntoView({behavior:'smooth',block:'center'})
};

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
const composerMore=$('composer-more'),composerNode=$('composer');
const composerTray=$('composer-tray'),stickerPanel=$('sticker-panel');
function setComposerPanel(panel){
  composerPanel=panel;
  if(panel!=='stickers')stickerManage=false;
  composerNode.classList.toggle('tools-open',panel==='plus');
  composerNode.classList.toggle('stickers-open',panel==='stickers');
  composerMore.setAttribute('aria-expanded',String(panel!==null));
  composerTray.hidden=panel!=='plus';
  stickerPanel.hidden=panel!=='stickers';
  $('sticker-button').setAttribute('aria-expanded',String(panel==='stickers'));
  syncComposing();
  setBusy(busy)
}
box.addEventListener('focus',()=>{if(composerPanel)setComposerPanel(null)});
imageFile.addEventListener('cancel',()=>{pickerOpen=false;setComposerPanel(null);syncComposing()});
window.addEventListener('focus',()=>{if(pickerOpen){pickerOpen=false;syncComposing()}});
composerMore.onclick=event=>{event.stopPropagation();if(window.veilMobile&&!composerPanel)box.blur();setComposerPanel(composerPanel?null:'plus')};
log.addEventListener('scroll',()=>{composerFollowingBottom=log.scrollHeight-log.scrollTop-log.clientHeight<80});
new ResizeObserver(()=>{if(composerFollowingBottom)requestAnimationFrame(()=>{log.scrollTop=log.scrollHeight})}).observe($('composer-footer'));
document.addEventListener('click',event=>{if(!composerNode.contains(event.target))setComposerPanel(null)});
const virtualDialog=$('virtual-card-dialog'),virtualForm=$('virtual-card-form');
let virtualCardKind='transfer',virtualClientId='';
function openVirtualCard(kind){
  virtualCardKind=kind;
  virtualClientId=(crypto.randomUUID?crypto.randomUUID():Math.random().toString(36).slice(2)+Date.now().toString(36)).replace(/[^A-Za-z0-9_-]/g,'').slice(0,64);
  if(virtualClientId.length<8)virtualClientId=('card'+Date.now().toString(36)+'00000000').slice(0,16);
  const transfer=kind==='transfer';
  $('virtual-card-title').textContent=transfer?'发送虚拟转账':'送一份虚拟礼物';
  $('virtual-card-submit').textContent=transfer?'发送转账':'送出礼物';
  $('virtual-card-amount-label').hidden=!transfer;$('virtual-card-note-label').hidden=!transfer;
  $('virtual-card-icon-label').hidden=transfer;$('virtual-card-gift-label').hidden=transfer;
  $('virtual-card-amount').required=transfer;$('virtual-card-content').required=!transfer;
  $('virtual-card-amount').value='';$('virtual-card-note').value='';$('virtual-card-icon').value='🎁';$('virtual-card-content').value='';
  setComposerPanel(null);virtualDialog.showModal();(transfer?$('virtual-card-amount'):$('virtual-card-icon')).focus();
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
  const submit=$('virtual-card-submit');submit.disabled=true;
  try{
    const r=await api('/api/message/action',{action:transfer?'create_transfer':'create_gift',card});
    const data=await r.json();
    if(!r.ok||!data||data.ok===false){add('error',(data&&data.message)||'卡片发送失败，重试');return}
    virtualDialog.close();
  }catch(error){add('error',error.message||'卡片发送失败，重试')}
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
window.veilDesktop.onShowActivity(()=>setPage('activity'));
window.veilDesktop.onShowView((view,target)=>window.veilWorkspace.go(view,target,true));
window.veilDesktop.onShowSettings(()=>setPage('more'));
if(detachedView&&['chat','activity','context','instructions','memory','life','mcp','more','peter','diagnostics'].includes(detachedView)){
  document.body.classList.add('detached-window');$('detached-header').hidden=false;
  $('detached-title').append(' · '+({chat:'聊天',activity:'活动记录',context:'实时上下文',instructions:'指令',memory:'记忆',life:'生活',mcp:'MCP',more:'设置',peter:'角色档案',diagnostics:'诊断'}[detachedView]));setPage(detachedView);
}else if(window.veilMobile)setPage('together');
else{setPage('chat');box.focus()}
if(!navigator.mediaDevices?.getUserMedia||typeof MediaRecorder==='undefined'){
  voiceHold.dataset.unavailable='true';
  voiceHold.disabled=true;
  voiceHold.title='当前环境无法录音';
}
setBusy(true);poll();

if(detachedView==='life')loadLife();
if(detachedView==='peter')window.peterLoadPage?.();
setInterval(()=>{if(document.body.dataset.currentPage==='life'&&!document.hidden)loadLife()},15000);
const configOverviewRefresh=$('config-overview-refresh');
document.querySelectorAll('[data-setting-page]').forEach(button=>button.onclick=()=>window.veilWorkspace.go(button.dataset.settingPage));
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

// ---- Ticket 222: stickers (表情包). In chat a sticker is the text "[表情包：图集/名字]"; the window draws the picture. ----
var STICKER_MARK=/^\[表情包：([^\[\]\/\n]{1,30})\/([^\[\]\n]{1,40})\]\n?([\s\S]*)$/;
var stickerLib=null,stickerLoading=null,stickerPackId=null,stickerManage=false;
const missingStickers=new Set();
function loadStickers(force=false){
  if(stickerLib&&!force)return Promise.resolve(stickerLib);
  if(!stickerLoading)stickerLoading=api('/api/stickers').then(async r=>{const d=await r.json();if(!r.ok)throw new Error(d.error||'表情包读取失败');stickerLib=d;return d}).finally(()=>{stickerLoading=null});
  return stickerLoading;
}
function findSticker(lib,pack,name){
  const p=(lib.packs||[]).find(x=>x.name.toLowerCase()===pack.trim().toLowerCase());
  return p&&p.stickers.find(s=>s.name.toLowerCase()===name.trim().toLowerCase())||null;
}
function stickerBubble(d,text){
  if(!canLoadChatMedia)return false;
  const m=STICKER_MARK.exec(text||'');if(!m)return false;
  d.classList.add('sticker-msg');
  const holder=document.createElement('div');holder.className='msg-sticker-wrap';
  const label=document.createElement('span');label.className='msg-sticker-label';label.textContent=`表情包：${m[1]}/${m[2]}`;
  holder.appendChild(label);d.appendChild(holder);
  // a sticker used to turn the whole message into a bare image, so any text after the
  // marker inherited that transparent styling and lost its bubble. The text now gets its own bubble
  // (.msg-sticker-caption); old messages re-render this way too, nothing to migrate.
  const caption=m[3]&&m[3].trim();if(caption){const c=document.createElement('div');c.className='msg-sticker-caption';c.innerHTML=render(caption);d.appendChild(c)}
  const show=lib=>{
    const s=findSticker(lib,m[1],m[2]);if(!s)return;
    window.veilDesktop.stickerUrl(s.file).then(url=>{
      const img=document.createElement('img');
      img.className='msg-sticker';
      img.alt=`${m[1]}/${m[2]}`;
      img.loading='lazy';
      img.onload=()=>{
        label.remove()
      };
      img.src=url;
      holder.appendChild(img)
    }).catch(()=>{
    });
  };
  loadStickers().then(lib=>{
    if(findSticker(lib,m[1],m[2])||missingStickers.has(m[0]))return show(lib);
    missingStickers.add(m[0]);
    return loadStickers(true).then(show);
  }).catch(()=>{});
  return true;
}
const stickerButton=$('sticker-button'),stickerPacks=$('sticker-packs'),stickerGrid=$('sticker-grid'),stickerTools=$('sticker-tools'),stickerStatus=$('sticker-status');
function stickerSay(text){stickerStatus.textContent=text||'';stickerStatus.hidden=!text}
async function stickerPost(body){
  const r=await api('/api/stickers',body,120000);const d=await r.json();
  if(!r.ok)throw new Error(d.error||'没成功');
  stickerLib={packs:d.packs};return d;
}
function stickerCurrentPack(){const packs=stickerLib?.packs||[];return packs.find(p=>p.id===stickerPackId)||packs[0]||null}
function renderStickers(){
  const pack=stickerCurrentPack();stickerPackId=pack?.id||null;
  stickerPacks.replaceChildren();
  for(const p of stickerLib?.packs||[]){
    const b=document.createElement('button');b.type='button';b.className='sticker-tab';b.role='tab';b.setAttribute('aria-selected',String(p.id===stickerPackId));
    b.textContent=p.name;b.title=`${p.name}，${p.stickers.length} 个表情`;b.onclick=event=>{event.stopPropagation();stickerPackId=p.id;renderStickers()};stickerPacks.appendChild(b);
  }
  stickerGrid.replaceChildren();
  if(!pack){
    const e=document.createElement('div');
    e.className='sticker-empty';
    const p=document.createElement('p');
    p.textContent='还没有表情包';
    const b=document.createElement('button');
    b.type='button';
    b.textContent='导入表情包';
    b.onclick=event=>{
      event.stopPropagation();
      stickerManage=true;
      renderStickers()
    };
    e.append(p,b);
    stickerGrid.appendChild(e)
  }
  else if(!pack.stickers.length){const e=document.createElement('p');e.className='sticker-empty';e.textContent='还没有表情';stickerGrid.appendChild(e)}
  else for(const s of pack.stickers){
    const tile=document.createElement(stickerManage?'div':'button');tile.className=stickerManage?'sticker-tile':'sticker-cell';tile.title=s.name;
    if(!stickerManage){tile.type='button';tile.setAttribute('aria-label',`发送表情包 ${s.name}`)}
    const img=document.createElement('img');img.alt=s.name;img.loading='lazy';
    window.veilDesktop.stickerUrl(s.file).then(url=>{img.src=url}).catch(()=>{});
    if(stickerManage){
      const name=document.createElement('input');name.value=s.name;name.maxLength=10;name.title='改名，最多 10 字';
      name.onkeydown=e=>{if(e.key==='Enter')name.blur()};
      name.onchange=async()=>{try{await stickerPost({action:'rename',id:s.id,name:name.value});renderStickers()}catch(e){stickerSay(e.message);name.value=s.name}};
      const del=document.createElement('button');del.type='button';del.className='sticker-del';del.textContent='×';del.title='删除这张';
      del.onclick=async()=>{
        if(del.dataset.sure!=='1'){
          del.dataset.sure='1';
          del.textContent='确定？';
          setTimeout(()=>{
            del.dataset.sure='';
            del.textContent='×'
          },3000);
          return
        }
        try{
          await stickerPost({action:'delete',id:s.id});
          renderStickers()
        }catch(e){
          stickerSay(e.message)
        }
      };
      tile.append(img,name,del);
    }else{
      const label=document.createElement('span');label.textContent=s.name;
      tile.append(img,label);
      tile.onclick=()=>{
        if(selectedImages.length){
          stickerSay('先处理发送区里的图片');
          return
        }
        if(stopping||stopped||sending||voiceSending){
          stickerSay('发送或录音中，稍后再点');
          return
        }
        send(`[表情包：${pack.name}/${s.name}]`);
        closeStickerPanel()
      };
    }
    stickerGrid.appendChild(tile);
  }
  stickerTools.hidden=!stickerManage;
  $('sticker-manage').setAttribute('aria-label',stickerManage?'完成管理':'管理表情包');
  $('sticker-manage').title=stickerManage?'完成管理':'管理表情包';
  $('sticker-manage').innerHTML=window.veilIcon(stickerManage?'check':'settings-2',18);
  $('sticker-pack-name').value=pack?.name||'';
}
async function openStickerPanel(){
  setComposerPanel('stickers');
  stickerSay('载入中…');
  try{await loadStickers(true)}catch(e){stickerSay(e.message);return}
  stickerSay('');
  renderStickers();
}
function closeStickerPanel(){setComposerPanel(null);stickerManage=false}
stickerButton.onclick=()=>{composerPanel==='stickers'?closeStickerPanel():openStickerPanel()};
$('sticker-manage').onclick=()=>{stickerManage=!stickerManage;stickerSay('');renderStickers()};
$('sticker-add-pack').onclick=async()=>{
  const input=$('sticker-new-pack');if(!input.value.trim())return;
  try{const d=await stickerPost({action:'add_pack',name:input.value});stickerPackId=d.pack.id;input.value='';stickerSay('');renderStickers()}catch(e){stickerSay(e.message)}
};
$('sticker-rename-pack').onclick=async()=>{
  const pack=stickerCurrentPack();
  if(!pack)return;
  try{
    await stickerPost({action:'rename_pack',id:pack.id,name:$('sticker-pack-name').value});
    stickerSay('');
    renderStickers()
  }catch(e){
    stickerSay(e.message)
  }
};
$('sticker-delete-pack').onclick=async e=>{
  const pack=stickerCurrentPack();if(!pack)return;const b=e.currentTarget;
  if(b.dataset.sure!=='1'||b.dataset.packId!==pack.id){
    b.dataset.sure='1';
    b.dataset.packId=pack.id;
    b.textContent=`再点一次删除「${pack.name}」和里面的 ${pack.stickers.length} 张`;
    setTimeout(()=>{
      if(b.dataset.packId===pack.id){
        b.dataset.sure='';
        b.dataset.packId='';
        b.textContent='删除图集'
      }
    },4000);
    return
  }
  b.dataset.sure='';b.dataset.packId='';b.textContent='删除图集';
  try{await stickerPost({action:'delete_pack',id:pack.id});stickerPackId=null;renderStickers()}catch(err){stickerSay(err.message)}
};
$('sticker-add-links').onclick=async()=>{
  const pack=stickerCurrentPack(),box=$('sticker-links');
  if(!pack){stickerSay('先新建图集');return}
  if(!box.value.trim())return;
  const button=$('sticker-add-links');button.disabled=true;
  try{
    const parsed=await stickerPost({action:'parse',text:box.value});
    const rows=parsed.rows;let added=0,done=0;const failed=[];
    try{
      for(;done<rows.length;done+=10){
        stickerSay(`下载 ${Math.min(done+10,rows.length)}/${rows.length}…`);
        const d=await stickerPost({action:'add_links',pack:pack.id,rows:rows.slice(done,done+10)});
        added+=d.added;failed.push(...d.failed);
      }
    }catch(e){
      // Keep only what was not saved yet, so a retry never adds the same pictures twice.
      const left=[...failed,...rows.slice(done)].map(f=>`${f.name||''}：${f.url||''}`);
      box.value=left.join('\n');renderStickers();
      stickerSay(`中途出错：${e.message}。已加 ${added} 张，其余可重试`);
      return;
    }
    const skipped=parsed.skipped.length;
    box.value=failed.map(f=>`${f.name||''}：${f.url||''}`).join('\n');
    stickerSay(`添加了 ${added} 张`+(failed.length?`，${failed.length} 张没下载成（可重试）`:'')+(skipped?`，${skipped} 行看不懂，跳过`:''));
    renderStickers();
  }catch(e){stickerSay(e.message)}finally{button.disabled=false}
};
$('sticker-upload').onclick=()=>$('sticker-file').click();
$('sticker-file').onchange=async e=>{
  const pack=stickerCurrentPack();const files=[...e.target.files];e.target.value='';
  if(!pack||!files.length)return;let ok=0;const bad=[];
  for(const file of files){
    try{
      if(file.size>2*1024*1024)throw new Error('超过 2MB');
      const dataUrl=await fileAsDataUrl(file);
      const r=await api('/api/stickers/upload',{pack:pack.id,name:file.name.replace(/\.[^.]+$/,'').slice(0,10)||'表情',data:dataUrl.slice(dataUrl.indexOf(',')+1)},60000);
      const d=await r.json();if(!r.ok)throw new Error(d.error||'没成功');stickerLib={packs:d.packs};ok++;
    }catch(err){bad.push(`${file.name}（${err.message}）`)}
  }
  stickerSay((ok?`上传了 ${ok} 张`:'')+(bad.length?` 没成功：${bad.join('、')}`:''));renderStickers();
};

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

  // Boot unified workspace shell & memory library add-on
  window.veilSetPage=setPage;
  window.workspaceRequest=async function workspaceRequest(url,opt){
    if(opt&&String(opt.method||'GET').toUpperCase()==='POST'){
      let payload={};
      if(typeof opt.body==='string'){try{payload=JSON.parse(opt.body)}catch{payload={}}}
      else if(opt.body&&typeof opt.body==='object')payload=opt.body;
      return api(url,payload,opt.timeoutMs||30000);
    }
    return api(url,undefined,opt?.timeoutMs||30000);
  };

})();

function openWorkspaceModal(title, subtitle, build) {
  const backdrop=$('veil-modal-backdrop');
  const body=$('veil-modal-body');
  const previous=document.activeElement;
  const close=()=>{
    backdrop.hidden=true;
    backdrop.onkeydown=null;
    body.replaceChildren();
    previous?.focus();
  };
  $('veil-modal-title').textContent=title;
  $('veil-modal-card').classList.toggle('wide',!!subtitle);
  const content=veilElement('div','stack-sm');
  body.replaceChildren(content);
  if(subtitle)content.append(veilElement('small','muted',subtitle));
  $('veil-modal-close').onclick=close;
  backdrop.onclick=e=>{if(e.target===backdrop)close()};
  backdrop.onkeydown=e=>{if(e.key==='Escape')close()};
  backdrop.hidden=false;
  $('veil-modal-close').focus();
  build(content,close);
  return close;
}
