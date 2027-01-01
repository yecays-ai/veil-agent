import {shiftMonth, newId, DEFAULT_BACKGROUNDS, CARD_BACKGROUND_PRESETS} from './ledger';
import type {
  CardBackgroundPreset, CategoryMeta, MemberId, PeterReceiptItem, PeterWalletState, RealAccount, TransactionDraft, TransactionItem,
} from '../types/ledger';

// Electron file: frames report an opaque origin, so also check the sending window.
const parentOrigin = location.protocol === 'file:' ? 'null' : location.origin;

export function fromParent(event: MessageEvent) {
  return window.parent !== window && event.source === window.parent && event.origin === parentOrigin;
}

export function postParent(message: unknown) {
  window.parent.postMessage(message, parentOrigin === 'null' ? '*' : parentOrigin);
}

export function request<T = unknown>(path: string, body?: unknown) {
  const id = newId();
  const listener = new AbortController();
  let timer: number;
  return new Promise<T>((resolve, reject) => {
    timer = window.setTimeout(() => reject(new Error('账本连接超时')), 15_000);
    window.addEventListener('message', event => {
      if (!fromParent(event) || event.data?.type !== 'bookkeepingResponse' || event.data.id !== id) return;
      const {result} = event.data;
      if (result?.ok) resolve(result.data);
      else reject(new Error(result?.data?.error || result?.data?.message || '账本请求失败'));
    }, {signal: listener.signal});
    postParent({type: 'bookkeepingRequest', id, path, body});
  }).finally(() => {
    clearTimeout(timer);
    listener.abort();
  });
}

type LedgerSnapshot = {
  period: {key: string; label: string; start: Date; end: Date; daysLeft: number};
  currentRows: TransactionItem[];
  accounts: Required<RealAccount>[];
  transactions: TransactionItem[];
  categories: CategoryMeta[];
  prefs: {bookName: string; homeHeadline: string; monthStartDay: number; allowComments: boolean;
    walletPrefs: Record<MemberId, {monthlyBudget: number; background: CardBackgroundPreset}>};
};

export type WalletData = {
  revision: number;
  pocket_cents: number;
  savings_cents: number;
  goal: {name: string; amount_cents: number} | null;
  goal_remaining_cents: number | null;
  transactions: Array<Pick<PeterReceiptItem, 'id' | 'revision' | 'actor'> & {
    action: PeterReceiptItem['actionType']; is_transfer?: boolean; reason: string; amount_cents: number; at: string;
  }>;
  warning?: string;
};

export type LedgerData = {
  ledger_revision: number;
  periods: {current: string; daysLeft: number; [key: string]: string | number};
  accounts: Array<Omit<RealAccount, 'balance' | 'original'> & {balance_cents: number; opening_cents: number}>;
  transactions: TransactionDraft[];
  categories: CategoryMeta[];
  prefs: Omit<LedgerSnapshot['prefs'], 'walletPrefs'> & {
    walletPrefs?: Partial<Record<MemberId, {
      monthlyBudget_cents: number;
      background?: Pick<CardBackgroundPreset, 'id'> | CardBackgroundPreset;
    }>>;
  };
  wallet: WalletData;
  warning?: string;
};

export function snapshotToView(raw: LedgerData): LedgerSnapshot {
  const {current, start, end, daysLeft} = raw.periods;
  const period = {key: current, label: shiftMonth(current).label, daysLeft,
    start: new Date(start + 'T00:00:00'), end: new Date(end + 'T00:00:00')};
  const accounts = raw.accounts.map(a => ({...a, original: a, balance: a.balance_cents / 100}));
  const transactions = raw.transactions.map(t => ({
    ...t, original: t, note: t.note ?? '', monthKey: raw.periods[t.dateKey] as string,
    accountName: t.accountName || accounts.find(a => a.id === t.accountId)?.name || '未指定账户',
  }));
  const prefsFor = (id: MemberId) => {
    const pref = raw.prefs.walletPrefs?.[id];
    const saved = pref?.background;
    const background = CARD_BACKGROUND_PRESETS.find(b => b.id === saved?.id)
      ?? (saved && 'imageUrl' in saved ? saved : DEFAULT_BACKGROUNDS[id]);
    return {monthlyBudget: (pref?.monthlyBudget_cents ?? 0) / 100, background};
  };
  const walletPrefs = {lan: prefsFor('lan'), peter: prefsFor('peter')};
  const currentRows = transactions.filter(tx => tx.monthKey === period.key);
  return {period, currentRows, accounts, transactions, categories: raw.categories, prefs: {...raw.prefs, walletPrefs}};
}

const receiptTime = new Intl.DateTimeFormat('zh-CN', {
  hour12: false, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
});

export function walletToView(wallet: WalletData): PeterWalletState {
  return {
    pocketBalance: wallet.pocket_cents / 100,
    piggyBalance: wallet.savings_cents / 100,
    goalTitle: wallet.goal?.name || '',
    goalAmount: (wallet.goal?.amount_cents ?? 0) / 100,
    goalRemaining: (wallet.goal_remaining_cents ?? 0) / 100,
    receipts: wallet.transactions.slice().reverse().map(r => {
      const time = Date.parse(r.at);
      return {
        id: r.id, revision: r.revision, actionType: r.action, isTransfer: !!r.is_transfer,
        title: r.reason, actor: r.actor, amount: r.amount_cents / 100,
        timestamp: Number.isFinite(time) ? receiptTime.format(time) : r.at,
      };
    }),
  };
}
