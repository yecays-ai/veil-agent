let bookkeepingFrame;
function bookkeepingRequest(path, body){
  if(!['/api/bookkeeping','/api/wallet','/api/budget/summary'].includes(path)
      || path==='/api/budget/summary' && body!==undefined) throw Error('Unsupported bookkeeping request');
  return window.veilDesktop.request(path,body);
}
function openBookkeepingBudget(){
  return window.veilWorkspace.go('workspace-budget');
}
function refreshBookkeeping(refresh=true){
  if(!bookkeepingFrame?.contentWindow)return;
  const style=getComputedStyle(bookkeepingFrame);
  const alpha=document.documentElement.classList.contains('mobile') ? 1 : Number(style.getPropertyValue('--view-alpha').trim() || style.getPropertyValue('--window-alpha').trim() || 1);
  bookkeepingFrame.contentWindow.postMessage({type:'bookkeepingRefresh',alpha,refresh:refresh!==false},'*');
}
function openBookkeeping(){
  const page=document.body.dataset.currentPage;
  const host=$(page==='me'?'me-bookkeeping-host':'ledger-bookkeeping-host');
  if(!bookkeepingFrame){
    bookkeepingFrame=document.createElement('iframe');
    bookkeepingFrame.className='bookkeeping-frame';
    bookkeepingFrame.title='我们的账本';
    bookkeepingFrame.setAttribute('sandbox','allow-scripts allow-same-origin allow-forms allow-downloads allow-modals');
    bookkeepingFrame.referrerPolicy='no-referrer';
    bookkeepingFrame.onload=refreshBookkeeping;
  }
  const src='bookkeeping/dist/index.html'+(page==='me'?'?view=wallet&member=lan':'?view=home')+(window.veilMobile?'&phone=1':'');
  if(bookkeepingFrame.getAttribute('src')!==src)bookkeepingFrame.src=src;
  else refreshBookkeeping();
  if(bookkeepingFrame.parentElement!==host)host.replaceChildren(bookkeepingFrame);
}
function bindWallet(){
  $('bookkeeping-budget-back').onclick=()=>window.veilWorkspace.go('bookkeeping');
  window.addEventListener('message',async event=>{
    if(event.source!==bookkeepingFrame?.contentWindow || !event.data)return;
    const {type,id,path,body}=event.data;
    if(type==='bookkeepingBudget')return openBookkeepingBudget();
    if(type==='bookkeepingExit')return window.veilMobile?.openApps();
    if(type!=='bookkeepingRequest')return;
    let result;
    try{result=await bookkeepingRequest(path,body)}
    catch(e){result={ok:false,status:400,data:{error:e.message}}}
    event.source.postMessage({type:'bookkeepingResponse',id,result},'*');
  });
}
