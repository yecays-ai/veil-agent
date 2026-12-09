// Shared desktop/mobile bubble presentation. chat.js owns message and turn state.
const bubbleTranslationQueue=new Map(),bubbleTranslationKey='veil-chat-auto-translate';
const bubbleTranslationToggle=document.getElementById('chat-auto-translate');
const bubbleTranslationStatus=document.getElementById('chat-translation-status');
let bubbleTranslationEnabled=false,bubbleTranslationRevision=0;
try{bubbleTranslationEnabled=localStorage.getItem(bubbleTranslationKey)==='on'}catch(_){}
if(bubbleTranslationToggle)bubbleTranslationToggle.checked=bubbleTranslationEnabled;
function setBubbleTranslationEnabled(enabled){
  if(bubbleTranslationToggle)bubbleTranslationToggle.checked=enabled;
  if(bubbleTranslationEnabled===enabled)return;
  bubbleTranslationEnabled=enabled;bubbleTranslationRevision++;
  bubbleTranslationUnavailable=false;
  if(bubbleTranslationStatus)bubbleTranslationStatus.hidden=true;
  bubbleTranslationObserver?.disconnect();bubbleTranslationQueue.clear();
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
let bubbleTranslationRunning=false,bubbleTranslationUnavailable=false;
let bubbleTranslationObserver;
function bubbleVisibilityChanged(entries){
  if(!bubbleTranslationEnabled||bubbleTranslationUnavailable)return;
  for(const {target,isIntersecting} of entries){
    if(!isIntersecting||!target.hasAttribute("data-translation-candidate"))continue;
    bubbleTranslationObserver.unobserve(target);
    const text=target.dataset.messageText;
    if(text)bubbleTranslationQueue.set(target,text);
  }
  void drainBubbleTranslations();
}
function discardBubbleTranslation(node){
  bubbleTranslationObserver?.unobserve(node);
  bubbleTranslationQueue.delete(node);
  node.removeAttribute('data-translation-candidate');
}
function clearBubbleTranslations(){
  bubbleTranslationObserver?.disconnect();
  bubbleTranslationQueue.clear();
}
function queueBubbleTranslation(node,text){
  discardBubbleTranslation(node);
  const eligible=node.classList.contains('assistant')&&!node.classList.contains('sticker-msg')&&
    !node.dataset.mediaId&&typeof text==='string'&&text.length<=3000&&
    !/https?:\/\/|\x60/.test(text)&&(/[\u3400-\u9fff]/.test(text)
      ?/[A-Za-z]{2,}/.test(text):/[A-Za-z]/.test(text));
  node.toggleAttribute('data-translation-candidate',eligible);
  if(!eligible||!bubbleTranslationEnabled||bubbleTranslationUnavailable)return;
  bubbleTranslationObserver??=new IntersectionObserver(bubbleVisibilityChanged,{root:log});
  bubbleTranslationObserver.observe(node);
}
async function drainBubbleTranslations(){
  if(!bubbleTranslationEnabled||bubbleTranslationRunning||bubbleTranslationUnavailable)return;
  bubbleTranslationRunning=true;
  try{
    for(const [node,text] of bubbleTranslationQueue){
      bubbleTranslationQueue.delete(node);
      if(!node.isConnected||node.dataset.messageText!==text)continue;
      const revision=bubbleTranslationRevision;
      const current=()=>revision===bubbleTranslationRevision&&node.isConnected&&node.dataset.messageText===text;
      try{
        let result=await api('/api/chat/translate',{text},12500);
        let data=await result.json();
        if(!current())continue;
        // Only retry transient failures, once; disabling translation cancels the retry.
        if([0,429,502,503].includes(result.status)&&!['translation_not_configured','translation_limit','translation_budget_blocked'].includes(data.code)){
          await new Promise(resolve=>setTimeout(resolve,1200));
          if(!current())continue;
          result=await api('/api/chat/translate',{text},12500);
          data=await result.json();
        }
        if(revision!==bubbleTranslationRevision)continue;
        if(result.status===404||data.code==='translation_not_configured'){
          bubbleTranslationUnavailable=true;bubbleTranslationObserver.disconnect();bubbleTranslationQueue.clear();
          if(bubbleTranslationStatus){bubbleTranslationStatus.textContent='翻译服务还没接通。';bubbleTranslationStatus.hidden=false;}
          break;
        }
        if(!result.ok){
          const notice={
            translation_limit:'这一小时的自动翻译已达上限。',
            translation_budget_blocked:'暂时不能确认免费或预算可用，已暂停翻译。'
          }[data.code];
          if(notice&&bubbleTranslationStatus){bubbleTranslationStatus.textContent=notice;bubbleTranslationStatus.hidden=false;}
          continue;
        }
        if(bubbleTranslationStatus)bubbleTranslationStatus.hidden=true;
        const {translation}=data;
        if(revision!==bubbleTranslationRevision||typeof translation!=='string'||!translation||!node.isConnected||node.dataset.messageText!==text)continue;
        const line=document.createElement('div');
        line.className='msg-translation';line.lang='zh-Hans';line.textContent=translation;
        scrollIfFollowing(()=>{node.querySelector('.msg-translation')?.remove();node.append(line)});
      }catch(_){/* The original message remains available. */}
    }
  }finally{bubbleTranslationRunning=false}
}

let stopReplyPending=false, stopReplyInFlight=false;
function setBusy(b){
  busy=b;
  if(!b&&!stopReplyInFlight)stopReplyPending=false;
  const waiting=b||revealQueue.length>0;
  const hasDraft=!!box.value.trim()||selectedImages.length>0;
  const canStop=waiting&&!hasDraft&&!transcribingVoice&&!stopping&&!stopped;
  const mode=canStop?'stop':'send';
  if(sendBtn.dataset.mode!==mode)sendBtn.dataset.mode=mode;
  const label=stopReplyInFlight?'正在停止回复':canStop?(stopReplyPending?'正在停止回复':b?'停止回复':'立即显示剩余消息'):'发送';
  sendBtn.setAttribute('aria-label',label);sendBtn.title=label;
  sendBtn.disabled=stopReplyInFlight||(canStop?stopReplyPending:(sending||choosingImage||voiceSending||stopping||stopped||speechIsActive()||!!voiceRecorder||voicePermissionPending));
  voiceHold.disabled=(sending||stopping||stopped||voiceSending||speechIsActive())&&!voiceRecorder;
  if(waiting&&!typing&&!stopped){
    scrollIfFollowing(()=>{
      typing=document.createElement('div');typing.id='typing';typing.setAttribute('role','status');
      const avatar=document.createElement('img');avatar.className='typing-avatar';avatar.alt='';
      avatar.src=$('avatar-change')?.querySelector('img.peter-avatar')?.getAttribute('src')||'assets/pep.png';
      const indicator=document.createElement('span');indicator.className='msg assistant typing-indicator';
      const stop=document.createElement('button');stop.type='button';stop.className='typing-stop-draft';
      stop.textContent='■';stop.setAttribute('aria-label','停止当前回复');stop.title='停止当前回复';stop.onclick=stopTurn;
      typing.append(avatar,indicator,stop);col.appendChild(typing);
    });
  }
  if(waiting&&typing){
    const indicator=typing.children[1],stop=typing.lastElementChild;
    stop.hidden=!hasDraft||!busy||stopping||stopped||transcribingVoice;
    stop.disabled=stopReplyInFlight||stopReplyPending;
    if(indicator.dataset.kind!==(transcribingVoice?'voice':'reply')){
      indicator.dataset.kind=transcribingVoice?'voice':'reply';
      indicator.textContent=transcribingVoice?'转写中…':'';
      if(!transcribingVoice)for(let i=0;i<3;i++)indicator.appendChild(document.createElement('i'));
      typing.setAttribute('aria-label',transcribingVoice?'正在转写语音':'正在回复');
    }
  }
  if((!waiting||stopped)&&typing){typing.remove();typing=null}
}
async function stopTurn(){
  if(stopReplyPending||transcribingVoice||stopping||stopped)return;
  flushRevealQueue();
  if(!busy){setBusy(false);return}
  stopReplyInFlight=stopReplyPending=true;setBusy(busy);
  try{
    if(!(await api('/api/stop',{})).ok)throw Error('stop failed');
  }catch(_){stopReplyPending=false;if(busy)notify('没能停止回复，请再试一次','error')}
  finally{stopReplyInFlight=false;setBusy(busy)}
}
