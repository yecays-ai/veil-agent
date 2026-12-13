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
  if(!b&&!stopReplyInFlight)stopReplyPending=false;
  const waiting=(b||revealQueue.length>0)&&!stopReplyPending;
  const hasDraft=!!box.value.trim()||selectedImages.length>0;
  const canStop=waiting&&!hasDraft&&!transcribingVoice&&!stopping&&!stopped;
  const mode=canStop?'stop':'send';
  if(sendBtn.dataset.mode!==mode)sendBtn.dataset.mode=mode;
  const stopLabel=stopReplyInFlight||stopReplyPending?'正在停止回复':b?'停止回复':'立即显示剩余消息';
  const label=stopReplyInFlight||canStop?stopLabel:'发送';
  sendBtn.setAttribute('aria-label',label);sendBtn.title=label;
  sendBtn.disabled=stopReplyInFlight||(canStop?stopReplyPending:(sending||choosingImage||voiceSending||stopping||stopped||!!voiceRecorder||voicePermissionPending));
  const replyBtn=$('request-reply'),stopInComposer=waiting&&hasDraft&&!transcribingVoice&&!stopping&&!stopped;
  replyBtn.dataset.mode=stopInComposer?'stop':'request';
  replyBtn.title=stopInComposer?stopLabel:'请求回复';
  replyBtn.setAttribute('aria-label',replyBtn.title);
  replyBtn.disabled=stopReplyInFlight||(stopInComposer&&stopReplyPending);
  voiceHold.disabled=(sending||stopping||stopped||voiceSending)&&!voiceRecorder;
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
  if(!busy){flushRevealQueue();setBusy(false);return}
  stopReplyInFlight=stopReplyPending=true;setBusy(busy);
  try{
    if(!(await api('/api/stop',{})).ok)throw Error('stop failed');
  }catch(_){stopReplyPending=false;if(busy)notify('没能停止回复，请再试一次','error')}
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

function syncVoiceClock(clock, audio, seconds) {
  if (Number.isFinite(seconds) && seconds > 0) clock.dataset.duration = seconds;
  const duration = formatVoiceTime(Number.isFinite(audio?.duration) && audio.duration > 0 ? audio.duration : Number(clock.dataset.duration));
  const playing = audio && !audio.ended && (!audio.paused || audio.currentTime > 0);
  clock.textContent = playing
    ? (audio.currentTime < 1 ? '0:00' : formatVoiceTime(audio.currentTime)) + ' / ' + duration
    : duration;
}

function bindVoiceClock(clock, audio, duration) {
  const update = () => syncVoiceClock(clock, audio);
  syncVoiceClock(clock, audio, duration);
  for (const event of ['loadedmetadata', 'durationchange', 'timeupdate', 'play', 'pause', 'ended'])
    audio.addEventListener(event, update);
}
