// Shared desktop/mobile photo delivery, photo groups, and gallery.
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
