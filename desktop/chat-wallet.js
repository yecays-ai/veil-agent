let bookkeepingFrame;
function bookkeepingRequest(path, body){
  const only=(value, keys)=>value && typeof value==='object' && !Array.isArray(value) && Object.keys(value).every(key=>keys.includes(key));
  const budget = path==='/api/models' && only(body,['limits']) && only(body.limits,['daily_cny','monthly_cny'])
    || path==='/api/budget/category' && only(body,['limits']) && only(body.limits,['autonomy','daily_max_runs','glance'])
    || path==='/api/experience-memory' && only(body,['daily_budget_cny'])
    || path==='/api/brain/consolidation/settings' && only(body,['values','expected_revision']) && only(body.values,['enabled','daily_budget_cny','interval_hours','max_runs_per_day']);
  if(!budget && !(['/api/bookkeeping','/api/wallet'].includes(path) || path==='/api/budget/summary' && body===undefined)) throw Error('Unsupported bookkeeping request');
  return window.veilDesktop.request(path,body);
}
function refreshBookkeeping(refresh=true){
  if(!bookkeepingFrame?.contentWindow)return;
  const style=getComputedStyle(bookkeepingFrame);
  const alpha=document.documentElement.classList.contains('mobile') ? 1 : Number(style.getPropertyValue('--view-alpha').trim() || style.getPropertyValue('--window-alpha').trim() || 1);
  bookkeepingFrame.contentWindow.postMessage({type:'bookkeepingRefresh',alpha,refresh:refresh!==false},'*');
}
function openBookkeeping(){
  const page=document.body.dataset.currentPage;
  const host=$({'me':'me-bookkeeping-host','workspace-budget':'budget-bookkeeping-host'}[page]||'ledger-bookkeeping-host');
  if(!bookkeepingFrame){
    bookkeepingFrame=document.createElement('iframe');
    bookkeepingFrame.className='bookkeeping-frame';
    bookkeepingFrame.title='我们的账本';
    bookkeepingFrame.setAttribute('sandbox','allow-scripts allow-same-origin allow-forms allow-downloads allow-modals');
    bookkeepingFrame.referrerPolicy='no-referrer';
    bookkeepingFrame.onload=refreshBookkeeping;
  }
  const src='bookkeeping/dist/index.html'+(page==='me'?'?view=wallet&member=lan':page==='workspace-budget'?'?view=api_budget':'?view=home')+(window.veilMobile?'&phone=1':'');
  if(bookkeepingFrame.getAttribute('src')!==src)bookkeepingFrame.src=src;
  else refreshBookkeeping();
  if(bookkeepingFrame.parentElement!==host)host.replaceChildren(bookkeepingFrame);
}
function bindWallet(){
  window.addEventListener('message',async event=>{
    if(event.source!==bookkeepingFrame?.contentWindow || !event.data)return;
    const {type,id,path,body}=event.data;
    if(type==='bookkeepingExit')return window.veilMobile?.openApps();
    if(type!=='bookkeepingRequest')return;
    let result;
    try{result=await bookkeepingRequest(path,body)}
    catch(e){result={ok:false,status:400,data:{error:e.message}}}
    event.source.postMessage({type:'bookkeepingResponse',id,result},'*');
  });
}
