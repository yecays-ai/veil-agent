let messageReceipt=null;
function latestReceiptOwner(){return [...col.querySelectorAll('.msg.user[data-time]')].at(-1)}
function replyDotsReady(){
  const owner=latestReceiptOwner();
  return !owner||owner.classList.contains('recalled')||owner.dataset.processing||owner.dataset.readAt||owner.dataset.readShown;
}
function syncMessageReceipt(){
  const owner=latestReceiptOwner();
  if(!owner?.dataset.messageId||owner.classList.contains('recalled')){messageReceipt?.remove();return}
  if(!messageReceipt){
    messageReceipt=document.createElement('div');
    messageReceipt.className='message-receipt';
  }
  if(!owner.dataset.readShown&&!phoneComposerOpen()&&
     (owner.dataset.readAt||(owner.dataset.processing&&typing?.children[1]?.dataset.kind==='reply'))){
    owner.dataset.readShown='true';
  }
  const label=owner.dataset.readShown?'已读':'已送达';
  if(messageReceipt.textContent===label&&owner.nextElementSibling===messageReceipt)return;
  scrollIfFollowing(()=>{
    messageReceipt.textContent=label;
    if(owner.nextElementSibling!==messageReceipt)owner.after(messageReceipt);
  });
}
