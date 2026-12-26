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
export function snapshotToView(raw: any): LedgerSnapshot {
  configurePeriod(raw.prefs.monthStartDay);
  const accounts = raw.accounts.map((a: any) => ({...a, original: a, balance: a.balance_cents / 100}));
  const transactions = raw.transactions.map((t: any) => {
    const date = new Date(t.dateKey + 'T12:00:00');
    const day = date.toLocaleDateString('zh-CN', {month: 'long', day: 'numeric'});
    return {
      ...t, original: t, amount: t.amount_cents / 100, monthKey: periodKey(t.dateKey),
      dateLabel: day, dateGroupLabel: day + ' · ' + date.toLocaleDateString('zh-CN', {weekday: 'short'}),
      accountName: t.accountName || accounts.find((a: RealAccount) => a.id === t.accountId)?.name || '未指定账户',
    };
  });
  const walletPrefs = Object.fromEntries((['lan', 'peter'] as const).map(id => {
    const pref = raw.prefs.walletPrefs?.[id] ?? {};
    const background = CARD_BACKGROUND_PRESETS.find(b => b.id === pref.background?.id)
      ?? pref.background ?? INITIAL_WALLETS[id].background;
    return [id, {monthlyBudget: (pref.monthlyBudget_cents ?? 0) / 100, background}];
  }));
  return {accounts, transactions, categories: raw.categories, prefs: {...raw.prefs, walletPrefs}};
}

export function walletToView(wallet: any): PeterWalletState {
  return {
    pocketBalance: wallet.pocket_cents / 100,
    piggyBalance: wallet.savings_cents / 100,
    goalTitle: wallet.goal?.name || '',
    goalAmount: (wallet.goal?.amount_cents ?? 0) / 100,
    goalRemaining: (wallet.goal_remaining_cents ?? 0) / 100,
    receipts: wallet.transactions.slice().reverse().map((r: any) => ({
      id: r.id, revision: r.revision, actionType: r.action, isTransfer: !!r.is_transfer,
      title: r.reason, actor: r.actor, amount: r.amount_cents / 100,
      timestamp: new Date(r.at).toLocaleString('zh-CN', {
        hour12: false, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
      }),
    })),
  };
}
