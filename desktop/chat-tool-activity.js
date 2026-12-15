// Tool activity status display helpers.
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
