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
    if(!isIntersecting)continue;
    bubbleTranslationObserver.unobserve(target);
    const text=target.dataset.messageText;
    if(text)bubbleTranslationQueue.set(target,text);
  }
  void drainBubbleTranslations();
}
function queueBubbleTranslation(node,text){
  const eligible=node.classList.contains('assistant')&&!node.classList.contains('sticker-msg')&&
    !node.dataset.mediaId&&typeof text==='string'&&text.length<=3000&&
    /[a-z]/i.test(text)&&!/[\u3400-\u9fff]|https?:\/\/|\x60/.test(text);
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
      try{
        const result=await api('/api/chat/translate',{text},10000);
        if(revision!==bubbleTranslationRevision)continue;
        if(result.status===404||result.status===503){
          bubbleTranslationUnavailable=true;bubbleTranslationObserver.disconnect();bubbleTranslationQueue.clear();
          if(bubbleTranslationStatus)bubbleTranslationStatus.hidden=false;
          break;
        }
        if(!result.ok)continue;
        const {translation}=await result.json();
        if(revision!==bubbleTranslationRevision||typeof translation!=='string'||!translation||!node.isConnected||node.dataset.messageText!==text)continue;
        const line=document.createElement('div');
        line.className='msg-translation';line.lang='zh-Hans';line.textContent=translation;
        scrollIfFollowing(()=>{node.querySelector('.msg-translation')?.remove();node.append(line)});
      }catch(_){/* The original message remains available. */}
    }
  }finally{bubbleTranslationRunning=false}
}

let stopReplyPending=false;
function setBusy(b){
  busy=b;
  if(!b)stopReplyPending=false;
  const waiting=b||revealQueue.length>0,canStop=waiting&&!transcribingVoice&&!stopping&&!stopped;
  const mode=canStop?'stop':'send';
  if(sendBtn.dataset.mode!==mode){
    sendBtn.dataset.mode=mode;
    sendBtn.innerHTML=window.veilIcon(mode,18);
  }
  const label=canStop?(stopReplyPending?'正在停止回复':b?'停止回复':'立即显示剩余消息'):'发送';
  sendBtn.setAttribute('aria-label',label);sendBtn.title=label;
  sendBtn.disabled=canStop?stopReplyPending:(sending||voiceSending||stopping||stopped||speechIsActive()||!!voiceRecorder||voicePermissionPending);
  voiceHold.disabled=(sending||stopping||stopped||voiceSending||speechIsActive())&&!voiceRecorder;
  if(waiting&&!typing&&!stopped){
    scrollIfFollowing(()=>{
      typing=document.createElement('div');typing.id='typing';typing.setAttribute('role','status');
      const avatar=document.createElement('img');avatar.className='typing-avatar';avatar.alt='';
      avatar.src=$('avatar-change')?.querySelector('img.peter-avatar')?.getAttribute('src')||'assets/pep.png';
      const indicator=document.createElement('span');indicator.className='typing-indicator';
      typing.append(avatar,indicator);col.appendChild(typing);
    });
  }
  if(waiting&&typing){
    const indicator=typing.lastElementChild;
    if(indicator.dataset.kind!==(transcribingVoice?'voice':'reply')){
      indicator.dataset.kind=transcribingVoice?'voice':'reply';
      indicator.innerHTML=transcribingVoice?'转写中…':'<i></i><i></i><i></i>';
      typing.setAttribute('aria-label',transcribingVoice?'正在转写语音':'正在回复');
    }
  }
  if((!waiting||stopped)&&typing){typing.remove();typing=null}
}
async function stopTurn(){
  if(stopReplyPending||transcribingVoice||stopping||stopped)return;
  flushRevealQueue();
  if(!busy){setBusy(false);return}
  stopReplyPending=true;setBusy(busy);
  try{
    if(!(await api('/api/stop',{})).ok)throw Error('stop failed');
  }catch(_){stopReplyPending=false;setBusy(busy);notify('没能停止回复，请再试一次','error')}
}
