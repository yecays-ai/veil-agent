// Approval alerts: a desktop notification only for decisions waiting on the user.
(function(){
  let approvalsPrimed=false; const seenApprovalIds=new Set();
  function notifyNewApprovals(pending){
    const fresh=pending.filter(item=>!seenApprovalIds.has(item.id));
    pending.forEach(item=>seenApprovalIds.add(item.id));
    if(!approvalsPrimed){approvalsPrimed=true;return;}
    if(!fresh.length||document.hasFocus())return;
    try{
      if(window.veilDesktop?.notifyApproval)window.veilDesktop.notifyApproval(fresh[0]).catch(()=>{});
    }catch(e){}
  }
  function render(items){
    const block=document.getElementById('pending-approvals-block');
    const list=document.getElementById('pending-approvals-list');
    if(!block||!list)return;
    const pending=(Array.isArray(items)?items:[]).filter(item=>item.status==='pending');
    notifyNewApprovals(pending);
    block.hidden=!pending.length;
    document.getElementById('pending-approvals-count').textContent=pending.length?pending.length+' 件待处理':'';
    list.replaceChildren();
    for(const item of pending){
      const row=document.createElement('article');row.className='pending-approval';
      const text=document.createElement('p');text.textContent=item.prompt;row.appendChild(text);
      const meta=document.createElement('div');meta.className='pending-meta';
      const kindText=item.kind==='budget'?'预算申请 ¥'+String(item.amount_cny||'')
        :item.kind==='action'?'动作申请':'';
      meta.textContent=(kindText?kindText+' · ':'')+'请求于 '
        +String(item.created_at||'').replace('T',' ').slice(0,16)
        +' · 过期 '+String(item.expires_at||'').replace('T',' ').slice(0,16);
      row.appendChild(meta);
      const actions=document.createElement('div');actions.className='tool-row';
      const yes=document.createElement('button');yes.type='button';yes.className='yes';yes.textContent='同意一次';
      const no=document.createElement('button');no.type='button';no.textContent='拒绝';
      yes.onclick=()=>window.decidePending(item.id,'approved',yes,no);
      no.onclick=()=>window.decidePending(item.id,'denied',yes,no);
      actions.append(yes,no);row.appendChild(actions);list.appendChild(row);
    }
  }
  window.veilApprovalsNotify={render};
  window.veilDesktop.onOpenApprovals(()=>{
    window.setPage('activity');
    setTimeout(()=>{document.getElementById('pending-approvals-block')?.scrollIntoView({behavior:'smooth',block:'center'});},80);
  });
})();
