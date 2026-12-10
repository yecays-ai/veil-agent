// Shared desktop/mobile bubble presentation. chat.js owns message and turn state.
const bubbleTranslationRequests=new Map(),bubbleTranslationKey='veil-chat-auto-translate';
const bubbleTranslationToggle=document.getElementById('chat-auto-translate');
const bubbleTranslationStatus=document.getElementById('chat-translation-status');
let bubbleTranslationEnabled=false,bubbleTranslationRevision=0;
let bubbleTranslationRunning=0,bubbleTranslationUnavailable=false,bubbleTranslationObserver;
try{bubbleTranslationEnabled=localStorage.getItem(bubbleTranslationKey)==='on'}catch(_){}
if(bubbleTranslationToggle)bubbleTranslationToggle.checked=bubbleTranslationEnabled;
function setBubbleTranslationEnabled(enabled){
  if(bubbleTranslationToggle)bubbleTranslationToggle.checked=enabled;
  if(bubbleTranslationEnabled===enabled)return;
  bubbleTranslationEnabled=enabled;
  bubbleTranslationUnavailable=false;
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
  if(typeof text!=='string'||text.length>3000||/https?:\/\/|\x60{3}/.test(text))return false;
  const prose=text.replace(/\x60[^\x60\n]+\x60/g,' ');
  return !/\x60/.test(prose)&&(/[\u3400-\u9fff]/.test(prose)
    ?/[A-Za-z]{2,}/.test(prose):/[A-Za-z]/.test(prose));
}
function queueBubbleTranslation(node,text){
  discardBubbleTranslation(node);
  const eligible=node.classList.contains('assistant')&&!node.classList.contains('sticker-msg')&&
    !node.dataset.mediaId&&isBubbleTranslationText(text);
  node.toggleAttribute('data-translation-candidate',eligible);
  if(!eligible||!bubbleTranslationEnabled||bubbleTranslationUnavailable)return;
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
  const translated=await requestBubbleTranslation(text);
  if(!translated||revision!==bubbleTranslationRevision||!node.isConnected||node.dataset.messageText!==text)return;
  const line=document.createElement('div');
  line.className='msg-translation';line.lang='zh-Hans';line.textContent=translated;
  scrollIfFollowing(()=>{node.querySelector('.msg-translation')?.remove();node.append(line)});
}
function requestBubbleTranslation(text){
  if(!bubbleTranslationEnabled||bubbleTranslationUnavailable)return Promise.resolve(null);
  const existing=bubbleTranslationRequests.get(text);
  if(existing)return existing.promise;
  if(bubbleTranslationRequests.size>=128){
    const prior=[...bubbleTranslationRequests].find(([,job])=>job.state==='done');
    if(!prior)return Promise.resolve(null);
    bubbleTranslationRequests.delete(prior[0]);
  }
  let resolve;
  const promise=new Promise(done=>{resolve=done});
  bubbleTranslationRequests.set(text,{promise,resolve,state:'queued'});
  drainBubbleTranslations();
  return promise;
}
function drainBubbleTranslations(){
  if(!bubbleTranslationEnabled||bubbleTranslationUnavailable)return;
  for(const [text,job] of bubbleTranslationRequests){
    if(bubbleTranslationRunning>=3)break;
    if(job.state!=='queued')continue;
    job.state='running';
    bubbleTranslationRunning++;
    void fetchBubbleTranslation(text,job).finally(()=>{bubbleTranslationRunning--;drainBubbleTranslations()});
  }
}
async function fetchBubbleTranslation(text,job){
  const current=()=>!bubbleTranslationUnavailable&&bubbleTranslationRequests.get(text)===job;
  let translation=null;
  try{
    let result=await api('/api/chat/translate',{text},12500);
    let data=await result.json();
    if(!current())return;
    if([0,429,502,503].includes(result.status)&&!['translation_not_configured','translation_limit','translation_budget_blocked'].includes(data.code)){
      await new Promise(resolve=>setTimeout(resolve,1200));
      if(!current())return;
      result=await api('/api/chat/translate',{text},12500);
      data=await result.json();
    }
    if(!current())return;
    if(result.status===404||data.code==='translation_not_configured'){
      bubbleTranslationUnavailable=true;clearBubbleTranslations();
      if(bubbleTranslationStatus){bubbleTranslationStatus.textContent='翻译服务没有接通';bubbleTranslationStatus.hidden=false;}
      return;
    }
    if(!result.ok){
      const notice={
        translation_limit:'这一小时自动翻译已达上限。',
        translation_budget_blocked:'暂时无法确认免费或预算可用，已暂停翻译。'
      }[data.code];
      if(notice&&bubbleTranslationStatus){bubbleTranslationStatus.textContent=notice;bubbleTranslationStatus.hidden=false;}
      return;
    }
    if(typeof data.translation==='string'&&data.translation){
      translation=data.translation;
      if(bubbleTranslationStatus)bubbleTranslationStatus.hidden=true;
    }
  }catch(_){/* The original message remains available. */}
  finally{
    if(current()){
      if(translation)job.state='done';
      else bubbleTranslationRequests.delete(text);
    }
    job.resolve(translation);
  }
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
