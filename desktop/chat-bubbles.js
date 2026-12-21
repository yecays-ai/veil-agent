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
  const showIndicator=waiting&&!stopped&&(transcribingVoice||replyDotsReady());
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
  const input=veilElement('textarea');input.value=node.dataset.messageText||'';input.maxLength=12000;input.rows=5;input.setAttribute('aria-label','Message text');
  const cancel=veilElement('button','','Cancel'),save=veilElement('button','','Save'),status=veilElement('p');
  status.setAttribute('role','alert');
  const close=openChatDialog({title:'Edit message', content:[input,status], buttons:[cancel,save], initialFocus:input,
    cancelButton:cancel, returnFocus:node, dismissLabel:'Cancel edit', dialogClass:'chat-edit-dialog'});
  save.onclick=async()=>{
    const content=input.value.trim();
    if(!content){status.textContent='消息不能为空。';input.focus();return}
    status.textContent='';save.disabled=true;input.readOnly=true;
    const error=await runMessageAction('edit',node.dataset.messageId,{content});
    if(!error){close();return}
    status.textContent=error;save.disabled=false;input.readOnly=false;input.focus();
  };
  input.setSelectionRange(input.value.length,input.value.length);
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
  const title=messageIds?.length>1?'Delete selected messages?':'Delete message?';
  const text=veilElement('p','','This will permanently remove the selected chat record(s), attached media when no longer referenced, and their future conversation context.');
  const cancel=veilElement('button','','Cancel'),remove=veilElement('button','danger','Delete');
  const close=openChatDialog({title, content:[text], buttons:[cancel,remove], initialFocus:remove,
    cancelButton:cancel, returnFocus:node||$('selection-delete'), dismissLabel:'Cancel delete', role:'alertdialog'});
  remove.onclick=()=>{close();void runMessageAction('delete',node?.dataset.messageId,messageIds?{message_ids:messageIds}:undefined)};
}
async function runMessageAction(action,messageId,extra={}){
  try{
    const response=await api('/api/message/action',{action,message_id:messageId,...extra});
    const result=await response.json();
    if(!response.ok||!result.ok)throw new Error(result.message||result.error||'Message action failed.');
    notify(result.message||'Done');
    if(action==='delete'&&extra.message_ids){multiSelect=false;selectedMessageIds.clear();updateSelectionBar();refreshMessageSelection()}
    if(action==='regenerate')setBusy(true);
  }catch(error){
    const message=error.message||'消息操作没成功。';
    if(action!=='edit')notify(message,'error');
    return message;
  }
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
function renderVirtualCard(node,card,result=false){
  if(!card||!['transfer','gift'].includes(card.type))return;
  node.classList.add('virtual-card-message');
  const gift=card.type==='gift';
  const cardNode=document.createElement('section');
  cardNode.className='virtual-card'+(result?' virtual-card-event':'');
  let label=gift?'虚拟礼物':'虚拟转账',detail=cardRelation(card);
  if(result){
    label=gift?'礼物结果':'转账结果';
    const who=card.actor==='user'?'你':characterName();
    const verb=gift?(card.action==='accept'?'收下了':'退回了'):
      ({receive:'收下了',decline:'拒绝了',return:'退回了'}[card.action]||'处理了');
    detail=who+verb;
  }
  cardNode.append(virtualCardHeading(label,detail,gift?(card.icon||'🎁'):null));
  if(!gift){
    const value=document.createElement('strong');value.className='virtual-card-value';
    value.textContent='¥'+(card.amount||(result?'':'0'));
    cardNode.append(value);
  }
  const note=document.createElement('p');note.className='virtual-card-note';
  note.textContent=gift?(card.content||''):(card.note||(result?'':'仅聊天虚拟互动'));
  if(note.textContent){note.tabIndex=0;cardNode.append(note)}
  const state=document.createElement('div');state.className='virtual-card-state';
  state.textContent=result?'仅改这张虚拟卡片':cardStatusText(card);
  cardNode.append(state);
  const choices=result?[]:virtualCardActions(card);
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

// Sticker library, bubble rendering and composer panel bindings (invoked by chat.js).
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
  const file=lib=>lib.history?.[`[表情包：${m[1]}/${m[2]}]`]||findSticker(lib,m[1],m[2])?.file;
  const show=lib=>{
    const stickerFile=file(lib);if(!stickerFile)return;
    window.veilDesktop.stickerUrl(stickerFile).then(url=>{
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
    if(file(lib)||missingStickers.has(m[0]))return show(lib);
    missingStickers.add(m[0]);
    return loadStickers(true).then(show);
  }).catch(()=>{});
  return true;
}

function bindVeilStickers() {
  const stickerButton=$('sticker-button'),stickerPacks=$('sticker-packs'),stickerGrid=$('sticker-grid'),stickerTools=$('sticker-tools'),stickerStatus=$('sticker-status');
  function stickerSay(text){stickerStatus.textContent=text||'';stickerStatus.hidden=!text}
  async function stickerPost(body){
    const r=await api('/api/stickers',body,120000);const d=await r.json();
    if(!r.ok)throw new Error(d.error||'没成功');
    stickerLib=d;return d;
  }
  function stickerCurrentPack(){const packs=stickerLib?.packs||[];return packs.find(p=>p.id===stickerPackId)||packs[0]||null}
  let stickerSend=Promise.resolve();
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
          if(stopping||stopped||voiceSending){
            stickerSay('发送或录音中，稍后再点');
            return
          }
          pendingStickerSends++;syncComposing();
          stickerSend=stickerSend.then(async()=>{
            try{await send(`[表情包：${pack.name}/${s.name}]`,true)}
            finally{pendingStickerSends--;syncComposing()}
          });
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
        const d=await r.json();if(!r.ok)throw new Error(d.error||'没成功');stickerLib=d;ok++;
      }catch(err){bad.push(`${file.name}（${err.message}）`)}
    }
    stickerSay((ok?`上传了 ${ok} 张`:'')+(bad.length?` 没成功：${bad.join('、')}`:''));renderStickers();
  };

}
