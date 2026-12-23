const WALLET_LABEL={reward:'奖励',fine:'罚款',save:'存入储蓄罐',withdraw:'取出储蓄',goal:'储蓄目标',gift:'赠送',expense:'支出',owe:'欠款',owed:'应收'};
const walletMoney=c=>(c<0?'−':'')+'¥'+Math.floor(Math.abs(c)/100)+'.'+String(Math.abs(c)%100).padStart(2,'0');
let walletVersion=-1,walletRequest=0;
function renderWallet(data){
  if(data.transactions.length<walletVersion)return;
  walletVersion=data.transactions.length;
  $('wallet-title').textContent=characterName()+' 的小钱包';
  $('wallet-pocket').textContent=walletMoney(data.pocket_cents);
  $('wallet-savings').textContent=walletMoney(data.savings_cents);
  $('wallet-goal').hidden=!data.goal;
  if(data.goal){
    $('wallet-goal-label').textContent=data.goal.name+' · '+walletMoney(data.savings_cents)+' / '+walletMoney(data.goal.amount_cents)
      +(data.savings_cents>=data.goal.amount_cents?'，目标达成':'，还差 '+walletMoney(data.goal.amount_cents-data.savings_cents));
    $('wallet-goal-progress').max=data.goal.amount_cents;
    $('wallet-goal-progress').value=Math.min(data.savings_cents,data.goal.amount_cents);
  }
  $('wallet-iou').hidden=!data.iou_cents;
  $('wallet-iou').textContent=data.iou_cents?(data.iou_cents>0?'虚拟应收：':'虚拟欠款：')+walletMoney(Math.abs(data.iou_cents)):'';
  const host=$('wallet-history');host.replaceChildren();
  if(!data.transactions.length){host.textContent='还没有交易记录';return}
  for(const row of [...data.transactions].reverse()){
    const entry=document.createElement('article'),left=document.createElement('div'),reason=document.createElement('p'),info=document.createElement('small'),amount=document.createElement('strong');
    reason.textContent=row.reason;
    info.className='muted';info.textContent=(row.actor==='character'?characterName():userName())+' · '+WALLET_LABEL[row.action]+' · '+new Date(row.at).toLocaleString('zh-CN');
    amount.textContent=({reward:'+',fine:'−',gift:'−',expense:'−'}[row.action]||'')+walletMoney(row.amount_cents);
    if(row.action==='reward')amount.className='wallet-in';
    if(['fine','gift','expense'].includes(row.action))amount.className='wallet-out';
    left.append(reason,info);entry.append(left,amount);host.append(entry);
  }
}
async function loadWallet(){
  const request=++walletRequest;
  try{
    const r=await api('/api/wallet'),data=await r.json();
    if(!r.ok)throw Error(data.error||'钱包读取失败');
    if(request===walletRequest)renderWallet(data);
  }catch(e){
    if(request!==walletRequest)return;
    if(walletVersion<0)$('wallet-history').textContent=e.message;
    else $('wallet-title').textContent=characterName()+' 的小钱包（未刷新）';
  }
}
function bindWallet(){
  const form=$('wallet-form'),amount=$('wallet-amount'),reason=$('wallet-reason'),submit=form.querySelector('button[type=submit]');let pending=null;
  document.querySelectorAll('[data-wallet-action]').forEach(button=>button.onclick=()=>{
    if(submit.disabled)return;
    const action=button.dataset.walletAction;
    form.dataset.action=action;
    $('wallet-action-title').textContent=WALLET_LABEL[action];
    amount.value='1';reason.value='';
    reason.placeholder=action==='goal'?'想攒钱做什么？':'留下一句话';
    form.hidden=false;amount.focus();
  });
  form.querySelectorAll('[data-wallet-amount]').forEach(button=>button.onclick=()=>amount.value=button.dataset.walletAmount);
  $('wallet-cancel').onclick=()=>{if(!submit.disabled)form.hidden=true};
  form.addEventListener('submit',async e=>{
    e.preventDefault();
    const raw=$('wallet-amount').value;
    if(!/^(?:\d+|\d*\.\d{1,2})$/.test(raw))return notify('请输入最多两位小数的金额','error');
    const [whole,fraction='']=raw.split('.'),cents=Number(whole)*100+Number(fraction.padEnd(2,'0'));
    if(!Number.isSafeInteger(cents)||cents<=0)return notify('请输入有效金额','error');
    const args={action:form.dataset.action,amount_cents:cents,reason:reason.value.trim()};
    const key=JSON.stringify(args);
    if(pending?.key!==key)pending={key,id:newMessageId()};
    submit.disabled=true;
    try{
      const r=await api('/api/wallet',{...args,id:pending.id}),data=await r.json();
      if(!r.ok)throw Error(data.error||'交易未保存');
      if(data.transactions.length>=walletVersion){++walletRequest;renderWallet(data)}
      form.hidden=true;pending=null;
    }catch(e){notify(e.message,'error')}
    finally{submit.disabled=false}
  });
}
