// Shared desktop/mobile photo delivery, photo groups, and gallery.
let photoDraftRevision=0;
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
  if(image.media)return image.media;
  const dataUrl=await fileAsDataUrl(image.file), comma=dataUrl.indexOf(',');
  const r=await api('/api/media',{mime:image.mime,name:image.file.name,upload_id:image.key.replaceAll('-',''),data:dataUrl.slice(comma+1)});
  const result=await r.json();
  if(!r.ok)throw Object.assign(new Error(result?.error||'image upload failed'),{result,status:r.status});
  if(!result?.media?.id)throw new Error('missing upload receipt');
  image.media=result.media;return image.media;
}
async function sendOneImage(image,caption){
  if(image.cancel)image.cancel.disabled=true;
  // The first attempt fixes the request id and caption. A retry after an unconfirmed network failure
  // sends the same full payload for the same id; if the server explicitly rejected the request before
  // committing it, clear the locked payload so the user can edit the caption or add/remove photos.
  if(!image.requestPayload)image.requestPayload={requestId:image.photoRequestId,caption};
  const {requestId,caption:lockedCaption}=image.requestPayload;
  let submitted=false;
  try{
    const media=await uploadImage(image);
    submitted=true;
    const r=await api('/api/send',{text:lockedCaption,request_id:requestId,media:{id:media.id}});
    let result={};try{result=await r.json()}catch(e){}
    if(!r.ok)throw Object.assign(new Error(result.error||'send'),{result,status:r.status});
    return result;
  }catch(e){
    if(findMessageBubble(requestId))return {};
    const detail=e.result?.error;
    const rejected=['invalid image','image storage failed','invalid media','storage','media_storage'].includes(detail);
    const uncertain=!rejected&&(!e.status||[502,503,504].includes(e.status));
    if(uncertain&&submitted){
      try{
        const r=await api('/api/events?photo_receipt='+encodeURIComponent(requestId),undefined,3500);
        if(r.ok&&(await r.json()).photo_receipt==='committed')return {};
      }catch(_){/* the ordinary event poll can still confirm this exact ID */}
      if(findMessageBubble(requestId))return {};
    }
    if(detail==='invalid media')image.media=null;
    if((e.status===409&&detail==='busy')||rejected||!submitted)image.requestPayload=null;
    throw Object.assign(e,{requestId,uncertain,upload:!submitted});
  }
}

function clearSentPhotoDraft(draftText,quote,fromBox,revision){
  if(fromBox&&photoDraftRevision===revision&&pendingQuote===quote&&box.value===draftText){
    window.veilInteractions?.markDraftSent();box.value='';resizeBox();draftActive=false;syncComposing();
    if(quote)clearQuote();
  }
}

function confirmLatePhoto(requestId){
  const images=selectedImages.filter(image=>image.photoRequestId===requestId&&image.awaitingReceipt);
  if(!images.length)return;
  for(const image of images)image.onLateReceipt?.();
  selectedImages=selectedImages.filter(image=>!images.includes(image));
  renderImagePreviews();
  syncComposing();
}

async function sendPhotoGroup(images,text,quote,fromBox){
  const draftValue=box.value,revision=photoDraftRevision;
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
      image.awaitingReceipt=false;
      if(!image.requestPayload)image.onLateReceipt=last?()=>clearSentPhotoDraft(draftValue,quote,fromBox,revision):null;
      let result;
      try{result=await sendOneImage(image,(last&&text)||'[图片]')}
      catch(error){
        if(error.uncertain){
          image.awaitingReceipt=!error.upload;
          image.status=error.upload?'上传未确认，可重试':'等待收回执';
          renderImagePreviews();
        }
        throw error;
      }
      admitted.add(image);
      if(result.duplicate&&findMessageBubble(image.photoRequestId))takePendingText(image.photoRequestId)?.remove();
      selectedImages=selectedImages.filter(item=>item!==image);
      renderImagePreviews();
      image.onLateReceipt?.();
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

function removeImage(image){
  selectedImages=selectedImages.filter(item=>item!==image);
  if(image?.url)URL.revokeObjectURL(image.url);
  renderImagePreviews();
  if(!selectedImages.length){imageFile.value='';imagePreview.hidden=true;composer.classList.remove('image-drop-active')}
  syncComposing();
}
function renderImagePreviews(){
  imagePreview.replaceChildren();
  selectedImages.forEach((image,index)=>{
    const slot=document.createElement('span');slot.className='image-slot';
    const img=document.createElement('img');img.src=image.url;img.alt='待发送图片 '+(index+1);slot.appendChild(img);
    const cancel=document.createElement('button');
    cancel.type='button';
    cancel.textContent='×';
    cancel.title='取消这张';
    cancel.setAttribute('aria-label','取消这张图片');
    cancel.onclick=()=>removeImage(image);
    image.cancel=cancel;
    slot.appendChild(cancel);
    if(image.status){
      const note=document.createElement('span');
      note.className='image-send-status';
      note.setAttribute('role','status');
      note.textContent=image.status;
      slot.appendChild(note);
    }
    imagePreview.appendChild(slot);
  });
  imagePreview.hidden=!selectedImages.length;setBusy(busy);
}
async function detectImageType(file){
  if(IMAGE_TYPES.has(file.type))return file.type;
  if(file.type)return null;
  const bytes=new Uint8Array(await file.slice(0,12).arrayBuffer());
  if(bytes.length>=8&&[137,80,78,71,13,10,26,10].every((v,i)=>bytes[i]===v))return'image/png';
  if(bytes.length>=3&&bytes[0]===255&&bytes[1]===216&&bytes[2]===255)return'image/jpeg';
  if(bytes.length>=4&&String.fromCharCode(...bytes.slice(0,4))==='GIF8')return'image/gif';
  if(bytes.length>=12&&String.fromCharCode(...bytes.slice(0,4))==='RIFF'&&String.fromCharCode(...bytes.slice(8,12))==='WEBP')return'image/webp';
  return null;
}
function canvasBlob(canvas,quality){return new Promise(resolve=>canvas.toBlob(resolve,'image/jpeg',quality))}
async function prepareImage(file,mime){
  if(file.size>25*1024*1024)throw new Error('source too large');
  if(typeof ImageDecoder==='function'){
    const decoder=new ImageDecoder({data:file.stream(),type:mime});
    try{await decoder.tracks.ready;const track=decoder.tracks.selectedTrack;if(!track||track.codedWidth*track.codedHeight>40_000_000)throw new Error('too many pixels')}
    finally{decoder.close()}
  }
  const bitmap=await createImageBitmap(file);
  const canvas=document.createElement('canvas');
  const context=canvas.getContext('2d',{alpha:false});context.fillStyle='#fff';context.fillRect(0,0,canvas.width,canvas.height);
  let blob=null;
  for(const edge of [2048,1792,1536,1280,1024,896,768]){
    const scale=Math.min(1,edge/Math.max(bitmap.width,bitmap.height));
    canvas.width=Math.max(1,Math.round(bitmap.width*scale));canvas.height=Math.max(1,Math.round(bitmap.height*scale));
    context.fillStyle='#fff';context.fillRect(0,0,canvas.width,canvas.height);
    context.drawImage(bitmap,0,0,canvas.width,canvas.height);
    for(const quality of [.9,.82,.74,.66,.58,.5,.42,.34]){
      blob=await canvasBlob(canvas,quality);
      if(blob&&blob.size<=4.8*1024*1024)break;
    }
    if(blob&&blob.size<=4.8*1024*1024)break;
  }
  bitmap.close();
  if(!blob||blob.size>4.8*1024*1024)throw new Error('encoded image too large');
  const stem=(file.name||'photo').replace(/\.[^.]*$/,'').slice(0,100)||'photo';
  return new File([blob],stem+'.jpg',{type:'image/jpeg'});
}
async function chooseImages(files){
  const list=[...files].filter(Boolean);
  if(!list.length)return;
  const room=MAX_IMAGES-selectedImages.length;
  if(room<=0){add('error','一次最多 '+MAX_IMAGES+' 张图片');return}
  const choice=++imageChoice;choosingImage=true;syncComposing();setBusy(busy);
  let problem='';
  try{
    for(const file of list.slice(0,room)){
      const mime=await detectImageType(file);
      if(!mime){problem='只支持 PNG、JPEG、GIF、WebP';continue}
      let prepared;
      try{prepared=await prepareImage(file,mime)}catch(e){problem=e.message==='source too large'?'原图超过 25 MB':'图片读不了，换一张';continue}
      if(choice!==imageChoice)return;
      selectedImages.push({file:prepared,url:URL.createObjectURL(prepared),media:null,mime:prepared.type,key:newMessageId()});
      renderImagePreviews();
    }
    imageFile.value='';
    if(problem)add('error',problem);
  }finally{
    if(choice===imageChoice){choosingImage=false;syncComposing();setBusy(busy)}
  }
}

function fileAsDataUrl(file){return new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(String(reader.result));reader.onerror=reject;reader.readAsDataURL(file)})}
