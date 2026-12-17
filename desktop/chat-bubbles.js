// Shared desktop/mobile bubble presentation. chat.js owns message and turn state.
const bubbleTranslationRequests=new Map(),bubbleTranslationKey='veil-chat-auto-translate';
const bubbleTranslationToggle=document.getElementById('chat-auto-translate');
const bubbleTranslationStatus=document.getElementById('chat-translation-status');
let bubbleTranslationEnabled=false,bubbleTranslationRevision=0;
let bubbleTranslationRunning=0,bubbleTranslationObserver;
try{bubbleTranslationEnabled=localStorage.getItem(bubbleTranslationKey)==='on'}catch(_){}
if(bubbleTranslationToggle)bubbleTranslationToggle.checked=bubbleTranslationEnabled;
function setBubbleTranslationEnabled(enabled){
  if(bubbleTranslationToggle)bubbleTranslationToggle.checked=enabled;
  if(bubbleTranslationEnabled===enabled)return;
  bubbleTranslationEnabled=enabled;
  if(bubbleTranslationStatus)bubbleTranslationStatus.hidden=true;
  clearBubbleTranslations();
  if(enabled){
    col.querySelectorAll('[data-translation-candidate]').forEach(node=>queueBubbleTranslation(node,node.dataset.messageText));
  }else{
    scrollIfFollowing(()=>col.querySelectorAll('.msg-translation').forEach(node=>node.remove()));
  }
}
bubbleTranslationToggle?.addEventListener('change',()=>{
  const enabled=bubbleTranslationToggle.checked;
  try{localStorage.setItem(bubbleTranslationKey,enabled?'on':'off')}catch(_){}
  setBubbleTranslationEnabled(enabled);
});
window.addEventListener('storage',event=>{
  if(event.key===bubbleTranslationKey)setBubbleTranslationEnabled(event.newValue==='on');
});
function discardBubbleTranslation(node){
  bubbleTranslationObserver?.unobserve(node);
  node.removeAttribute('data-translation-candidate');
}
function clearBubbleTranslations(){
  bubbleTranslationRevision++;
  bubbleTranslationObserver?.disconnect();
  for(const job of bubbleTranslationRequests.values())job.resolve(null);
  bubbleTranslationRequests.clear();
}
function isBubbleTranslationText(text){
  if(typeof text!=='string')return false;
  const prose=text.replace(/\x60{3}[\s\S]*?(?:\x60{3}|$)|\x60[^\x60\n]+\x60|https?:\/\/[^\s<>\x60\u3000-\u303f\uff00-\uffef]*[^\s<>\x60\u3000-\u303f\uff00-\uffef.,!?;:)]/g,' ').normalize('NFKC');
  return /[\u3400-\u9fff]/.test(prose)?/[A-Za-z]{2,}/.test(prose):/[A-Za-z]/.test(prose);
}
function queueBubbleTranslation(node,text){
  discardBubbleTranslation(node);
  const eligible=node.classList.contains('assistant')&&!node.classList.contains('sticker-msg')&&
    !node.dataset.mediaId&&isBubbleTranslationText(text);
  node.toggleAttribute('data-translation-candidate',eligible);
  if(!eligible||!bubbleTranslationEnabled)return;
  bubbleTranslationObserver??=new IntersectionObserver(entries=>{
    for(const {target,isIntersecting} of entries){
      if(!isIntersecting||!target.hasAttribute('data-translation-candidate'))continue;
      bubbleTranslationObserver.unobserve(target);
      void translateVisibleBubble(target,target.dataset.messageText);
    }
  },{root:log});
  bubbleTranslationObserver.observe(node);
}
function prefetchLiveBubble(e){
  if(e.kind==='assistant'&&!e.media&&!e.virtual_card&&!e.virtual_card_event&&
     !document.hidden&&log.scrollHeight-log.scrollTop-log.clientHeight<80&&
     isBubbleTranslationText(e.text)&&!STICKER_MARK.test(e.text))requestBubbleTranslation(e.text);
}
async function translateVisibleBubble(node,text){
  const revision=bubbleTranslationRevision;
  const result=await requestBubbleTranslation(text);
  if(!result||revision!==bubbleTranslationRevision||!node.isConnected||node.dataset.messageText!==text)return;
  const line=document.createElement('div');
  line.className='msg-translation';line.lang='zh-Hans';line.textContent=result.translation||result.error;
  scrollIfFollowing(()=>{node.querySelector('.msg-translation')?.remove();node.append(line)});
}
function requestBubbleTranslation(text){
  if(!bubbleTranslationEnabled)return Promise.resolve(null);
  if([...text].length>3000)return Promise.resolve({error:'这条太长，未翻译（最多 3000 字）。'});
  const existing=bubbleTranslationRequests.get(text);
  if(existing)return existing.promise;
  if(bubbleTranslationRequests.size>=128){
    const prior=[...bubbleTranslationRequests].find(([,job])=>job.state==='done');
    if(!prior)return Promise.resolve({error:'翻译队列正忙，这条没翻译。'});
    bubbleTranslationRequests.delete(prior[0]);
  }
  let resolve;
  const promise=new Promise(done=>{resolve=done});
  bubbleTranslationRequests.set(text,{promise,resolve,state:'queued'});
  drainBubbleTranslations();
  return promise;
}
function drainBubbleTranslations(){
  if(!bubbleTranslationEnabled)return;
  for(const [text,job] of bubbleTranslationRequests){
    if(bubbleTranslationRunning>=3)break;
    if(job.state!=='queued')continue;
    job.state='running';
    bubbleTranslationRunning++;
    void fetchBubbleTranslation(text,job).finally(()=>{bubbleTranslationRunning--;drainBubbleTranslations()});
  }
}
async function fetchBubbleTranslation(text,job){
  const current=()=>bubbleTranslationRequests.get(text)===job;
  let translated={error:'翻译失败，原文仍可读。'};
  try{
    const result=await api('/api/chat/translate',{text},12500);
    const data=await result.json();
    if(!current())return;
    if(result.ok){
      translated=data.translation?{translation:data.translation}:null;
      if(translated&&bubbleTranslationStatus)bubbleTranslationStatus.hidden=true;
    }else{
      const explanation={
        translation_not_configured:'翻译服务还没接通。',
        translation_provider_refused:data.status===402?'翻译接口拒绝：账号额度或余额不足。':'翻译接口拒绝：API Key 无效或没有权限。',
        translation_budget_blocked:'预算校验没通过，这条没翻译。',
        translation_busy:'翻译服务正忙，这条没翻译。',
        translation_too_long:'这条太长，未翻译（最多 3000 字）。',
      }[data.code];
      if(explanation)translated={error:explanation};
      if(data.code==='translation_not_configured'&&bubbleTranslationStatus){
        bubbleTranslationStatus.textContent=explanation;bubbleTranslationStatus.hidden=false;
      }
    }
  }catch(_){/* Show the failure under the affected bubble, not in chat history. */}
  finally{
    if(current()){
      if(translated?.translation)job.state='done';
      else bubbleTranslationRequests.delete(text);
    }
    job.resolve(translated);
  }
}

let readBubbleObserver, readBubbleBatch;
const viewedBubbles=new Set(), pendingBubbleReads=new Set();
function observeReadBubble(node,preview){
  if(preview||!node.dataset.messageId||node.classList.contains('recalled'))return;
  if(!readBubbleObserver){
    readBubbleObserver=new IntersectionObserver(entries=>{
      for(const {target,intersectionRatio} of entries){
        if(!target.isConnected){readBubbleObserver.unobserve(target);continue}
        if(intersectionRatio<=0||document.hidden||!document.hasFocus()||log.hidden||
            target.classList.contains('recalled')||viewedBubbles.has(target.dataset.messageId))continue;
        viewedBubbles.add(target.dataset.messageId);
        pendingBubbleReads.add(target.dataset.messageId);
        readBubbleObserver.unobserve(target);
      }
      if(pendingBubbleReads.size&&!readBubbleBatch)readBubbleBatch=setTimeout(sendBubbleReads,80);
    },{root:log});
    const refresh=()=>{
      if(document.hidden||!document.hasFocus())return;
      for(const target of col.querySelectorAll('.msg.assistant[data-message-id]:not(.recalled)')){
        if(viewedBubbles.has(target.dataset.messageId))continue;
        readBubbleObserver.unobserve(target);
        readBubbleObserver.observe(target);
      }
    };
    document.addEventListener('visibilitychange',refresh);
    window.addEventListener('focus',refresh);
  }
  if(!viewedBubbles.has(node.dataset.messageId))readBubbleObserver.observe(node);
}
async function sendBubbleReads(){
  readBubbleBatch=null;
  const ids=[...pendingBubbleReads].slice(0,100);
  for(const id of ids)pendingBubbleReads.delete(id);
  try{
    if(!(await api('/api/message/action',{action:'read',message_ids:ids})).ok)throw Error('read receipt');
  }catch(_){for(const id of ids)viewedBubbles.delete(id)}
  if(pendingBubbleReads.size&&!readBubbleBatch)readBubbleBatch=setTimeout(sendBubbleReads,80);
}

let stopReplyPending=false, stopReplyInFlight=false;
function phoneComposerOpen(){
  return window.veilMobile&&(composerPanel||window.veilMobile.isEditingDraft?.()||document.documentElement.classList.contains('phone-keyboard-open'));
}
function setBusy(b){
  busy=b;
  messageActionLayer?.querySelectorAll('[data-requires-idle]').forEach(button=>{button.disabled=b||sending||stopping||stopped});
  if(!b&&!stopReplyInFlight)stopReplyPending=false;
  const waiting=(b||revealQueue.length>0)&&!stopReplyPending;
  const hasDraft=!!box.value.trim()||selectedImages.length>0;
  const canStop=(waiting||backgroundCount>0)&&!hasDraft&&!transcribingVoice&&!stopping&&!stopped;
  const mode=canStop?'stop':'send';
  if(sendBtn.dataset.mode!==mode)sendBtn.dataset.mode=mode;
  const stopLabel=stopReplyInFlight||stopReplyPending?'正在停止回复':b?'停止回复':revealQueue.length?'立即显示剩余消息':'停止后台任务（'+backgroundCount+'）';
  const label=stopReplyInFlight||canStop?stopLabel:'发送';
  sendBtn.setAttribute('aria-label',label);sendBtn.title=label;
  sendBtn.disabled=stopReplyInFlight||(canStop?stopReplyPending:(sending||choosingImage||voiceSending||stopping||stopped||!!voiceRecorder||voicePermissionPending));
  const replyBtn=$('request-reply'),stopInComposer=(waiting||backgroundCount>0)&&hasDraft&&!transcribingVoice&&!stopping&&!stopped;
  replyBtn.dataset.mode=stopInComposer?'stop':'request';
  replyBtn.title=stopInComposer?stopLabel:'请求回复';
  replyBtn.setAttribute('aria-label',replyBtn.title);
  replyBtn.disabled=stopReplyInFlight||(stopInComposer&&stopReplyPending);
  voiceHold.disabled=voiceHold.dataset?.unavailable==='true'||(sending||stopping||stopped||voiceSending)&&!voiceRecorder;
  const stillComposing=phoneComposerOpen();
  const showIndicator=waiting&&!stopped&&(transcribingVoice||(!stillComposing&&replyDotsReady()));
  if(showIndicator&&!typing){
    scrollIfFollowing(()=>{
      typing=document.createElement('div');typing.id='typing';typing.className='msg assistant';typing.setAttribute('role','status');
      const avatar=document.createElement('img');avatar.className='typing-avatar';avatar.alt='';
      avatar.src=$('avatar-change')?.querySelector('img.peter-avatar')?.getAttribute('src')||'assets/pep.png';
      const indicator=document.createElement('span');indicator.className='typing-indicator';indicator.setAttribute('aria-hidden','true');
      typing.append(avatar,indicator);col.appendChild(typing);
    });
  }
  if(showIndicator&&typing){
    const indicator=typing.children[1];
    if(indicator.dataset.kind!==(transcribingVoice?'voice':'reply')){
      indicator.dataset.kind=transcribingVoice?'voice':'reply';
      indicator.textContent=transcribingVoice?'转写中…':'';
      if(!transcribingVoice)for(let i=0;i<3;i++)indicator.appendChild(document.createElement('i'));
      typing.setAttribute('aria-label',transcribingVoice?'正在转写语音':'正在回复');
    }
  }
  if(!showIndicator&&typing){scrollIfFollowing(()=>typing.remove());typing=null}
  if(messageReceipt)syncMessageReceipt();
}
async function stopTurn(){
  if(stopReplyPending||transcribingVoice||stopping||stopped)return;
  if(!busy&&!backgroundCount){flushRevealQueue();setBusy(false);return}
  stopReplyInFlight=stopReplyPending=true;setBusy(busy);
  try{
    if(!(await api('/api/stop',{})).ok)throw Error('stop failed');
  }catch(_){stopReplyPending=false;if(busy||backgroundCount)notify('没能停止回复，请再试一次','error')}
  finally{stopReplyInFlight=false;setBusy(busy)}
}

async function requestReply(event){
  if(event.currentTarget.dataset.mode==='stop')return stopTurn();
  if(stopReplyInFlight||stopReplyPending||stopping||stopped)return;
  const r=await api('/api/request-reply',{});
  if(!r.ok)add('error','没提交成功，稍后重试');
}

// Shared-element motion: measure the source, render once, animate only the confirmed bubble.
// Reference: https://motion.dev/examples/js-shared-view-animation
const pendingBubbleMotion=new Map(), shiftEffects=new WeakMap();
const bubbleMotionAllowed=()=>!document.hidden&&!window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
function rememberBubbleOrigin(id,source=box){
  if(!bubbleMotionAllowed())return;
  if(pendingBubbleMotion.size>=8)pendingBubbleMotion.delete(pendingBubbleMotion.keys().next().value);
  pendingBubbleMotion.set(id,{rect:source.getBoundingClientRect(),at:performance.now()});
}
function renderBubbleWithMotion(event,render,live=false){
  const reply=event.kind==='assistant'&&live==='first-reply'&&typing?.querySelector('.typing-indicator[data-kind="reply"]');
  const origin=event.kind==='user'?pendingBubbleMotion.get(event.request_id):null;
  if(event.kind==='user')pendingBubbleMotion.delete(event.request_id);
  const freshOrigin=origin&&performance.now()-origin.at<8000&&origin.rect.width>0?origin.rect:null;
  const follow=(live||freshOrigin)&&bubbleMotionAllowed()&&log.scrollHeight-log.scrollTop-log.clientHeight<80;
  const source=follow&&(freshOrigin||reply?.getBoundingClientRect?.());
  const view=source&&log.getBoundingClientRect();
  const positions=[];
  if(freshOrigin&&follow){
    for(let item=col.lastElementChild;item&&positions.length<14;item=item.previousElementSibling){
      const rect=item.getBoundingClientRect();
      if(rect.bottom<view.top)break;
      positions.push([item,rect.top]);
    }
  }
  const node=render();
  if(!source||!node||typeof node.animate!=='function')return node;
  const to=node.getBoundingClientRect();
  if(to.bottom<=view.top||to.top>=view.bottom)return node;
  // The scroll jump happens before paint; invert it for the visible old rows.
  for(const [item,top] of positions){
    shiftEffects.get(item)?.cancel();
    const shift=top-item.getBoundingClientRect().top;
    if(Math.abs(shift)>0.5)shiftEffects.set(item,item.animate(
      [{translate:'0 '+shift+'px'},{translate:'0 0px'}],
      {duration:240,easing:'cubic-bezier(.2,.75,.25,1)'}));
  }
  const cap=(n,max)=>Math.max(-max,Math.min(max,n));
  const x=cap((freshOrigin?source.right-to.right:source.left-to.left),92);
  const y=cap(source.top+source.height/2-to.top-to.height/2,96);
  node.animate([
    {transform:'translate('+x+'px,'+y+'px) scale(.96)',opacity:freshOrigin ? .84 : .35,transformOrigin:freshOrigin?'right center':'left center'},
    {transform:'none',opacity:1,transformOrigin:freshOrigin?'right center':'left center'}
  ],{duration:freshOrigin?240:200,easing:'cubic-bezier(.2,.75,.25,1)'});
  return node;
}

function bubbleDelay(text){const n=Array.from(text).length;return n<=60?1200:n<=200?2400:3600}
function revealNext(){
  if(revealTimer!==null||!revealQueue.length)return;
  const e=revealQueue[0];
  let delay=0;
  if(e.kind==='assistant')delay=Math.max(0,bubbleDelay(e.text)-(roundHasReply?0:Math.max(0,Date.now()-roundStartedAt)));
  const reveal=()=>{
    revealTimer=null;revealQueue.shift();
    applyRevealedEvent(e);
    setBusy(busy);revealNext();
  };
  if(delay)revealTimer=setTimeout(reveal,delay);else reveal();
}

function setMessageQuote(node,id,text){
  node.dataset.replyTo=id;
  if(text!=null)node.dataset.quoteText=text;
  drawMessageQuote(node)
}
function drawMessageQuote(node){
  const id=node.dataset.replyTo;
  if(!id||node.classList.contains('recalled'))return;
  node.querySelector(':scope > .chat-message-quote')?.remove();
  const source=findMessageBubble(id),visible=source&&!source.classList.contains('recalled');
  const excerpt=source?(visible?source.dataset.messageText:undefined):node.dataset.quoteText;
  const view=document.createElement('button');
  view.type='button';view.className='chat-quote-preview chat-message-quote';view.disabled=!visible;
  const who=document.createElement('strong'),text=document.createElement('span');
  who.textContent=excerpt==null?'原消息不可用':userName();
  text.textContent=excerpt==null?'':excerpt.slice(0,200)||'附件';
  if(visible)view.onclick=()=>source.scrollIntoView({block:'center'});
  view.append(who,text);node.prepend(view);
}
function refreshMessageQuotes(id,text){
  for(const node of document.querySelectorAll('.msg[data-reply-to]')){
    if(node.dataset.replyTo!==id)continue;
    if(text===null)delete node.dataset.quoteText;
    else node.dataset.quoteText=text.slice(0,200);
    drawMessageQuote(node)
  }
}
function quoteMessage(node){
  const who=node.classList.contains('assistant')?($('title').textContent||(characterName())):'我';
  pendingQuote={who,text:node.dataset.messageText||''};
  $('quote-author').textContent=who;$('quote-text').textContent=pendingQuote.text;$('quote-bar').hidden=false;
  box.focus();box.setSelectionRange(box.value.length,box.value.length);
}
function clearQuote() {pendingQuote=null;$('quote-bar').hidden=true;}

let backgroundCount=0;
let messageActionLayer=null;
let selectedMessageIds=new Set();
let multiSelect=false;
function findMessageBubble(messageId){
  if(!messageId)return null;
  return [...col.querySelectorAll('.msg[data-message-id]')].find(node=>node.dataset.messageId===messageId)||null;
}
function moveAssistantHeadToNext(node){
  const head=node.querySelector(':scope > .msg-assistant-head');
  const next=node.nextElementSibling;
  if(head&&next?.matches('.msg.assistant.grouped')){next.prepend(head);next.classList.remove('grouped')}
}
function removeMessageBubble(messageId){
  const node=findMessageBubble(messageId);
  if(!node)return;
  selectedMessageIds.delete(messageId);updateSelectionBar();
  if(messageActionLayer?.dataset.messageId===messageId)closeMessageActions();
  discardBubbleTranslation(node);moveAssistantHeadToNext(node);
  node.remove();detachPhotoBubble(node);
  syncMessageReceipt();
  const last=[...col.querySelectorAll('.msg[data-time]')].at(-1);
  previousMessage=last?{kind:last.classList.contains('user')?'user':'assistant',time:Date.parse(last.dataset.time)||Date.now()}:null;
}
function closeMessageActions(){
  if(!messageActionLayer)return;
  messageActionLayer.stopPositioning?.();
  messageActionLayer.remove();messageActionLayer=null;
  document.removeEventListener('keydown',dismissMessageActions);
}
function dismissMessageActions(event){if(event.key==='Escape')closeMessageActions()}
function canRegenerateMessage(node){
  const requestId=node.dataset.requestId;
  if(!requestId)return false;
  const messages=[...col.querySelectorAll('.msg[data-message-id]')],index=messages.indexOf(node);
  return index>=0&&!messages.slice(index+1).some(next=>next.classList.contains('user')||
    (next.classList.contains('assistant')&&next.dataset.requestId!==requestId));
}
function recallAllowed(node){
  const sentAt=Date.parse(node.dataset.time||'');
  const alreadyAnswered=[...col.querySelectorAll('.msg.assistant[data-message-id]')].some(reply=>reply.dataset.requestId===node.dataset.requestId);
  return node.classList.contains('user')&&!alreadyAnswered&&Number.isFinite(sentAt)&&Date.now()>=sentAt&&Date.now()-sentAt<=120000;
}
function showMessageEditDialog(node){
  const layer=document.createElement('div');layer.className='chat-confirm-layer';
  const backdrop=document.createElement('button');backdrop.type='button';backdrop.className='chat-confirm-backdrop';backdrop.setAttribute('aria-label','Cancel edit');
  const dialog=document.createElement('section');
  dialog.className='chat-confirm-dialog chat-edit-dialog';
  dialog.setAttribute('role','dialog');
  dialog.setAttribute('aria-modal','true');
  dialog.setAttribute('aria-labelledby','message-edit-title');
  const title=document.createElement('h2');title.id='message-edit-title';title.textContent='Edit message';
  const input=document.createElement('textarea');input.value=node.dataset.messageText||'';input.maxLength=12000;input.rows=5;input.setAttribute('aria-label','Message text');
  const buttons=document.createElement('div'),cancel=document.createElement('button'),save=document.createElement('button');
  cancel.type=save.type='button';cancel.textContent='Cancel';save.textContent='Save';
  const close=()=>{layer.remove();node.focus({preventScroll:true})};backdrop.onclick=cancel.onclick=close;
  save.onclick=()=>{const content=input.value.trim();if(!content){notify('Message cannot be empty.','error');input.focus();return}close();void runMessageAction('edit',node.dataset.messageId,{content})};
  dialog.addEventListener('keydown',event=>{
    if(event.key==='Escape'){
      event.preventDefault();
      close();
      return
    }
    if(event.key==='Tab'){
      const targets=[input,cancel,save],index=targets.indexOf(document.activeElement);
      if(event.shiftKey&&index===0){
        event.preventDefault();
        save.focus()
      }else if(!event.shiftKey&&index===2){
        event.preventDefault();
        input.focus()
      }
    }
  });
  buttons.append(cancel,save);dialog.append(title,input,buttons);layer.append(backdrop,dialog);document.body.appendChild(layer);input.focus();input.setSelectionRange(input.value.length,input.value.length);
}
function showMessageActions(event,node){
  event.preventDefault();
  if(stopping||stopped||node.classList.contains('recalled')||!node.dataset.messageId)return;
  closeMessageActions();
  const voice=node.classList.contains('voice-message')||!!node.querySelector('.msg-voice');
  const transcript=node.querySelector('.msg-voice .voice-transcript');
  const user=node.classList.contains('user'),favorite=node.dataset.favorite==='true';
  const actions=voice?[
    ['transcribe',transcript&&!transcript.hidden?'Hide text':'Transcribe','file-text',!transcript?.textContent.trim()],
    ['favorite',favorite?'取消收藏':'收藏','star',false],['download','Download','download',!node.dataset.mediaFilename],
    ['request','This request','eye',false],['delete','Delete','trash',false],...(user?[['recall','Recall','undo',!recallAllowed(node)]]:[])
  ]:[
    ['copy','Copy','copy',!(node.dataset.messageText||'').trim()||!!node.dataset.mediaFilename],
    ['edit','Edit','pencil',node.classList.contains('virtual-card-message')||!((node.dataset.messageText||'').trim())||!!node.dataset.mediaFilename],
    ['quote','Quote','quote',!(node.dataset.messageText||'').trim()],
    ['memory','Memory','brain',user],['request','This request','eye',false],['select','Select','select',false],
    ['favorite',favorite?'取消收藏':'收藏','star',false],...(user?[['recall','Recall','undo',!recallAllowed(node)]]:[]),
    ['delete','Delete','trash',false],['regenerate','Regenerate','rotate-ccw',user||!canRegenerateMessage(node)]
  ];
  if(!user)actions.splice(2,0,['heart','偷看心情','eye',false]);
  const layer=document.createElement('div');layer.className='chat-action-layer';layer.dataset.messageId=node.dataset.messageId;
  const backdrop=document.createElement('button');backdrop.type='button';backdrop.className='chat-action-backdrop';backdrop.setAttribute('aria-label','Close message actions');backdrop.onclick=closeMessageActions;
  const selected=node.cloneNode(true);
  selected.classList.remove('is-selected');
  selected.classList.add('chat-action-selected');
  selected.removeAttribute('data-message-id');
  selected.removeAttribute('tabindex');
  selected.setAttribute('aria-hidden','true');
  const menu=document.createElement('div');menu.className='chat-message-actions';menu.setAttribute('role','menu');menu.setAttribute('aria-label','Message actions');
  const mobileActions=document.documentElement.classList.contains('mobile'),reactionBar=window.veilInteractions.buildReactionBar(node,closeMessageActions,mobileActions);if(reactionBar&&!mobileActions)menu.appendChild(reactionBar);
  for(const [action,label,iconName,disabled] of actions){
    const button=document.createElement('button');button.type='button';button.className='chat-action-item'+(action==='delete'?' danger':'');button.setAttribute('role','menuitem');
    if(!disabled&&['edit','delete','recall','regenerate','favorite'].includes(action))button.dataset.requiresIdle='';
    button.disabled=disabled===true||('requiresIdle' in button.dataset&&(busy||sending));
    button.innerHTML=window.veilIcon(iconName,24)+`<small>${label}</small>`;
    button.onclick=()=>{
      if(action==='delete'){closeMessageActions();showMessageDeleteConfirm(node);return}
      if(action==='copy'){
        const content=node.dataset.messageText||'';closeMessageActions();
        (window.veilDesktop?.copyText?window.veilDesktop.copyText(content):navigator.clipboard.writeText(content)).then(()=>notify('消息已复制。')).catch(()=>notify('复制失败','error'));
        return;
      }
      if(action==='transcribe'){
        const text=node.querySelector('.msg-voice .voice-transcript');
        if(text){text.hidden=!text.hidden;if(!text.hidden&&!user)window.veilInteractions?.reportVoiceState(node.dataset.messageId,'transcript_viewed')}
        closeMessageActions();return;
      }
      if(action==='quote'){closeMessageActions();quoteMessage(node);return}
      if(action==='memory'||action==='heart'){closeMessageActions();inspection.showMessageMemory(node,action==='heart');return}
      if(action==='request'){closeMessageActions();inspection.openSnapshotForMessage(node.dataset.messageId);return}
      if(action==='select'){closeMessageActions();multiSelect=true;selectedMessageIds.add(node.dataset.messageId);updateSelectionBar();refreshMessageSelection();return}
      if(action==='download'){
        const filename=node.dataset.mediaFilename;closeMessageActions();
        if(filename)window.veilDesktop.mediaUrl(filename).then(url=>{const link=document.createElement('a');link.href=url;link.download=filename;link.click()}).catch(()=>notify('Unable to download this voice message.','error'));
        return;
      }
      if(action==='edit'){closeMessageActions();showMessageEditDialog(node);return}
      if(action==='favorite'){closeMessageActions();void runMessageAction('favorite',node.dataset.messageId,{favorite:node.dataset.favorite!=='true'});return}
      closeMessageActions();void runMessageAction(action,node.dataset.messageId);
    };
    menu.appendChild(button);
  }
  layer.append(backdrop,selected,menu);if(mobileActions&&reactionBar){reactionBar.classList.add('is-floating');layer.append(reactionBar)}document.body.appendChild(layer);messageActionLayer=layer;
  layer.stopPositioning=window.veilInteractions.watchMenuPosition(log,node,selected,menu,closeMessageActions,mobileActions?reactionBar:null);
  (mobileActions&&reactionBar?reactionBar:menu).querySelector('button')?.focus({preventScroll:true});document.addEventListener('keydown',dismissMessageActions);
}
function showMessageDeleteConfirm(node,messageIds=null){
  const layer=document.createElement('div');layer.className='chat-confirm-layer';
  const backdrop=document.createElement('button');backdrop.type='button';backdrop.className='chat-confirm-backdrop';backdrop.setAttribute('aria-label','Cancel delete');
  const dialog=document.createElement('section');dialog.className='chat-confirm-dialog';dialog.setAttribute('role','alertdialog');dialog.setAttribute('aria-modal','true');dialog.setAttribute('aria-labelledby','message-delete-title');
  const title=document.createElement('h2');title.id='message-delete-title';title.textContent=messageIds?.length>1?'Delete selected messages?':'Delete message?';
  const text=document.createElement('p');text.textContent='This will permanently remove the selected chat record(s), attached media when no longer referenced, and their future conversation context.';
  const buttons=document.createElement('div'),cancel=document.createElement('button'),remove=document.createElement('button');
  cancel.type=remove.type='button';cancel.textContent='Cancel';remove.textContent='Delete';remove.className='danger';
  const close=()=>{layer.remove();node?.focus({preventScroll:true})};backdrop.onclick=cancel.onclick=close;
  dialog.addEventListener('keydown',event=>{
    if(event.key==='Escape'){event.preventDefault();close();return}
    if(event.key==='Tab'){
      const targets=[cancel,remove],index=targets.indexOf(document.activeElement);
      if(event.shiftKey&&index===0){event.preventDefault();remove.focus()}
      else if(!event.shiftKey&&index===1){event.preventDefault();cancel.focus()}
    }
  });
  remove.onclick=()=>{close();void runMessageAction('delete',node?.dataset.messageId,messageIds?{message_ids:messageIds}:undefined)};
  buttons.append(cancel,remove);dialog.append(title,text,buttons);layer.append(backdrop,dialog);document.body.appendChild(layer);remove.focus();
}
async function runMessageAction(action,messageId,extra={}){
  try{
    const response=await api('/api/message/action',{action,message_id:messageId,...extra});
    const result=await response.json();
    if(!response.ok||!result.ok)throw new Error(result.message||result.error||'Message action failed.');
    notify(result.message||'Done');
    if(action==='delete'&&extra.message_ids){multiSelect=false;selectedMessageIds.clear();updateSelectionBar();refreshMessageSelection()}
    if(action==='regenerate')setBusy(true);
  }catch(error){notify(error.message||'Message action failed.','error')}
}
function refreshMessageSelection(){
  document.querySelectorAll('.msg[data-message-id]').forEach(node=>node.classList.toggle('is-selected',selectedMessageIds.has(node.dataset.messageId)));
}
function updateSelectionBar(){
  const bar=$('selection-bar');if(!bar)return;
  col.classList.toggle('photo-select',multiSelect);
  bar.hidden=!multiSelect;$('selection-count').textContent=`已选 ${selectedMessageIds.size} 条`;
  $('selection-delete').disabled=selectedMessageIds.size===0;
}
