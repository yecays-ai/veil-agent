'use strict';
// Inspection and editing of instructions, alongside immutable request snapshots.
window.createVeilChatInspection = function ({$, api, notify, shortTime, detachedView}) {
  let instructionsData=null,instructionsOpen='',instructionsEditing='',instructionsSaving=false,instructionsQuery='';
  function instructionMatches(row,query){
    if(!query)return true;
    const hay=[row.title,row.site,row.note,row.text].map(value=>String(value||'').toLocaleLowerCase());
    return hay.some(value=>value.includes(query));
  }
  function instructionSnippet(row,query){
    if(!query)return '';
    const text=String(row.text||'').toLocaleLowerCase();
    const at=text.indexOf(query);
    if(at<0)return '';
    const source=String(row.text||'');
    const from=Math.max(0,at-28),to=Math.min(source.length,at+query.length+46);
    return (from>0?'…':'')+source.slice(from,to)+(to<source.length?'…':'');
  }
  function renderInstructions(data){
    instructionsData=data;
    const list=$('instructions-list');list.replaceChildren();
    const categories=Array.isArray(data.categories)?data.categories:[];
    const query=String(instructionsQuery||'').toLocaleLowerCase();
    let total=0,shown=0,matches=[];
    for(const group of categories){
      const entries=(Array.isArray(group.entries)?group.entries:[]).filter(row=>instructionMatches(row,query));
      total+=Array.isArray(group.entries)?group.entries.length:0;
      if(!entries.length)continue;
      shown+=entries.length;matches=matches.concat(entries);
      const section=document.createElement('section');section.className='instr-section';
      const heading=document.createElement('h3');heading.className='instr-heading';heading.textContent=group.title;
      const count=document.createElement('small');
      count.textContent=query?entries.length+' 条匹配':entries.length+' 条'+(group.editable?' · '+group.editable+' 条可改':'');
      heading.appendChild(count);section.appendChild(heading);
      for(const row of entries)section.appendChild(instructionEntry(row));
      list.appendChild(section);
    }
    if(!shown){const p=document.createElement('p');p.className='instr-meta';p.textContent=query?'没有匹配的指令':'没有登记任何指令';list.appendChild(p)}
    $('instructions-status').textContent=query?shown+' 条匹配 · 共 '+total+' 条':total+' 条 · 更新于 '+shortTime(data.generated_at);
    const maintenance=$('instructions-maintenance');
    const counts=data&&data.maintenance;
    if(maintenance){
      if(!counts){maintenance.hidden=true}
      else{
        maintenance.hidden=false;
        maintenance.textContent='你改过 '+Number(counts.overridden||0)+' 条'
          +(Number(counts.default_changed||0)?('；其中 '+Number(counts.default_changed)+' 条代码里的默认后来更新过，你的版本仍在用'):'')
          +'。';
      }
    }
  }
  function instructionEntry(row){
    const details=document.createElement('details');details.className='instr-entry';
    const searching=!!instructionsQuery;
    const autoOpen=searching&&(instructionsSnippet(row,instructionsQuery)||'').trim().length>0;
    details.open=instructionsOpen===row.id||autoOpen;
    const summary=document.createElement('summary');
    const line=document.createElement('span');line.className='instr-line';
    const chev=document.createElement('span');chev.className='instr-chev';chev.textContent=details.open?'▾':'▸';
    const title=document.createElement('span');title.className='instr-title';title.textContent=row.title;
    const badge=document.createElement('span');badge.className='instr-badge';
    badge.textContent=(row.kind_label||'')+(row.kind==='text'&&!row.editable?' · 只读':'');
    line.append(chev,title,badge);
    if(row.overridden){const changed=document.createElement('span');changed.className='instr-badge changed';changed.textContent='你改过';line.appendChild(changed)}
    if(row.default_changed){const stale=document.createElement('span');stale.className='instr-badge stale';stale.textContent='默认已更新';line.appendChild(stale)}
    summary.appendChild(line);
    const snippet=searching?instructionSnippet(row,instructionsQuery):'';
    if(snippet){const text=document.createElement('span');text.className='instr-snippet';text.textContent=snippet;summary.appendChild(text)}
    summary.onclick=(event)=>{
      event.preventDefault();
      instructionsOpen=details.open?'':row.id;
      if(instructionsOpen!==row.id)instructionsEditing='';
      renderInstructions(instructionsData);
    };
    details.appendChild(summary);
    if(details.open){
      const body=document.createElement('div');body.className='instr-body';
      const meta=document.createElement('p');meta.className='instr-meta';
      meta.textContent=row.site+(row.note?'　'+row.note:'')
        +(row.default_changed?'　代码里的默认后来更新过，你这一版仍在用。':'');
      body.appendChild(meta);
      const source=document.createElement('p');source.className='instr-source';source.textContent='来源：'+row.source;body.appendChild(source);
      if(row.kind==='text'&&row.editable&&instructionsEditing===row.id){
        body.appendChild(instructionEditor(row));
      }else if(row.kind==='text'&&row.editable){
        const pre=document.createElement('pre');pre.className='instr-text';pre.textContent=row.text||'（空）';body.appendChild(pre);
        const actions=document.createElement('div');actions.className='instr-actions';
        const edit=document.createElement('button');edit.type='button';edit.textContent='改这一条';
        edit.onclick=()=>{instructionsEditing=row.id;instructionsOpen=row.id;renderInstructions(instructionsData)};
        if(row.overridden){
          const reset=document.createElement('button');reset.type='button';reset.textContent='恢复默认';
          reset.onclick=async()=>{
            if(!confirm('恢复这一条的默认内容？当前版本会在本机保留备份。'))return;
            reset.disabled=true;
            try{
              const response=await api('/api/instructions',{id:row.id,action:'reset'});
              const data=await response.json();
              if(!response.ok)throw Error(data.error||'恢复失败');
              instructionsOpen=row.id;renderInstructions(data.page);notify('已恢复默认，下次请求生效。');
            }catch(error){notify('恢复失败：'+error.message)}finally{reset.disabled=false}
          };
          actions.append(reset);
        }
        const hint=document.createElement('span');hint.className='instr-hint';
        hint.textContent=row.category==='autonomy'?'保存后，下一次自主活动用新内容':'保存后，下一次请求用新内容';
        actions.append(edit,hint);body.appendChild(actions);
      }else{
        const pre=document.createElement('pre');pre.className='instr-text';
        pre.textContent=row.text||'（这一条每轮由程序生成，没有固定原文；上面写了它在请求里的位置）';
        body.appendChild(pre);
      }
      details.appendChild(body);
    }
    return details;
  }
  function instructionEditor(row){
    const box=document.createElement('div');box.className='instr-actions';box.style.flexDirection='column';box.style.alignItems='stretch';
    const area=document.createElement('textarea');area.className='instr-editor';area.value=row.text;area.spellcheck=false;
    const error=document.createElement('p');error.className='instr-error';error.hidden=true;
    const row2=document.createElement('div');row2.className='instr-actions';
    const save=document.createElement('button');save.type='button';save.textContent='保存';save.disabled=instructionsSaving;
    const cancel=document.createElement('button');cancel.type='button';cancel.textContent='取消';
    cancel.onclick=()=>{instructionsEditing='';renderInstructions(instructionsData)};
    save.onclick=async()=>{
      if(instructionsSaving)return;
      instructionsSaving=true;save.disabled=true;save.textContent='保存中…';
      try{
        const response=await api('/api/instructions',{id:row.id,text:area.value});
        const data=await response.json();
        if(!response.ok){error.hidden=false;error.textContent='没有保存：'+((data&&data.error)||response.status);return}
        instructionsData=data.page;instructionsEditing='';instructionsOpen=row.id;
        renderInstructions(instructionsData);
        notify(row.category==='autonomy'?'已保存，下一次自主活动用新内容。':'已保存，下一次请求用新内容。');
      }catch(err){error.hidden=false;error.textContent='没有保存：'+err.message}
      finally{instructionsSaving=false;save.textContent='保存';save.disabled=false}
    };
    row2.append(save,cancel);
    box.append(area,error,row2);
    return box;
  }
  let instructionLoad=0;
  async function loadInstructions(){
    const seq=++instructionLoad;
    $('instructions-status').textContent='正在读取指令…';
    try{
      const response=await api('/api/instructions');
      const data=await response.json();
      if(!response.ok)throw new Error((data&&data.error)||response.status);
      if(seq===instructionLoad)renderInstructions(data);
    }catch(error){
      if(seq!==instructionLoad)return;
      instructionsData=null;
      $('instructions-status').textContent='读取失败';
      $('instructions-list').textContent='读取失败：'+error.message+'。重新打开此页可重试。';
    }
  }
  let instructionsTab='list',snapshotListLoad=0;
  const snapshotLoads=new WeakMap();
  function setInstructionsTab(tab){
    instructionsTab=tab==='snapshots'?'snapshots':'list';
    const list=$('instructions-pane-list'),snaps=$('instructions-pane-snapshots');
    if(list)list.hidden=instructionsTab!=='list';
    if(snaps)snaps.hidden=instructionsTab!=='snapshots';
    const listTab=$('instr-tab-list'),snapTab=$('instr-tab-snapshots');
    if(listTab){listTab.classList.toggle('active',instructionsTab==='list');listTab.setAttribute('aria-selected',String(instructionsTab==='list'))}
    if(snapTab){snapTab.classList.toggle('active',instructionsTab==='snapshots');snapTab.setAttribute('aria-selected',String(instructionsTab==='snapshots'))}
    if(instructionsTab==='snapshots')loadSnapshots();
  }
  function snapshotKind(kind){return {chat:'聊天',autonomy:'自主活动',glance:'瞄一眼'}[kind]||kind||'请求'}
  async function loadSnapshots(openLatest=false){
    const box=$('snapshot-list');if(!box)return;
    const load=++snapshotListLoad;
    box.textContent='正在读取最近请求…';
    try{
      const response=await api('/api/request-snapshots?limit=12');const data=await response.json();
      if(load!==snapshotListLoad)return;
      if(!response.ok){box.textContent='读取失败：'+((data&&data.error)||response.status);return}
      box.replaceChildren();
      const items=Array.isArray(data.items)?data.items:[];
      if(!items.length){const p=document.createElement('p');p.className='muted';p.textContent='还没有请求快照；发出新请求后可刷新。';box.appendChild(p);$('snapshot-detail').hidden=true;return}
      for(const item of items){
        const button=document.createElement('button');button.type='button';button.className='snapshot-row';
        const kind=document.createElement('strong');kind.textContent=snapshotKind(item.kind);
        const when=document.createElement('span');when.textContent=shortTime(item.created_at)||item.created_at||'';
        const model=document.createElement('span');model.textContent=item.model||'';
        const extra=[];
        extra.push(Number(item.steps??1)+' 次已发起请求');
        if(item.unsent)extra.push(item.unsent+' 次未发送预检');
        extra.push('约 '+Number(item.estimated_tokens||0)+' token');
        if(item.truncated_blocks)extra.push('截断 '+item.truncated_blocks+' 段');
        if(item.redacted)extra.push('打码 '+item.redacted+' 处');
        const size=document.createElement('span');size.textContent=extra.join(' · ');
        button.append(kind,when,model,size);
        button.onclick=()=>openSnapshot(item.request_id);
        box.appendChild(button);
      }
      if(openLatest)await openSnapshot(items[0].request_id);
    }catch(error){if(load===snapshotListLoad)box.textContent='读取失败：'+error.message+'。点击刷新最近请求重试。'}
  }
  async function openSnapshot(requestId,messageId,detail=$('snapshot-detail'),readOnly=document.documentElement.classList.contains('mobile')){
    const load={};snapshotLoads.set(detail,load);
    detail.hidden=false;detail.textContent='正在读取这一轮请求…';
    const url=messageId?('/api/request-snapshot?message_id='+encodeURIComponent(messageId)):('/api/request-snapshot?id='+encodeURIComponent(requestId||''));
    try{
      const response=await api(url);const data=await response.json();
      if(snapshotLoads.get(detail)!==load)return false;
      if(!response.ok)throw new Error((data&&data.error)||'没有这一轮的快照');
      renderSnapshot(detail,data,(data.steps||[]).length-1,readOnly);return true;
    }catch(error){if(snapshotLoads.get(detail)===load){detail.textContent='读取快照失败：'+error.message+'。点击请求可重试。'}return false}
  }
  async function openInstructionEdit(id){
    if(!instructionsData||document.body.dataset.currentPage!=='instructions'){
      if(!await window.veilWorkspace.go('instructions', null, true))return;
    }
    setInstructionsTab('list');
    if(!instructionsData)return;
    instructionsQuery='';$('instructions-search').value='';
    instructionsOpen=id;instructionsEditing=id;renderInstructions(instructionsData);
    $('instructions-list').querySelector('details[open]')?.scrollIntoView({block:'start'});
  }
  async function editSnapshotInstruction(id){
    if(detachedView&&detachedView!=='instructions'){
      // P2-2 review: the chosen instruction must open in the instructions window too, not only its list.
      if(await window.veilDesktop.detachView('instructions',{x:window.screenX+80,y:window.screenY+80}))
        await window.veilDesktop.openInstruction?.(id);
      return;
    }
    await openInstructionEdit(id);
  }
  window.veilDesktop?.onOpenInstruction?.(id=>{if(typeof id==='string')openInstructionEdit(id)});
  function renderSnapshot(box,bundle,step,readOnly){
    box.hidden=false;box.replaceChildren();
    const steps=Array.isArray(bundle.steps)?bundle.steps:[];
    if(!steps.length){const p=document.createElement('p');p.className='muted';p.textContent='这一轮没有记录。';box.appendChild(p);return}
    const index=Math.max(0,Math.min(step,steps.length-1));
    const record=steps[index];
    const comparison=record.comparison||{};
    const head=document.createElement('article');head.className='surface snapshot-head';
    const title=document.createElement('h3');title.textContent=snapshotKind(record.kind)+' · '+(shortTime(record.created_at)||record.created_at||'');
    const meta=document.createElement('p');meta.className='muted';
    meta.textContent=(record.model||'')+' · 约 '+Number(record.estimated_tokens||0)+' token · 第 '+(index+1)+'/'+steps.length+' 次请求'+(record.trim_note?'　'+record.trim_note:'');
    head.append(title,meta);
    const provenance=document.createElement('p');provenance.className='muted';
    provenance.textContent='请求 '+bundle.request_id+' · '+(record.sent===false?'未发送：仅组装预检，不能当作模型已收到':'已发起模型请求（不代表模型成功回复）')
      +' · '+(comparison.request_id?'对比上一轮 '+comparison.request_id:'没有可对比的上一轮')
      +((comparison.removed||[]).length?' · 上轮有、本轮未发送：'+comparison.removed.join('、'):'');
    head.appendChild(provenance);
    if(bundle.failure){const failure=document.createElement('p');failure.className='instr-error';failure.textContent='本轮模型失败记录：'+bundle.failure;head.appendChild(failure)}
    if((record.memory_ids||[]).length){
      const ids=document.createElement('p');ids.className='muted';
      ids.textContent='自动想起的记忆：'+record.memory_ids.length+' 条（'+record.memory_ids.slice(0,6).join('、')+'）';
      head.appendChild(ids);
    }
    const range=document.createElement('p');range.className='snap-range';
    const cut=Number(record.truncated_blocks||0),hidden=Number(record.redacted||0);
    const tools=Array.isArray(record.tools)?record.tools:[];
    const parts=[];
    parts.push(record.complete?'正文与工具定义都记录了':'有内容被截断或省略'+(cut?'（'+cut+' 段）':''));
    parts.push(hidden?('敏感串打码 '+hidden+' 处（打码处不可还原）'):'没有发现需要打码的敏感串');
    parts.push('工具定义 '+tools.length+' 个 · '+(Math.round(Number(record.tools_bytes||0)/1024*10)/10)+' KB'+(record.tools_complete?'':'（参数过大，已省略）'));
    range.textContent='记录范围：'+parts.join('；');
    head.appendChild(range);
    box.appendChild(head);
    if(steps.length>1){
      const tabs=document.createElement('div');tabs.className='snapshot-steps';
      steps.forEach((step,stepIndex)=>{
        const button=document.createElement('button');button.type='button';
        button.className=stepIndex===index?'active':'';
        const calls=(step.blocks||[]).filter(block=>block.role==='tool').length;
        button.textContent='第 '+(stepIndex+1)+' 次'+(stepIndex>0&&calls?' · '+calls+' 个工具返回':'');
        button.onclick=()=>renderSnapshot(box,bundle,stepIndex,readOnly);
        tabs.appendChild(button);
      });
      box.appendChild(tabs);
    }
    if(tools.length){
      const toolsBox=document.createElement('details');toolsBox.className='snap-tools';
      const summary=document.createElement('summary');summary.textContent='工具能力 · '+tools.length+' 个 · '+Number(record.tools_bytes||0)+' 字节 · '+(comparison.tools_changed===null||comparison.tools_changed===undefined?'无上一轮':comparison.tools_changed?'变化':'未变')+' · 来源：工具定义 / 本地覆盖';
      toolsBox.appendChild(summary);
      for(const tool of tools){
        const item=document.createElement('details');item.className='snap-tool';
        const line=document.createElement('summary');line.textContent=tool.name||'';
        item.appendChild(line);
        const pre=document.createElement('pre');pre.className='instr-text';
        pre.textContent='来源：'+(tool.source||'旧快照未记录来源')+'\n说明：'+(tool.description||'（空）')+'\n参数：'+JSON.stringify(tool.parameters||{},null,1);
        item.appendChild(pre);toolsBox.appendChild(item);
        if(!readOnly&&tool.instruction_id){const edit=document.createElement('button');edit.type='button';edit.textContent='编辑工具说明（下一轮生效）';edit.onclick=()=>editSnapshotInstruction(tool.instruction_id);item.appendChild(edit)}
      }
      box.appendChild(toolsBox);
    }
    const blocks=Array.isArray(record.blocks)?record.blocks:[];
    blocks.forEach((block,blockIndex)=>{
      if(record.cache_prefix>0&&blockIndex===Number(record.cache_prefix)){
        const line=document.createElement('p');line.className='snap-boundary';
        line.textContent='以上是固定前缀（是否命中缓存取决于供应商）；以下是历史与临时内容';
        box.appendChild(line);
      }
      const details=document.createElement('details');details.className='snap-block';
      const summary=document.createElement('summary');
      const label=document.createElement('strong');label.textContent='#'+(blockIndex+1)+' '+block.title;
      const meta2=document.createElement('span');meta2.className='muted';
      meta2.textContent=' '+block.role+' · '+(block.original_chars??block.chars)+' 字符'+(block.bytes!==undefined?' / '+block.bytes+' 字节':'')
        +' · '+(record.sent===false?'未发送':'已发起请求')+' · '+(comparison.changes?.[blockIndex]||'旧快照未对比')
        +' · 来源：'+(block.source||'旧快照未记录来源')
        +(block.label?' · '+block.label:'')+(block.truncated?' · 显示原文已截断':'')
        +' · '+(!readOnly&&block.instruction_id?'可编辑指令':'只读');
      summary.append(label,meta2);details.appendChild(summary);
      const pre=document.createElement('pre');pre.className='instr-text';pre.textContent=block.text||'（空）';details.appendChild(pre);
      if(!readOnly&&block.instruction_id){
        const edit=document.createElement('button');edit.type='button';edit.textContent='编辑指令（下一轮生效，保留本轮快照）';
        edit.onclick=()=>editSnapshotInstruction(block.instruction_id);details.appendChild(edit);
      }
      box.appendChild(details);
    });
  }
  async function openSnapshotTarget(target){
    const isMessage = target.startsWith('message:');
    const id = target.slice(8);
    if (!id || (!isMessage && !target.startsWith('request:'))) return;
    setInstructionsTab('snapshots');
    await (isMessage ? openSnapshot(null,id) : openSnapshot(id));
  }
  window.veilOpenSnapshot = openSnapshotTarget;
  function openSnapshotForMessage(messageId){
    if(document.documentElement.classList.contains('mobile')){
      const layer=document.createElement('dialog');layer.className='chat-confirm-dialog message-memory-dialog';
      layer.setAttribute('aria-label','本次请求');
      const title=document.createElement('h2');title.textContent='本次请求';
      const detail=document.createElement('section');detail.className='message-memory-content';
      const close=document.createElement('button');close.type='button';close.textContent='关闭';
      close.onclick=()=>layer.close();layer.addEventListener('close',()=>layer.remove(),{once:true});
      layer.append(title,detail,close);document.body.appendChild(layer);layer.showModal();
      return openSnapshot(null,messageId,detail,true);
    }
    return window.veilWorkspace.go('instructions', 'message:' + messageId);
  }
  $('instr-tab-list').onclick=()=>setInstructionsTab('list');
  $('instr-tab-snapshots').onclick=()=>setInstructionsTab('snapshots');
  $('snapshots-refresh').onclick=()=>loadSnapshots(document.body.dataset.currentPage==='context');

  $('instructions-search').addEventListener('input',event=>{
    instructionsQuery=String(event.target.value||'').trim().toLocaleLowerCase();
    instructionsOpen='';instructionsEditing='';
    if(instructionsData)renderInstructions(instructionsData);
  });

  function memoryDisplay(raw){
    const match=raw.match(/^---\s*\r?\n([\s\S]*?)\r?\n---\s*(?:\r?\n|$)([\s\S]*)$/);
    if(!match)return {date:'',tags:[],body:raw.trim()};
    const lines=match[1].split(/\r?\n/),tags=[];let date='',inTags=false;
    for(const line of lines){
      if(/^created:\s*/.test(line))date=line.replace(/^created:\s*/, '').replace(/^['"]|['"]$/g,'');
      if(/^tags:\s*$/.test(line)){inTags=true;continue}
      if(inTags&&/^-\s+/.test(line)){tags.push(line.replace(/^-\s+/, '').replace(/^['"]|['"]$/g,''));continue}
      if(inTags&&!/^\s/.test(line))inTags=false;
    }
    const parsed=Date.parse(date);if(Number.isFinite(parsed))date=new Date(parsed).toLocaleString();
    return {date,tags:tags.slice(0,3),body:match[2].trim()};
  }
  async function readRawMemory(memoryId,messageId){
    let offset=0,version='',text='';
    do{
      const params=new URLSearchParams({id:memoryId,offset:String(offset)});if(version)params.set('version',version);
      if(messageId&&document.documentElement.classList.contains('mobile'))params.set('message_id',messageId);
      const response=await api('/api/memory/read?'+params.toString());const page=await response.json();
      if(!response.ok)throw new Error(page.error||'这条记忆读不了');
      if(typeof page.text!=='string'||typeof page.version!=='string')throw new Error('记忆格式无法识别');
      version=page.version;text+=page.text;offset=page.next_offset;
    }while(offset!==null);
    return text;
  }
  async function showMessageMemory(node,heart=false){
    const explanation=veilElement('p','',heart?'当时留下的心情':'这条回复关联的记忆 · 显示当前内容');
    const content=veilElement('div','message-memory-content');
    const status=veilElement('p','',heart?'读取中…':'读取记忆中…');
    content.append(status);
    const closeButton=veilElement('button','','Close');
    openChatDialog({title:heart?'偷看心情':'Recall Memory', content:[explanation,content],
      dialogClass:'message-memory-dialog', dismissLabel:'Close memory details', buttons:[closeButton],
      initialFocus:closeButton, cancelButton:closeButton, returnFocus:node});
    try{
      const result=await api('/api/message/action',{action:heart?'heart':'memory',message_id:node.dataset.messageId});
      const data=await result.json();if(!result.ok)throw new Error(data.message||'读不到记忆引用');
      if(heart){
        if(data.time)explanation.textContent=new Date(data.time).toLocaleString();
        status.style.whiteSpace='pre-wrap';
        const caption=note=>note===''?'放下了之前的心事。':(note||'当时没有留下新的心情。');
        status.textContent=caption(data.note);
        if(data.idea)content.append(veilElement('p','','当时惦记的事'),veilElement('p','',data.idea));
        if(data.followup){
          const later=veilElement('p','',typeof data.followup.note==='string'?'随后留下的心情':'随后惦记的事');
          content.append(later);
          if(typeof data.followup.note==='string'){
            const note=veilElement('p','',caption(data.followup.note));
            note.style.whiteSpace='pre-wrap';
            content.append(note);
          }
          if(data.followup.idea)content.append(veilElement('p','',data.followup.idea));
        }
        return;
      }
      if(!Array.isArray(data.items)||!data.items.length){status.textContent='没有自动带入记忆';return}
      content.replaceChildren();
      for(const memoryId of data.items.slice(0,5)){
        const section=document.createElement('section');section.className='message-memory-entry';
        const heading=document.createElement('h3');heading.textContent='Memory';
        const body=document.createElement('pre');body.textContent='正在读取…';section.append(heading,body);content.appendChild(section);
        try{
          const text=await readRawMemory(memoryId,node.dataset.messageId);
          const memory=memoryDisplay(text);const kind=data.kinds&&typeof data.kinds[memoryId]==='string'?data.kinds[memoryId]:'';heading.textContent=[kind,memory.date,...memory.tags].filter(Boolean).join(' · ')||'Memory';
          body.textContent=memory.body||'（空记忆）';
        }catch(error){body.textContent=error.message||'这条记忆读不了'}
      }
      if(data.items.length>5){const note=document.createElement('p');note.textContent=`仅显示前 5 条，共 ${data.items.length} 条。`;content.appendChild(note)}
    }catch(error){status.textContent=error.message||'读不到记忆引用'}
  }
  return {
    readRawMemory, showMessageMemory,
    loadSnapshots,
    openSnapshotForMessage,
    openInstructions() {
      setInstructionsTab(instructionsTab);
      return loadInstructions();
    },
  };
};

let identityNames={character_name:'角色',user_name:'用户'};
function characterName(){return identityNames.character_name}
function userName(){return identityNames.user_name}
function identityText(text){return String(text).replace(/\{(character_name|user_name)\}/g,(_,key)=>identityNames[key])}
function applyIdentity(state){
  if(identityNames.character_name===(state.character_name||state.name)&&identityNames.user_name===state.user_name)return;
  identityNames={character_name:state.character_name||state.name||'角色',user_name:state.user_name||'用户'};
  for(const attr of ['text','title','aria-label','placeholder','alt'])for(const node of document.querySelectorAll('[data-identity-'+attr+']')){
    const value=identityText(node.getAttribute('data-identity-'+attr));
    if(attr==='text')node.textContent=value;else node.setAttribute(attr,value);
  }
}
function semanticRole(value){
  const aliases={user:'user',character:'character',Lan:'user',lan:'user',Peter:'character',peter:'character',assistant:'character'};
  if(Object.hasOwn(aliases,value))return aliases[value];
  if(value===userName())return 'user';
  if(value===characterName())return 'character';
  return value;
}

const CONTEXT_KINDS={chat:'聊天',autonomy:'自主活动',glance:'瞄一眼'};
let liveContextKey='';
function shortTime(value){const d=value?new Date(value):null;return d&&Number.isFinite(d.getTime())?d.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'}):''}
function contextRow(parts){
  const row=document.createElement('div');row.className='context-row';
  const head=document.createElement('div');head.className='head';
  for(const [tag,cls,text] of parts.head){const el=document.createElement(tag);if(cls)el.className=cls;el.textContent=text;head.appendChild(el)}
  row.appendChild(head);
  for(const [cls,text] of parts.lines){if(!text)continue;const el=document.createElement('div');el.className=cls;el.textContent=text;row.appendChild(el)}
  return row;
}
const TOOL_GROUP_LABELS={web:'上网',github:'GitHub',desktop_control:'动电脑',memory_admin:'整理记忆',build:'干活',garden_forum:'花园论坛',garden_play:'花园游戏',garden_more:'花园其他',nowhere:'乌有乡',xiaohongshu:'小红书',social:'社交',other:'未分组的新工具'};
function kb(bytes){return (bytes/1024).toFixed(1)+'KB'}
function toolGroupLabel(group){return group?(TOOL_GROUP_LABELS[group]||group.replace(/^mcp_/,'服务 ')):'一直带着'}
function renderToolInventory(inv){
  // every tool, its size, whether each request carries it, and how often it was used lately.
  const list=$('context-tools'),summary=$('context-tools-summary');if(!list||!summary)return;
  list.replaceChildren();
  const rows=inv&&Array.isArray(inv.rows)?inv.rows:[];
  if(!rows.length){summary.textContent='';const p=document.createElement('p');p.className='muted';p.textContent='还没有记录。';list.appendChild(p);return}
  const budget=inv.budget||{},over=Array.isArray(inv.over)?inv.over:[];
  summary.textContent=`一直带着 ${kb(inv.always_on_bytes||0)}`+(budget.always_on?` / 上限 ${kb(budget.always_on)}`:'')+` · 调用次数取最近 ${inv.recent_call_total||0} 次`;
  for(const item of over){
    const text=item.kind==='always_on'?`一直带着的工具超出上限：${kb(item.bytes)} / ${kb(item.limit)}`:`「${toolGroupLabel(item.group)}」这一组超出上限：${kb(item.bytes)} / ${kb(item.limit)}`;
    list.appendChild(contextRow({head:[['span','note-status active','超出预算']],lines:[['meta',text]]}));
  }
  const groups=new Map();for(const row of rows){const key=row.group||'';if(!groups.has(key))groups.set(key,[]);groups.get(key).push(row)}
  for(const [group,items] of groups){
    const total=items.reduce((sum,row)=>sum+(row.bytes||0),0);
    list.appendChild(contextRow({head:[['strong','',toolGroupLabel(group)],['time','',`${items.length} 个 · ${kb(total)}`+(group?' · 要用时展开':'')]],
      lines:[['meta',items.map(row=>`${row.name} ${kb(row.bytes||0)}`+(row.recent_calls?` ×${row.recent_calls}`:'')).join('、')]]}));
  }
}
function recallDetails(r){
  const n=v=>Array.isArray(v)?v.length:0;
  const ids=v=>Array.isArray(v)?v.join(', '):'';
  const lines=[];
  if(r.query_chars)lines.push(`这句 ${r.query_chars} 字符（hash ${r.query_hash||'?'}）`);
  const hasBase=Object.prototype.hasOwnProperty.call(r,'relationship_base');
  const base=r.relationship_base||{},baseItems=Array.isArray(base.items)?base.items:[];
  const baseState=!hasBase?'未记录（这条诊断早于关系底色功能）'
    :`存储 ${base.stored_count??'?'} / 有效 ${base.active_count??'?'} / 初选 ${Array.isArray(base.preselected_items)?n(base.preselected_items):'?'} / 选中 ${Array.isArray(base.selected_items)?n(base.selected_items):'?'} / 注入 ${baseItems.length}`
      +(baseItems.length?`：${baseItems.join(', ')}（${base.chars||0} 字，${base.tokens||0} tokens）`:'')
      +(base.reason?`（${base.reason}）`:'');
  lines.push(`关系底色：${baseState}`);
  if(n(base.cross_section_conflicts))lines.push(`跨区冲突提示：${ids(base.cross_section_conflicts)}`);
  if(n(base.dropped))lines.push('关系底色未注入：'+base.dropped.map(x=>`${x.id}（${x.reason||'?'}）`).join('；'));
  if(base.space_tokens!==null&&base.space_tokens!==undefined)lines.push(`本轮必需块之后剩 ${base.space_tokens} tokens 给记忆`);
  if(n(r.relevant_recall))lines.push('相关召回：'+ids(r.relevant_recall));
  const a=r.association||{};
  if(a.candidates!==undefined)lines.push(`扩展候选 ${a.candidates} 条`+(a.reason?`（${a.reason}）`:'')+(n(a.dropped)?'；没选：'+a.dropped.map(x=>`${x.id}（${x.reason||'?'}）`).join('；'):''));
  if(n(r.ombre))lines.push(`记忆返回：${ids(r.ombre)}`);
  if(n(r.hidden))lines.push('不可见：'+r.hidden.map(x=>`${x.id}（${x.reason||'?'}）`).join('；'));
  if(n(r.vector))lines.push(`向量候选：${ids(r.vector)}`);
  const j=r.judge||{};
  if(j.candidates!==undefined)lines.push(`判官候选 ${j.candidates} 条，选中：${ids(j.picked)||'无'}`);
  if(n(r.dropped))lines.push('去重/冷却：'+r.dropped.map(x=>`${x.id}（${x.reason||'?'}）`).join('；'));
  if(n(r.injected))lines.push(`注入：${ids(r.injected)}`);
  if(n(r.opening))lines.push(`开场：${ids(r.opening)}`);
  const b=r.budget||{};
  if(b.space!==undefined)lines.push(`本轮记忆预算：可用 ${b.space} tokens，记忆 ${b.memory_allowance??'?'}，实际 ${b.memory_used??'?'}（${b.reason==='proportional'?'与历史按需分配':'全部放得下'}）；历史保留 ${b.history_allowance??'?'}，最近一轮保护 ${b.protected??'?'}`);
  if(n(r.items))lines.push('注入明细：'+r.items.map(x=>`${x.id}（${x.source||'?'}${x.tokens?`，${x.tokens} tokens`:''}${x.complete===false?'，只给完整段落':''}${x.event?`，事件 ${x.event}`:''}）`).join('；'));
  if(n(r.reused))lines.push(`已在历史里、未重复粘贴：${ids(r.reused)}`);
  if(n(r.budget_dropped))lines.push(`预算舍弃：${ids(r.budget_dropped)}`);
  if(r.final_trim)lines.push('最终请求又被裁（已预算但仍超长）：'+r.final_trim);
  if(r.failure)lines.push('检索故障：'+r.failure);
  return lines.join('\n')||'这轮没有诊断';
}
function recallText(r){
  if(!r)return '';
  const n=v=>Array.isArray(v)?v.length:0;
  const parts=[];
  // a row with "recall = 0" must never again read as "he has no relationship background".
  const hasBase=Object.prototype.hasOwnProperty.call(r,'relationship_base');
  const base=r.relationship_base||{},baseItems=Array.isArray(base.items)?base.items:[];
  parts.push(!hasBase?'关系底色未记录'
    :baseItems.length?`关系底色 ${baseItems.length} 条${base.degraded?'（没全放下）':''}`
    :`关系底色 0 条${base.reason?`（${base.reason}）`:''}`);
  const relevant=n(r.relevant_recall);
  parts.push(`相关 ${relevant} 条`);
  if(n(r.opening))parts.push(`开场 ${n(r.opening)} 条`);
  parts.push(`记忆 ${n(r.ombre)} 条`);
  if(n(r.hidden)){
    const reasons=[...new Set((r.hidden||[]).map(x=>x&&x.reason).filter(Boolean))];
    parts.push(`不可见 ${n(r.hidden)} 条${reasons.length?'（'+reasons.join('/')+'）':''}`);
  }
  const j=r.judge||{};
  if(j.status==='failed')parts.push('判官失败，用普通检索');
  else if(j.status==='empty')parts.push('判官没找到相关的');
  else if(j.status==='chosen')parts.push(`判官选 ${n(j.picked)} 条`);
  else parts.push('没用判官');
  parts.push(`注入 ${n(r.injected)} 条`);
  if(n(r.dropped))parts.push(`去重/冷却 ${n(r.dropped)} 条`);
  if(n(r.budget_dropped))parts.push(`预算舍弃 ${n(r.budget_dropped)} 条`);
  if(r.final_trim)parts.push('最终请求又裁掉记忆');
  if(r.failure)parts.push('检索故障：'+r.failure);
  return '记忆：'+parts.join('；');
}
let voiceStyleEnabled=false,voiceStyleSaved=null;
function renderVoiceStyle(v){
  // Lan's rules and sample exchanges for how he talks; never overwrite text she is editing.
  const block=$('voice-style-block');if(!block)return;
  if(!v||v.available!==true){block.hidden=true;return}
  block.hidden=false;voiceStyleEnabled=v.enabled===true;
  $('voice-style-summary').textContent=(voiceStyleEnabled?'开着':'已关闭')+` · ${v.samples||0} 段样例 · ${v.characters||0} / ${v.limit||0} 字`;
  $('voice-style-toggle').checked=voiceStyleEnabled;
  if(detachedView){$('voice-style-control').hidden=$('voice-style-save').hidden=true;$('voice-style-text').readOnly=true} // a detached context window only reads
  const box=$('voice-style-text'),text=typeof v.text==='string'?v.text:'';
  if(voiceStyleSaved===null||box.value===voiceStyleSaved)box.value=text;
  voiceStyleSaved=text;
}
async function postVoiceStyle(body,done){
  const note=$('voice-style-note');note.textContent='';
  try{const r=await api('/api/voice-style',body);const d=await r.json();
    if(!r.ok)throw new Error(d.error||'没保存成功');
    if(body.text!==undefined&&$('voice-style-text').value===body.text)voiceStyleSaved=null;
    renderVoiceStyle(d.voice_style);note.textContent=done}
  catch(e){note.textContent=e.message||'没保存成功'}
}
let workCheckpointClosing=false;
function renderWorkCheckpoint(cp){
  const block=$('work-checkpoint-block'),list=$('work-checkpoint'),summary=$('work-checkpoint-summary'),close=$('work-checkpoint-close');
  if(!block)return;
  if(!cp){block.hidden=true;return}
  block.hidden=false;
  const state={open:'进行中',closed:'已结束',expired:'已失效'}[cp.status]||cp.status||'';
  summary.textContent=state+(cp.status==='open'?'：结束后不再带入':'');
  list.replaceChildren();
  const rows=(items,label)=>Array.isArray(items)&&items.length?label+'：'+items.slice(0,4).map(r=>`${r.tool||'?'} ${r.path||''}${r.state?'（'+r.state+'）':''}`).join('；')+(items.length>4?`；另有 ${items.length-4} 条`:''):'';
  const lines=[
    ['meta',cp.goal?'目标：'+cp.goal:'目标：待确认'],
    ['meta',rows(cp.confirmed,'已确认')],
    ['meta',rows(cp.unconfirmed,'未确认（先核实）')],
    ['meta',rows(cp.failed,'失败或被拒绝')],
    ['meta','下一步：'+(cp.next_step||'待确认')],
    ['meta','记录于 '+(shortTime(cp.updated_at)||'未知')+(cp.closed_at?'，结束于 '+shortTime(cp.closed_at):'')]
  ];
  list.appendChild(contextRow({head:[['strong','','工作断点'],['meta','',cp.goal?'':'目标待确认']],lines}));
  if(close){
    close.hidden=cp.status!=='open'||!!detachedView||workCheckpointClosing;
    close.textContent=workCheckpointClosing?'正在结束…':'结束这个断点';
  }
}
function bindLiveContextControls(){
  if($('voice-style-toggle')){
    $('voice-style-toggle').onchange=async event=>{
      const toggle=event.currentTarget;toggle.disabled=true;
      try{await postVoiceStyle({enabled:toggle.checked},toggle.checked?'已开启':'已关闭')}
      finally{toggle.checked=voiceStyleEnabled;toggle.disabled=false}
    };
    $('voice-style-save').onclick=()=>postVoiceStyle({text:$('voice-style-text').value},'已保存，旧版本留在 persona/versions 里。');
  }
  if($('work-checkpoint-close')){
    $('work-checkpoint-close').onclick=async()=>{
      if(workCheckpointClosing)return;
      if(!confirm('结束这个断点？'))return;
      workCheckpointClosing=true;renderWorkCheckpoint(liveCheckpoint);
      try{const r=await api('/api/work-checkpoint',{action:'close',id:liveCheckpoint&&liveCheckpoint.id});const d=await r.json();
        if(!r.ok)throw new Error(d.error||'没有结束成功');
        liveCheckpoint=d.work_checkpoint||liveCheckpoint;
      }catch(e){alert(e.message||'没有结束成功')}
      finally{workCheckpointClosing=false;if(liveCheckpoint)renderWorkCheckpoint(liveCheckpoint)}
    };
  }
}

let liveCheckpoint=null;
function renderLiveContext(live){
  live=live||{};
  const key=JSON.stringify(live);
  if(key===liveContextKey)return;
  liveContextKey=key;
  liveCheckpoint=live.work_checkpoint||null;
  renderWorkCheckpoint(liveCheckpoint);
  const turns=Array.isArray(live.turns)?live.turns:[],turnList=$('context-turns');turnList.replaceChildren();
  if(!turns.length){const p=document.createElement('p');p.className='muted';p.textContent='还没有记录';turnList.appendChild(p)}
  for(const turn of turns){
    const tools=Array.isArray(turn.tools)?turn.tools:[];
    const counts={};for(const item of tools){const name=item.tool||'?';counts[name]=(counts[name]||0)+1}
    const toolText=Object.entries(counts).map(([name,count])=>count>1?`${name} ×${count}`:name).join('、');
    const row = contextRow({head:[['time','',shortTime(turn.time)],['strong','',CONTEXT_KINDS[turn.kind]||turn.kind||'请求']],
      lines:[[ 'meta',(turn.history_dropped_rounds>0?`原文 ${turn.history_rounds??0} 轮（共 ${turn.history_total_rounds??'?'} 轮，未带 ${turn.history_dropped_rounds} 轮${turn.history_dropped_since?'，最早 '+shortTime(turn.history_dropped_since):''}）`:`原文 ${turn.history_rounds??0} 轮`)+` · 背景 ${turn.background_count||0} 段 · 长期记忆 ${turn.memory_count||0} 条`+(turn.estimated_input_tokens?` · 约 ${turn.estimated_input_tokens} tokens`:'')],
        ['meta',turn.trim_note||''],
        ['meta',recallText(turn.recall)],
        ['meta',toolText?'工具：'+toolText:'']]});
    if(turn.recall){
      const details=document.createElement('details');
      const summary=document.createElement('summary');summary.className='meta';summary.textContent='候选明细';
      const body=document.createElement('div');body.className='meta';body.style.whiteSpace='pre-wrap';body.textContent=recallDetails(turn.recall);
      details.append(summary,body);row.appendChild(details);
    }
    turnList.appendChild(row);
  }
  renderToolInventory(live.tool_inventory);
  renderVoiceStyle(live.voice_style);
}


function renderDashboard(s){
    window.diagnosticsRenderStatus?.(s);
    activityEnabled=s.activity_enabled===true;
    const nextDate=s.next_wake_at?new Date(s.next_wake_at):null;
    const next=nextDate&&Number.isFinite(nextDate.getTime())?nextDate.toLocaleString():'';
    $('next-wake').textContent=next||s.next_wake_reason||'没有确定的唤醒时间';
    $('next-wake-reason').textContent=next?'下次自主活动时间':'';
    const state=!activityEnabled?'已暂停':(s.autonomy_busy?'正在活动':'已开启');
    $('header-autonomy-status').textContent=state;
    $('autonomy-indicator').className='status-dot '+(!activityEnabled?'is-offline':s.autonomy_busy?'is-busy':'is-online');
    $('header-next-wake').textContent=nextDate&&Number.isFinite(nextDate.getTime())
      ?nextDate.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'}):'未确定';
    $('header-next-wake').parentElement.title=next||s.next_wake_reason||'没有确定的唤醒时间';
    $('activity-state').textContent=state;
    $('activity-status').textContent=state;
    if(document.body.dataset.currentPage==='activity')
      renderActivity(s.activity_history||[],s.tool_activity||[],s.glance_activity||[]);

    const context=dashboardContext();
    if(context==='full'&&s.live_context)renderLiveContext(s.live_context);
    if(context==='voice'&&Object.hasOwn(s,'voice_style'))renderVoiceStyle(s.voice_style);
    renderModels(s.models);
    $('activity-toggle').checked=activityEnabled;
    $('activity-toggle').disabled=stopping||stopped||exiting;
    $('wakes-today').textContent=Number.isInteger(s.wakes_today)&&Number.isInteger(s.daily_max_runs)?s.wakes_today+' / '+s.daily_max_runs+' 次':'未提供';
    $('quiet-status').textContent=s.quiet_hours||'未配置';
    $('quiet-toggle').checked=s.quiet_enabled===true;
    $('quiet-toggle').disabled=!s.quiet_hours||stopping||stopped||exiting;
    const glanceEnabled=s.glance_enabled===true;
    $('glance-status').textContent=!glanceEnabled?'已暂停':s.autonomy_busy?'正在瞄一眼':'已开启（15–40 分钟）';
    const glanceNext=s.glance_next_at?new Date(s.glance_next_at):null;
    $('glance-next').textContent=glanceNext&&Number.isFinite(glanceNext.getTime())?glanceNext.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'}):(!glanceEnabled?'未排定':'等待电脑前活动');
    $('glance-toggle').checked=glanceEnabled;
    $('glance-toggle').disabled=stopping||stopped||exiting;
    $('exit-service').disabled=stopping||stopped||exiting;
    applyIdentity(s);document.title=characterName();$('title').textContent=characterName();$('header-model-name').textContent=s.models?.use?.peter||'';
    const capabilityText=s.capability_record||'No capability updates recorded yet.';
    if($('capability-record-text').textContent!==capabilityText)$('capability-record-text').textContent=capabilityText;
    const currentCapabilities=s.current_capabilities||'Current capabilities are not available.';
    if($('current-capabilities-text').textContent!==currentCapabilities)$('current-capabilities-text').textContent=currentCapabilities;
}

function veilElement(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = String(text);
  return node;
}

function openChatDialog({title, content, buttons, initialFocus, cancelButton, returnFocus=document.activeElement,
                         role='dialog', dialogClass='', buttonClass='', dismissLabel='Close', onCancel}) {
  const layer=veilElement('div','chat-confirm-layer');
  const backdrop=veilElement('button','chat-confirm-backdrop');
  backdrop.type='button';
  backdrop.tabIndex=-1;
  backdrop.setAttribute('aria-label',dismissLabel);
  const dialog=veilElement('section','chat-confirm-dialog'+(dialogClass?' '+dialogClass:''));
  dialog.setAttribute('role',role);
  dialog.setAttribute('aria-modal','true');
  dialog.setAttribute('aria-label',title);
  const actions=veilElement('div',buttonClass);
  for(const button of buttons)button.type='button';
  actions.append(...buttons);
  dialog.append(veilElement('h2','',title),...content,actions);
  layer.append(backdrop,dialog);
  const close=()=>{
    if(!layer.isConnected)return;
    layer.remove();
    returnFocus?.focus({preventScroll:true});
  };
  const cancel=()=>{close();onCancel?.()};
  backdrop.onclick=cancel;
  cancelButton.onclick=cancel;
  dialog.addEventListener('keydown',event=>{
    if(event.key==='Escape'){event.preventDefault();cancel();return}
    if(event.key!=='Tab')return;
    const targets=[...dialog.querySelectorAll('button:not(:disabled),textarea:not(:disabled)')];
    const edge=event.shiftKey?targets[0]:targets.at(-1);
    if(document.activeElement===edge){
      event.preventDefault();
      (event.shiftKey?targets.at(-1):targets[0])?.focus();
    }
  });
  document.body.append(layer);
  initialFocus.focus();
  return close;
}
