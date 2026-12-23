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
  album.lastElementChild.replaceChildren(...(caption?caption.cloneNode(true).childNodes:[]));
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
    image.src=url;refreshPhotoStack(group);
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
  const dataUrl=await fileAsDataUrl(image.file), comma=dataUrl.indexOf(',');
  const r=await api('/api/media',{mime:image.mime,name:image.file.name,upload_id:image.key.replaceAll('-',''),data:dataUrl.slice(comma+1)});
  const result=await r.json();
  if(!r.ok||!result?.media?.id)throw Error('image upload failed');
  return result.media;
}

function clearSentPhotoDraft(draftText,quote,fromBox,revision){
  if(fromBox&&photoDraftRevision===revision&&pendingQuote===quote&&box.value===draftText){
    chatComposer.forgetDraft();box.value='';resizeBox();syncComposing(false);
    if(quote)clearQuote();
  }
}

function mediaKindFor(mime){return mime==='application/pdf'?'file':mime&&mime.startsWith('video/')?'video':undefined}
function mediaLabelFor(mime){return mime==='application/pdf'?'[PDF]':mime&&mime.startsWith('video/')?'[视频]':'[图片]'}
async function sendPhotoGroup(images,text,quote,fromBox){
  const draftValue=box.value,revision=photoDraftRevision;
  const group=photosSendGroup(images),accepted=new Set();
  imageUploading=true;syncComposing(true);
  try{
    flushRevealQueue();
    scrollIfFollowing(()=>images.forEach((image,index)=>{
      const id=image.photoRequestId,url=URL.createObjectURL(image.file);
      const put=()=>add('user',(index===images.length-1&&text)||mediaLabelFor(image.mime),{time:new Date().toISOString(),
        media:{id,localUrl:url,name:image.file.name,mime:image.mime,kind:mediaKindFor(image.mime)},request_id:id},true);
      if(!index)rememberBubbleOrigin(id,image.cancel?.previousElementSibling||box);
      const node=index?put():renderBubbleWithMotion({kind:'user',request_id:id},put,true);
      node.releasePhotoPreview=()=>URL.revokeObjectURL(url);
      pendingTextBubbles.set(id,node);
    }));
    for(const image of images){
      if(!selectedImages.includes(image))continue;
      const last=images.filter(item=>selectedImages.includes(item)).at(-1)===image;
      if(image.cancel)image.cancel.disabled=true;
      const {id}=await uploadImage(image);
      const sent=await api('/api/send',{text:(last&&text)||mediaLabelFor(image.mime),request_id:image.photoRequestId,media:{id}});
      if(!sent.ok){const failure=await sent.json().catch(()=>({}));notify(failure.message||failure.error||'图片未发送','error');break;}
      accepted.add(image);
      removeImage(image);
    }
  }catch(error){notify(error.message||'图片未发送','error')}finally{
    if(!selectedImages.some(image=>!images.includes(image)))clearSentPhotoDraft(draftValue,quote,fromBox,revision);
    for(const image of images){
      if(!accepted.has(image))takePendingText(image.photoRequestId)?.remove();
      if(selectedImages.includes(image))removeImage(image);
    }
    refreshPhotoStack(group);imageUploading=false;syncComposing(false);
  }
}
function photosSendGroup(images){
  const group=images.map(image=>photoRequestGroup(image.photoRequestId)).find(Boolean)||newMessageId();
  for(const image of images)image.photoRequestId||=mediaKindFor(image.mime)?newMessageId():'photo-'+group+'_'+newMessageId();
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
    if(mediaKindFor(image.mime)){const name=document.createElement('span');name.textContent=(image.mime.startsWith('video/')?'🎬 ':'📄 ')+image.file.name;slot.append(name)}
    else{const img=document.createElement('img');img.src=image.url;img.alt='待发送图片 '+(index+1);slot.appendChild(img)}
    const cancel=document.createElement('button');
    cancel.type='button';
    cancel.textContent='×';
    cancel.title='取消这张';
    cancel.setAttribute('aria-label','取消这张图片');
    cancel.onclick=()=>removeImage(image);
    image.cancel=cancel;
    slot.appendChild(cancel);
    imagePreview.appendChild(slot);
  });
  imagePreview.hidden=!selectedImages.length;setBusy(busy);
}
async function detectImageType(file){
  if(IMAGE_TYPES.has(file.type))return file.type;
  const low=(file.name||'').toLowerCase();
  if(file.type==='application/pdf'||(!file.type&&low.endsWith('.pdf')))return 'application/pdf';
  if(['video/mp4','video/webm','video/quicktime'].includes(file.type))return file.type;
  if(!file.type){if(low.endsWith('.mp4'))return 'video/mp4';if(low.endsWith('.webm'))return 'video/webm';if(low.endsWith('.mov'))return 'video/quicktime'}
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
  const choice=++imageChoice;choosingImage=true;syncComposing(true);setBusy(busy);
  let problem='';
  try{
    for(const file of list.slice(0,room)){
      const mime=await detectImageType(file);
      if(!mime){problem='只支持图片、PDF 或 MP4/WebM/MOV 视频';continue}
      let prepared;
      if(mime==='application/pdf'&&file.size>5*1024*1024){problem='PDF 最大 5 MB';continue}
      if(mime.startsWith('video/')&&file.size>20*1024*1024){problem='视频最大 20 MB';continue}
      try{prepared=mediaKindFor(mime)?new File([file],file.name,{type:mime}):await prepareImage(file,mime)}catch(e){problem=e.message==='source too large'?'原图超过 25 MB':'图片读不了，换一张';continue}
      if(choice!==imageChoice)return;
      selectedImages.push({file:prepared,url:URL.createObjectURL(prepared),mime:prepared.type,key:newMessageId()});
      renderImagePreviews();
    }
    imageFile.value='';
    if(problem)add('error',problem);
  }finally{
    if(choice===imageChoice){choosingImage=false;syncComposing(false);setBusy(busy)}
  }
}

function fileAsDataUrl(file){return new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(String(reader.result));reader.onerror=reject;reader.readAsDataURL(file)})}

function renderChatAlbum(node,media,text,group){
  renderChatPhoto(node,media,text,group);
  node.querySelectorAll('.album-photo').forEach(child=>child.remove());
  for(const pic of media.album||[]){
    const child=document.createElement('span');child.className='album-photo';node.appendChild(child);
    renderChatPhoto(child,pic,'',group);
  }
}
