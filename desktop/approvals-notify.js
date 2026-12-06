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
    const inline=document.getElementById('chat-pending-approvals');
    if(inline){inline.hidden=!pending.length;inline.replaceChildren(...pending.map(item=>card(item,true)));}
    block.hidden=!pending.length;
    document.getElementById('pending-approvals-count').textContent=pending.length?pending.length+' 件待处理':'';
    list.replaceChildren(...pending.map(item=>card(item,false)));
  }
  function card(item, compact){
      const row=document.createElement('article');row.className='pending-approval';
      const body=document.createElement('div');body.className='pending-approval-body';
      if(compact){
        const badge=document.createElement('span');badge.className='pending-badge';
        badge.textContent=item.kind==='enable'?'申请开启':item.kind==='extra_wake'?'多醒一次':item.kind==='budget'?'预算申请':'待你决定';
        body.appendChild(badge);
      }
      const text=document.createElement('p');text.textContent=item.prompt;body.appendChild(text);
      row.appendChild(body);
      const meta=document.createElement('div');meta.className='pending-meta';
      const kindText=item.kind==='budget'?'预算申请 ¥'+String(item.amount_cny||'')
        :item.kind==='action'?'动作申请':'';
      meta.textContent=(kindText?kindText+' · ':'')+'请求于 '
        +String(item.created_at||'').replace('T',' ').slice(0,16)
        +' · 过期 '+String(item.expires_at||'').replace('T',' ').slice(0,16);
      if(!compact)row.appendChild(meta);
      const actions=document.createElement('div');actions.className='tool-row';
      const yes=document.createElement('button');yes.type='button';yes.className='yes';yes.textContent=item.kind==='enable'?'同意开启':'同意一次';
      const no=document.createElement('button');no.type='button';no.textContent='拒绝';
      yes.onclick=()=>window.decidePending(item.id,'approved',yes,no);
      no.onclick=()=>window.decidePending(item.id,'denied',yes,no);
      actions.append(yes,no);row.appendChild(actions);return row;
  }
  function openChat(){
    window.setPage('chat');
    document.querySelector('#chat-pending-approvals button')?.focus({preventScroll:true});
  }
  window.veilApprovalsNotify={render,openChat};
  window.veilDesktop.onOpenApprovals(openChat);
})();
