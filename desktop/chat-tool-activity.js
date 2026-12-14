// Tool activity display and fixed-plan desktop undo.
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
let desktopTidyRuns=[];
function setDesktopTidyRuns(runs){desktopTidyRuns=Array.isArray(runs)?runs:[]}
function findDesktopTidyRun(item){
  const canon=item.canonical_tool||item.tool;
  if(!['desktop_tidy_apply','desktop_tidy_revert','windows_files'].includes(canon))return null;
  const m=String(item.path||item.detail||'').match(/tidy-\d{8}-\d{6}-[a-f0-9]+/i);
  if(!m)return null;
  return desktopTidyRuns.find(r=>r&&r.tidy_id===m[0])||null;
}
function renderDesktopTidyResult(run,api,rerender){
  const box=document.createElement('div');box.className='nowhere-readable desktop-tidy-card';
  const moved=Array.isArray(run.moved)?run.moved:[];
  const skipped=Array.isArray(run.skipped)?run.skipped:[];
  const rev=run.revert&&typeof run.revert==='object'?run.revert:null;
  const head=document.createElement('div');head.className='nowhere-result-head';
  const title=document.createElement('strong');title.textContent=`${run.summary||'桌面整理'}（${run.folder||'desktop'}）`;
  head.appendChild(title);box.appendChild(head);
  const stats=document.createElement('p');stats.className='nowhere-result-meta';
  stats.textContent=`搬运 ${moved.length} 项 · 跳过 ${skipped.length} 项`+(rev?` · 已撤回 ${(rev.restored||[]).length} 项`+((rev.conflicts||[]).length?` · 冲突未覆盖 ${(rev.conflicts||[]).length} 项`:''):'');
  box.appendChild(stats);
  if(moved.length){
    const h=document.createElement('p');h.className='nowhere-result-meta';h.textContent='搬了哪些：';box.appendChild(h);
    const ul=document.createElement('ul');
    for(const m of moved.slice(0,25)){const li=document.createElement('li');li.textContent=`${m.action==='trash'?'[回收目录] ':'[移动] '}${m.source} -> ${m.destination}`+(m.restored?'（已撤回）':'');ul.appendChild(li)}
    box.appendChild(ul);
  }
  if(skipped.length){
    const h=document.createElement('p');h.className='nowhere-result-meta';h.textContent='跳过哪些：';box.appendChild(h);
    const ul=document.createElement('ul');
    for(const s of skipped.slice(0,15)){const li=document.createElement('li');li.textContent=`${s.source}：${s.reason}`;ul.appendChild(li)}
    box.appendChild(ul);
  }
  if(rev){
    const conflicts=Array.isArray(rev.conflicts)?rev.conflicts:[];
    const missing=Array.isArray(rev.missing)?rev.missing:[];
    if(conflicts.length){
      const h=document.createElement('p');h.className='nowhere-result-meta';h.textContent='撤回冲突，文件未搬：';box.appendChild(h);
      const ul=document.createElement('ul');
      for(const c of conflicts){const li=document.createElement('li');li.textContent=`${c.source}（保留在 ${c.destination}）：${c.reason}`;ul.appendChild(li)}
      box.appendChild(ul);
    }
    if(missing.length){
      const h=document.createElement('p');h.className='nowhere-result-meta';h.textContent='撤回时现位置缺失：';box.appendChild(h);
      const ul=document.createElement('ul');
      for(const m of missing){const li=document.createElement('li');li.textContent=`${m.source}：${m.reason}`;ul.appendChild(li)}
      box.appendChild(ul);
    }
    if(rev.icon_restore&&rev.icon_restore.message){
      const p=document.createElement('p');p.className='nowhere-result-meta';p.textContent=`图标恢复：${rev.icon_restore.message}`;box.appendChild(p);
    }
  }
  const hasPending=run.status==='doing'||run.status==='reverted_partial'||moved.some(m=>!m.restored);
  if(hasPending){
    const btn=document.createElement('button');btn.type='button';btn.className='ghost-btn desktop-tidy-revert-btn';btn.textContent='撤回这次整理';
    btn.addEventListener('click',async()=>{
      btn.disabled=true;btn.textContent='正在撤回...';
      try{
        const response=await api('/api/desktop-tidy/revert',{tidy_id:run.tidy_id});
        const result=await response.json();
        if(!response.ok||(!result.ok&&!result.partial))throw new Error(result.text||result.error||'撤回失败');
        setDesktopTidyRuns(result.runs);
        rerender();
      }catch(err){btn.disabled=false;btn.textContent=err.message||'撤回失败，重试'}
    });
    box.appendChild(btn);
  }
  return box;
}

function renderLabJob(job){
  const card=$('lab-job');
  if(!card)return;
  card.hidden=!job?.job_id;
  if(card.hidden)return;
  const state={running:'执行中',stopping:'正在停止',finishing:'正在保存',done:'已完成',
    stopped:'已停止',interrupted:'已中断',failed:'执行失败',partial:'部分完成',unknown:'结果未知'};
  $('lab-job-title').textContent=[job.goal,state[job.status]||job.status,(job.seconds||0)+' 秒'].join(' · ');
  const stop=$('lab-job-stop');
  stop.hidden=job.status!=='running'&&!job.can_retry;
  if(!stop.disabled)stop.textContent=job.status==='running'?'停止任务':'结束本次授权';
  if(stop.dataset.job!==job.job_id){
    stop.dataset.job=job.job_id;
    stop.disabled=false;
    stop.textContent=job.status==='running'?'停止任务':'结束本次授权';
    stop.onclick=async()=>{
      stop.disabled=true;
      try{
        if(!(await api('/api/lab/stop',{job_id:job.job_id})).ok)throw Error();
      }catch{
        if(stop.dataset.job===job.job_id){stop.disabled=false;stop.textContent='停止失败，重试'}
      }
    };
  }
  const output=$('lab-job-output');
  if(output.textContent!==job.tail){
    output.textContent=job.tail;
    output.scrollTop=output.scrollHeight;
  }
  $('lab-job-files').textContent=[...(job.native_outputs||[]),...(job.paths||[])].join('\n');
}
