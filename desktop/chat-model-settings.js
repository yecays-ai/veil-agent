'use strict';
// All model selectors and settings forms share one server snapshot.
window.createVeilModelSettings = function ({$, api, add, syncVeilSelect, isStopping}) {
  let modelsView=null,modelsSignature='',editingEndpoint=null,editingModel=null,editingBuiltin=null,modelBilling='call',modelsSaving=false;
  const fetchedModelsByEndpoint={};
  const mobile=Boolean(window.veilMobile);
  if(mobile)for(const panel of document.querySelectorAll('[data-desktop-model-settings]'))panel.hidden=true;
  function modelName(m){return (m.label||m.model)+(m.builtin?'':' · '+m.endpoint_name)}
  function modelPrice(m){
    if(m.builtin)return `输入 ¥${m.input_cny_per_million} / 输出 ¥${m.output_cny_per_million}（每百万 tokens）`;
    return m.billing==='call'?'每次 ¥'+m.cny_per_call:'输入 ¥'+m.input_cny_per_million+' / 输出 ¥'+m.output_cny_per_million+'（每百万 tokens）';
  }
  function fillModelSelect(select,view,value,followOption){
    const follow=followOption?[(()=>{const o=document.createElement('option');o.value='follow-chat';o.textContent='跟随聊天模型';return o})()]:[];
    const optional=select.id==='use-delegate'?[(()=>{const o=document.createElement('option');o.value='';o.textContent='跟随聊天模型';return o})()]:[];
    const placeholder=!value&&select.id!=='use-delegate'?[(()=>{const o=document.createElement('option');o.value='';o.textContent='请选择模型';o.disabled=true;return o})()]:[];
    select.replaceChildren(...optional,...placeholder,...follow,...view.models.map(m=>{const o=document.createElement('option');o.value=m.id;o.textContent=modelName(m)+(m.key_set?'':'（没有 Key）');o.dataset.modelName=m.label||m.model;o.dataset.modelGroup=m.builtin?'内置':m.endpoint_name;o.dataset.modelNote=m.key_set?'':'未配置 Key';return o}));
    select.value=value;
    syncVeilSelect(select);
  }
  function modelItem(title,detail,onEdit,onDelete,extraAction){
    const row=document.createElement('div');row.className='model-item';
    const text=document.createElement('div');const strong=document.createElement('strong');strong.textContent=title;const small=document.createElement('small');small.textContent=detail;text.append(strong,small);
    const actions=document.createElement('div');actions.className='tool-row';
    if(extraAction){const b=document.createElement('button');b.type='button';b.textContent=extraAction.label;b.onclick=extraAction.onClick;actions.append(b)}
    if(onEdit){const b=document.createElement('button');b.type='button';b.textContent='编辑';b.onclick=onEdit;actions.append(b)}
    if(onDelete){const b=document.createElement('button');b.type='button';b.className='danger';b.textContent='删除';b.onclick=()=>{if(b.dataset.confirm){onDelete()}else{b.dataset.confirm='1';b.textContent='再点一次删除';setTimeout(()=>{delete b.dataset.confirm;b.textContent='删除'},4000)}};actions.append(b)}
    row.append(text,actions);return row;
  }
  function renderModels(view){
    const card=$('models-card'),sw=$('model-switch');
    if(!view){card.hidden=true;sw.disabled=true;return}
    card.hidden=false;sw.disabled=modelsSaving||isStopping();
    const signature=JSON.stringify(view);
    if(signature===modelsSignature)return;
    modelsSignature=signature;modelsView=view;
    fillModelSelect(sw,view,view.use.peter);
    fillModelSelect($('use-peter'),view,view.use.peter);fillModelSelect($('use-autonomy'),view,view.use.autonomy,true);fillModelSelect($('use-delegate'),view,view.use.delegate||'');fillModelSelect($('use-background'),view,view.use.background);fillModelSelect($('use-glance'),view,view.use.glance,true);
    $('models-migration').textContent=view.migration_notice||'';$('models-migration').hidden=!view.migration_notice;
    const endpoints=$('endpoint-list');endpoints.replaceChildren();
    if(!view.endpoints.length){const p=document.createElement('p');p.className='muted';p.textContent='还没有接口';endpoints.append(p)}
    for(const e of view.endpoints){
      const count=view.models.filter(m=>!m.builtin&&m.endpoint===e.id).length;
      endpoints.append(modelItem(e.name,e.base_url+' · '+(e.key_set?'key 已保存 '+e.key_hint:'没有 key')+(count?' · '+count+' 个模型':''),
        ()=>openEndpointForm(e),
        ()=>{delete fetchedModelsByEndpoint[e.id];saveModels({endpoints:modelsPayload().endpoints.filter(x=>x.id!==e.id),models:modelsPayload().models.filter(m=>m.endpoint!==e.id)},'接口已删除。')},
        {label:'添模型',onClick:()=>openModelForm(null,e.id)}));
    }
    const models=$('model-list');models.replaceChildren();
    for(const m of view.models)models.append(modelItem(modelName(m),m.model+' · '+modelPrice(m)+(m.builtin?' · 最长输入 '+m.max_input_tokens+' · 输出上限 '+(m.max_output_tokens??view.output_limits.chat):' · 思考'+(m.thinking?'开':'关')),
      m.builtin?()=>openBuiltinForm(m):()=>openModelForm(m),m.builtin?null:()=>saveModels({models:modelsPayload().models.filter(x=>x.id!==m.id)},'模型已删除。')));
    $('model-chat-output-limit').value=view.output_limit_overrides?.chat??'';
    $('model-tools-output-limit').value=view.output_limit_overrides?.tools??'';
    $('add-model').disabled=!view.endpoints.length;
    renderFallbacks();
    renderAdvanced();
  }
  function renderFallbacks(){
    const list=$('model-fallback-list'),view=modelsView,selected=view.authorized_models||[];
    const addButton=$('model-fallback-add');
    const choices=view.models.filter(m=>m.key_set&&!selected.includes(m.id)).map(m=>({value:m.id,name:m.label||m.model,group:m.builtin?'内置':m.endpoint_name,note:''}));
    addButton.disabled=modelsSaving||!choices.length;
    const setBackup=(id,enabled)=>saveModels({fallback:{id,enabled}},null,true);
    addButton.onclick=()=>window.openVeilModelPicker('添加备用模型',choices,null,id=>setBackup(id,true));
    list.replaceChildren(...selected.map((id,index)=>{
      const m=view.models.find(item=>item.id===id);
      const row=document.createElement('li'),label=document.createElement('span'),remove=document.createElement('button');
      label.textContent=(index+1)+'. '+(m?modelName(m):id)+(m&&!m.key_set?' · 未配置 Key':'');
      remove.type='button';remove.textContent='移除';remove.disabled=modelsSaving;
      remove.onclick=()=>setBackup(id,false);
      row.append(label,remove);
      return row;
    }));
    if(!selected.length){const row=document.createElement('li');row.textContent='未设置备用模型';list.append(row)}
  }

  function modelsPayload(){
    const v=modelsView;
    const use={...v.use};if(!v.use_explicit?.autonomy)delete use.autonomy;
    return {endpoints:v.endpoints.map(e=>({id:e.id,name:e.name,base_url:e.base_url})),
      models:v.models.filter(m=>!m.builtin).map(m=>{const out={};for(const k of ['id','endpoint','model','label','thinking','billing','cny_per_call','input_cny_per_million','cached_input_cny_per_million','output_cny_per_million','max_input_tokens','provider_output_tokens','reasoning_field','input_modalities','requires_user_wake','story_thinking'])if(m[k]!==undefined)out[k]=m[k];return out}),
      use,request_options:{...v.request_options},presets:{...v.presets},
      builtin_overrides:{...v.builtin_overrides},output_limits:{...v.output_limit_overrides}};
  }
  function openBuiltinForm(model){
    editingBuiltin=model;
    $('builtin-model-form').hidden=false;
    $('builtin-model-title').textContent=model.label;
    $('builtin-model-key-env').textContent='API Key '+(model.key_set?'已保存':'尚未填写')+' · 本机变量 '+model.api_key_env;
    $('builtin-model-key').value='';
    for(const [id,value] of [['name',model.model],['url',model.base_url],['max-input',model.max_input_tokens],['max-output',model.max_output_tokens??''],
      ['input-price',model.input_cny_per_million],
      ['cached-price',model.cached_input_cny_per_million],['output-price',model.output_cny_per_million]])$('builtin-model-'+id).value=value;
    $('builtin-model-reset').hidden=!model.overridden;
    $('builtin-model-reasoning-field').value=model.reasoning_field||'';
    $('builtin-model-thinking').checked=model.thinking==='enabled';
    syncVeilSelect($('builtin-model-reasoning-field'));
    populateProtocolOptions('builtin-model',model);
    $('builtin-model-name').focus();
  }
  function populateProtocolOptions(prefix, model){
    const wake=$(prefix+'-wake-boundary'), story=$(prefix+'-story-thinking');
    wake.value=typeof model?.requires_user_wake==='boolean'?String(model.requires_user_wake):'';
    story.value=model?.story_thinking||'';
    syncVeilSelect(wake); syncVeilSelect(story);
  }
  function readProtocolOptions(prefix){
    const wake=$(prefix+'-wake-boundary').value, story=$(prefix+'-story-thinking').value;
    return {...(wake?{requires_user_wake:wake==='true'}:{}),...(story?{story_thinking:story}:{})};
  }
  function closeBuiltinForm(){$('builtin-model-form').hidden=true;editingBuiltin=null}
  $('builtin-model-cancel').onclick=closeBuiltinForm;
  $('builtin-model-reset').onclick=async()=>{if(!editingBuiltin)return;const builtin_overrides={...modelsView.builtin_overrides};delete builtin_overrides[editingBuiltin.endpoint_name];if(await saveModels({builtin_overrides},'内置模型已恢复默认。'))closeBuiltinForm()};
  $('builtin-model-form').onsubmit=async event=>{
    event.preventDefault();if(!editingBuiltin)return;
    const next={model:$('builtin-model-name').value,base_url:$('builtin-model-url').value,
      max_input_tokens:Number($('builtin-model-max-input').value),thinking:$('builtin-model-thinking').checked?'enabled':'disabled',
      input_cny_per_million:$('builtin-model-input-price').value,
      cached_input_cny_per_million:$('builtin-model-cached-price').value,
      output_cny_per_million:$('builtin-model-output-price').value,
      reasoning_field:$('builtin-model-reasoning-field').value,...readProtocolOptions('builtin-model')};
    const previous=modelsView.builtin_overrides[editingBuiltin.endpoint_name];
    if(previous?.input_modalities&&next.model===editingBuiltin.model&&next.base_url===editingBuiltin.base_url)next.input_modalities=previous.input_modalities;
    if($('builtin-model-max-output').value)next.max_output_tokens=Number($('builtin-model-max-output').value);
    const changes={builtin_overrides:{...modelsView.builtin_overrides,[editingBuiltin.endpoint_name]:next}};
    if($('builtin-model-key').value)changes.builtin_keys={[editingBuiltin.endpoint_name]:$('builtin-model-key').value};
    if(await saveModels(changes,'内置模型已保存。'))closeBuiltinForm();
  };
  $('model-output-limits-form').onsubmit=event=>{
    event.preventDefault();
    const output_limits={};
    for(const key of ['chat','tools']){
      const value=$('model-'+key+'-output-limit').value;
      if(value) output_limits[key]=Number(value);
    }
    saveModels({output_limits},'回复上限已保存，下次请求生效。');
  };
  function showAdvanced(options={}){
    $('model-advanced-temperature').value=options.temperature??'';
    $('model-advanced-top-p').value=options.top_p??'';
    $('model-advanced-max-tokens').value=options.max_tokens??'';
    $('model-advanced-reasoning').value=options.reasoning_effort||'';
    if(!mobile){
      $('model-advanced-body').value=JSON.stringify(options.extra_body||{},null,2);
      $('model-advanced-headers').value=JSON.stringify(options.extra_headers||{},null,2);
    }
    syncVeilSelect($('model-advanced-reasoning'));
    window.syncVeilModelParameters?.();
  }
  function renderAdvanced(){
    if(!modelsView)return;
    const role=$('model-advanced-purpose').value;
    const selected=modelsView.use[role]==='follow-chat'?modelsView.use.peter:modelsView.use[role];
    const model=modelsView.models.find(item=>item.id===selected);
    $('model-advanced-selected').textContent=model?'当前模型：'+modelName(model):'当前未选择模型';
    $('model-advanced-max-tokens').max=String(modelsView.output_ceiling||1024);
    showAdvanced(modelsView.request_options?.[$('model-advanced-purpose').value]);
    if(mobile)return;
    const current=$('model-advanced-presets').value;
    const option=(name,value)=>{const node=document.createElement('option');node.value=value;node.textContent=name;return node};
    $('model-advanced-presets').replaceChildren(option('选择预设',''),...Object.keys(modelsView.presets||{}).map(name=>option(name,name)));
    $('model-advanced-presets').value=current in (modelsView.presets||{})?current:'';
    syncVeilSelect($('model-advanced-presets'));
  }
  function readAdvanced(){
    const options={};
    for(const [id,key] of [['temperature','temperature'],['top-p','top_p'],['max-tokens','max_tokens']]){
      const value=$('model-advanced-'+id).value.trim();
      if(value)options[key]=Number(value);
    }
    if($('model-advanced-reasoning').value)options.reasoning_effort=$('model-advanced-reasoning').value;
    if(mobile)return options;
    for(const [id,key] of [['body','extra_body'],['headers','extra_headers']]){
      const value=JSON.parse($('model-advanced-'+id).value.trim()||'{}');
      if(!value||typeof value!=='object'||Array.isArray(value))throw Error('请求体和请求头都要填 JSON 对象。');
      if(Object.keys(value).length)options[key]=value;
    }
    return options;
  }
  function advancedError(error){showModelsError(error instanceof SyntaxError?'请求体或请求头不是有效 JSON。':error.message)}
  $('model-advanced-purpose').onchange=renderAdvanced;
  function saveAdvanced(role,values,notice){
    if(mobile)return saveModels({request_parameters:{role,values:values||{}}},notice,true);
    const request_options={...modelsView.request_options};
    if(values)request_options[role]=values;
    else delete request_options[role];
    return saveModels({request_options},notice);
  }
  $('model-advanced-save').onclick=async()=>{try{
    await saveAdvanced($('model-advanced-purpose').value,readAdvanced(),'高级参数已保存，下次请求生效。');
  }catch(error){advancedError(error)}};
  $('model-advanced-reset').onclick=()=>saveAdvanced($('model-advanced-purpose').value,null,
    mobile?'此用途的常规参数已恢复默认。':'此用途已恢复默认。');
  $('model-advanced-preset-save').onclick=async()=>{try{const name=$('model-advanced-preset-name').value.trim();if(!name)throw Error('先填写预设名称。');if(Object.hasOwn(modelsView.presets||{},name)&&!confirm('覆盖同名预设？'))return;await saveModels({presets:{...modelsView.presets,[name]:readAdvanced()}},'预设已保存。')}catch(error){advancedError(error)}};
  $('model-advanced-apply').onclick=()=>{const name=$('model-advanced-presets').value;if(!name||!Object.hasOwn(modelsView.presets||{},name))return;const role=$('model-advanced-purpose').value;saveModels({request_options:{...modelsView.request_options,[role]:modelsView.presets[name]}},'预设已应用，下次请求生效。')};
  $('model-advanced-delete').onclick=()=>{const name=$('model-advanced-presets').value;if(!name||!Object.hasOwn(modelsView.presets||{},name))return;const presets={...modelsView.presets};delete presets[name];saveModels({presets},'预设已删除。')};
  function showModelsError(text){const el=$('models-error');el.textContent=text||'';el.hidden=!text}
  async function saveModels(change,done,narrow=false){
    if(!modelsView)return false;
    if(modelsSaving){showModelsError('保存中，稍后再点');return false}
    modelsSaving=true;showModelsError('');
    try{
      const r=await api('/api/models',narrow?change:{...modelsPayload(),...change});const data=await r.json();
      if(!r.ok){const msg=(data&&(data.message||data.error))||'保存失败，检查 Agent 连接';showModelsError(msg);add('error',msg);return false}
      modelsSignature='';renderModels(data.models);if(done)add('notice',done);return true;
    }catch(e){const msg='保存失败，检查 Agent 连接';showModelsError(msg);add('error',msg);return false}
    finally{modelsSaving=false;$('model-switch').disabled=isStopping();renderFallbacks()}
  }
  async function useModel(role,id){
    if(!modelsView||modelsSaving||id===modelsView.use[role])return;
    modelsSaving=true;
    try{
      const r=await api('/api/models/use',{role,model:id});const data=await r.json();
      if(!r.ok){add('error',(data&&data.message)||'切换失败，重试');modelsSignature='';renderModels(modelsView);return}
      modelsSignature='';renderModels(data.models);
      const m=data.models.models.find(x=>x.id===id);
      if(role==='glance'){add('notice',id==='follow-chat'?'已跟随聊天模型':'瞄一眼改用 '+modelName(m)+'，下一次瞄一眼生效。');return}
      if(role==='autonomy'){add('notice','自主活动改用 '+modelName(m)+'，下次自主活动起生效');return}
      if(role==='delegate'){add('notice',id?'子 Agent 改用 '+modelName(m)+'。':'子 Agent 已改回跟随聊天模型');return}
      add('notice',role==='peter'?('下一句起，'+characterName()+' 用 ')+modelName(m)+'。':'记忆后台改成 '+modelName(m)+'，重启后生效');
    }catch(e){add('error','切换失败，检查 Agent 连接')}
    finally{modelsSaving=false;$('model-switch').disabled=isStopping();renderFallbacks()}
  }
  $('model-switch').onchange=e=>useModel('peter',e.target.value);
  $('use-peter').onchange=e=>useModel('peter',e.target.value);
  $('use-autonomy').onchange=e=>useModel('autonomy',e.target.value);
  $('use-delegate').onchange=e=>useModel('delegate',e.target.value);
  $('use-background').onchange=e=>useModel('background',e.target.value);
  $('use-glance').onchange=e=>useModel('glance',e.target.value);
  function openEndpointForm(e){
    editingEndpoint=e||null;$('endpoint-form').hidden=false;$('add-endpoint').hidden=true;
    $('endpoint-name').value=e?e.name:'';$('endpoint-url').value=e?e.base_url:'';$('endpoint-key').value='';
    $('endpoint-key').placeholder=e?'留空保留原 Key':'sk-…';$('endpoint-fetch-status').hidden=true;$('endpoint-fetch-status').textContent='';
    $('endpoint-name').focus();
  }
  function closeEndpointForm(){showModelsError('');$('endpoint-form').hidden=true;$('add-endpoint').hidden=false;$('endpoint-key').value='';$('endpoint-fetch-status').hidden=true;editingEndpoint=null}
  $('add-endpoint').onclick=()=>openEndpointForm(null);
  $('endpoint-cancel').onclick=closeEndpointForm;
  $('endpoint-fetch').onclick=async()=>{
    const btn=$('endpoint-fetch'),status=$('endpoint-fetch-status'),endpoint=editingEndpoint;
    btn.disabled=true;status.hidden=false;status.textContent='正在连接接口并拉取模型列表…';
    try{
      const body={base_url:$('endpoint-url').value.trim()};
      if(endpoint)body.endpoint_id=endpoint.id;
      const rawKey=$('endpoint-key').value.trim();if(rawKey)body.key=rawKey;
      const r=await api('/api/models/fetch',body,20000);const data=await r.json();
      if(!r.ok||!data.ok)throw Error((data&&data.message)||'拉取失败');
      if(endpoint===editingEndpoint&&endpoint&&body.base_url===endpoint.base_url&&!rawKey) fetchedModelsByEndpoint[endpoint.id]=data.models||[];
      status.textContent=`连接成功，可用模型共 ${(data.models||[]).length} 个。保存接口后可在下方「添加模型」直接点选。`;
    }catch(err){status.textContent=err.message||'拉取失败';}
    finally{btn.disabled=false;}
  };
  $('endpoint-form').onsubmit=async ev=>{
    ev.preventDefault();
    const item={name:$('endpoint-name').value,base_url:$('endpoint-url').value};
    if($('endpoint-key').value.trim())item.key=$('endpoint-key').value.trim();
    const endpoints=modelsPayload().endpoints;
    if(editingEndpoint){const i=endpoints.findIndex(x=>x.id===editingEndpoint.id);endpoints[i]={...endpoints[i],...item};delete fetchedModelsByEndpoint[editingEndpoint.id]}else endpoints.push(item);
    if(await saveModels({endpoints},editingEndpoint?'接口已更新。':'接口已添加'))closeEndpointForm();
  };
  function catalogModel(endpointId,name){return (fetchedModelsByEndpoint[endpointId]||[]).find(model=>model.id===name)}
  function updateInputHint(){
    $('model-max-input').placeholder=catalogModel($('model-endpoint').value,$('model-name').value)?.max_input_tokens??32768;
  }
  function renderFetchedModelsList(endpointId){
    const box=$('model-fetch-box'),list=$('model-fetch-list'),items=fetchedModelsByEndpoint[endpointId];
    if(!Array.isArray(items)||!items.length){box.hidden=true;list.replaceChildren();return}
    box.hidden=false;
    const query=($('model-fetch-filter').value||'').trim().toLowerCase();
    const matched=query?items.filter(item=>item.id.toLowerCase().includes(query)||(item.owned_by||'').toLowerCase().includes(query)):items;
    list.replaceChildren();
    if(!matched.length){const p=document.createElement('p');p.className='muted';p.textContent='没有匹配的模型名';list.append(p);return}
    for(const item of matched.slice(0,200)){
      const btn=document.createElement('button');btn.type='button';btn.className='model-fetch-item';
      btn.setAttribute('role','option');btn.setAttribute('aria-selected',String($('model-name').value===item.id));
      btn.textContent=item.owned_by?`${item.id}（${item.owned_by}）`:item.id;
      btn.onclick=()=>{
        $('model-name').value=item.id;
        updateInputHint();
        if(!$('model-label').value.trim())$('model-label').value=item.id.split('/').pop().slice(0,40);
        renderFetchedModelsList(endpointId);
      };
      list.append(btn);
    }
  }
  async function fetchModelsForSelect(){
    const endpointId=$('model-endpoint').value,btn=$('model-fetch-btn'),status=$('model-fetch-status');
    if(!endpointId)return;
    btn.disabled=true;status.hidden=false;status.textContent='正在拉取模型列表…';
    try{
      const r=await api('/api/models/fetch',{endpoint_id:endpointId},20000);const data=await r.json();
      if(!r.ok||!data.ok)throw Error((data&&data.message)||'拉取失败');
      fetchedModelsByEndpoint[endpointId]=data.models||[];
      status.textContent=`已获取 ${fetchedModelsByEndpoint[endpointId].length} 个模型，点击下方任意模型即可填入。`;
      renderFetchedModelsList(endpointId);
    }catch(err){status.textContent=err.message||'拉取失败';$('model-fetch-box').hidden=true;}
    finally{btn.disabled=false;}
  }
  $('model-fetch-btn').onclick=fetchModelsForSelect;
  $('model-fetch-filter').oninput=()=>renderFetchedModelsList($('model-endpoint').value);
  $('model-name').oninput=updateInputHint;
  $('model-endpoint').onchange=()=>{
    const endpointId=$('model-endpoint').value;
    updateInputHint();
    $('model-fetch-filter').value='';
    if(fetchedModelsByEndpoint[endpointId]){
      $('model-fetch-status').hidden=false;$('model-fetch-status').textContent=`已缓存 ${fetchedModelsByEndpoint[endpointId].length} 个模型，点击可填入。`;
      renderFetchedModelsList(endpointId);
    }else{$('model-fetch-status').hidden=true;$('model-fetch-box').hidden=true;}
  };
  function setBilling(kind){
    modelBilling=kind;
    document.querySelectorAll('[data-billing]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.billing===kind)));
    document.querySelectorAll('[data-billing-field]').forEach(f=>f.hidden=f.dataset.billingField!==kind);
  }
  document.querySelectorAll('[data-billing]').forEach(b=>b.onclick=()=>setBilling(b.dataset.billing));
  function openModelForm(m,defaultEndpointId){
    editingModel=m||null;$('model-form').hidden=false;$('add-model').hidden=true;
    const select=$('model-endpoint');select.replaceChildren(...modelsView.endpoints.map(e=>{const o=document.createElement('option');o.value=e.id;o.textContent=e.name;return o}));
    select.value=m?m.endpoint:(defaultEndpointId||modelsView.endpoints[0].id);syncVeilSelect(select);
    $('model-fetch-filter').value='';
    if(fetchedModelsByEndpoint[select.value]){
      $('model-fetch-status').hidden=false;$('model-fetch-status').textContent=`已缓存 ${fetchedModelsByEndpoint[select.value].length} 个模型，点击可填入。`;
      renderFetchedModelsList(select.value);
    }else{$('model-fetch-status').hidden=true;$('model-fetch-box').hidden=true;}
    $('model-name').value=m?m.model:'';$('model-label').value=m?m.label:'';
    $('model-per-call').value=m&&m.cny_per_call||'';$('model-input-price').value=m&&m.input_cny_per_million||'';
    $('model-cached-price').value=m&&m.billing==='tokens'&&m.cached_input_cny_per_million!==m.input_cny_per_million?m.cached_input_cny_per_million:'';
    $('model-output-price').value=m&&m.output_cny_per_million||'';$('model-max-input').value=m?m.max_input_tokens:'';
    updateInputHint();
    $('model-reasoning-field').value=(m&&m.reasoning_field)||'';
    syncVeilSelect($('model-reasoning-field'));
    populateProtocolOptions('model',m);
    $('model-thinking').checked=m?m.thinking:true;setBilling(m?m.billing:'call');$('model-name').focus();
  }
  function closeModelForm(){showModelsError('');$('model-form').hidden=true;$('add-model').hidden=false;$('model-fetch-box').hidden=true;$('model-fetch-status').hidden=true;editingModel=null}
  $('add-model').onclick=()=>openModelForm(null);
  $('model-cancel').onclick=closeModelForm;
  $('model-form').onsubmit=async ev=>{
    ev.preventDefault();
    const item={endpoint:$('model-endpoint').value,model:$('model-name').value,label:$('model-label').value,thinking:$('model-thinking').checked,
      billing:modelBilling,reasoning_field:$('model-reasoning-field').value,...readProtocolOptions('model')};
    const reported=catalogModel(item.endpoint,item.model);
    item.max_input_tokens=Number($('model-max-input').value)||reported?.max_input_tokens||32768;
    const same=editingModel?.model===item.model&&editingModel.endpoint===item.endpoint;
    const output=reported?.max_output_tokens??(same?editingModel.provider_output_tokens:null);
    if(output) item.provider_output_tokens=output;
    if(modelBilling==='call')item.cny_per_call=$('model-per-call').value;
    else{item.input_cny_per_million=$('model-input-price').value;item.output_cny_per_million=$('model-output-price').value;if($('model-cached-price').value!=='')item.cached_input_cny_per_million=$('model-cached-price').value}
    const models=modelsPayload().models;
    if(editingModel){const i=models.findIndex(x=>x.id===editingModel.id);models[i]={id:editingModel.id,...item}}else models.push(item);
    if(await saveModels({models},editingModel?'模型已更新。':'模型已添加'))closeModelForm();
  };
  return renderModels;
};
