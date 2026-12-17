// Approval alerts: a desktop notification only for decisions waiting on the user.
(function(){
  let approvalsPrimed=false, requestedApproval='', lookupApproval=null; const seenApprovalIds=new Set();
  function notifyNewApprovals(pending){
    const fresh=pending.filter(item=>!seenApprovalIds.has(item.id));
    pending.forEach(item=>seenApprovalIds.add(item.id));
    if(!approvalsPrimed){approvalsPrimed=true;return;}
    if(!fresh.length||document.hasFocus())return;
    try{
      if(window.veilDesktop?.notifyApproval)window.veilDesktop.notifyApproval(fresh[0]).catch(()=>{});
    }catch(e){}
  }
  function render(items, loadFailed=false){
    const block=document.getElementById('pending-approvals-block');
    const list=document.getElementById('pending-approvals-list');
    if(!block||!list)return;
    const pending=(Array.isArray(items)?items:[]).filter(item=>item.status==='pending');
    notifyNewApprovals(pending);
    const inline=document.getElementById('chat-pending-approvals');
    if(inline){inline.hidden=!pending.length;inline.replaceChildren(...pending.map(item=>card(item,true)));}
    // 读不到申请不等于没有申请：保留旧卡片，明确标出“这次没读到”。
    block.hidden=!pending.length&&!loadFailed;
    const count=document.getElementById('pending-approvals-count');
    if(loadFailed)count.textContent=pending.length?pending.length+' 件待处理 · 没读到最新':'没读到申请列表，正在重试';
    else count.textContent=pending.length?pending.length+' 件待处理':'';
    list.replaceChildren(...pending.map(item=>card(item,false)));
    focusRequested();
  }
  function card(item, compact){
      const row=document.createElement('article');row.className='pending-approval';row.dataset.approvalId=item.id;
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
  function focusRequested(){
    if(!requestedApproval)return;
    const id=requestedApproval;
    const node=id.startsWith('live-') ?
      [...document.querySelectorAll('.approval:not(.done)')].find(card=>card.dataset.id===id.slice(5)) :
      [...document.querySelectorAll('#chat-pending-approvals [data-approval-id]')].find(card=>card.dataset.approvalId===id);
    if(!node)return;
    requestedApproval='';
    node.scrollIntoView?.({block:'center'});
    node.querySelector('button')?.focus({preventScroll:true});
  }
  async function openChat(approvalId){
    if(!await window.veilWorkspace.go('chat'))return;
    requestedApproval=typeof approvalId==='string'?approvalId:'';
    if(requestedApproval){focusRequested();if(requestedApproval&&!requestedApproval.startsWith('live-'))void lookupApproval?.(requestedApproval);}
    else document.querySelector('#chat-pending-approvals button')?.focus({preventScroll:true});
  }
  function renderTimeline(d,kind,text,time){

    d.className='notice';
    const match=String(text||'').match(/^(瞄一眼 · 弹幕已显示|弹幕已显示|弹窗已显示|[^:：]+ 申请|你已同意|你已拒绝|系统通知)[:：]\s*(.*)$/s);
    if(match){
      const tags={'瞄一眼 · 弹幕已显示':['瞄一眼 · 弹幕','danmu'],'弹窗已显示':['弹窗','sys'],'弹幕已显示':['弹幕','danmu'],'你已同意':['已同意','approved'],'你已拒绝':['已拒绝','denied'],'系统通知':['系统','sys']};
      const [label,tone]=tags[match[1]]||(match[1].endsWith(' 申请')?['申请','ask']:[match[1],'sys']);
      d.className='notice timeline-pill timeline-'+tone;
      const badge=document.createElement('span');badge.className='timeline-badge';badge.textContent=label;
      const body=document.createElement('span');body.className='timeline-body';body.textContent=match[2];
      d.append(badge,body);
      if(time){
        const stamp=document.createElement('span');stamp.className='timeline-time';
        stamp.textContent=new Date(time).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});
        d.appendChild(stamp);
      }
    }else{d.textContent=kind==='system'&&time?`${new Date(time).toLocaleTimeString()} · ${text}`:text}
    if(kind==='system' && String(text).startsWith('维护：经历整理待人工核查')){
      const review=document.createElement('button');review.type='button';review.className='veil-btn sm';
      review.textContent='查看待核查条目';review.onclick=()=>window.openMemoryReview?.();d.appendChild(review);
    }

  }
  function createLoader({api,notify,onChange}){
    let pendingApprovalItems=[],pendingApprovalAt=0,pendingApprovalError=false;
  let pendingApprovalSeq=0;
  async function loadPendingApprovals(force=false){
    if(!force&&Date.now()-pendingApprovalAt<10000)return;
    pendingApprovalAt=Date.now();
    const seq=++pendingApprovalSeq;
    try{
      const r=await api('/api/pending-approvals');
      if(!r.ok)throw new Error(r.status);
      const d=await r.json();
      if(seq!==pendingApprovalSeq)return;
      pendingApprovalItems=Array.isArray(d.items)?d.items:[];
      pendingApprovalError=false;
    }catch(e){
      if(seq!==pendingApprovalSeq)return;
      // 读不到申请 ≠ 没有申请：保留旧列表并明确标注，很快重试。
      pendingApprovalError=true;pendingApprovalAt=Date.now()-5000;
    }
    publish();
  }
  function publish(){render(pendingApprovalItems,pendingApprovalError);onChange()}
  async function decidePending(id,decision,yes,no){
    yes.disabled=no.disabled=true;
    try{
      const r=await api('/api/pending-approvals',{id,decision});
      const d=await r.json();
      if(!r.ok)throw new Error(d.error||'处理失败');
      pendingApprovalItems=pendingApprovalItems.filter(item=>item.id!==id);
      publish();
      notify(decision==='approved'?'已同意。':'已拒绝。','success');
      await loadPendingApprovals(true);
    }catch(e){
      notify(e.message||'处理失败','error');
      yes.disabled=no.disabled=false;
    }
  }
      lookupApproval=async id=>{
      await loadPendingApprovals(true);
      if(pendingApprovalError||requestedApproval!==id)return;
      requestedApproval='';
      const state=pendingApprovalItems.find(item=>item.id===id)?.status;
      const label={approved:'这条申请已经同意。',denied:'这条申请已经拒绝。',expired:'这条申请已过期。',revoked:'这条申请已撤销。'};
      notify(label[state]||'这条申请已不在待处理列表。');
    };
    window.decidePending=decidePending;
    return {get items(){return pendingApprovalItems},load:loadPendingApprovals};
  }
  window.veilApprovalsNotify={render,openChat,focusRequested,renderTimeline,createLoader};
  window.veilDesktop.onOpenApprovals(openChat);
})();
