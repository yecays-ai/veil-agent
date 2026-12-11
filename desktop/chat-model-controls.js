'use strict';
// Shared model chooser and parameter widgets. No network or model settings storage.
(() => {
  const byId = id => document.getElementById(id);
  const sheet = byId('model-picker');
  const chooser = byId('model-picker-choice');
  let tom = null;
  sheet.addEventListener('close', () => { if (!sheet.open) { tom?.destroy(); tom = null; } });
  window.openVeilModelPicker = (title, choices, selected, choose) => {
    if (sheet.open) return;
    tom?.destroy();
    byId('model-picker-title').textContent = title;
    chooser.replaceChildren();
    const options = choices.map((entry,index) => ({...entry, index:String(index), current:entry.value === selected}));
    const optgroups = [...new Set(options.map(entry => entry.group))].map(group => ({value:group,label:group}));
    tom = new window.TomSelect(chooser, {
      options, optgroups, valueField:'index', labelField:'name', searchField:['name','group'],
      optgroupField:'group', lockOptgroupOrder:true, maxOptions:null, maxItems:1,
      placeholder:'搜索模型或渠道', hideSelected:false, openOnFocus:true,
      render:{
        option(entry, escape) {
          return '<div class="model-picker-option"><span>' + escape(entry.name)
            + (entry.note ? '<small>' + escape(entry.note) + '</small>' : '')
            + '</span>' + (entry.current ? '<span aria-label="当前使用">✓</span>' : '') + '</div>';
        },
        no_results() { return '<div class="model-picker-empty">没找到匹配的模型</div>'; },
      },
      onChange(index) {
        if (index === '' || !options[index]) return;
        const value = options[index].value;
        sheet.close();
        choose(value);
      },
    });
    tom.control_input.setAttribute('aria-label','搜索模型或渠道');
    sheet.showModal();
    tom.open();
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
