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
