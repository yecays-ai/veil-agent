// Port of the original VEIL rectangularCropGeometry / ImageCropDialog.
window.chooseWallpaperCrop = async function (source, { width, height, label = '壁纸' }, save) {
  const dialog = document.getElementById('wallpaper-crop');
  const frame = dialog.querySelector('.wallpaper-crop-frame');
  const image = frame.querySelector('img'), zoom = dialog.querySelector('input');
  const submit = dialog.querySelector('[type=submit]'), cancel = dialog.querySelector('[data-cancel]');
  const error = dialog.querySelector('[role=alert]');
  dialog.querySelector('h2').textContent = '调整' + label;
  image.alt = label + '裁剪预览';
  submit.textContent = '保存' + label;
  image.src = source;
  try { await image.decode(); }
  catch { image.removeAttribute('src'); throw new Error('这张图片打不开，请换一张。'); }

  if (!image.naturalWidth || !image.naturalHeight || image.naturalWidth * image.naturalHeight > 40_000_000) {
    image.removeAttribute('src');
    throw new Error('图片尺寸过大，请换一张。');
  }
  const ratio = width / height;
  const maxWidth = Math.min(440, window.innerWidth - 64);
  const maxHeight = Math.max(80, window.innerHeight - 230);
  const w = Math.min(maxWidth, maxHeight * ratio), h = w / ratio;
  frame.style.width = w + 'px';
  frame.style.height = h + 'px';
  const iw = image.naturalWidth, ih = image.naturalHeight;
  let x = 0, y = 0, scale, drag;
  zoom.value = '1';
  function render() {
    scale = Math.max(w / iw, h / ih) * Number(zoom.value);
    const limitX = Math.max(0, (iw * scale - w) / 2);
    const limitY = Math.max(0, (ih * scale - h) / 2);
    x = Math.max(-limitX, Math.min(limitX, x));
    y = Math.max(-limitY, Math.min(limitY, y));
    image.style.width = iw * scale + 'px';
    image.style.height = ih * scale + 'px';
    image.style.transform = 'translate(-50%, -50%) translate(' + x + 'px,' + y + 'px)';
  }
  return new Promise(resolve => {
    const events = new AbortController(), opts = { signal: events.signal };
    function finish(value) {
      events.abort();
      dialog.close();
      image.removeAttribute('src');
      resolve(value);
    }
    cancel.addEventListener('click', () => finish(null), opts);
    dialog.addEventListener('cancel', event => { event.preventDefault(); if (!submit.disabled) finish(null); }, opts);
    zoom.addEventListener('input', render, opts);
    frame.addEventListener('pointerdown', event => {
      if (!event.isPrimary || event.button !== 0 || submit.disabled) return;
      frame.setPointerCapture(event.pointerId);
      drag = { id: event.pointerId, x: x - event.clientX, y: y - event.clientY };
    }, opts);
    frame.addEventListener('pointermove', event => {
      if (drag?.id !== event.pointerId || submit.disabled) return;
      x = drag.x + event.clientX; y = drag.y + event.clientY; render();
    }, opts);
    frame.addEventListener('lostpointercapture', () => { drag = null; }, opts);
    dialog.querySelector('form').addEventListener('submit', async event => {
      event.preventDefault();
      for (const control of [submit, cancel, zoom]) control.disabled = true;
      error.hidden = true;
      try {
        const canvas = document.createElement('canvas');
        const density = Math.min(2048 / Math.max(w, h), 1 / scale);
        canvas.width = Math.max(1, Math.round(w * density));
        canvas.height = Math.max(1, Math.round(h * density));
        const context = canvas.getContext('2d');
        context.fillStyle = '#fff';
        context.fillRect(0, 0, canvas.width, canvas.height);
        context.drawImage(image, (iw - w / scale) / 2 - x / scale, (ih - h / scale) / 2 - y / scale,
          w / scale, h / scale, 0, 0, canvas.width, canvas.height);
        let dataUrl;
        for (const quality of [.88, .74, .60, .46]) {
          dataUrl = canvas.toDataURL('image/jpeg', quality);
          if (dataUrl.length <= 6_990_000) break;
        }
        if (dataUrl.length > 6_990_000) throw new Error('图片压缩后仍过大，请裁小一点。');
        await save(dataUrl);
        finish(dataUrl);
      } catch (reason) {
        error.textContent = reason.message || label + '没有保存，请重试。';
        error.hidden = false;
      } finally {
        for (const control of [submit, cancel, zoom]) control.disabled = false;
      }
    }, opts);
    error.hidden = true;
    render();
    dialog.showModal();
  });
};

function bindAppearance({$,notify}){
  const APPEARANCE_KEY='veil-desktop-appearance-v1';
  const appearanceDefaults={windowOpacity:88,pageOpacity:{chat:88,activity:88,context:88,memory:88,mcp:88,more:88},bubbleOpacity:90,backgroundOpacity:100,petSize:320};
  function clampSetting(value,min,max,fallback){const n=Number(value);return Number.isFinite(n)?Math.max(min,Math.min(max,Math.round(n))):fallback}
  function loadAppearance(){
    try{
      const saved=JSON.parse(localStorage.getItem(APPEARANCE_KEY)||'{}');
      const pageOpacity={};
      for(const page of ['chat','activity','context','memory','mcp','more'])pageOpacity[page]=clampSetting(saved.pageOpacity?.[page],20,100,clampSetting(saved.windowOpacity,20,100,88));
      return {windowOpacity:clampSetting(saved.windowOpacity,20,100,88),pageOpacity,
        bubbleOpacity:clampSetting(saved.bubbleOpacity,55,100,90),backgroundOpacity:clampSetting(saved.backgroundOpacity,0,100,100),petSize:clampSetting(saved.petSize,160,720,320)};
    }catch{return {...appearanceDefaults}}
  }
  let appearance=loadAppearance();
  function storeAppearance(){try{localStorage.setItem(APPEARANCE_KEY,JSON.stringify(appearance))}catch{}}
  function applyAppearance(){
    document.documentElement.style.setProperty('--window-alpha',String(appearance.windowOpacity/100));
    document.documentElement.style.setProperty('--bubble-alpha',String(appearance.bubbleOpacity/100));
    document.documentElement.style.setProperty('--background-opacity',String(appearance.backgroundOpacity/100));
    if(window.veilMobile)document.documentElement.style.setProperty('--phone-chat-shade',String(appearance.pageOpacity.chat/100));
    for(const page of ['chat','activity','context','memory','mcp','more']){
      document.querySelector(`[data-page-view="${page}"]`)?.style.setProperty('--view-alpha',String(appearance.pageOpacity[page]/100));
      $(`${page}-opacity`).value=String(appearance.pageOpacity[page]);$(`${page}-opacity-value`).value=appearance.pageOpacity[page]+'%';
    }
    $('window-opacity').value=String(appearance.windowOpacity);$('window-opacity-value').value=appearance.windowOpacity+'%';
    $('bubble-opacity').value=String(appearance.bubbleOpacity);$('bubble-opacity-value').value=appearance.bubbleOpacity+'%';
    $('background-opacity').value=String(appearance.backgroundOpacity);$('background-opacity-value').value=appearance.backgroundOpacity+'%';
    $('pet-size').value=String(appearance.petSize);$('pet-size-value').value=appearance.petSize+' px';
  }
  applyAppearance();
  window.addEventListener('storage',event=>{
    if(event.key===APPEARANCE_KEY){appearance=loadAppearance();applyAppearance()}
    if(event.key===`${APPEARANCE_KEY}-css`){try{$('custom-css').value=event.newValue||'';applyCustomCSS(event.newValue||'')}catch{}}
  });
  $('open-budget-settings').onclick=()=>window.veilWorkspace.go('workspace-budget');
  function setAllWindowOpacity(value){
    appearance.windowOpacity=clampSetting(value,20,100,88);
    for(const page of ['chat','activity','context','memory','mcp','more'])appearance.pageOpacity[page]=appearance.windowOpacity;
    applyAppearance();
    storeAppearance()
  }
  $('window-opacity').oninput=()=>setAllWindowOpacity($('window-opacity').value);
  for(const page of ['chat','activity','context','memory','mcp','more'])$(`${page}-opacity`).oninput=()=>{appearance.pageOpacity[page]=clampSetting($(`${page}-opacity`).value,20,100,88);applyAppearance();storeAppearance()};
  $('bubble-opacity').oninput=()=>{appearance.bubbleOpacity=clampSetting($('bubble-opacity').value,55,100,90);applyAppearance();storeAppearance()};
  $('background-opacity').oninput=()=>{appearance.backgroundOpacity=clampSetting($('background-opacity').value,0,100,100);applyAppearance();storeAppearance()};
  $('pet-size').oninput=()=>{appearance.petSize=clampSetting($('pet-size').value,160,720,320);$('pet-size-value').value=appearance.petSize+' px';storeAppearance()};
  $('pet-size').onchange=()=>window.veilDesktop.setPetSize(appearance.petSize);
  window.veilDesktop.petSize().then(size=>{if(Number.isFinite(size)){appearance.petSize=clampSetting(size,160,720,320);applyAppearance();storeAppearance()}}).catch(()=>{});
  function setBackground(dataUrl,name){
    document.documentElement.style.setProperty('--user-background',dataUrl?`url("${dataUrl}")`:'none');
    $('background-name').textContent=name||'还没选图片';$('clear-background').disabled=!dataUrl;
  }
  window.veilDesktop.getBackground().then(dataUrl=>setBackground(dataUrl,dataUrl?'已保存的背景图片':'' )).catch(()=>setBackground(null,''));
  $('choose-background').onclick=async()=>{
    const button=$('choose-background');
    button.disabled=true;
    try{
      const selected=await window.veilDesktop.chooseBackground();
      if(!selected)return;
      if(selected.file?.size>25*1024*1024)throw new Error('请选小于 25 MB 的图片。');
      const url=selected.file?URL.createObjectURL(selected.file):selected.dataUrl;
      try{
        const viewport={width:window.innerWidth,height:window.innerHeight};
        if(window.veilMobile&&(navigator.standalone||matchMedia('(display-mode: standalone)').matches)){
          viewport.height=Math.max(viewport.height,document.body.clientHeight);
        }
        const dataUrl=await window.chooseWallpaperCrop(url,viewport,window.veilDesktop.saveBackground);
        if(dataUrl){setBackground(dataUrl,selected.name);notify('背景图已保存')}
      }finally{if(selected.file)URL.revokeObjectURL(url)}
    }catch(error){notify(error.message||'背景图读取失败','error')}
    finally{button.disabled=false}
  };
  $('clear-background').onclick=async()=>{if(await window.veilDesktop.clearBackground()){setBackground(null,'');notify('背景图已移除')}};
  function applyCustomCSS(value){
    const css=String(value||'');
    if(css.length>20000||/@import\b|url\s*\(|expression\s*\(|-moz-binding|behavior\s*:/i.test(css))throw new Error('CSS 不能加载外部资源或脚本');
    $('custom-style').textContent=css;
  }
  try{$('custom-css').value=localStorage.getItem(`${APPEARANCE_KEY}-css`)||'';applyCustomCSS($('custom-css').value)}catch{$('custom-css').value=''}
  window.veilDesktop?.getCustomCss?.().then(css=>{
    const value=typeof css==='string'?css:css?.text;
    if(typeof value==='string'){
      try{applyCustomCSS(value);$('custom-css').value=value}catch{}
    }
  }).catch(()=>{});
  window.veilDesktop?.onCustomCssChanged?.(css=>{
    if(typeof css!=='string')return;
    try{applyCustomCSS(css);if($('custom-css'))$('custom-css').value=css}catch{}
  });
  $('apply-css').onclick=async()=>{
    try{
      applyCustomCSS($('custom-css').value);
      localStorage.setItem(`${APPEARANCE_KEY}-css`,$('custom-css').value);
      if(window.veilDesktop?.saveCustomCss)await window.veilDesktop.saveCustomCss($('custom-css').value);
      notify('CSS 已保存');
    }catch(error){notify(error.message,'error')}
  };
  async function openCustomCssFile(){
    try{if(!await window.veilDesktop.openCustomCss())throw new Error()}
    catch{notify('打开 CSS 文件失败','error')}
  }
  $('open-custom-css-file')?.addEventListener('click',openCustomCssFile);
  $('reload-custom-css')?.addEventListener('click',async()=>{
    try{
      const css=await window.veilDesktop.getCustomCss();
      if(css?.blocked||typeof css?.text!=='string')throw new Error('CSS 文件无效或无法读取');
      applyCustomCSS(css.text);$('custom-css').value=css.text;notify('已从文件重载 CSS');
    }catch(error){notify(error.message,'error')}
  });
  $('reset-appearance').onclick=async()=>{
    appearance={...appearanceDefaults,pageOpacity:{...appearanceDefaults.pageOpacity}};
    applyAppearance();
    storeAppearance();
    window.veilDesktop.setPetSize(appearance.petSize);
    $('custom-css').value='';
    $('custom-style').textContent='';
    localStorage.removeItem(`${APPEARANCE_KEY}-css`);
    await window.veilDesktop?.resetCustomCss?.().catch(()=>{
    });
    await window.veilDesktop.clearBackground();
    setBackground(null,'');
    notify('已恢复默认')
  };
}
