export type MemberId = 'lan' | 'peter';

export type AppTab =
  | 'home'
  | 'records'
  | 'add'
  | 'reports'
  | 'wallet'
  | 'settings'
  | 'api_budget';

export type CardBackgroundKind = 'image' | 'gradient' | 'custom';

export interface CardBackgroundPreset {
  id: string;
  name: string;
  subtitle: string;
  kind: CardBackgroundKind;
  imageUrl?: string;
  gradientClass?: string;
}

export interface WalletProfile {
  id: MemberId;
  displayName: string;
  cardTitle: string;
  roleLabel: string;
  balance: number;
  monthlyIncome: number;
  monthlyExpense: number;
  monthlyBudget: number;
  background: CardBackgroundPreset;
}

export type CategoryIconId =
  | 'bowl'
  | 'tote'
  | 'ticket'
  | 'metro'
  | 'coffee'
  | 'gift'
  | 'charm'
  | 'shirt'
  | 'home_heart'
  | 'camera'
  | 'pen'
  | 'pouch'
  | 'gem';

export type TransactionCategory = string;
export type TransactionType = 'expense' | 'income';

export interface CategoryMeta {
  id: TransactionCategory;
  label: string;
  type: 'expense' | 'income';
  iconId: CategoryIconId;
  barColor: string;
  tintBg: string;
}

export interface RealAccount {
  id: string;
  name: string;
  subtitle: string;
  balance: number;
  accentColor: string;
  kind: 'bank' | 'wechat' | 'alipay' | 'cash';
}

export interface TransactionItem {
  id: string;
  title: string;
  category: TransactionCategory;
  memberId: MemberId;
  memberName: string;
  type: TransactionType;
  amount: number;
  monthKey: string;
  dateKey: string;
  dateGroupLabel: string;
  dateLabel: string;
  timeLabel: string;
  isShared: boolean;
  note: string;
  accountId?: string;
  accountName?: string;
  linkedReceiptId?: string;
}

export type TransactionDraft = Omit<TransactionItem, 'memberName' | 'monthKey' | 'dateGroupLabel' | 'dateLabel' | 'accountName'>;

export interface ChartPoint {
  id: string;
  shortLabel: string;
  fullLabel: string;
  lanAmount: number;
  peterAmount: number;
}

export interface PeriodSummaryItem {
  id: 'today' | 'week' | 'year';
  label: string;
  subLabel: string;
  income: number;
  expense: number;
}

export interface RecordsFilterState {
  monthKey: string;
  member: 'all' | MemberId;
  type: 'all' | TransactionType;
  category: 'all' | TransactionCategory;
}

// Peter's Virtual Pocket Wallet (Independent from Real Ledger)
export type PeterReceiptActionType =
  | 'reward'
  | 'spend'
  | 'fine'
  | 'debt'
  | 'goal'
  | 'piggy_in'
  | 'piggy_out'
  | 'chat_transfer';

export interface PeterReceiptItem {
  id: string;
  actionType: PeterReceiptActionType;
  title: string;
  actor: 'Lan' | 'Peter';
  amount: number;
  timestamp: string;
  revision?: string;
}

export interface PeterWalletState {
  pocketBalance: number;
  piggyBalance: number;
  goalTitle: string;
  goalAmount: number;
  goalRemaining: number;
  receipts: PeterReceiptItem[];
}
