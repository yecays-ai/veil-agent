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


function photoRequestGroup(id){
  return /^photo-([a-z0-9-]+)_[a-z0-9-]+$/.exec(id||'')?.[1];
}
function photoBubbles(group){
  return [...col.querySelectorAll('[data-photo-group]')].filter(node=>node.dataset.photoGroup===group);
}

function refreshPhotoStack(group){
  if(!group)return;
  const photos=photoBubbles(group);
  let album=col.querySelector('.chat-photo-album[data-album="'+group+'"]');
  const images=photos.map(node=>{
    const img=node.querySelector('.msg-image');
    return {src:img?.getAttribute('src')||'',alt:img?.alt,width:img?.naturalWidth,height:img?.naturalHeight};
  });
  const previous=album?.photoStack;
  if(photos.length<2||images.some(image=>!image.src)||!window.veilCreatePhotoStack){
    previous?.view.destroy();album?.remove();
    photos.forEach(node=>node.classList.remove('photo-album-member'));
    return;
  }
  if(!album){
    album=document.createElement('section');album.className='chat-photo-album';
    album.dataset.album=group;album.setAttribute('aria-label','图片组');
    album.append(document.createElement('div'),document.createElement('div'));
    album.lastElementChild.className='chat-photo-album-caption';
  }
  if(album.nextElementSibling!==photos[0])col.insertBefore(album,photos[0]);
  const stage=album.firstElementChild;
  if(previous&&previous.photos.length===photos.length&&photos.every((node,i)=>node===previous.photos[i])){
    images.forEach((image,i)=>{
      if(previous.images[i].src===image.src)return;
      Object.assign(previous.images[i],image);
      const img=stage.querySelector('.cps-photo[data-index="'+i+'"] img');
      if(img)img.src=image.src;
    });
  }else{
    previous?.view.destroy();
    const view=window.veilCreatePhotoStack(stage,{images,side:'right',minCount:2,onPhotoClick(index){
      if(multiSelect){photos[index]?.click();return}
      const img=photos[index]?.querySelector('.msg-image');
      if(img)openPhotoGallery(img,photos);
    }});
    stage.oncontextmenu=event=>{
      const button=event.target.closest('.cps-photo[data-index]');
      const node=button&&photos[Number(button.dataset.index)];
      if(node?.dataset.messageId)showMessageActions(event,node);
    };
    album.photoStack={photos,images,view};
  }
  const caption=photos.at(-1).querySelector('.msg-photo-caption');
  album.lastElementChild.replaceChildren(...(caption?[caption.cloneNode(true)]:[]));
  photos.forEach(node=>node.classList.add('photo-album-member'));
}
function detachPhotoBubble(node){
  const group=node.dataset.photoGroup;
  delete node.dataset.photoGroup;
  node.classList.remove('photo-album-member');
  if(group)refreshPhotoStack(group);
}
function renderChatPhoto(node,media,text,group){
  if(group)node.dataset.photoGroup=group;
  let button=node.querySelector('.msg-image-button');
  if(!button){
    button=document.createElement('button');button.type='button';button.className='msg-image-button';
    const img=document.createElement('img');img.className='msg-image';
    button.append(img);node.append(button);
    button.onclick=()=>{if(!multiSelect&&img.src)openPhotoGallery(img,photoBubbles(node.dataset.photoGroup))};
  }
  const image=button.firstElementChild;
  image.alt=media.name||'图片';
  button.setAttribute('aria-label','查看图片：'+image.alt);
  if(media.localUrl)image.src=media.localUrl;
  else if(canLoadChatMedia)window.veilDesktop.mediaUrl(media.filename).then(url=>{
    const local=image.src;
    if(local.startsWith('blob:')){
      const remote=new Image();
      remote.onload=()=>{image.src=url;refreshPhotoStack(group);URL.revokeObjectURL(local)};
      remote.src=url;
    }else{image.src=url;refreshPhotoStack(group)}
  }).catch(()=>{image.alt='图片读不了'});
  node.querySelector('.msg-photo-caption')?.remove();
  if(text&&text!=='[图片]'){
    const caption=document.createElement('div');caption.className='msg-photo-caption';
    caption.innerHTML=render(text);node.append(caption);
  }
}
function openPhotoGallery(image,bubbles){
  const images=bubbles.map(node=>node.querySelector('.msg-image')).filter(img=>img?.src);
  openImageLightbox(image.src,image.alt);
  if(images.length<2)return;
  const current=document.getElementById('image-lightbox').querySelector('img');
  const position=document.createElement('span');position.className='photo-gallery-position';
  let index=images.indexOf(image),start;
  const go=step=>{
    index=(index+step+images.length)%images.length;
    current.src=images[index].src;current.alt=images[index].alt;
    position.textContent=(index+1)+' / '+images.length;
  };
  const nav=document.createElement('div');nav.className='photo-gallery-nav';
  current.parentElement.append(nav);
  for(const [label,icon,step] of [['上一张','chevron-left',-1],['下一张','chevron-right',1]]){
    const button=document.createElement('button');button.type='button';button.title=label;
    button.setAttribute('aria-label',label);button.innerHTML=window.veilIcon(icon,22);
    button.onclick=e=>{e.stopPropagation();go(step)};nav.append(button);
    if(step<0)nav.append(position);
  }
  current.onpointerdown=e=>{start=e.clientX};
  current.onpointerup=e=>{if(start!==undefined&&Math.abs(start-e.clientX)>32)go(start>e.clientX?1:-1);start=undefined};
  go(0);
}

async function uploadImage(image){
  if(!image)return null;
  if(image.media)return image.media;
  const dataUrl=await fileAsDataUrl(image.file), comma=dataUrl.indexOf(',');
  const r=await api('/api/media',{mime:image.mime,name:image.file.name,upload_id:image.key.replaceAll('-',''),data:dataUrl.slice(comma+1)});
  if(!r.ok)throw new Error('image upload failed');
  const result=await r.json();image.media=result.media;return image.media;
}
async function sendOneImage(image,caption){
  if(image.cancel)image.cancel.disabled=true;
  // The first attempt fixes the request id and caption. A retry after an unconfirmed network failure
  // sends the same full payload for the same id; if the server explicitly rejected the request before
  // committing it, clear the locked payload so the user can edit the caption or add/remove photos.
  if(!image.requestPayload)image.requestPayload={requestId:image.photoRequestId,caption};
  const {requestId,caption:lockedCaption}=image.requestPayload;
  try{
    const media=await uploadImage(image);
    const r=await api('/api/send',{text:lockedCaption,request_id:requestId,media:{id:media.id}});
    let result={};try{result=await r.json()}catch(e){}
    if(!r.ok){
      if(result.error==='invalid media')image.media=null;
      if((r.status===409&&result.error==='busy')||result.error==='invalid media'
        ||result.error==='storage'||result.error==='media_storage'){
        image.requestPayload=null;
      }
      throw Object.assign(new Error(result.error||'send'),{result,status:r.status,image,requestId});
    }
    if(image.cancel)image.cancel.disabled=false;
    return result;
  }catch(e){
    if(!e.status&&!image.media)image.requestPayload=null;
    throw Object.assign(e,{image:e.image||image,requestId:e.requestId||requestId});
  }
}

async function sendPhotoGroup(images,text,draftText,quote,fromBox){
  const group=photosSendGroup(images);
  const admitted=new Set();
  imageUploading=true;syncComposing();
  try{
    flushRevealQueue();
    scrollIfFollowing(()=>images.forEach((image,index)=>{
      const id=image.photoRequestId;
      if(findMessageBubble(id)||pendingTextBubbles.has(id))return;
      const caption=image.requestPayload?.caption||(index===images.length-1&&text)||'[图片]';
      const put=()=>add('user',caption,null,new Date().toISOString(),
        {kind:'image',id,localUrl:image.url,name:image.file.name},null,id,false,[],null,null,true);
      if(!index)rememberBubbleOrigin(id,image.cancel?.previousElementSibling||box);
      pendingTextBubbles.set(id,index?put():renderBubbleWithMotion({kind:'user',request_id:id},put,true));
    }));
    for(const image of images){
      if(!selectedImages.includes(image))continue;
      const last=images.filter(item=>selectedImages.includes(item)).at(-1)===image;
      const result=await sendOneImage(image,(last&&text)||'[图片]');
      admitted.add(image);
      if(result.duplicate&&findMessageBubble(image.photoRequestId))takePendingText(image.photoRequestId)?.remove();
      selectedImages=selectedImages.filter(item=>item!==image);
      renderImagePreviews();
      if(last&&fromBox&&box.value.trim()===draftText){
        box.value='';resizeBox();reportTyping(false);
        if(pendingQuote===quote)clearQuote();
      }
    }
    if(!selectedImages.length){imageFile.value='';composer.classList.remove('image-drop-active')}
  }finally{
    for(const image of images){
      if(!admitted.has(image))takePendingText(image.photoRequestId)?.remove();
      if(image.cancel)image.cancel.disabled=false;
    }
    refreshPhotoStack(group);syncMessageReceipt();
    imageUploading=false;syncComposing();
  }
}
function photosSendGroup(images){
  const group=images.map(image=>photoRequestGroup(image.photoRequestId)).find(Boolean)||newMessageId();
  for(const image of images)image.photoRequestId||='photo-'+group+'_'+newMessageId();
  return group;
}

let imageLightboxEl=null;
function closeImageLightbox(){
  if(!imageLightboxEl)return;
  imageLightboxEl.hidden=true;
  imageLightboxEl.querySelector('.photo-gallery-nav')?.remove();
  const img=imageLightboxEl.querySelector('img');
  if(img){img.removeAttribute('src');img.onpointerdown=img.onpointerup=null}
}
function openImageLightbox(src,alt){
  if(!src)return;
  if(!imageLightboxEl){
    imageLightboxEl=document.createElement('div');
    imageLightboxEl.id='image-lightbox';
    imageLightboxEl.className='image-lightbox';
    imageLightboxEl.setAttribute('role','dialog');
    imageLightboxEl.setAttribute('aria-modal','true');
    imageLightboxEl.setAttribute('aria-label','查看大图');
    const closeBtn=document.createElement('button');
    closeBtn.type='button';
    closeBtn.className='image-lightbox-close';
    closeBtn.setAttribute('aria-label','关闭大图');
    closeBtn.textContent='×';
    closeBtn.onclick=closeImageLightbox;
    const img=document.createElement('img');
    img.className='image-lightbox-img';
    img.onclick=event=>event.stopPropagation();
    imageLightboxEl.append(closeBtn,img);
    imageLightboxEl.onclick=closeImageLightbox;
    document.addEventListener('keydown',event=>{if(event.key==='Escape'&&imageLightboxEl&&!imageLightboxEl.hidden)closeImageLightbox()});
    document.body.appendChild(imageLightboxEl);
  }
  imageLightboxEl.querySelector('.photo-gallery-nav')?.remove();
  const img=imageLightboxEl.querySelector('img');
  img.onpointerdown=img.onpointerup=null;
  img.src=src;
  img.alt=alt||'图片';
  imageLightboxEl.hidden=false;
}
