// Tool activity status display helpers.
function activityStatus(state,detail){
  if(state==='进行中'||state==='部分完成')return {text:state,className:'running'};
  if(state==='成功')return {text:'成功',className:'success'};
  // 工单 415：拒绝的原因各不相同，状态只报「被拒绝」，真实原因在展开的「执行结果」里。
  if(state==='被拒绝')return {text:'被拒绝',className:'failure'};
  if(state==='待选择')return {text:'待他选择',className:'running'};
  if(state==='出错'||state==='失败')return {text:String(detail||'').startsWith('工具内部故障')?'工具内部故障':'失败',className:'failure'};
  return {text:state||'未知',className:'neutral'};
}
function activityTime(value){const date=value?new Date(value):null;return date&&Number.isFinite(date.getTime())?date.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit',second:'2-digit'}):'--:--:--'}

function activityDetails(record){
  const lines=[record.started_at+' → '+record.finished_at,
    '结果：'+record.result+'；'+record.result_reason];
  const note=record.note||record.decision;
  if(note)lines.push('当时想法/记录：'+note);
  if(record.deferred_thought)lines.push('未送出念头：'+record.deferred_thought);
  lines.push('已留存文件：'+((record.lab_files_changed||[]).join('、')||'无'));
  for(const item of record.tools||[])lines.push(item.tool+' | '+item.path+' | '+item.state+
    (item.result_state==='已截断'?'；结果截断，只给部分':
      item.result_state==='结果过长'?'；结果过长，没给模型':''));
  if(record.current_focus)lines.push('当时关注：'+record.current_focus);
  if(record.next_step)lines.push('下一步：'+record.next_step);
  lines.push('本次费用：¥'+record.cost_cny);
  return lines.join('\n');
}
const TOOL_LABELS={
  subagent:'子 Agent', run_command:'运行命令', desktop_icons_read:'查看桌面图标', desktop_icons_arrange:'排列桌面图标',
  desktop_icons_restore:'恢复桌面图标', read_text_file:'读取文件', read_multiple_files:'读取多个文件', read_image:'查看图片',
  write_file:'写入文件', append_file:'追加文件', edit_file:'编辑文件', delete_file:'删除文件',
  list_directory:'查看文件夹', directory_tree:'查看目录树', search_files:'查找文件', get_file_info:'查看文件信息',
  create_directory:'创建文件夹', move_lab_file:'移动 Lab 文件', lab_file_digest:'核对 Lab 文件', hold:'保存记忆',
  breath_search:'查找记忆', trace:'更新记忆', dream:'整理记忆', letter_write:'写记忆信件',
  letter_read:'读记忆信件', memory_history:'查看记忆历史', memory_catalog:'查看记忆目录', memory_read:'读取记忆',
  long_task_status:'查看长期任务', long_task_update:'更新长期任务', web_search:'联网搜索', web_fetch:'读取网页',
  send_message:'发送消息', screen_pop:'屏幕弹出',
};
const NOWHERE_TOOL_LABELS={say:'记录乌有乡语录',quotes:'查看旅程语录',bury:'埋藏纪念品'};
function combinedActivity(){
  const tools=toolActivity.map(item=>({...item,kind:item.category||'tool'}));
  const autonomy=autonomyActivity.map((item,index)=>({call_id:'autonomy:'+(item.started_at||index),tool:'自主活动',path:item.result_reason||item.decision||(characterName()+' 完成了一次自主活动'),state:item.result==='完成'?'成功':item.result,detail:activityDetails(item),started_at:item.started_at,finished_at:item.finished_at,source:'自主活动',kind:'autonomy'}));
  const glances=glanceActivity.map((item,index)=>({call_id:'glance:'+(item.started_at||index),tool:'瞄一眼',path:(item.foreground?.application||'未识别窗口')+' · '+(item.foreground?.title||item.result_reason||''),state:item.result==='完成'?'成功':item.result,detail:['窗口：'+(item.foreground?.application||'未识别窗口')+' · '+(item.foreground?.title||'窗口标题不可用'),item.decision,item.result_reason!==item.decision?item.result_reason:'','本次费用：¥'+item.cost_cny].filter(Boolean).join('\n'),started_at:item.started_at,finished_at:item.finished_at,source:'瞄一眼',kind:'glance'}));
  return [...tools,...autonomy,...glances].sort((a,b)=>String(b.started_at||b.finished_at||'').localeCompare(String(a.started_at||a.finished_at||'')));
}
function createActivityRow(item,key){
  const details=document.createElement('details');details.className='tool-activity-row';details.dataset.activityCallId=key;details.open=item.state==='进行中';
  const summary=document.createElement('summary'),head=document.createElement('div');head.className='activity-record-head';
  const title=document.createElement('div'),time=document.createElement('time'),name=document.createElement('strong'),status=document.createElement('span');
  title.append(time,name);head.append(title,status);
  const meta=document.createElement('div');meta.className='activity-record-meta';
  const code=document.createElement('code'),source=document.createElement('span');meta.append(code,source);summary.append(head,meta);
  const body=document.createElement('div');body.className='activity-detail';const dl=document.createElement('dl');
  const values={};
  for(const label of ['操作对象','开始时间','完成时间','执行结果']){
    const dt=document.createElement('dt'),dd=document.createElement('dd');dt.textContent=label;
    if(label==='执行结果'){values.result=document.createElement('pre');values.resultContainer=dd;dd.appendChild(values.result)}else values[label]=dd;
    dl.append(dt,dd);
  }
  body.appendChild(dl);details.append(summary,body);
  return {details,time,name,status,code,source,values};
}
function activityDate(value){
  if(!value)return '';
  const date=new Date(value);
  return Number.isFinite(date.getTime())?date.toLocaleString():String(value);
}
function appendNowhereField(parent,label,value){
  if(value===null||value===undefined||value==='')return;
  const line=document.createElement('p');line.className='nowhere-result-meta';
  const name=document.createElement('span');name.textContent=label+'：';line.append(name,document.createTextNode(String(value)));parent.appendChild(line);
}
function renderNowhereResult(item,parsed){
  const card=document.createElement('div');card.className='nowhere-readable';
  const heading=document.createElement('strong');
  if(parsed.kind==='say'){
    heading.textContent=(characterName()+' 留下一段语录');card.appendChild(heading);
    if(parsed.text!==null){const quote=document.createElement('blockquote');quote.className='nowhere-quote';quote.textContent=parsed.text;card.appendChild(quote)}
    else{const note=document.createElement('p');note.className='nowhere-result-meta';note.textContent='语录已记下';card.appendChild(note)}
    if(parsed.truncated)appendNowhereField(card,'说明','语录按长度上限截短');
  }else if(parsed.kind==='quotes'){
    heading.textContent=`本旅程语录（${parsed.returnedCount} 条）`;card.appendChild(heading);
    if(!parsed.quotes.length){const empty=document.createElement('p');empty.className='nowhere-result-meta';empty.textContent=parsed.returnedCount?'没有可展示的原文':'这次没有语录';card.appendChild(empty)}
    for(const quoteData of parsed.quotes){
      const entry=document.createElement('article');entry.className='nowhere-quote-entry';
      const quote=document.createElement('blockquote');quote.className='nowhere-quote';quote.textContent=quoteData.text;entry.appendChild(quote);
      const meta=document.createElement('div');meta.className='nowhere-result-meta-list';
      if(quoteData.place)appendNowhereField(meta,'地点',quoteData.place);
      if(quoteData.sim_time)appendNowhereField(meta,'旅程时间',activityDate(quoteData.sim_time));
      if(Array.isArray(quoteData.pos)&&quoteData.pos.length>=2)appendNowhereField(meta,'坐标',quoteData.pos.slice(0,2).join('，'));
      entry.appendChild(meta);card.appendChild(entry);
    }
    if(parsed.duplicateCount){const note=document.createElement('p');note.className='nowhere-result-meta';note.textContent=`其中 ${parsed.duplicateCount} 条重复`;card.appendChild(note)}
  }else{
    heading.textContent='埋藏纪念品';card.appendChild(heading);
    if(parsed.name)appendNowhereField(card,'纪念品',parsed.name);
    if(parsed.pos&&parsed.pos.length>=2)appendNowhereField(card,'地点',parsed.pos.slice(0,2).join('，'));
    if(parsed.source)appendNowhereField(card,'来源',parsed.source);
    if(parsed.buried_at)appendNowhereField(card,'埋藏时间',activityDate(parsed.buried_at));
    if(parsed.description)appendNowhereField(card,'纪念品描述',parsed.description);
    if(parsed.note){const note=document.createElement('blockquote');note.className='nowhere-quote nowhere-note';note.textContent=parsed.note;card.appendChild(note)}
  }
  const raw=document.createElement('details');raw.className='nowhere-raw-result';
  const summary=document.createElement('summary');summary.textContent='查看原始结果';
  const pre=document.createElement('pre');pre.textContent=String(item.detail||'');raw.append(summary,pre);card.appendChild(raw);
  return card;
}
function updateActivityRow(row,item){
  row.time.textContent=activityTime(item.started_at||item.finished_at);
  const nowhereKind=window.VeilNowhereActivity?.toolKind(item.canonical_tool||item.tool);
  row.name.textContent=nowhereKind?NOWHERE_TOOL_LABELS[nowhereKind]:(TOOL_LABELS[item.tool]||item.tool);
  const screenPopOpen=['还开着','弹幕播放中'].includes(item.screen_pop_state);
  const state=item.screen_pop_state
    ? {text:item.screen_pop_state,className:screenPopOpen?'running':'success'}
    : activityStatus(item.state,item.detail);
  row.status.className='activity-state '+state.className;row.status.textContent=state.text;
  row.code.textContent=nowhereKind?'乌有乡':item.tool;row.source.textContent='来源：'+(item.source||'聊天');
  row.values['操作对象'].textContent=nowhereKind?'乌有乡旅行记录':(item.path||'未提供');
  row.values['开始时间'].textContent=item.started_at?new Date(item.started_at).toLocaleString():'旧记录没有开始时间';
  row.values['完成时间'].textContent=item.finished_at?new Date(item.finished_at).toLocaleString():item.state==='进行中'?'尚未完成':'旧记录没有完成时间';
  const resultNote=item.result_state==='已截断'?'\n结果已截断':
    item.result_state==='结果过长'?'\n结果过长，没给模型':'';
  const resultDetail=String(item.detail||state.text);
  const friendly=window.VeilNowhereActivity?.parse(item,toolActivity);
  if(friendly){
    // 内容没变就复用现有 DOM，避免刷新时重建 <pre> 把滚动位置弹回顶部
    const friendlyKey=String(item.detail||'')+'\u0000'+JSON.stringify(friendly);
    if(row.friendlyKey!==friendlyKey||!row.values.resultContainer.querySelector('.nowhere-readable')){
      const oldRaw=row.values.resultContainer.querySelector('.nowhere-raw-result');
      const rawWasOpen=oldRaw?.open===true,rawTop=oldRaw?.querySelector('pre')?.scrollTop||0;
      const rendered=renderNowhereResult(item,friendly);
      const raw=rendered.querySelector('.nowhere-raw-result');if(raw)raw.open=rawWasOpen;
      row.values.resultContainer.replaceChildren(rendered);
      const newPre=raw?.querySelector('pre');if(newPre&&rawTop)newPre.scrollTop=rawTop;
      row.friendlyKey=friendlyKey;
    }
  }
  else{
    row.friendlyKey=null;
    // 刷新时内容没变就不要动 DOM：重新挂载或重写 textContent 会把「执行结果」框的滚动位置弹回顶部
    const container=row.values.resultContainer,pre=row.values.result;
    if(container.firstElementChild!==pre||container.childNodes.length!==1)container.replaceChildren(pre);
    const nextText=resultDetail+(resultNote&& !resultDetail.includes('结果已截断')?resultNote:'');
    if(pre.textContent!==nextText){const top=pre.scrollTop;pre.textContent=nextText;pre.scrollTop=top}
  }
}
function renderActivityTimeline(){
  const all=combinedActivity();
  const visible=all.filter(item=>activityFilter==='all'||item.kind===activityFilter||(activityFilter==='autonomy'&&item.source==='自主活动'));
  const list=$('activity-timeline');$('activity-count').textContent=all.length+' 条记录';
  const running=toolActivity.filter(item=>item.state==='进行中').length;
  $('activity-work-status').textContent=running?`${running} 项工具执行中`:'等待工具调用';
  $('activity-work-dot').className='status-dot '+(running?'is-busy':'is-online');
  const present=new Set(all.map(item=>String(item.call_id||`${item.tool}:${item.started_at||item.finished_at||''}`)));
  for(const [key,row] of activityRowNodes){if(!present.has(key)){row.details.remove();activityRowNodes.delete(key)}}
  const visibleKeys=new Set(visible.map(item=>String(item.call_id||`${item.tool}:${item.started_at||item.finished_at||''}`)));
  for(const node of [...list.children])if(!visibleKeys.has(node.dataset.activityCallId||''))node.remove();
  let empty=list.querySelector('[data-activity-empty]');
  if(!visible.length){
    if(!empty){empty=document.createElement('p');empty.dataset.activityEmpty='true';empty.className='muted';list.appendChild(empty)}
    empty.textContent=all.length?'没有记录':'还没有记录';return;
  }
  empty?.remove();
  let cursor=list.firstElementChild;
  for(const item of visible){
    const key=String(item.call_id||`${item.tool}:${item.started_at||item.finished_at||''}`);
    let row=activityRowNodes.get(key);
    if(!row){row=createActivityRow(item,key);activityRowNodes.set(key,row)}
    updateActivityRow(row,item);
    if(row.details===cursor)cursor=cursor.nextElementSibling;
    else list.insertBefore(row.details,cursor);
  }
}
let activitySignature='';
function renderActivity(history,tools,glances){
  const records=[history,tools,glances].map(items=>Array.isArray(items)?items:[]);
  const signature=JSON.stringify(records);
  if(signature===activitySignature)return;
  activitySignature=signature;
  [autonomyActivity,toolActivity,glanceActivity]=records;
  renderActivityTimeline();
}
