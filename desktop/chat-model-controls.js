'use strict';
// Shared model chooser and parameter widgets. No network or model settings storage.
(() => {
  const byId = id => document.getElementById(id);
  const sheet = byId('model-picker');
  const search = byId('model-picker-search');
  const results = byId('model-picker-results');
  const viewport = window.visualViewport;
  const fitPhone = () => {
    if (!sheet.open || !document.documentElement.classList.contains('mobile') || !viewport) return;
    sheet.style.setProperty('--picker-top', viewport.offsetTop + 'px');
    sheet.style.setProperty('--picker-height', viewport.height + 'px');
  };
  viewport?.addEventListener('resize', fitPhone);
  viewport?.addEventListener('scroll', fitPhone);
  sheet.addEventListener('close', () => {
    if (sheet.open) return;
    search.oninput = null;
    results.replaceChildren();
  });
  window.openVeilModelPicker = (title, choices, selected, choose) => {
    if (sheet.open) return;
    byId('model-picker-title').textContent = title;
    search.value = '';
    const groups = new Map();
    for (const entry of choices) {
      if (!groups.has(entry.group)) {
        const group = document.createElement('section');
        const heading = document.createElement('h3');
        heading.textContent = entry.group;
        group.append(heading);
        groups.set(entry.group, group);
      }
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'model-picker-option';
      const label = document.createElement('span');
      label.textContent = entry.name;
      if (entry.note) {
        const note = document.createElement('small');
        note.textContent = entry.note;
        label.append(note);
      }
      button.append(label);
      if (entry.value === selected) {
        button.setAttribute('aria-current','true');
        const tick = document.createElement('span');
        tick.textContent = '✓';
        tick.setAttribute('aria-hidden','true');
        button.append(tick);
      }
      button.onclick = () => { sheet.close(); choose(entry.value); };
      button.dataset.search = (entry.name + ' ' + entry.group).toLowerCase();
      groups.get(entry.group).append(button);
    }
    const empty = document.createElement('p');
    empty.className = 'model-picker-empty';
    empty.textContent = '没找到匹配的模型';
    results.replaceChildren(...groups.values(),empty);
    search.oninput = () => {
      const terms = search.value.toLowerCase().trim().split(/\s+/);
      let any = false;
      for (const group of groups.values()) {
        let match = false;
        for (const button of group.querySelectorAll('button')) {
          button.hidden = !terms.every(term => button.dataset.search.includes(term));
          match ||= !button.hidden;
        }
        group.hidden = !match;
        any ||= match;
      }
      empty.hidden = any;
      results.scrollTop = 0;
    };
    search.oninput();
    sheet.showModal();
    fitPhone();
  };
  window.pickFromVeilSelect = select => {
    const choices = [...select.options].filter(option => !option.disabled).map(option => ({
      value:option.value, name:option.dataset.modelName || option.textContent,
      group:option.dataset.modelGroup || '跟随与关闭', note:option.dataset.modelNote || '',
    }));
    window.openVeilModelPicker('选择模型', choices, select.value, id => {
      if (id === select.value) return;
      select.value = id;
      select.dispatchEvent(new Event('change',{bubbles:true}));
    });
  };
  const parameters = ['temperature','top-p'].map(id => {
    const field = byId('model-advanced-' + id);
    const track = byId('model-slider-' + id);
    const reset = byId('model-default-' + id);
    const max = Number(field.max);
    const slider = window.noUiSlider.create(track, {
      range:{min:0,max}, start:max/2, step:0.01, connect:'lower',
      handleAttributes:[{'aria-label':field.getAttribute('aria-label')}],
    });
    const sync = () => {
      const blank = field.value === '';
      slider.set(blank ? max/2 : Number(field.value));
      track.classList.toggle('uses-default',blank);
      reset.disabled = blank;
    };
    const setFromSlider = (_, index, values) => {
      field.value = String(Math.round(values[index] * 100) / 100);
      track.classList.remove('uses-default');
      reset.disabled = false;
    };
    slider.on('slide',setFromSlider);
    slider.on('change',setFromSlider);
    field.addEventListener('input',sync);
    reset.onclick = () => { field.value = ''; sync(); };
    return sync;
  });
  window.syncVeilModelParameters = () => parameters.forEach(sync => sync());
})();

function bindSelectControls(){
  const veilSelectState=new WeakMap();
  let veilSelectCurrent=null;
  const menu=veilElement('div','veil-select-menu');
  menu.id='veil-select-options';
  menu.setAttribute('role','listbox');
  document.body.append(menu);

  function syncVeilSelect(select){
    const state=veilSelectState.get(select);if(!state)return;
    const option=select.selectedOptions[0];
    state.trigger.textContent=option?.textContent||'请选择';
    state.trigger.disabled=select.disabled;
    if(veilSelectCurrent!==select)return;
    menu.replaceChildren(...[...select.options].map((item,index)=>{
      const button=document.createElement('button');
      button.type='button';
      button.className='veil-select-option';
      button.role='option';
      button.textContent=item.textContent;
      button.disabled=item.disabled;
      button.setAttribute('aria-selected',String(index===select.selectedIndex));
      button.onclick=()=>{
        select.selectedIndex=index;
        select.dispatchEvent(new Event('input',{bubbles:true}));
        select.dispatchEvent(new Event('change',{bubbles:true}));
        closeVeilSelect(true);
      };
      return button;
    }));
  }
  function closeVeilSelect(restoreFocus=false){
    if(!veilSelectCurrent)return;
    const state=veilSelectState.get(veilSelectCurrent);
    state.trigger.setAttribute('aria-expanded','false');
    menu.classList.remove('open');
    menu.replaceChildren();
    if(restoreFocus)state.trigger.focus();
    veilSelectCurrent=null}
  function openVeilSelect(select,focusSelected=false){
    closeVeilSelect();
    const state=veilSelectState.get(select);
    if(!state||select.disabled)return;
    if(select.hasAttribute('data-model-picker'))return window.pickFromVeilSelect(select);
    veilSelectCurrent=select;
    syncVeilSelect(select);
    const trigger=state.trigger,rect=trigger.getBoundingClientRect();
    menu.style.minWidth=Math.max(rect.width,Math.min(360,Math.max(...[...select.options].map(option=>[...option.textContent].length*8+32),240)) )+'px';
    menu.classList.add('open');
    menu.style.left=Math.max(8,Math.min(rect.left,innerWidth-menu.offsetWidth-8))+'px';
    const menuHeight=menu.offsetHeight,top=rect.bottom+6+menuHeight>innerHeight-8?Math.max(8,rect.top-menuHeight-6):rect.bottom+6;
    menu.style.top=top+'px';
    trigger.setAttribute('aria-expanded','true');
    if(focusSelected)(menu.querySelector('[aria-selected="true"]')||menu.querySelector('.veil-select-option'))?.focus()}
  function enhanceVeilSelect(select){
    if(!select.isConnected||veilSelectState.has(select))return;
    const trigger=document.createElement('button');
    trigger.type='button';
    trigger.className='veil-select-trigger';
    trigger.setAttribute('aria-haspopup',select.hasAttribute('data-model-picker')?'dialog':'listbox');
    trigger.setAttribute('aria-expanded','false');
    trigger.setAttribute('aria-label',select.getAttribute('aria-label')||select.closest('label')?.childNodes[0]?.textContent?.trim()||select.parentElement?.textContent?.replace(select.textContent,'').trim()||'选择');
    trigger.setAttribute('aria-controls',select.hasAttribute('data-model-picker')?'model-picker':menu.id);
    const wrapper=document.createElement('span');
    wrapper.className='veil-select';
    const parent=select.parentElement;
    select.classList.add('veil-select-native');
    select.setAttribute('aria-hidden','true');
    select.tabIndex=-1;
    if(parent.tagName==='LABEL'){
      parent.append(wrapper);
      parent.after(select);
    }else select.after(wrapper);
    wrapper.append(trigger);
    const state={trigger};
    veilSelectState.set(select,state);
    trigger.onclick=()=>veilSelectCurrent===select?closeVeilSelect():openVeilSelect(select);
    trigger.onkeydown=event=>{
      if(event.key==='ArrowDown'||event.key==='ArrowUp'){
        event.preventDefault();
        openVeilSelect(select,true);
      }else if(event.key==='Escape')closeVeilSelect();
    };
    select.addEventListener('change',()=>syncVeilSelect(select));
    syncVeilSelect(select)}

  menu.onkeydown=event=>{
    const options=[...menu.querySelectorAll('.veil-select-option:not(:disabled)')];
    const index=options.indexOf(document.activeElement);
    if(event.key==='ArrowDown'||event.key==='ArrowUp'){
      event.preventDefault();
      const target=index+(event.key==='ArrowDown'?1:-1);
      options[Math.max(0,Math.min(options.length-1,target))]?.focus();
    }else if(event.key==='Home'||event.key==='End'){
      event.preventDefault();
      options[event.key==='Home'?0:options.length-1]?.focus();
    }else if(event.key==='Escape'){
      event.preventDefault();
      closeVeilSelect(true);
    }else if(event.key==='Tab')closeVeilSelect();
  };

  function enhanceVeilSelects(root=document){if(root.matches?.('select'))enhanceVeilSelect(root);root.querySelectorAll?.('select').forEach(enhanceVeilSelect)}
  enhanceVeilSelects();
  new MutationObserver(records=>{
    if(veilSelectCurrent&&!veilSelectCurrent.isConnected)closeVeilSelect();
    const dirty=new Set();
    for(const record of records){
      const select=record.target.closest?.('select');
      if(select)dirty.add(select);
      else for(const node of record.addedNodes){
        if(node.nodeType===Node.ELEMENT_NODE)enhanceVeilSelects(node);
      }
    }
    dirty.forEach(syncVeilSelect);
  }).observe(document.body,{childList:true,subtree:true,attributes:true,attributeFilter:['disabled','label','value']});
  document.addEventListener('click',event=>{if(!veilSelectCurrent)return;const state=veilSelectState.get(veilSelectCurrent);if(!menu.contains(event.target)&&!state.trigger.contains(event.target))closeVeilSelect()});
  window.addEventListener('resize',()=>closeVeilSelect());window.addEventListener('scroll',()=>closeVeilSelect(),true);
  return syncVeilSelect;
}
