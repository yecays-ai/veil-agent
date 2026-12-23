const LIFE_LABEL={event:'日历记录',note:'待办便签',plan:'长期计划',diary:'日记',deadline:'截止日'};
let lifeRows=[],lifeOwner='all',lifeKind='all',lifeDay='';
const lifeDateKey=d=>d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');
const lifeToday=()=>lifeDateKey(new Date());
let lifeRevision=0,lifeLoadRevision=0,lifeFolded=0,lifePeriods=null;
// both see every record; the filter only picks who wrote it. Moods are two emoji a day (Lan above, Peter below);
// daily todos keep a per-day log, so a past day shows what was ticked then and stays read-only.
let lifeMoods={},lifeChecks={started:null,days:{}},lifePicker=null,lifeRenderDeferred=false,lifeAutoRecordEnabled=true;
const lifeActor=x=>semanticRole(x.created_by||x.owner||'共同');
const lifeWriter=x=>lifeActor(x)==='user'?userName():lifeActor(x)==='character'?characterName():lifeActor(x);
const lifeOneOffNote=x=>x.kind==='note'&&x.repeat!=='daily'&&x.repeat!=='weekly';
const lifeWeeklyDue=(x,day)=>day>=x.date&&(Date.parse(day)-Date.parse(x.date))%604800000===0;
const lifeEventOrder=(a,b)=>(a.time||'99:99').localeCompare(b.time||'99:99')||String(a.title).localeCompare(String(b.title));
async function loadLife(){
  if(lifeKind==='wallet')return loadWallet();
  const revision=lifeRevision,loadRevision=++lifeLoadRevision;
  try{
    const r=await api('/api/life');
    const d=await r.json();
    if(!r.ok)throw Error(d.error||'读取失败');
    if(revision!==lifeRevision||loadRevision!==lifeLoadRevision)return;
    lifeRows=d.records||[];
    lifePeriods=d.periods??null;
    lifeFolded=d.folded||0;
    lifeMoods=d.moods&&typeof d.moods==='object'?d.moods:{};
    lifeChecks=d.daily_checks&&typeof d.daily_checks==='object'?{started:d.daily_checks.started||null,days:d.daily_checks.days||{}}:{started:null,days:{}};
    lifeAutoRecordEnabled=d.auto_record_enabled!==false;
    const auto=$('life-auto-record');
    if(auto)auto.textContent='聊天约定自动记日历：'+(lifeAutoRecordEnabled?'开':'关');
  // An open emoji panel is not torn down by the 15-second refresh; the page catches up when it closes.
  if(lifePicker){
      lifeRenderDeferred=true;
      return
    }
    renderLife()
  }catch(e){
    if(revision!==lifeRevision||loadRevision!==lifeLoadRevision)return;
    lifeRows=[];
    lifePeriods=null;
    lifeFolded=0;
    if(lifePicker){
      lifeRenderDeferred=true;
      return
    }
    renderLife();
    $('life-count').textContent=e.message||'生活记录暂不可用'
  }
}
function lifeCalendar(selected,records){
  const month=new Date(selected.getFullYear(),selected.getMonth(),1),start=new Date(month);start.setDate(1-((month.getDay()+6)%7));
  const grid=document.createElement('div');grid.className='life-calendar';
  const heading=document.createElement('div');heading.className='life-calendar-heading';
  const prev=document.createElement('button');prev.type='button';prev.setAttribute('aria-label','上个月');prev.textContent='‹';
  const next=document.createElement('button');next.type='button';next.setAttribute('aria-label','下个月');next.textContent='›';
  const label=document.createElement('strong');label.textContent=month.toLocaleDateString('zh-CN',{year:'numeric',month:'long'});
  const today=document.createElement('button');today.type='button';today.className='calendar-today';today.textContent='今天';today.onclick=()=>{lifeDay=lifeToday();$('life-day').value=lifeDay;renderLife()};
  prev.onclick=()=>{lifeDay=lifeDateKey(new Date(month.getFullYear(),month.getMonth()-1,1));$('life-day').value=lifeDay;renderLife()};
  next.onclick=()=>{lifeDay=lifeDateKey(new Date(month.getFullYear(),month.getMonth()+1,1));$('life-day').value=lifeDay;renderLife()};
  const monthNav=document.createElement('div');monthNav.className='calendar-month-nav';monthNav.append(prev,label,next);heading.append(monthNav,today);grid.append(heading);
  const days=document.createElement('div');days.className='life-calendar-days';
  for(const name of ['一','二','三','四','五','六','日']){const cell=document.createElement('span');cell.textContent=name;days.append(cell)}
  const slots=Math.ceil(((month.getDay()+6)%7+new Date(month.getFullYear(),month.getMonth()+1,0).getDate())/7)*7;
  for(let i=0;i<slots;i++){
    const date=new Date(start);date.setDate(start.getDate()+i);const key=lifeDateKey(date),cell=document.createElement('button');cell.type='button';cell.className=date.getMonth()===month.getMonth()?'':'outside';
    const number=document.createElement('span');number.className='calendar-day-number';number.textContent=String(date.getDate());cell.append(number);
    const count=records.filter(x=>x.state!=='cancelled'&&((x.kind==='event'||lifeOneOffNote(x))&&x.date===key||x.repeat==='weekly'&&lifeWeeklyDue(x,key))).length,mood=lifeMoodsFor(key),moodText=[mood.user&&(userName()+' ')+mood.user.emoji,mood.character&&(characterName()+' ')+mood.character.emoji].filter(Boolean);
    // Under the number: the two moods in one line (Lan, then Peter), with the dot after them when something is written.
    if(count||moodText.length){cell.classList.add('has-record');const line=document.createElement('span');line.className='calendar-day-line';line.setAttribute('aria-hidden','true');
      for(const person of ['user','character'])if(mood[person]){const face=document.createElement('span');face.className='calendar-mood '+person;face.textContent=mood[person].emoji;line.append(face)}
      if(count){const marker=document.createElement('span');marker.className='calendar-day-marker';line.append(marker)}cell.append(line)}
    if(key===lifeToday())cell.classList.add('today');if(key===lifeDay)cell.classList.add('selected');
    const period=lifePeriodOn(key);if(period)cell.classList.add('calendar-period-day');
    const aria=[date.toLocaleDateString('zh-CN',{year:'numeric',month:'long',day:'numeric'}),period?'经期记录':'',count?`${count} 项安排或待办`:'',moodText.length?'心情 '+moodText.join('、'):''].filter(Boolean).join('，');
    cell.setAttribute('aria-label',aria);cell.setAttribute('aria-pressed',String(key===lifeDay));cell.onclick=()=>{lifeDay=key;$('life-day').value=key;renderLife()};days.append(cell)
  }
  grid.append(days,lifePeriodSummary());return grid
}
function lifeDeadlineLabel(date,today){
  const days=Math.round((Date.parse(date)-Date.parse(today))/86400000);
  return days===0?'今天截止':days>0?'还剩 '+days+' 天':'已过 '+(-days)+' 天'
}
function lifeDeadlineSection(records,today){
  const section=document.createElement('section');section.className='agenda-group life-deadlines';
  const head=document.createElement('header');head.className='agenda-group-heading';
  const title=document.createElement('h3');title.textContent='截止日';head.append(title);section.append(head);
  const active=records.filter(row=>row.kind==='deadline'&&row.state==='active').sort((a,b)=>a.date.localeCompare(b.date));
  for(const row of active){
    const card=document.createElement('button');card.type='button';card.className='life-card deadline-row';
    const name=document.createElement('strong');name.textContent=row.title;
    const remaining=document.createElement('span');remaining.textContent=lifeDeadlineLabel(row.date,today);
    remaining.className='deadline-count';
    card.append(name,remaining);card.onclick=()=>showLife(row);section.append(card);
  }
  if(!active.length){const empty=document.createElement('p');empty.className='agenda-empty';empty.textContent='还没有截止日';section.append(empty)}
  const add=document.createElement('button');add.type='button';add.className='agenda-add';add.textContent='＋ 添加截止日';
  add.onclick=()=>lifeForm({kind:'deadline',date:lifeDay});head.append(add);return section
}
function lifePeriodOn(day){
  return lifePeriods?.find(row=>row.start<=day&&day<=(row.end||row.start));
}
function lifePeriodSummary(){
  const line=document.createElement('div');line.className='life-period-summary';
  if(!lifePeriods)return line;
  const today=lifeToday(),latest=lifePeriods.at(-1),selected=lifePeriodOn(lifeDay);
  const row=selected||(latest&&!latest.end&&lifeDay>=latest.start?latest:null);
  const summary=document.createElement('div');summary.className='life-period-copy';
  const label=document.createElement('strong');label.textContent='经期';
  const status=document.createElement('span');
  const day=latest?Math.round((Date.parse(today)-Date.parse(latest.start))/86400000)+1:0;
  status.textContent=day>0?'周期第 '+day+' 天'+(lifePeriodOn(today)?' · 经期':!latest.end?' · 未记结束':''):'还没有记录';
  label.textContent=day>0?'经期 · '+status.textContent:'经期';
  if(latest)status.textContent=latest.end?latest.start+' 至 '+latest.end:latest.start+' 开始';
  const button=document.createElement('button');button.type='button';button.className='agenda-add';
  button.textContent=row?'编辑经期':'记经期';button.disabled=lifeDay>today&&!row;
  button.onclick=()=>lifePeriodForm(row,lifeDay);
  summary.append(label,status);line.append(summary,button);return line;
}
function lifePeriodForm(row,selected){
  const detail=$('life-detail');detail.classList.add('open');
  detail.innerHTML='<button class="life-close" type="button">关闭</button><h2>经期</h2><label class="life-field">开始日期<input id="lp-start" type="date" required></label><label class="life-field">结束日期（可留空）<input id="lp-end" type="date"></label><div class="detail-actions"><button type="button" id="lp-save">保存</button></div>';
  detail.querySelector('.life-close').onclick=()=>detail.classList.remove('open');
  const start=detail.querySelector('#lp-start'),end=detail.querySelector('#lp-end'),save=detail.querySelector('#lp-save');
  start.value=row?.start||selected;end.value=row?.end||'';
  const submit=async(data,button)=>{
    button.disabled=true;
    try{
      lifeRevision++;
      const r=await api('/api/life',{period:{previous:row?.start??null,...data}}),d=await r.json();
      if(!r.ok)throw Error(d.error||'经期记录没能保存');
      lifePeriods=d.periods;detail.classList.remove('open');renderLife();
    }catch(err){notify(err.message||'经期记录没能保存','error')}
    finally{button.disabled=false}
  };
  save.onclick=()=>submit({start:start.value,end:end.value||null},save);
  if(row){
    const remove=document.createElement('button');remove.type='button';remove.textContent='删除';
    remove.onclick=()=>{if(remove.textContent==='删除')remove.textContent='确认删除';else return submit({delete:true},remove)};
    detail.querySelector('.detail-actions').append(remove);
  }
}
function lifeMoodsFor(day){const slot=lifeMoods[day];return slot&&typeof slot==='object'?Object.fromEntries(Object.entries(slot).map(([key,value])=>[semanticRole(key),value])):{}}
function lifeAgendaRow(x,kind){
  const row=document.createElement('div');
  row.className='life-agenda-row';
  if(x.state==='cancelled')row.style.textDecoration='line-through';
  if(kind==='note'){
    const done=x.state==='completed';
    const box=document.createElement('button');
    box.type='button';
    box.className='agenda-check';
    box.textContent=done?'✓':'';
    box.setAttribute('aria-label',(done?'改回未完成：':'标记完成：')+x.title);
    box.onclick=()=>saveLife({id:x.id,state:done?'active':'completed'},true);
    row.append(box)
  }else{
    const dot=document.createElement('span');
    dot.className='agenda-dot';
    row.append(dot)
  }
  if(kind==='event'){
    const time=document.createElement('span');
    time.className='agenda-time';
    time.textContent=(x.time||'全天')+(x.remind?' ⏰':'');
    row.append(time)
  }
  const title=document.createElement('button');
  title.type='button';
  title.className='agenda-title';
  title.textContent=x.title;
  title.onclick=()=>showLife(x);
  row.append(title);
  const owner=document.createElement('span');
  owner.className='agenda-owner';
  owner.textContent=lifeWriter(x);
  owner.title=lifeWriter(x)+' 写的';
  row.append(owner);
  if(x.kind==='note'&&!x.source&&!x.read_only){
    const del=document.createElement('button');
    del.type='button';
    del.className='agenda-delete';
    del.textContent='×';
    del.title='删除这一条';
    del.onclick=()=>armDelete(del,x);
    row.append(del)
  }
  return row
}
// Mood slots for the selected day: clicking the date only selects it; clicking a slot (empty too) opens the panel.
function lifeMoodSection(day,today){
  const section=document.createElement('section');section.className='agenda-group agenda-moods';const title=document.createElement('h3');title.textContent='心情';section.append(title);
  const slots=document.createElement('div');slots.className='mood-slots';const mood=lifeMoodsFor(day),future=day>today;
  for(const person of ['user','character']){
    const slot=document.createElement('button');slot.type='button';slot.className='mood-slot '+person;slot.dataset.person=person;
    const face=document.createElement('span');face.className='mood-slot-emoji';face.textContent=mood[person]?.emoji||'＋';if(!mood[person])face.classList.add('empty');
    const name=document.createElement('small');name.textContent=person==='user'?'你':(characterName());slot.append(face,name);
    if(future){slot.disabled=true;slot.title='还没到这一天'}
    slot.setAttribute('aria-label',(person==='user'?'你的心情':(characterName()+' 的心情'))+'：'+(mood[person]?.emoji||'还没贴'));
    slot.onclick=()=>person==='user'?openMoodPicker(day,section):lifeMoodHint(section,(characterName()+' 的心情'));
    slots.append(slot)
  }
  section.append(slots);if(future){const hint=document.createElement('p');hint.className='agenda-empty';hint.textContent='到那天才能贴';section.append(hint)}
  if(lifePicker&&lifePicker.day===day)openMoodPicker(day,section,lifePicker);
  return section
}
function lifeMoodHint(section,text){
  if(!section.isConnected)section=document.querySelector('.agenda-moods')||section;
  let hint=section.querySelector('.mood-hint');
  if(!hint){
    hint=document.createElement('p');
    hint.className='mood-hint';
    hint.setAttribute('role','status');
    section.append(hint)
  }
  hint.textContent=text;
  clearTimeout(lifeMoodHint.timer);
  lifeMoodHint.timer=setTimeout(()=>hint.remove(),3000)
}
const MOOD_CATEGORIES=[['开心','😀😄😊😆🤗😌🥳'],['爱','😍🥰😘💕❤️🫶💋'],['难过','😢😭🥺😔😞💔🫠'],['生气','😠😤😡🙄😒💢🤬'],['累','😴🥱😪😩😮‍💨🤒🤯'],['其他','🤔😶😳🙃🤪😎👀']];
function lifeRecentEmoji(){try{const list=JSON.parse(localStorage.getItem('veil-life-recent-emoji')||'[]');return Array.isArray(list)?list.filter(x=>typeof x==='string'&&x).slice(0,16):[]}catch(e){return []}}
function lifeRememberEmoji(emoji){try{localStorage.setItem('veil-life-recent-emoji',JSON.stringify([emoji,...lifeRecentEmoji().filter(x=>x!==emoji)].slice(0,16)))}catch(e){}}
function closeMoodPicker(){
  const open=document.querySelector('.mood-picker');
  if(open)open.remove();
  document.removeEventListener('pointerdown',moodPickerOutside,true);
  document.removeEventListener('keydown',moodPickerKey,true);
  lifePicker=null;
  if(lifeRenderDeferred){
    lifeRenderDeferred=false;
    renderLife()
  }
}
function moodPickerOutside(event){const picker=document.querySelector('.mood-picker');if(picker&&!picker.contains(event.target)&&!event.target.closest?.('.mood-slot[data-person="user"]'))closeMoodPicker()}
function moodPickerKey(event){if(event.key==='Escape'){event.preventDefault();closeMoodPicker()}}
async function saveMood(day,emoji,picker){
  const status=picker.querySelector('.mood-picker-status');status.textContent='正在保存…';picker.querySelectorAll('button').forEach(b=>b.disabled=true);
  lifeRevision++;
  try{const r=await api('/api/life',{mood:{date:day,emoji}});const d=await r.json();if(!r.ok)throw Error(d.error||'心情没存上');
    const slot=d.moods&&typeof d.moods==='object'?d.moods:{};if(Object.keys(slot).length)lifeMoods[day]=slot;else delete lifeMoods[day];
    if(emoji)lifeRememberEmoji(emoji);closeMoodPicker();renderLife()}
  catch(e){status.textContent=e.message==='mood must be one emoji'?'不是 emoji，换一个':e.message||'心情没存上';picker.querySelectorAll('button').forEach(b=>b.disabled=false)}
}
function openMoodPicker(day,section,restore=null){
  document.querySelector('.mood-picker')?.remove();
  const current=lifeMoodsFor(day).user?.emoji||'',state=restore||{day,tab:0,more:false,group:0,query:''};lifePicker=state;
  const picker=document.createElement('div');picker.className='mood-picker';picker.setAttribute('role','dialog');picker.setAttribute('aria-label','选今天的心情');
  const head=document.createElement('header');const title=document.createElement('strong');title.textContent='你的心情';const hint=document.createElement('small');hint.textContent=current?'再点一次取消':'选一个就保存';
  const close=document.createElement('button');
  close.type='button';
  close.className='mood-picker-close';
  close.textContent='×';
  close.setAttribute('aria-label','关闭');
  close.onclick=closeMoodPicker;
  head.append(title,hint,close);
  picker.append(head);
  const button=(emoji,name)=>{
    const b=document.createElement('button');
    b.type='button';
    b.className='mood-choice';
    b.textContent=emoji;
    b.title=name||emoji;
    const on=emoji===current;
    b.setAttribute('aria-pressed',String(on));
    b.setAttribute('aria-label',(on?'清除心情 ':'选 ')+(name||emoji));
    b.onclick=()=>saveMood(day,on?'':emoji,picker);
    return b
  };
  const recent=lifeRecentEmoji();
  if(recent.length){
    const row=document.createElement('div');
    row.className='mood-row mood-recent';
    const label=document.createElement('small');
    label.textContent='最近用过';
    row.append(label);
    for(const e of recent)row.append(button(e));
    picker.append(row)
  }
  const tabs=document.createElement('div');tabs.className='mood-tabs';tabs.setAttribute('role','tablist');const grid=document.createElement('div');grid.className='mood-row mood-grid';
  const showTab=index=>{state.tab=index;tabs.querySelectorAll('button').forEach((b,i)=>b.setAttribute('aria-selected',String(i===index)));grid.replaceChildren(...window.veilInteractions.splitEmoji(MOOD_CATEGORIES[index][1]).map(e=>button(e)))};
  MOOD_CATEGORIES.forEach(([name],index)=>{const tab=document.createElement('button');tab.type='button';tab.setAttribute('role','tab');tab.textContent=name;tab.onclick=()=>showTab(index);tabs.append(tab)});
  picker.append(tabs,grid);showTab(state.tab);
  const moreToggle=document.createElement('button');moreToggle.type='button';moreToggle.className='mood-more-toggle';const more=document.createElement('div');more.className='mood-more';
  const fillMore=()=>{
    more.replaceChildren();const groups=Array.isArray(window.VEIL_EMOJI)?window.VEIL_EMOJI:[];
    const search=document.createElement('input');search.type='search';search.className='mood-search';search.placeholder='搜索英文名';search.value=state.query;
    const groupTabs=document.createElement('div');groupTabs.className='mood-tabs mood-group-tabs';const all=document.createElement('div');all.className='mood-row mood-all';
    const paint=()=>{const query=state.query.trim().toLowerCase();groupTabs.hidden=!!query;groupTabs.querySelectorAll('button').forEach((b,i)=>b.setAttribute('aria-selected',String(i===state.group)));
      const items=query?groups.flatMap(g=>g[1]).filter(([e,name])=>name.includes(query)||e===query).slice(0,240):(groups[state.group]?.[1]||[]);
      all.replaceChildren(...items.map(([e,name])=>button(e,name)));if(!items.length){const empty=document.createElement('p');empty.className='agenda-empty';empty.textContent=groups.length?'没找到，可直接粘贴':'列表没加载，可直接粘贴';all.append(empty)}};
    groups.forEach(([name],index)=>{const tab=document.createElement('button');tab.type='button';tab.textContent=name;tab.onclick=()=>{state.group=index;paint()};groupTabs.append(tab)});
    search.oninput=()=>{state.query=search.value;paint()};
    const own=document.createElement('form');
    own.className='mood-own';
    const input=document.createElement('input');
    input.placeholder='或粘贴任意 emoji';
    input.maxLength=16;
    input.setAttribute('aria-label','粘贴任意 emoji');
    const save=document.createElement('button');
    save.type='submit';
    save.textContent='贴上';
    own.append(input,save);
    own.onsubmit=event=>{
      event.preventDefault();
      const value=input.value.trim();
      if(!value)return;
      if(!window.veilInteractions.isOneEmoji(value)){
        picker.querySelector('.mood-picker-status').textContent='一次贴一个 emoji';
        return
      }
      saveMood(day,value,picker)
    };
    more.append(search,groupTabs,all,own);paint()};
  const syncMore=()=>{moreToggle.textContent=state.more?'收起 emoji':'更多 emoji';moreToggle.setAttribute('aria-expanded',String(state.more));more.hidden=!state.more;if(state.more&&!more.childElementCount)fillMore()};
  moreToggle.onclick=()=>{state.more=!state.more;syncMore();if(state.more)more.scrollIntoView({block:'nearest'})};picker.append(moreToggle,more);syncMore();
  const status=document.createElement('p');status.className='mood-picker-status';status.setAttribute('role','status');picker.append(status);
  section.append(picker);document.addEventListener('pointerdown',moodPickerOutside,true);document.addEventListener('keydown',moodPickerKey,true);
  if(!restore)picker.querySelector('.mood-tabs button')?.focus()
}
// Daily todos stay in one fixed section that follows the selected day: today can be ticked, a past day shows that
// day's log read-only ("没有记录" when nothing tells us), and a future day shows empty circles that cannot be ticked.
function lifeDailySection(dailies,day,today,weekly=[]){
  const section=document.createElement('section');
  section.className='agenda-group agenda-daily';
  const head=document.createElement('header');
  head.className='agenda-group-heading';
  const title=document.createElement('h3');
  title.textContent=weekly.length?'重复待办':'每日待办';
  const count=document.createElement('span');
  head.append(title,count);
  section.append(head);
  const log=lifeChecks.days?.[day]||{},logged=!!lifeChecks.started&&day>=lifeChecks.started;let done=0,shown=0;
  for(const x of dailies){
    if(day<today&&(x.created_at||'').slice(0,10)>day&&!log[x.id])continue;shown++;
    const row=document.createElement('div');row.className='life-agenda-row daily-row';const box=document.createElement('button');box.type='button';box.className='agenda-check';
    const label=document.createElement('button');label.type='button';label.className='agenda-title';label.textContent=x.title;label.onclick=()=>showLife(x);
    const note=document.createElement('span');note.className='agenda-owner';
    if(day===today){
      const finished=x.state==='completed';
      if(finished)done++;
      box.textContent=finished?'✓':'';
      box.setAttribute('aria-label',(finished?'改回未完成：':'标记完成：')+x.title);
      box.onclick=()=>saveLife({id:x.id,state:finished?'active':'completed'},true)
    }
    else if(day>today){box.disabled=true;box.setAttribute('aria-label','还没到这一天：'+x.title);row.classList.add('future')}
    else{box.disabled=true;row.classList.add('past');const entry=log[x.id];
      if(entry&&entry.state==='completed'){
        done++;
        box.textContent='✓';
        const at=String(entry.at||'');
        note.textContent=(at.length>=16?at.slice(11,16)+' ':'')+(entry.by?entry.by+' 勾的':'勾了')+(at.slice(0,10)>day?' · 过了 0 点补的':'')+(entry.reconstructed?'（按旧记录补）':'');
        box.setAttribute('aria-label','那天完成了：'+x.title)
      }
      else if(entry||logged){box.setAttribute('aria-label','那天没有勾：'+x.title)}
      else{box.classList.add('unknown');box.textContent='–';note.textContent='没有记录';box.setAttribute('aria-label','那天没有记录：'+x.title)}}
    row.append(box,label,note);section.append(row)
  }
  count.textContent=day>today?`${shown} 项 · 还没到`:day<today?`${done} / ${shown} · 只能看`:`${done} / ${shown}`;
  if(!shown){const empty=document.createElement('p');empty.className='agenda-empty';empty.textContent=dailies.length?'那天没有这些待办':'还没有每日待办';section.append(empty)}
  if(day===today){
    for(const x of weekly.filter(x=>!dailies.includes(x)&&x.state!=='cancelled')){
      const first=Date.parse(x.date),week=604800000;
      const next=new Date(first+Math.max(0,Math.ceil((Date.parse(today)-first)/week))*week).toISOString().slice(0,10);
      const link=document.createElement('button');link.type='button';link.className='agenda-add';
      link.textContent=x.title+' · 下次 '+next.slice(5);
      link.onclick=()=>{lifeDay=next;renderLife()};section.append(link);
    }
    const add=document.createElement('button');add.type='button';add.className='agenda-add';add.textContent='＋ 写一条每日待办';add.onclick=()=>lifeForm({kind:'note',date:today,repeat:'daily'});section.append(add)
  }
  return section
}
function renderLife(){
  const wallet=lifeKind==='wallet';
  $('wallet-panel').hidden=!wallet;
  document.querySelector('.life-header').hidden=wallet;
  for(const el of [$('life-records'),$('life-count').parentElement,$('life-new'),$('life-auto-record'),document.querySelector('.life-filter')])if(el)el.hidden=wallet;
  if(wallet){$('life-detail').classList.remove('open');loadWallet();return}
  const host=$('life-records'),today=lifeToday();host.replaceChildren();if(!lifeDay)lifeDay=today;$('life-day').value=lifeDay;
  const selected=new Date(lifeDay+'T12:00:00'),selectedLabel=selected.toLocaleDateString('zh-CN',{month:'long',day:'numeric'}),ownerFilter=x=>lifeOwner==='all'||lifeActor(x)===lifeOwner;
  if(lifeKind==='sticky'){
    host.classList.remove('life-overview');
    renderStickyWall(host);return;
  }
  const relevant=lifeRows.filter(x=>x.kind!=='diary'&&ownerFilter(x));
  const events=relevant.filter(x=>x.kind==='event'&&x.date===lifeDay).sort(lifeEventOrder);
  const dayChecks=lifeChecks.days?.[lifeDay]||{};
  const dailies=relevant.filter(x=>x.kind==='note'&&(
    x.repeat==='daily'||x.repeat==='weekly'&&lifeWeeklyDue(x,lifeDay)
  )&&(lifeDay>=today||(x.created_at||'').slice(0,10)<=lifeDay||dayChecks[x.id]));
  const weekly=relevant.filter(x=>x.kind==='note'&&x.repeat==='weekly');
  const notes=relevant.filter(x=>lifeOneOffNote(x)&&(
    x.date===lifeDay||
    x.date<lifeDay&&x.state!=='completed'&&lifeDay>=today||
    lifeDay===today&&(x.completed_at||'').slice(0,10)===today
  ));
  const plans=relevant.filter(x=>x.kind==='plan'&&x.state==='active');
  if(lifeKind==='all'||lifeKind==='event'){
    const done=notes.filter(x=>x.state==='completed').length+dailies.filter(x=>
      lifeDay===today?x.state==='completed':lifeDay<today&&dayChecks[x.id]?.state==='completed'
    ).length;
    $('life-count').textContent=lifeKind==='all'?`${events.length} 项安排 · ${done}/${notes.length+dailies.length} 项待办完成`:`${events.length} 项安排`;
    host.classList.toggle('life-overview',lifeKind==='all');
    host.append(lifeCalendar(selected,relevant));
    if(lifeKind==='all'){
      const agenda=document.createElement('section');agenda.className='life-agenda';
      const dateHeading=document.createElement('header');
      dateHeading.className='agenda-date';
      const dateTitle=document.createElement('strong');
      dateTitle.textContent=selectedLabel;
      const weekday=document.createElement('span');
      weekday.textContent=selected.toLocaleDateString('zh-CN',{weekday:'long'});
      dateHeading.append(dateTitle,weekday);
      agenda.append(dateHeading);
      agenda.append(lifeMoodSection(lifeDay,today));
      const eventGroup=document.createElement('section');eventGroup.className='agenda-group';const eventTitle=document.createElement('h3');eventTitle.textContent='日程';eventGroup.append(eventTitle);
      for(const x of events)eventGroup.append(lifeAgendaRow(x,'event'));
      if(!events.length){const empty=document.createElement('p');empty.className='agenda-empty';empty.textContent=lifeDay===today?'今天没有安排':'这天没有安排';eventGroup.append(empty)}
      const addEvent=document.createElement('button');addEvent.type='button';addEvent.className='agenda-add';addEvent.textContent='＋ 写一条日程';addEvent.onclick=()=>lifeForm({kind:'event',date:lifeDay});eventGroup.append(addEvent);
      agenda.append(eventGroup);
      const todoGroup=document.createElement('section');
      todoGroup.className='agenda-group';
      const todoHeader=document.createElement('header');
      todoHeader.className='agenda-group-heading';
      const todoTitle=document.createElement('h3');
      todoTitle.textContent='一次性待办';
      const todoCount=document.createElement('span');
      todoCount.textContent=`${notes.filter(x=>x.state==='completed').length} / ${notes.length}`;
      todoHeader.append(todoTitle,todoCount);
      todoGroup.append(todoHeader);
      for(const x of notes)todoGroup.append(lifeAgendaRow(x,'note'));
      if(!notes.length){const empty=document.createElement('p');empty.className='agenda-empty';empty.textContent='这天没有一次性待办';todoGroup.append(empty)}
      const add=document.createElement('button');add.type='button';add.className='agenda-add';add.textContent='＋ 写一条待办';add.onclick=()=>lifeForm({kind:'note',date:lifeDay});todoGroup.append(add);agenda.append(todoGroup);
      if(plans.length){
        const planGroup=document.createElement('section');
        planGroup.className='agenda-group agenda-plans';
        const title=document.createElement('h3');
        title.textContent='长期计划';
        planGroup.append(title);
        for(const x of plans)planGroup.append(lifeAgendaRow(x,'plan'));
        agenda.append(planGroup)
      }
      const panel=document.createElement('div');panel.className='life-day-panel';
      panel.append(agenda,lifeDailySection(dailies,lifeDay,today,weekly),lifeDeadlineSection(relevant,today));
      const wall=document.createElement('section');wall.className='life-note-wall';
      renderStickyWall(wall,true);
      host.append(wall,panel);
    }else for(const x of events){
      const row=document.createElement('button');
      row.type='button';
      row.className='life-card';
      const title=document.createElement('strong');
      title.textContent=x.title;
      const meta=document.createElement('span');
      meta.textContent=`${lifeWriter(x)} 写的 · ${x.date}${x.time?' '+x.time:''}`;
      row.append(title,meta);
      row.onclick=()=>showLife(x);
      host.append(row)
    }
    return
  }
  host.classList.remove('life-overview');
  const rows=relevant.filter(x=>lifeKind==='completed'?x.state==='completed'&&x.kind!=='sticky':x.kind===lifeKind&&(lifeKind==='note'||lifeKind==='plan'||!lifeDay||x.date===lifeDay));
  $('life-count').textContent=`${rows.length} 条记录`+(lifeFolded&&(lifeKind==='note'||lifeKind==='completed')?` · 另有 ${lifeFolded} 条旧便签已折叠`:'');
  const stickyRows=lifeKind==='note'?rows.filter(x=>x.kind==='note'):[];
  if(stickyRows.length||lifeKind==='note'){
    const once=stickyRows.filter(lifeOneOffNote);
    host.append(lifeSticky(stickyRows.filter(x=>x.repeat==='daily'),today,today,true));
    const weekly=stickyRows.filter(x=>x.repeat==='weekly');
    if(weekly.length)host.append(lifeDailySection(weekly.filter(x=>lifeWeeklyDue(x,lifeDay)),lifeDay,today,weekly));
    const dates=[...new Set([today,...once.map(x=>x.date)])].sort().reverse();
    for(const day of dates)host.append(lifeSticky(once.filter(x=>x.date===day),day,today,false))
  }
  for(const x of rows.filter(x=>!stickyRows.includes(x))){
    const b=document.createElement('button');
    b.className='life-card';
    const title=document.createElement('strong');
    title.textContent=x.title;
    const meta=document.createElement('span');
    meta.textContent=`${LIFE_LABEL[x.kind]} · ${lifeWriter(x)} 写的 · ${x.date}${x.time?' '+x.time:''}`;
    const state=document.createElement('span');
    state.className='life-state';
    state.textContent=({completed:'已完成',paused:'已搁置',blocked:'受阻',expired:'已过期'})[x.state]||'进行中';
    b.append(title,meta,state);
    b.onclick=()=>showLife(x);
    host.append(b)
  }
}
function renderStickyWall(host,overview=false){
  const notes=lifeRows.filter(row=>row.kind==='sticky').sort((a,b)=>b.created_at.localeCompare(a.created_at));
  if(!overview)$('life-count').textContent=notes.length+' 张便签';
  const heading=document.createElement('header');heading.className='wall-heading';
  const title=document.createElement('h3');title.textContent='便签';
  const add=document.createElement('button');add.type='button';add.className='agenda-add';add.textContent='＋ 贴一张';
  add.onclick=()=>stickyForm();heading.append(title,add);host.append(heading);
  const sheets=document.createElement('div');sheets.className='wall-sheets';host.append(sheets);
  if(!notes.length){const blank=document.createElement('p');blank.className='wall-note wall-blank';blank.textContent='留张纸条给 '+characterName()+'。你们下次翻到再看，不通知。';sheets.append(blank)}
  for(const row of notes){
    const card=document.createElement('article');card.className='wall-note';
    const head=document.createElement('header'),date=document.createElement('time');
    date.dateTime=row.date||row.created_at?.slice(0,10)||'';
    if(date.dateTime){const [,month,day]=date.dateTime.split('-');date.textContent=Number(month)+'月'+Number(day)+'日';head.append(date)}
    const edit=document.createElement('button');edit.type='button';edit.className='agenda-add';edit.textContent='编辑';edit.onclick=()=>stickyForm(row);head.append(edit);
    const remove=document.createElement('button');remove.type='button';remove.className='agenda-add';remove.textContent='删除';remove.onclick=()=>armDelete(remove,row);head.append(remove);
    const content=document.createElement('p');content.className='wall-text';content.textContent=row.content;
    card.append(head,content);
    for(const reply of row.replies||[]){
      const thread=document.createElement('div');thread.className='wall-reply';
      const who=document.createElement('small');who.textContent=characterName()+' · '+reply.at.slice(0,16).replace('T',' ');
      const text=document.createElement('p');text.className='wall-text';text.textContent=reply.content;thread.append(who,text);card.append(thread);
    }
    sheets.append(card);
  }
}
function stickyForm(row){
  const detail=$('life-detail');detail.classList.add('open');
  detail.innerHTML='<button class="life-close" type="button">关闭</button><h2>贴一张便签</h2><label class="life-field">内容<textarea id="ls-content" rows="6" maxlength="12000"></textarea></label><button class="life-add" type="button" id="ls-save">贴上</button>';
  detail.querySelector('.life-close').onclick=()=>detail.classList.remove('open');
  const input=detail.querySelector('#ls-content'),save=detail.querySelector('#ls-save');
  input.value=row?.content||'';
  const identity=row?{id:row.id}:{create_id:newMessageId().replaceAll('-','')};
  save.onclick=async()=>{
    if(!input.value.trim())return;
    save.disabled=true;
    try{
      if(await saveLife({...identity,kind:'sticky',content:input.value},true))detail.classList.remove('open');
    }finally{save.disabled=false}
  };
}
function lifeSticky(items,day,today,daily){
  const note=document.createElement('section');
  note.className='life-sticky';
  const d=new Date(day+'T12:00:00');
  const head=document.createElement('header');
  const big=document.createElement('b');
  big.textContent=daily?'每日':String(d.getMonth()+1).padStart(2,'0')+'.'+String(d.getDate()).padStart(2,'0');
  const sub=document.createElement('span');
  sub.textContent=daily?'每天 0 点自动清空':'周'+'日一二三四五六'[d.getDay()]+' · 一起写的那张';
  const done=items.filter(x=>x.state==='completed').length;
  const cnt=document.createElement('em');
  cnt.textContent=items.length?done+' / '+items.length:'';
  head.append(big,sub,cnt);
  const title=document.createElement('h3');
  title.textContent=daily?'每日重复':day===today?'今日待办':'当天待办';
  const list=document.createElement('ul');
  for(const x of items){
    const li=document.createElement('li');
    const finished=x.state==='completed';
    li.classList.toggle('done',finished);
    const box=document.createElement('button');
    box.type='button';
    box.className='sticky-box';
    box.textContent=finished?'✓':'';
    box.setAttribute('aria-label',(finished?'改回未完成：':'标记完成：')+x.title);
    box.onclick=()=>saveLife({id:x.id,state:finished?'active':'completed'},true);
    const text=document.createElement('button');
    text.type='button';
    text.className='sticky-text';
    text.textContent=x.title;
    text.title=lifeWriter(x)+' 写的 · '+x.date;
    text.onclick=()=>showLife(x);
    const del=document.createElement('button');
    del.type='button';
    del.className='sticky-del';
    del.textContent='×';
    del.title='删除这一条';
    del.onclick=()=>armDelete(del,x);
    li.append(box,text,del);
    list.append(li)
  }
  if(!items.length){
    const empty=document.createElement('p');
    empty.className='sticky-empty';
    empty.textContent=daily?'还没有每日待办':'还没有待办';
    list.append(empty)
  }
  const form=document.createElement('form');
  form.className='sticky-add';
  const input=document.createElement('input');
  input.maxLength=200;
  input.placeholder=daily?'写每天要做的事，回车添加':'写今天要做的事，回车添加';
  form.append(input);
  form.onsubmit=ev=>{
    ev.preventDefault();
    const v=input.value.trim();
    if(!v)return;
    input.value='';
    saveLife({kind:'note',title:v,date:today,repeat:daily?'daily':'none'},true).then(ok=>{
      if(ok===false&&!input.value)input.value=v
    },()=>{
      if(!input.value)input.value=v;
      notify('保存失败','error')
    })
  };
  note.append(head,title,list);
  if(daily||day===today)note.append(form);
  return note
}
function armDelete(btn,x){
  if(btn.dataset.armed){
    delete btn.dataset.armed;
    btn.textContent=btn.className==='sticky-del'?'×':'删除';
    saveLife({id:x.id,delete:true},true).then(ok=>{
      if(ok)$('life-detail').classList.remove('open')
    },()=>notify('删除失败','error'));
    return
  }
  btn.dataset.armed='1';
  btn.textContent='确认删除';
  setTimeout(()=>{
    if(btn.isConnected&&btn.dataset.armed){
      delete btn.dataset.armed;
      btn.textContent=btn.className==='sticky-del'?'×':'删除'
    }
  },3000)
}
const LIFE_STATE_LABEL={active:'进行中',completed:'已完成',paused:'已搁置',cancelled:'已取消',blocked:'受阻',expired:'已过期'};
function showLife(x){
  $('life-detail').classList.add('open');
  $('life-detail').innerHTML=`<div class="detail-top"><button class="life-close" type="button">关闭</button></div>
    <h2 class="detail-title"></h2>
    <p class="detail-date"></p><div class="detail-content"></div><p class="detail-mood" hidden></p>
    <div class="detail-audit"></div><div class="detail-history"></div>
    <div class="detail-actions"><button id="life-edit">编辑</button><button id="life-done">标记完成</button><button id="life-delete">删除</button></div>`;
  const d=$('life-detail');
  d.querySelector('.detail-top').prepend(document.createTextNode(LIFE_LABEL[x.kind]+' · '+lifeWriter(x)+' 写的'));
  d.querySelector('.life-close').onclick=()=>d.classList.remove('open');
  d.querySelector('.detail-title').textContent=x.title;
  d.querySelector('.detail-date').textContent=(x.repeat==='daily'?'每天':x.repeat==='weekly'?'每周'+'日一二三四五六'[new Date(x.date+'T12:00:00').getDay()]+' · 从 '+x.date+' 起':x.date)+(x.kind==='event'?' · '+(x.time||'全天'):'')+' · '+(LIFE_STATE_LABEL[x.state]||x.state)+(x.kind==='deadline'&&x.state==='active'?' · '+lifeDeadlineLabel(x.date,lifeToday()):'');
  d.querySelector('.detail-content').textContent=x.content;
  // Old records may still carry the per-record mood text the form used to ask for; it stays readable here.
  if(x.mood){const mood=d.querySelector('.detail-mood');mood.hidden=false;mood.textContent='当时写的心情：'+x.mood}
  if(x.auto_recorded||x.remind||x.reminder_missed){
    const info=document.createElement('p');
    info.textContent=[x.auto_recorded?'自动记的':'',x.remind?(x.remind_before?'提前 '+x.remind_before+' 分钟提醒':'准点提醒'):'',x.reminder_missed?'提醒错过了 '+x.reminder_missed:''].filter(Boolean).join(' · ');
    d.querySelector('.detail-audit').before(info)
  }
  d.querySelector('.detail-audit').textContent='由 '+x.created_by+' 创建 · 最近由 '+x.updated_by+' 修改于 '+x.updated_at+(x.completed_at?' · 完成于 '+x.completed_at:'')+(x.history?.length?' · 历史版本 '+x.history.length+' 条':'');
  if(x.history?.length){
    const h=d.querySelector('.detail-history');
    const title=document.createElement('h3');
    title.textContent='修改历史';
    h.append(title);
    for(const item of [...x.history].reverse()){
      const row=document.createElement('div');
      row.textContent=[item.at||'',item.by?item.by+' 写的版本':'',item.title||'',item.date?item.date+(item.time?' '+item.time:''):'',LIFE_STATE_LABEL[item.state]||item.state||''].filter(Boolean).join(' · ');
      h.append(row)
    }
  }
  d.querySelector('#life-edit').disabled=x.state==='completed'||x.state==='expired'||!!x.read_only&&x.source!=='long_task_update';
  d.querySelector('#life-done').disabled=x.repeat==='weekly'&&(!lifeWeeklyDue(x,lifeToday())||lifeDay!==lifeToday())||x.state==='completed'||x.state==='expired'||!!x.read_only&&x.source!=='Ombre plan'&&x.source!=='long_task_update';
  d.querySelector('#life-edit').onclick=()=>lifeForm(x);
  const delBtn=d.querySelector('#life-delete');
  if(x.source||x.read_only||x.kind==='plan')delBtn.remove();else delBtn.onclick=()=>armDelete(delBtn,x);
  d.querySelector('#life-done').onclick=()=>{
    saveLife({id:x.id,state:'completed'})
  }
}
// The form no longer asks for a mood or an owner: who wrote it is filled in automatically. Events may take a time.
function lifeForm(x={}){
  const d=$('life-detail');
  d.classList.add('open');
  d.innerHTML=`<button class="life-close" type="button">关闭</button><h2>写下一条记录</h2>
    <label class="life-field">类型<select id="lf-kind"><option value="event">日历记录</option><option value="note">待办便签</option><option value="plan">长期计划</option><option value="deadline">截止日</option></select></label>
    <label class="life-field">标题<input id="lf-title"></label>
    <label class="life-field">内容<textarea id="lf-content" rows="7"></textarea></label>
    <label class="life-field"><span id="lf-date-label">日期</span><input id="lf-date" type="date"></label>
    <label class="life-field" id="lf-time-field">几点（可不填，不填就是全天）<input id="lf-time" type="time" step="60"></label>
    <label class="life-field" id="lf-remind-field"><input id="lf-remind" type="checkbox"> 提醒我 <select id="lf-remind-before"><option value="0">准点</option><option value="15">提前 15 分钟</option><option value="30">提前 30 分钟</option></select><small id="lf-remind-hint">填了几点才能提醒</small></label>
    <label class="life-field">重复<select id="lf-repeat"><option value="none">不重复</option><option value="daily">每天</option><option value="weekly">每周（按所选日期的星期）</option></select></label>
    <p class="life-form-writer"></p>
    <button id="lf-save" class="life-add">保存记录</button>`;
  d.querySelector('.life-close').onclick=()=>d.classList.remove('open');
  d.querySelector('#lf-kind').value=x.kind||'event';
  for(const id of ['lf-kind','lf-date'])d.querySelector('#'+id).disabled=!!x.source;
  d.querySelector('#lf-title').value=x.title||'';
  d.querySelector('#lf-content').value=x.content||'';
  d.querySelector('#lf-date').value=x.date||lifeToday();
  d.querySelector('#lf-time').value=x.time||'';
  d.querySelector('#lf-remind').checked=!!x.remind;
  d.querySelector('#lf-remind-before').value=String(x.remind_before||0);
  d.querySelector('.life-form-writer').textContent=x.id?lifeWriter(x)+' 写的这一条':'保存后算你写的';
  const syncKind=()=>{
    const kind=d.querySelector('#lf-kind').value,note=kind==='note';
    d.querySelector('#lf-repeat').disabled=!note||!!x.source;
    if(!note)d.querySelector('#lf-repeat').value='none';
    const event=kind==='event';
    d.querySelector('#lf-date-label').textContent=kind==='deadline'?'截止日期':'日期';
    d.querySelector('#lf-time-field').hidden=!event;
    d.querySelector('#lf-time').disabled=!event||!!x.source;
    d.querySelector('#lf-remind-field').hidden=!event;
    const available=event&&!!d.querySelector('#lf-time').value&&!x.source;
    d.querySelector('#lf-remind').disabled=!available;
    d.querySelector('#lf-remind-before').disabled=!available;
    d.querySelector('#lf-remind-hint').hidden=available;
    if(!available)d.querySelector('#lf-remind').checked=false
  };
  d.querySelector('#lf-kind').onchange=syncKind;
  d.querySelector('#lf-time').onchange=syncKind;
  d.querySelector('#lf-repeat').value=x.repeat||'none';
  syncKind();
  const save=d.querySelector('#lf-save'),createId=x.id?null:newMessageId().replaceAll('-','');
  save.onclick=async()=>{
    if(x.source==='long_task_update'){
      saveLife({id:x.id,title:d.querySelector('#lf-title').value,content:d.querySelector('#lf-content').value});
      return
    }
    const kind=d.querySelector('#lf-kind').value,date=d.querySelector('#lf-date').value,time=kind==='event'?d.querySelector('#lf-time').value:'';
    if(time&&!date){notify('写时间也要写日期','error');return}if(time&&!/^([01]\d|2[0-3]):[0-5]\d$/.test(time)){notify('24 小时制，如 09:30','error');return}
    save.disabled=true;
    try{
      await saveLife({...(x.id?{id:x.id}:{create_id:createId}),kind,title:d.querySelector('#lf-title').value,content:d.querySelector('#lf-content').value,date,time,repeat:d.querySelector('#lf-repeat').value,remind:kind==='event'&&!!time&&d.querySelector('#lf-remind').checked,remind_before:Number(d.querySelector('#lf-remind-before').value)})
    }finally{
      save.disabled=false
    }
  }
}
async function saveLife(x,quiet){
  lifeRevision++;
  let r,d;
  try{
    r=await api('/api/life',x);
    d=await r.json()
  }catch(e){
    notify('结果未确认，刷新生活页核对','error');
    await loadLife();
    return null
  }
  if(r.status===0){
    notify('结果未确认，刷新生活页核对','error');
    await loadLife();
    return null
  }
  if(!r.ok){
    notify(d.error||'保存失败','error');
    return false
  }
  if(!d.record){
    await loadLife();
    return true
  }
  const i=lifeRows.findIndex(y=>y.id===d.record.id);
  if(i<0)lifeRows.unshift(d.record);else lifeRows[i]=d.record;
  renderLife();
  if(quiet)return true;
  showLife(d.record);
  return true
}
// A grey line in chat says Peter changed one of Lan's records; clicking it opens that record on the life page.
// When the life page lives in its own window, or this is a detached chat window, the window that shows it opens it.
async function openLifeRecord(id){
  if((detachedViews.has('life')&&detachedView!=='life')||(detachedView&&detachedView!=='life')){window.veilDesktop.openLifeRecord?.(id);return}
  if(!await window.veilWorkspace.go('life',id,true))return;
  lifeKind='all';document.querySelectorAll('[data-life-kind]').forEach(x=>x.classList.toggle('active',x.dataset.lifeKind==='all'));
  await loadLife();let row=lifeRows.find(x=>x.id===id);
  // An old completed note can be folded out of the list; ask for it by id before saying it is gone.
  if(!row){let gone=false;try{const r=await api('/api/life',{find:id});const d=await r.json();if(r.ok&&d.found)row=d.record;else if(r.ok&&d.found===false)gone=true}catch(e){}
    if(!row){notify(gone?'这条记录已删':'读不到这条记录，再点一次','error');return}}
  if(row.date&&row.repeat!=='daily'){lifeDay=row.date;renderLife()}showLife(row)
}
function bindLife(){
  bindWallet();
window.veilDesktop.onOpenLifeRecord?.(id=>{if(typeof id==='string')openLifeRecord(id)});
const lifeAutoToggle=document.createElement('button');
  lifeAutoToggle.id='life-auto-record';
  lifeAutoToggle.type='button';
  lifeAutoToggle.textContent='聊天约定自动记日历：开';
  lifeAutoToggle.onclick=async()=>{
    lifeAutoToggle.disabled=true;
    try{
      const r=await api('/api/life',{auto_record:!lifeAutoRecordEnabled});
      const d=await r.json();
      if(!r.ok)throw Error(d.error||'设置失败');
      lifeAutoRecordEnabled=d.auto_record_enabled;
      lifeRevision++;
      lifeAutoToggle.textContent='聊天约定自动记日历：'+(lifeAutoRecordEnabled?'开':'关')
    }catch(err){
      notify(err.message,'error')
    }finally{
      lifeAutoToggle.disabled=false
    }
  };
  $('life-new').after(lifeAutoToggle);
document.querySelectorAll('[data-life-kind]').forEach(b=>b.onclick=()=>{
    lifeKind=b.dataset.lifeKind;
    document.querySelectorAll('[data-life-kind]').forEach(x=>x.classList.toggle('active',x===b));
    renderLife()
  });
  document.querySelectorAll('[data-life-owner]').forEach(b=>b.onclick=()=>{
    lifeOwner=b.dataset.lifeOwner;
    document.querySelectorAll('[data-life-owner]').forEach(x=>x.setAttribute('aria-pressed',String(x===b)));
    renderLife()
  });
  $('life-new').onclick=$('life-detail-new').onclick=()=>lifeKind==='sticky'?stickyForm():lifeForm();
  $('life-day').onchange=()=>{
    lifeDay=$('life-day').value;
    renderLife()
  };
}
