// The server's sticker catalog is shared data, not input-panel state.
window.createVeilStickerCatalog = api => {
  let catalog, loading;
  async function request(path, body, timeout) {
    const response = await api(path, body, timeout);
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || '表情包操作没成功。');
    return data;
  }
  return {
    current: () => catalog,
    load(force = false) {
      if (catalog && !force) return Promise.resolve(catalog);
      if (!loading) {
        const previous = catalog;
        loading = request('/api/stickers').then(data => {
          if (catalog === previous) catalog = data;
          return catalog;
        }).finally(() => { loading = null; });
      }
      return loading;
    },
    async write(body, upload = false) {
      return catalog = await request(upload ? '/api/stickers/upload' : '/api/stickers', body, upload ? 60000 : 120000);
    },
  };
};

// Panel, keyboard presence and sticker admissions belong to the composer, not the feed.
window.createVeilComposer = ({ $, input, root, api, clientId, enabled, stickers, stickerUrl, readFile,
                               mediaActive, stickerBlockReason, onSticker, onChange }) => {
  const more=$('composer-more'), tray=$('composer-tray'), stickerPanel=$('sticker-panel'), stickerButton=$('sticker-button');
  let panel=null, stickerPackId=null, stickerManage=false, ime=false, stickerSend=null;
  let composing, heartbeat, seq=0;
  const lease=25000;
  function keyboard(){
    return window.veilMobile?.isEditingDraft?.() ?? (document.hasFocus() && (ime || document.activeElement===input));
  }
  function sync(activity=false){
    if(!enabled)return;
    const active=(!document.hidden&&(keyboard()||panel!==null))||stickerSend!==null||mediaActive();
    if(active===composing&&!activity)return;
    composing=active;
    clearTimeout(heartbeat);
    const revision=++seq, failed=()=>{if(seq===revision)composing=undefined};
    api('/api/composing',{composing:active,client_id:clientId,seq:revision,activity})
      .then(response=>{if(!response.ok)failed()}).catch(failed);
    // A lease only clears disconnected clients. A close signal releases the wait immediately.
    if(active){
      heartbeat=setTimeout(()=>{composing=undefined;sync(false)},lease);
      heartbeat?.unref?.();
    }
  }
  function setPanel(next){
    if(panel===next)return;
    panel=next;
    if(panel&&window.veilMobile)input.blur();
    if(panel!=='stickers')stickerManage=false;
    root.classList.toggle('tools-open',panel==='plus');
    root.classList.toggle('stickers-open',panel==='stickers');
    more.setAttribute('aria-expanded',String(panel!==null));
    tray.hidden=panel!=='plus';
    stickerPanel.hidden=panel!=='stickers';
    stickerButton.setAttribute('aria-expanded',String(panel==='stickers'));
    sync(true);onChange();
  }
  const changed=()=>{sync(true);onChange()};
  input.addEventListener('focus',()=>{if(panel)setPanel(null);else changed()});
  input.addEventListener('pointerdown',()=>{if(panel)setPanel(null)});
  input.addEventListener('blur',()=>{ime=false;sync(false);onChange()});
  let hadDraft=false, cancelTimer;
  function forgetDraft(){
    clearTimeout(cancelTimer);
    hadDraft=false;
  }
  input.addEventListener('input',()=>{
    const hasText=!!input.value.trim();
    if(hasText)clearTimeout(cancelTimer);
    else if(hadDraft&&enabled){
      cancelTimer=setTimeout(()=>api('/api/composing',{composing:false,cancelled:true,client_id:clientId}).catch(()=>{}),1200);
    }
    hadDraft=hasText;
    sync(true);
  });
  input.addEventListener('compositionstart',()=>{ime=true;sync(true)});
  input.addEventListener('compositionend',()=>{ime=false;sync(true)});
  document.addEventListener('visibilitychange',()=>sync(false));
  window.addEventListener('veil:composer-visibility',changed);
  window.addEventListener('focus',()=>sync(false));
  window.addEventListener('blur',()=>sync(false));
  for(const button of [more,stickerButton,$('send')])button.addEventListener('mousedown',event=>{
    if(event.button===0&&document.activeElement===input)event.preventDefault();
  });
  more.onclick=()=>setPanel(panel?null:'plus');
  document.addEventListener('click',event=>{if(!event.composedPath().includes(root))setPanel(null)});

  const stickerPacks=$('sticker-packs'),stickerGrid=$('sticker-grid'),stickerTools=$('sticker-tools'),stickerStatus=$('sticker-status');
  function stickerSay(text){stickerStatus.textContent=text||'';stickerStatus.hidden=!text}
  function stickerCurrentPack(){const packs=stickers.current()?.packs||[];return packs.find(p=>p.id===stickerPackId)||packs[0]||null}
  async function editSticker(body, saved){
    try{
      const result=await stickers.write(body);
      saved?.(result);
      stickerSay('');renderStickers();
      return true;
    }catch(error){stickerSay(error.message);return false}
  }
  function confirmed(button, id, prompt, timeout){
    if(button.dataset.deleteId===id){button.resetDelete();return true}
    button.resetDelete?.();
    const label=button.textContent;
    button.dataset.deleteId=id;
    button.textContent=prompt;
    const timer=setTimeout(()=>button.resetDelete(),timeout);
    button.resetDelete=()=>{
      clearTimeout(timer);
      delete button.dataset.deleteId;
      button.textContent=label;
      delete button.resetDelete;
    };
    return false;
  }
  function renderStickers(){
    const pack=stickerCurrentPack();
    stickerPacks.replaceChildren();
    for(const p of stickers.current()?.packs||[]){
      const b=document.createElement('button');b.type='button';b.className='sticker-tab';b.role='tab';b.setAttribute('aria-selected',String(p.id===pack.id));
      b.textContent=p.name;b.title=`${p.name}，${p.stickers.length} 个表情`;b.onclick=()=>{stickerPackId=p.id;renderStickers()};stickerPacks.appendChild(b);
    }
    stickerGrid.replaceChildren();
    if(!pack){
      const empty=veilElement('div','sticker-empty');
      const importButton=veilElement('button','','导入表情包');
      importButton.type='button';
      importButton.onclick=()=>{stickerManage=true;renderStickers()};
      empty.append(veilElement('p','','还没有表情包'),importButton);
      stickerGrid.appendChild(empty);
    }
    else if(!pack.stickers.length)stickerGrid.appendChild(veilElement('p','sticker-empty','还没有表情'));
    else for(const s of pack.stickers){
      const tile=document.createElement(stickerManage?'div':'button');tile.className=stickerManage?'sticker-tile':'sticker-cell';tile.title=s.name;
      if(!stickerManage){tile.type='button';tile.setAttribute('aria-label',`发送表情包 ${s.name}`)}
      const img=document.createElement('img');img.alt=s.name;img.loading='lazy';
      stickerUrl(s.file).then(url=>{img.src=url}).catch(()=>{});
      if(stickerManage){
        const name=document.createElement('input');name.value=s.name;name.maxLength=10;name.title='改名，最多 10 字';
        name.onkeydown=e=>{if(e.key==='Enter')name.blur()};
        name.onchange=async()=>{
          if(!await editSticker({action:'rename',id:s.id,name:name.value}))name.value=s.name;
        };
        const del=veilElement('button','sticker-del','×');del.type='button';del.title='删除这张';
        del.onclick=()=>{if(confirmed(del,s.id,'确定？',3000))return editSticker({action:'delete',id:s.id})};
        tile.append(img,name,del);
      }else{
        const label=document.createElement('span');label.textContent=s.name;
        tile.append(img,label);
        tile.onclick=()=>{
          const reason=stickerBlockReason();
          if(reason){stickerSay(reason);return}
          const send=(stickerSend||Promise.resolve()).then(()=>onSticker(`[表情包：${pack.name}/${s.name}]`)).catch(error=>stickerSay(error.message));
          stickerSend=send;sync(true);
          send.then(()=>{if(stickerSend===send){stickerSend=null;sync(false)}});
        };
      }
      stickerGrid.appendChild(tile);
    }
    stickerTools.hidden=!stickerManage;
    const manage=$('sticker-manage');
    manage.title=stickerManage?'完成管理':'管理表情包';
    manage.setAttribute('aria-label',manage.title);
    manage.innerHTML=window.veilIcon(stickerManage?'check':'settings-2',18);
    $('sticker-pack-name').value=pack?.name||'';
  }
  async function openStickerPanel(){
    setPanel('stickers');
    stickerSay('载入中…');
    try{await stickers.load(true)}catch(e){stickerSay(e.message);return}
    stickerSay('');
    renderStickers();
  }
  stickerButton.onclick=()=>{panel==='stickers'?setPanel(null):void openStickerPanel()};
  $('sticker-manage').onclick=()=>{stickerManage=!stickerManage;stickerSay('');renderStickers()};
  $('sticker-add-pack').onclick=async()=>{
    const input=$('sticker-new-pack');if(!input.value.trim())return;
    return editSticker({action:'add_pack',name:input.value},d=>{stickerPackId=d.pack.id;input.value=''});
  };
  $('sticker-rename-pack').onclick=()=>{
    const pack=stickerCurrentPack();
    if(pack)return editSticker({action:'rename_pack',id:pack.id,name:$('sticker-pack-name').value});
  };
  $('sticker-delete-pack').onclick=e=>{
    const pack=stickerCurrentPack();
    if(pack&&confirmed(e.currentTarget,pack.id,`再点一次删除「${pack.name}」和里面的 ${pack.stickers.length} 张`,4000))
      return editSticker({action:'delete_pack',id:pack.id},()=>{stickerPackId=null});
  };
  $('sticker-add-links').onclick=async()=>{
    const pack=stickerCurrentPack(),box=$('sticker-links');
    if(!pack){stickerSay('先新建图集');return}
    if(!box.value.trim())return;
    const button=$('sticker-add-links');button.disabled=true;
    try{
      const parsed=await stickers.write({action:'parse',text:box.value});
      const rows=parsed.rows;let added=0,done=0;const failed=[];
      try{
        for(;done<rows.length;done+=10){
          stickerSay(`下载 ${Math.min(done+10,rows.length)}/${rows.length}…`);
          const d=await stickers.write({action:'add_links',pack:pack.id,rows:rows.slice(done,done+10)});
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
        const dataUrl=await readFile(file);
        await stickers.write({pack:pack.id,name:file.name.replace(/\.[^.]+$/,'').slice(0,10)||'表情',data:dataUrl.slice(dataUrl.indexOf(',')+1)},true);
        ok++;
      }catch(err){bad.push(`${file.name}（${err.message}）`)}
    }
    stickerSay((ok?`上传了 ${ok} 张`:'')+(bad.length?` 没成功：${bad.join('、')}`:''));renderStickers();
  };

  return {
    sync, setPanel, forgetDraft, isOpen:()=>panel!==null||keyboard(),
  };
};
