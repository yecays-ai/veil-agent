import {newId, INITIAL_WALLETS, CARD_BACKGROUND_PRESETS, periodKey, configurePeriod} from './ledger';
import type {CardBackgroundPreset, CategoryMeta, MemberId, PeterWalletState, RealAccount, TransactionItem} from '../types/ledger';
// file: iframes have an opaque origin; the window reference is still required.
const parentOrigin=location.protocol==='file:'?'null':location.origin;
export const fromParent=(event:MessageEvent)=>window.parent!==window&&event.source===window.parent&&event.origin===parentOrigin;
export const postParent=(message:unknown)=>window.parent.postMessage(message,parentOrigin==='null'?'*':parentOrigin);
async function bridge(path:string,data?:unknown):Promise<any>{
  return new Promise((resolve,reject)=>{
    const id=newId();
    const cleanup=()=>{clearTimeout(timer);window.removeEventListener('message',receive)};
    const receive=(e:MessageEvent)=>{if(!fromParent(e)||e.data?.type!=='bookkeepingResponse'||e.data.id!==id)return;cleanup();resolve(e.data.result)};
    const timer=window.setTimeout(()=>{cleanup();reject(new Error('账本连接超时'))},15000);
    window.addEventListener('message',receive);
    postParent({type:'bookkeepingRequest',id,path,body:data});
  });
}
export async function request(path:string,data?:unknown):Promise<any>{
  const result=await bridge(path,data);
  if(!result?.ok)throw new Error(result?.data?.error||result?.data?.message||'账本请求失败');
  return result.data;
}
type LedgerSnapshot = {
  accounts: RealAccount[];
  transactions: TransactionItem[];
  categories: CategoryMeta[];
  prefs: {bookName: string; homeHeadline: string; monthStartDay: number;
    walletPrefs: Record<MemberId, {monthlyBudget: number; background: CardBackgroundPreset}>};
};
export function snapshotToView(raw:any): LedgerSnapshot {
  configurePeriod(raw.prefs.monthStartDay);
  const accounts=raw.accounts.map((a:any)=>({...a,balance:a.balance_cents/100}));
  const transactions=raw.transactions.map((t:any)=>{
    const d=new Date(t.dateKey+'T12:00:00');
    const day=d.toLocaleDateString('zh-CN',{month:'long',day:'numeric'});
    return {...t,amount:t.amount_cents/100,monthKey:periodKey(t.dateKey),dateLabel:day,dateGroupLabel:day+' · '+d.toLocaleDateString('zh-CN',{weekday:'short'}),memberName:t.memberId==='lan'?'Lan':'Peter',accountName:t.accountName || accounts.find((a:any)=>a.id===t.accountId)?.name || '未指定账户'};
  });
  const p=raw.prefs;
  const prefs={...p,walletPrefs:Object.fromEntries((['lan','peter'] as const).map(id=>[id,{monthlyBudget:Number(p.walletPrefs?.[id]?.monthlyBudget_cents||0)/100,background:CARD_BACKGROUND_PRESETS.find(b=>b.id===p.walletPrefs?.[id]?.background?.id)||p.walletPrefs?.[id]?.background||INITIAL_WALLETS[id].background}]))};
  return {accounts,transactions,categories:raw.categories,prefs};
}
export function walletToView(raw:any):PeterWalletState {
  const x=raw.wallet||raw;
  const actions:Record<string,string>={reward:'reward',expense:'spend',gift:'spend',fine:'fine',owe:'debt',owed:'reward',save:'piggy_in',withdraw:'piggy_out',goal:'goal'};
  return {pocketBalance:x.pocket_cents/100,piggyBalance:x.savings_cents/100,goalTitle:x.goal?.name||'',goalAmount:(x.goal?.amount_cents||0)/100,goalRemaining:(x.goal_remaining_cents??0)/100,receipts:x.transactions.slice().reverse().map((r:any)=>({id:r.id,revision:r.revision,actionType:r.id.startsWith('transfer-')?'chat_transfer':actions[r.action],title:r.reason,actor:r.actor==='user'?'Lan':'Peter',amount:r.amount_cents/100,timestamp:new Date(r.at).toLocaleString("zh-CN",{hour12:false,year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit"})}))};
}
