const WALLET_LABEL={reward:'奖励',fine:'罚款',save:'存入储蓄罐',withdraw:'取出储蓄',goal:'储蓄目标',gift:'赠送',expense:'支出',owe:'欠款',owed:'应收'};
const walletMoney=c=>(c<0?'−':'')+'¥'+Math.floor(Math.abs(c)/100)+'.'+String(Math.abs(c)%100).padStart(2,'0');
let walletVersion=-1,walletRequest=0,bookkeepingTab="ledger",bookkeepingUrl="",bookkeepingFrame=null;
function renderWallet(data){
  if(data.revision<walletVersion)return;
  walletVersion=data.revision;
  $('wallet-title').textContent=characterName()+' 的小钱包';
  $('wallet-pocket').textContent=walletMoney(data.pocket_cents);
  $('wallet-savings').textContent=walletMoney(data.savings_cents);
  $('wallet-goal').hidden=!data.goal;
  if(data.goal){
    const remaining=data.goal_remaining_cents;
    $('wallet-goal-label').textContent=data.goal.name+' · '+walletMoney(data.savings_cents)+' / '+walletMoney(data.goal.amount_cents)
      +(remaining===0?'，目标达成':'，还差 '+walletMoney(remaining)+(data.pocket_cents<0?'（含欠款）':''));
    $('wallet-goal-progress').max=data.goal.amount_cents;
    $('wallet-goal-progress').value=Math.max(0,data.goal.amount_cents-remaining);
  }
  const host=$('wallet-history');host.replaceChildren();
  if(!data.transactions.length){host.textContent='还没有交易记录';return}
  for(const row of [...data.transactions].reverse()){
    const entry=document.createElement('article'),left=document.createElement('div'),reason=document.createElement('p'),info=document.createElement('small'),amount=document.createElement('strong');
    reason.textContent=row.reason||WALLET_LABEL[row.action];
    info.className='muted';info.textContent=(row.actor==='character'?characterName():userName())+' · '+WALLET_LABEL[row.action]+' · '+new Date(row.at).toLocaleString('zh-CN');
    const sign=({reward:'+',owed:'+',fine:'−',gift:'−',expense:'−',owe:'−'}[row.action]||'');
    amount.textContent=sign+walletMoney(row.amount_cents);
    if(sign)amount.className=sign==='+'?'wallet-in':'wallet-out';
    entry.tabIndex=0;entry.setAttribute('role','button');
    entry.onclick=()=>openWallet(row.action,row);
    entry.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();entry.click()}};
    left.append(reason,info);entry.append(left,amount);host.append(entry);
  }
}
async function loadWallet(){
  const request=++walletRequest;
  try{
    const r=await api('/api/wallet'),data=await r.json();
    if(!r.ok)throw Error(data.error||'钱包读取失败');
    if(request===walletRequest){
      renderWallet(data);bookkeepingUrl=data.bookkeeping_url||'';
      showBookkeeping();
    }
  }catch(e){
    if(request!==walletRequest)return;
    if(walletVersion<0)$('wallet-history').textContent=e.message;
    else $('wallet-title').textContent=characterName()+' 的小钱包（未刷新）';
  }
}
function openWallet(action,row=null){
  const form=$('wallet-form'),amount=$('wallet-amount'),reason=$('wallet-reason');
  form.dataset.action=action;form.dataset.targetId=row?.id||'';form.dataset.targetRevision=row?.revision||'';
  $('wallet-action-title').textContent=WALLET_LABEL[action];
  amount.value=row?walletMoney(row.amount_cents).slice(1):'';
  reason.value=row?.reason||'';reason.required=action==='goal';
  reason.placeholder=action==='goal'?'想攒钱做什么？':'备注（可选）';
  $('wallet-delete').hidden=!row;
  form.querySelector('button[type=submit]').textContent=row?'修改':'记一笔';
  if(!$('wallet-dialog').open)$('wallet-dialog').showModal();
}
function showBookkeeping(){
  const page=document.body.dataset.currentPage;
  if(!['me','bookkeeping'].includes(page))return;
  const isLedger=page==='bookkeeping';
  $('wallet-panel').hidden=!isLedger||bookkeepingTab!=='wallet';
  const host=$(isLedger?'ledger-bookkeeping-host':'me-bookkeeping-host');
  host.hidden=isLedger&&bookkeepingTab==='wallet';
  if(host.hidden)return;
  if(!bookkeepingUrl){
    bookkeepingFrame?.remove();bookkeepingFrame=null;host.textContent='尚未连接本机记账应用';
    return;
  }
  const url=new URL(bookkeepingUrl);
  if(url.origin===location.origin)return;
  const mode=isLedger?'ledger':'accounts';
  if(!bookkeepingFrame){
    bookkeepingFrame=document.createElement('iframe');
    bookkeepingFrame.className='bookkeeping-frame';
    bookkeepingFrame.title='记账应用';
    bookkeepingFrame.setAttribute('sandbox','allow-scripts allow-same-origin allow-forms allow-downloads');
    bookkeepingFrame.referrerPolicy='no-referrer';
  }
  if(bookkeepingFrame.parentElement!==host)host.replaceChildren(bookkeepingFrame);
  const source=url.origin+'/mobile'+(mode==='accounts'?'#!/account/list':'');
  if(bookkeepingFrame.dataset.route!==source){
    bookkeepingFrame.dataset.route=source;bookkeepingFrame.src=source;
  }
}
function openBookkeeping(){
  showBookkeeping();
  void loadWallet();
}
function bindWallet(){
  const dialog=$('wallet-dialog'),form=$('wallet-form'),amount=$('wallet-amount'),reason=$('wallet-reason'),submit=form.querySelector('button[type=submit]'),remove=$('wallet-delete');
  let pending=null;
  document.querySelectorAll('[data-bookkeeping-tab]').forEach(button=>button.onclick=()=>{
    bookkeepingTab=button.dataset.bookkeepingTab;
    document.querySelectorAll('[data-bookkeeping-tab]').forEach(b=>b.setAttribute('aria-pressed',String(b===button)));
    showBookkeeping();if(bookkeepingTab==='wallet')void loadWallet();
  });
  $('me-open-ledger').onclick=()=>{
    document.querySelector('[data-bookkeeping-tab="ledger"]').click();
    void window.veilWorkspace.go('bookkeeping');
  };
  document.querySelectorAll('[data-wallet-action]').forEach(button=>button.onclick=()=>openWallet(button.dataset.walletAction));
  form.querySelectorAll('[data-wallet-amount]').forEach(button=>button.onclick=()=>amount.value=button.dataset.walletAmount);
  const close=()=>{if(!submit.disabled)dialog.close()};
  $('wallet-cancel').onclick=close;
  dialog.onclick=e=>{if(e.target===dialog)close()};
  dialog.oncancel=e=>{if(submit.disabled)e.preventDefault()};
  const target=()=>({target_id:form.dataset.targetId,target_revision:form.dataset.targetRevision});
  async function post(args){
    const key=JSON.stringify(args);
    if(pending?.key!==key)pending={key,id:newMessageId()};
    submit.disabled=remove.disabled=true;
    try{
      const r=await api('/api/wallet',{...args,id:pending.id}),data=await r.json();
      if(!r.ok)throw Error(data.error||'交易未保存');
      renderWallet(data);dialog.close();pending=null;
    }catch(e){notify(e.message,'error');if(args.target_id)await loadWallet()}
    finally{submit.disabled=remove.disabled=false}
  }
  remove.onclick=()=>post({action:'delete',...target()});
  form.addEventListener('submit',e=>{
    e.preventDefault();
    const raw=amount.value;
    if(!/^(?:\d+|\d*\.\d{1,2})$/.test(raw))return notify('请输入最多两位小数的金额','error');
    const [whole,fraction='']=raw.split('.'),cents=Number(whole)*100+Number(fraction.padEnd(2,'0'));
    if(!Number.isSafeInteger(cents)||cents<=0)return notify('请输入有效金额','error');
    post({action:form.dataset.targetId?'edit':form.dataset.action,...(form.dataset.targetId?target():{}),amount_cents:cents,reason:reason.value.trim()});
  });
}
