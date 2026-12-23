'use strict';
// Unified model settings for Desktop & iPhone: provider-grouped cards, role routing, and preset chips.
window.createVeilModelSettings = function ({$, api, add, syncVeilSelect, isStopping}) {
  let modelsView=null,modelsSignature='',editingEndpoint=null,editingModel=null,editingBuiltin=null,modelBilling='call',modelsSaving=false;
  const fetchedModelsByEndpoint={};
  const modelName=m=>(m.label||m.model)+(m.builtin?'':' · '+m.endpoint_name);
  const modelPrice=m=>m.billing==='call'
    ? (m.cny_per_call!=null?`每次 ¥${m.cny_per_call}`:'')
    : (m.input_cny_per_million!=null||m.output_cny_per_million!=null?`输入 ¥${m.input_cny_per_million??0} / 输出 ¥${m.output_cny_per_million??0}`:'');
  const roleSelectors={peter:['use-peter'],autonomy:['use-autonomy'],delegate:['use-delegate'],
    background:['use-background'],glance:['use-glance'],image_gen:['use-image-gen']};
  const customModels=()=>modelsView.models.filter(m=>!m.builtin);
  const quickReasoning=$('chat-reasoning-level');
  quickReasoning.replaceChildren(...Array.from($('model-advanced-reasoning').options,o=>o.cloneNode(true)));
  function syncQuickReasoning(view){
    const model=view?.models.find(m=>m.id===view.use.peter);
    $('chat-reasoning-quick').hidden=!model?.thinking||model.protocol==='gemini_native';
    quickReasoning.value=view?.request_options?.peter?.reasoning_effort||'';
    quickReasoning.disabled=modelsSaving||isStopping();syncVeilSelect(quickReasoning);
  }
  quickReasoning.onchange=async()=>{
    const values={},effort=quickReasoning.value,previous=modelsView.request_options?.peter||{};
    for(const key of ['temperature','top_p','max_tokens'])if(Object.hasOwn(previous,key))values[key]=previous[key];
    if(effort)values.reasoning_effort=effort;else delete values.reasoning_effort;
    await saveModels({request_parameters:{role:'peter',values}},'推理强度已保存，下次请求生效。');
    syncQuickReasoning(modelsView);
  };
  const provider=$('chat-provider-select'),chips=$('chat-model-chips'),currentLabel=$('chat-current-model');
  let lastChatModel=null;
  const modelGroup=m=>m.builtin?'builtin':m.endpoint;
  provider.onchange=()=>renderModelChips(modelsView);
  function renderModelChips(view){
    const active=view?.use.peter,models=view?.models||[],current=models.find(m=>m.id===active);
    const groups=new Map(models.map(m=>[modelGroup(m),m.builtin?'内置':m.endpoint_name]));
    let group=provider.value;
    if(active!==lastChatModel||!groups.has(group))group=current?modelGroup(current):groups.keys().next().value||'';
    lastChatModel=active;
    provider.replaceChildren(...Array.from(groups,([id,name])=>modelOption(id,name)));
    provider.value=group;provider.disabled=!groups.size;syncVeilSelect(provider);
    currentLabel.hidden=!current||modelGroup(current)===group;
    currentLabel.textContent=current?'当前 '+(current.label||current.model):'';currentLabel.title=current?modelName(current):'';
    chips.replaceChildren(...models.filter(m=>modelGroup(m)===group).map(m=>{
      const chip=actionBtn(m.label||m.model,()=>useModel('peter',m.id));
      chip.dataset.modelId=m.id;chip.setAttribute('aria-pressed',String(m.id===active));chip.title=modelName(m)+(m.key_set?'':'（未配置 Key）');
      chip.disabled=modelsSaving||isStopping()||!m.key_set;return chip;
    }));
    if(!groups.size)chips.textContent='未配置模型';
  }
  function syncModelChips(){for(const chip of chips.children)chip.disabled=modelsSaving||isStopping()||!modelsView?.models.find(m=>m.id===chip.dataset.modelId)?.key_set}
  function modelOption(value,label){const o=document.createElement('option');o.value=value;o.textContent=label;return o}
  function actionBtn(label,onClick,danger=false){
    const b=document.createElement('button');b.type='button';b.textContent=label;
    if(danger){b.className='danger';b.onclick=()=>{if(b.dataset.confirm)onClick();else{b.dataset.confirm='1';b.textContent='确认删除';setTimeout(()=>{delete b.dataset.confirm;b.textContent=label},4000)}}}
    else b.onclick=onClick;
    return b;
  }
  function fillModelSelect(select,view,value,role){
    if(!select)return;
    const options=view.models.map(m=>{
      const o=modelOption(m.id,modelName(m)+(m.key_set?'':'（没有 Key）'));
      Object.assign(o.dataset,{modelName:m.label||m.model,modelGroup:m.builtin?'内置':m.endpoint_name,modelNote:m.key_set?'':'未配置 Key'});
      return o;
    });
    if(role==='autonomy'||role==='glance')options.unshift(modelOption('follow-chat','跟随聊天模型'));
    if(role==='delegate')options.unshift(modelOption('','跟随聊天模型'));
    else if(role==='image_gen')options.unshift(modelOption('','未配置（关闭）'));
    else if(!value){const p=modelOption('','请选择模型');p.disabled=true;options.unshift(p)}
    select.replaceChildren(...options);select.value=value;syncVeilSelect(select);
  }
  function modelRow(m,onEdit,onDelete){
    const row=document.createElement('div');row.className='provider-model-row';
    const info=document.createElement('div');
    const title=document.createElement('strong');title.textContent=m.label||m.model;
    if(m.protocol==='gemini_native'){const badge=document.createElement('span');badge.className='model-badge';badge.textContent='Gemini 原生';title.append(badge)}
    const sub=document.createElement('small');
    const price=modelPrice(m);
    sub.textContent=[m.model,price,m.builtin?'输入 '+m.max_input_tokens:'思考'+(m.thinking?'开':'关')].filter(Boolean).join(' · ');
    info.append(title,sub);
    const acts=document.createElement('div');acts.className='tool-row';
    if(onEdit)acts.append(actionBtn('编辑',onEdit));
    if(onDelete)acts.append(actionBtn('删除',onDelete,true));
    row.append(info,acts);return row;
  }
  function renderProviderCards(view){
    const epBox=$('endpoint-list'),builtBox=$('model-list');
    epBox.replaceChildren();builtBox.replaceChildren();
    if(!view.endpoints.length){const p=document.createElement('p');p.className='muted';p.textContent='还没有中转站接口，点上方「+ 添加中转站」即可新增。';epBox.append(p)}
    for(const e of view.endpoints){
      const card=document.createElement('div');card.className='provider-card';
      const head=document.createElement('div');head.className='provider-card-head';
      const info=document.createElement('div');
      const title=document.createElement('strong');title.textContent=e.name;
      const sub=document.createElement('small');sub.textContent=e.base_url+' · '+(e.key_set?'Key 已保存 '+e.key_hint:'未填 Key');
      info.append(title,sub);
      const acts=document.createElement('div');acts.className='tool-row';
      acts.append(actionBtn('+ 模型',()=>openModelForm(null,e.id)),actionBtn('编辑',()=>openEndpointForm(e)),
        actionBtn('删除',()=>{delete fetchedModelsByEndpoint[e.id];saveCatalog({endpoints:view.endpoints.filter(x=>x.id!==e.id),models:customModels().filter(m=>m.endpoint!==e.id)},'接口已删除。')},true));
      head.append(info,acts);card.append(head);
      const list=view.models.filter(m=>!m.builtin&&m.endpoint===e.id);
      if(list.length){
        const group=document.createElement('div');group.className='provider-models';
        for(const m of list)group.append(modelRow(m,()=>openModelForm(m),()=>saveCatalog({models:customModels().filter(x=>x.id!==m.id)},'模型已删除。')));
        card.append(group);
      }
      epBox.append(card);
    }
    const builtins=view.models.filter(m=>m.builtin);
    if(builtins.length){
      const card=document.createElement('div');card.className='provider-card';
      const head=document.createElement('div');head.className='provider-card-head';
      const title=document.createElement('strong');title.textContent='内置模型';head.append(title);card.append(head);
      const group=document.createElement('div');group.className='provider-models';
      for(const m of builtins)group.append(modelRow(m,()=>openBuiltinForm(m),null));
      card.append(group);builtBox.append(card);
    }
  }
  function renderModels(view){
    const card=$('models-card');
    if(!view){card.hidden=true;renderModelChips(null);syncQuickReasoning(null);return}
    card.hidden=false;syncModelChips();syncQuickReasoning(view);
    const signature=JSON.stringify(view);
    if(signature===modelsSignature)return;
    modelsSignature=signature;modelsView=view;renderModelChips(view);
    for(const [role,ids] of Object.entries(roleSelectors)){
      for(const id of ids)fillModelSelect($(id),view,(role==='delegate'||role==='image_gen')?(view.use[role]||''):view.use[role],role);
    }
    $('models-migration').textContent=view.migration_notice||'';$('models-migration').hidden=!view.migration_notice;
    renderProviderCards(view);
    $('add-model').disabled=!view.endpoints.length;
    renderFallbacks();renderAdvanced();
  }
  function renderFallbacks(){
    const list=$('model-fallback-list'),view=modelsView,selected=view.authorized_models||[],addBtn=$('model-fallback-add');
    const choices=view.models.filter(m=>m.key_set&&!selected.includes(m.id)).map(m=>({value:m.id,name:m.label||m.model,group:m.builtin?'内置':m.endpoint_name,note:''}));
    addBtn.disabled=modelsSaving||!choices.length;
    const setBackup=(id,enabled)=>saveModels({fallback:{id,enabled}});
    addBtn.onclick=()=>window.openVeilModelPicker('添加备用模型',choices,null,id=>setBackup(id,true));
    list.replaceChildren(...selected.map((id,i)=>{
      const m=view.models.find(x=>x.id===id),row=document.createElement('li'),lbl=document.createElement('span');
      lbl.textContent=(i+1)+'. '+(m?modelName(m):id)+(m&&!m.key_set?' · 未配置 Key':'');
      const rm=actionBtn('移除',()=>setBackup(id,false));rm.disabled=modelsSaving;
      row.append(lbl,rm);return row;
    }));
    if(!selected.length){const row=document.createElement('li');row.textContent='未设置备用模型';list.append(row)}
  }
  const saveCatalog=({endpoints=modelsView.endpoints,models=customModels()},notice)=>saveModels({endpoints,models},notice);
  function populateProtocolOptions(prefix,model){
    for(const [suffix,val] of [['-wake-boundary',typeof model?.requires_user_wake==='boolean'?String(model.requires_user_wake):''],['-story-thinking',model?.story_thinking||'']]){
      const el=$(prefix+suffix);if(el){el.value=val;syncVeilSelect(el)}
    }
  }
  function readProtocolOptions(prefix){
    const wake=$(prefix+'-wake-boundary')?.value||'',story=$(prefix+'-story-thinking')?.value||'';
    return {...(wake?{requires_user_wake:wake==='true'}:{}),...(story?{story_thinking:story}:{})};
  }
  function openBuiltinForm(m){
    editingBuiltin=m;$('builtin-model-form').hidden=false;$('builtin-model-title').textContent=m.label;
    $('builtin-model-key-env').textContent='API Key '+(m.key_set?'已保存':'尚未填写')+' · '+m.api_key_env;$('builtin-model-key').value='';
    for(const [id,val] of [['name',m.model],['url',m.base_url],['max-input',m.max_input_tokens],['max-output',m.max_output_tokens??''],
      ['input-price',m.input_cny_per_million],['cached-price',m.cached_input_cny_per_million],['output-price',m.output_cny_per_million]])$('builtin-model-'+id).value=val;
    $('builtin-model-reset').hidden=!m.overridden;$('builtin-model-thinking').checked=m.thinking==='enabled';
    for(const [id,val] of [['reasoning-field',m.reasoning_field||''],['protocol',m.protocol||'openai']]){const el=$('builtin-model-'+id);if(el){el.value=val;syncVeilSelect(el)}}
    populateProtocolOptions('builtin-model',m);$('builtin-model-name').focus();
  }
  const closeBuiltinForm=()=>{$('builtin-model-form').hidden=true;editingBuiltin=null};
  $('builtin-model-cancel').onclick=closeBuiltinForm;
  $('builtin-model-reset').onclick=async()=>{if(!editingBuiltin)return;const builtin_overrides={...modelsView.builtin_overrides};delete builtin_overrides[editingBuiltin.endpoint_name];if(await saveModels({builtin_overrides},'内置模型已恢复默认。'))closeBuiltinForm()};
  $('builtin-model-form').onsubmit=async ev=>{
    ev.preventDefault();if(!editingBuiltin)return;
    const next={model:$('builtin-model-name').value,base_url:$('builtin-model-url').value,max_input_tokens:Number($('builtin-model-max-input').value),
      thinking:$('builtin-model-thinking').checked?'enabled':'disabled',input_cny_per_million:$('builtin-model-input-price').value,
      cached_input_cny_per_million:$('builtin-model-cached-price').value,output_cny_per_million:$('builtin-model-output-price').value,
      reasoning_field:$('builtin-model-reasoning-field').value,protocol:$('builtin-model-protocol')?.value||'openai',...readProtocolOptions('builtin-model')};
    const prev=modelsView.builtin_overrides[editingBuiltin.endpoint_name];
    if(prev?.input_modalities&&next.model===editingBuiltin.model&&next.base_url===editingBuiltin.base_url&&next.protocol===(editingBuiltin.protocol||'openai'))next.input_modalities=prev.input_modalities;
    if($('builtin-model-max-output').value)next.max_output_tokens=Number($('builtin-model-max-output').value);
    const changes={builtin_overrides:{...modelsView.builtin_overrides,[editingBuiltin.endpoint_name]:next}};
    if($('builtin-model-key').value)changes.builtin_keys={[editingBuiltin.endpoint_name]:$('builtin-model-key').value};
    if(await saveModels(changes,'内置模型已保存。'))closeBuiltinForm();
  };
  function showAdvanced(opts={}){
    $('model-advanced-temperature').value=opts.temperature??'';$('model-advanced-top-p').value=opts.top_p??'';
    $('model-advanced-max-tokens').value=opts.max_tokens??'';$('model-advanced-reasoning').value=opts.reasoning_effort||'';
    if($('model-advanced-body'))$('model-advanced-body').value=JSON.stringify(opts.extra_body||{},null,2);
    if($('model-advanced-headers'))$('model-advanced-headers').value=JSON.stringify(opts.extra_headers||{},null,2);
    syncVeilSelect($('model-advanced-reasoning'));window.syncVeilModelParameters?.();
  }
  function renderPresetChips(){
    const box=$('model-preset-chips');if(!box)return;
    const presets=modelsView.presets||{},names=Object.keys(presets);
    if(!names.length){const s=document.createElement('span');s.className='muted';s.textContent='暂无预设（调好参数后可在下方存为预设）';box.replaceChildren(s);return}
    box.replaceChildren(...names.map(name=>{
      const chip=document.createElement('span');chip.className='preset-chip';
      const apply=document.createElement('button');apply.type='button';apply.textContent=name;
      apply.onclick=()=>saveModels({request_options:{...modelsView.request_options,[$('model-advanced-purpose').value]:presets[name]}},`已应用预设「${name}」，下次请求生效。`);
      const del=document.createElement('button');del.type='button';del.className='preset-del';del.textContent='×';del.setAttribute('aria-label','删除预设 '+name);
      del.onclick=()=>{const next={...presets};delete next[name];return saveModels({presets:next},'预设已删除。')};
      chip.append(apply,del);return chip;
    }));
  }
  function renderAdvanced(){
    if(!modelsView)return;
    const role=$('model-advanced-purpose').value,choice=modelsView.use[role];
    const sel=choice==='follow-chat'||(role==='delegate'&&!choice)?modelsView.use.peter:choice;
    const model=modelsView.models.find(x=>x.id===sel);
    $('model-advanced-selected').textContent=model?'当前模型：'+modelName(model):'当前未选择模型';
    $('model-advanced-max-tokens').max=String(modelsView.output_ceiling||1024);
    showAdvanced(modelsView.request_options?.[role]);renderPresetChips();
  }
  function readAdvanced(){
    const opts={};
    for(const [id,key] of [['temperature','temperature'],['top-p','top_p'],['max-tokens','max_tokens']]){const v=$('model-advanced-'+id).value.trim();if(v)opts[key]=Number(v)}
    if($('model-advanced-reasoning').value)opts.reasoning_effort=$('model-advanced-reasoning').value;
    for(const [id,key] of [['body','extra_body'],['headers','extra_headers']]){
      const el=$('model-advanced-'+id);if(!el)continue;
      const v=JSON.parse(el.value.trim()||'{}');
      if(!v||typeof v!=='object'||Array.isArray(v))throw Error('请求体和请求头都要填 JSON 对象。');
      if(Object.keys(v).length)opts[key]=v;
    }
    return opts;
  }
  const advancedError=err=>showModelsError(err instanceof SyntaxError?'请求体或请求头不是有效 JSON。':err.message);
  $('model-advanced-purpose').onchange=renderAdvanced;
  function saveAdvanced(role,values,notice){
    const request_options={...modelsView.request_options};
    if(values&&Object.keys(values).length)request_options[role]=values;else delete request_options[role];
    return saveModels({request_options},notice);
  }
  $('model-advanced-save').onclick=async()=>{try{await saveAdvanced($('model-advanced-purpose').value,readAdvanced(),'参数已保存，下次请求生效。')}catch(e){advancedError(e)}};
  $('model-advanced-reset').onclick=()=>saveAdvanced($('model-advanced-purpose').value,null,'此用途已恢复默认。');
  $('model-advanced-preset-save').onclick=async()=>{try{const name=$('model-advanced-preset-name').value.trim();if(!name)throw Error('先填写预设名称。');if(Object.hasOwn(modelsView.presets||{},name)&&!confirm('覆盖同名预设？'))return;if(await saveModels({presets:{...modelsView.presets,[name]:readAdvanced()}},'预设已保存。'))$('model-advanced-preset-name').value=''}catch(e){advancedError(e)}};
  function showModelsError(text){const el=$('models-error');el.textContent=text||'';el.hidden=!text}
  async function saveModels(change,done){
    if(!modelsView)return false;
    if(modelsSaving){showModelsError('保存中，稍后再点');return false}
    modelsSaving=true;syncModelChips();showModelsError('');
    try{
      const r=await api('/api/models',change);const data=await r.json();
      if(!r.ok){if(data?.models)renderModels(data.models);const msg=(data&&(data.message||data.error))||'保存失败，检查 Agent 连接';showModelsError(msg);add('error',msg);return false}
      modelsSignature='';renderModels(data.models);if(done)add('notice',done);return true;
    }catch{const msg='保存失败，检查 Agent 连接';showModelsError(msg);add('error',msg);return false}
    finally{modelsSaving=false;syncModelChips();syncQuickReasoning(modelsView);renderFallbacks()}
  }
  async function useModel(role,id){
    if(!modelsView||modelsSaving||id===modelsView.use[role])return;
    modelsSaving=true;syncModelChips();
    try{
      const r=await api('/api/models/use',{role,model:id});const data=await r.json();
      if(!r.ok){add('error',(data&&data.message)||'切换失败，重试');modelsSignature='';renderModels(data?.models||modelsView);return}
      modelsSignature='';renderModels(data.models);
      const m=data.models.models.find(x=>x.id===id);
      if(role==='image_gen'){add('notice',!id?'生图模型已关闭。':'生图模型已设为 '+modelName(m)+'，下次请求生效。');return}
      if(role==='glance'||role==='autonomy'||role==='delegate'){const lbl={glance:'瞄一眼',autonomy:'自主活动',delegate:'子 Agent'}[role];add('notice',lbl+(id==='follow-chat'||!id?'已改为跟随聊天模型。':'改用 '+modelName(m)+'，下次运行生效。'));return}
      add('notice',role==='peter'?('下一句起，'+characterName()+' 用 '+modelName(m)+'。'):'记忆后台改成 '+modelName(m)+'，重启后生效');
    }catch{modelsSignature='';renderModels(modelsView);add('error','切换失败，检查 Agent 连接')}
    finally{modelsSaving=false;syncModelChips();syncQuickReasoning(modelsView);renderFallbacks()}
  }
  for(const [role,ids] of Object.entries(roleSelectors))for(const id of ids){const el=$(id);if(el)el.onchange=e=>useModel(role,e.target.value)}
  function openEndpointForm(e){
    editingEndpoint=e||null;$('endpoint-form').hidden=false;$('add-endpoint').hidden=true;
    $('endpoint-name').value=e?e.name:'';$('endpoint-url').value=e?e.base_url:'';$('endpoint-key').value='';
    $('endpoint-key').placeholder=e?'留空保留原 Key':'sk-…';$('endpoint-fetch-status').hidden=true;$('endpoint-name').focus();
  }
  const closeEndpointForm=()=>{showModelsError('');$('endpoint-form').hidden=true;$('add-endpoint').hidden=false;$('endpoint-key').value='';$('endpoint-fetch-status').hidden=true;editingEndpoint=null};
  $('add-endpoint').onclick=()=>openEndpointForm(null);$('endpoint-cancel').onclick=closeEndpointForm;
  $('endpoint-fetch').onclick=async()=>{
    const btn=$('endpoint-fetch'),st=$('endpoint-fetch-status'),ep=editingEndpoint;
    btn.disabled=true;st.hidden=false;st.textContent='正在连接接口并拉取模型列表…';
    try{
      const body={base_url:$('endpoint-url').value.trim(),...(ep?{endpoint_id:ep.id}:{}),...($('endpoint-key').value.trim()?{key:$('endpoint-key').value.trim()}:{})};
      const r=await api('/api/models/fetch',body,20000);const data=await r.json();
      if(!r.ok||!data.ok)throw Error((data&&data.message)||'拉取失败');
      if(ep===editingEndpoint&&ep&&body.base_url===ep.base_url&&!body.key)fetchedModelsByEndpoint[ep.id]=data.models||[];
      st.textContent=`连接成功，可用模型共 ${(data.models||[]).length} 个。保存后可点「+ 模型」直接点选。`;
    }catch(err){st.textContent=err.message||'拉取失败'}finally{btn.disabled=false}
  };
  $('endpoint-form').onsubmit=async ev=>{
    ev.preventDefault();
    const item={name:$('endpoint-name').value,base_url:$('endpoint-url').value,...($('endpoint-key').value.trim()?{key:$('endpoint-key').value.trim()}:{})};
    const endpoints=[...modelsView.endpoints];
    if(editingEndpoint){const i=endpoints.findIndex(x=>x.id===editingEndpoint.id);endpoints[i]={...endpoints[i],...item};delete fetchedModelsByEndpoint[editingEndpoint.id]}else endpoints.push(item);
    if(await saveCatalog({endpoints},editingEndpoint?'接口已更新。':'接口已添加'))closeEndpointForm();
  };
  const catalogModel=(eid,name)=>(fetchedModelsByEndpoint[eid]||[]).find(m=>m.id===name);
  const updateInputHint=()=>{$('model-max-input').placeholder=catalogModel($('model-endpoint').value,$('model-name').value)?.max_input_tokens??32768};
  function renderFetchedModelsList(eid){
    const box=$('model-fetch-box'),list=$('model-fetch-list'),items=fetchedModelsByEndpoint[eid];
    if(!Array.isArray(items)||!items.length){box.hidden=true;list.replaceChildren();return}
    box.hidden=false;
    const q=($('model-fetch-filter').value||'').trim().toLowerCase();
    const matched=q?items.filter(x=>x.id.toLowerCase().includes(q)||(x.owned_by||'').toLowerCase().includes(q)):items;
    list.replaceChildren();
    if(!matched.length){const p=document.createElement('p');p.className='muted';p.textContent='没有匹配的模型名';list.append(p);return}
    for(const item of matched.slice(0,200)){
      const btn=document.createElement('button');btn.type='button';btn.className='model-fetch-item';
      btn.setAttribute('role','option');btn.setAttribute('aria-selected',String($('model-name').value===item.id));
      btn.textContent=item.owned_by?`${item.id}（${item.owned_by}）`:item.id;
      btn.onclick=()=>{$('model-name').value=item.id;updateInputHint();if(!$('model-label').value.trim())$('model-label').value=item.id.split('/').pop().slice(0,40);renderFetchedModelsList(eid)};
      list.append(btn);
    }
  }
  $('model-fetch-btn').onclick=async()=>{
    const eid=$('model-endpoint').value,btn=$('model-fetch-btn'),st=$('model-fetch-status');if(!eid)return;
    btn.disabled=true;st.hidden=false;st.textContent='正在拉取模型列表…';
    try{
      const r=await api('/api/models/fetch',{endpoint_id:eid},20000);const data=await r.json();
      if(!r.ok||!data.ok)throw Error((data&&data.message)||'拉取失败');
      fetchedModelsByEndpoint[eid]=data.models||[];st.textContent=`已获取 ${fetchedModelsByEndpoint[eid].length} 个模型，点选即可填入。`;renderFetchedModelsList(eid);
    }catch(err){st.textContent=err.message||'拉取失败';$('model-fetch-box').hidden=true}finally{btn.disabled=false}
  };
  $('model-fetch-filter').oninput=()=>renderFetchedModelsList($('model-endpoint').value);$('model-name').oninput=updateInputHint;
  function refreshModelCatalog(){
    const eid=$('model-endpoint').value;updateInputHint();$('model-fetch-filter').value='';
    const cached=fetchedModelsByEndpoint[eid];$('model-fetch-status').hidden=!cached;
    if(cached)$('model-fetch-status').textContent=`已缓存 ${cached.length} 个模型，点击可填入。`;
    renderFetchedModelsList(eid);
  }
  $('model-endpoint').onchange=refreshModelCatalog;
  function setBilling(kind){
    modelBilling=kind;
    document.querySelectorAll('[data-billing]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.billing===kind)));
    document.querySelectorAll('[data-billing-field]').forEach(f=>f.hidden=f.dataset.billingField!==kind);
  }
  document.querySelectorAll('[data-billing]').forEach(b=>b.onclick=()=>setBilling(b.dataset.billing));
  function openModelForm(m,defaultEid){
    editingModel=m||null;$('model-form').hidden=false;$('add-model').hidden=true;
    const sel=$('model-endpoint');sel.replaceChildren(...modelsView.endpoints.map(e=>modelOption(e.id,e.name)));
    sel.value=m?m.endpoint:(defaultEid||modelsView.endpoints[0].id);syncVeilSelect(sel);
    $('model-name').value=m?m.model:'';$('model-label').value=m?m.label:'';
    $('model-per-call').value=m&&m.cny_per_call||'';$('model-input-price').value=m&&m.input_cny_per_million||'';
    $('model-cached-price').value=m&&m.billing==='tokens'&&m.cached_input_cny_per_million!==m.input_cny_per_million?m.cached_input_cny_per_million:'';
    $('model-output-price').value=m&&m.output_cny_per_million||'';$('model-max-input').value=m?m.max_input_tokens:'';
    refreshModelCatalog();
    for(const [id,val] of [['reasoning-field',(m&&m.reasoning_field)||''],['protocol',(m&&m.protocol)||'openai']]){const el=$('model-'+id);if(el){el.value=val;syncVeilSelect(el)}}
    populateProtocolOptions('model',m);$('model-thinking').checked=m?m.thinking:true;setBilling(m?m.billing:'call');$('model-name').focus();
  }
  const closeModelForm=()=>{showModelsError('');$('model-form').hidden=true;$('add-model').hidden=false;$('model-fetch-box').hidden=true;$('model-fetch-status').hidden=true;editingModel=null};
  $('add-model').onclick=()=>openModelForm(null);$('model-cancel').onclick=closeModelForm;
  $('model-form').onsubmit=async ev=>{
    ev.preventDefault();
    const item={endpoint:$('model-endpoint').value,model:$('model-name').value,label:$('model-label').value,thinking:$('model-thinking').checked,
      billing:modelBilling,reasoning_field:$('model-reasoning-field').value,protocol:$('model-protocol')?.value||'openai',...readProtocolOptions('model')};
    const rep=catalogModel(item.endpoint,item.model);
    item.max_input_tokens=Number($('model-max-input').value)||rep?.max_input_tokens||32768;
    const same=editingModel?.model===item.model&&editingModel.endpoint===item.endpoint;
    const out=rep?.max_output_tokens??(same?editingModel.provider_output_tokens:null);
    if(out)item.provider_output_tokens=out;
    if(modelBilling==='call')item.cny_per_call=$('model-per-call').value;
    else{item.input_cny_per_million=$('model-input-price').value;item.output_cny_per_million=$('model-output-price').value;if($('model-cached-price').value!=='')item.cached_input_cny_per_million=$('model-cached-price').value}
    const models=customModels();
    if(editingModel){const i=models.findIndex(x=>x.id===editingModel.id);models[i]={id:editingModel.id,...item}}else models.push(item);
    if(await saveCatalog({models},editingModel?'模型已更新。':'模型已添加'))closeModelForm();
  };
  return renderModels;
};
