import { useMemberNames } from '../ledger/memberNames';
import {Segmented} from './Segmented';
import {BottomSheet, SheetClose, sheetPanelClass} from './BottomSheet';
import React, { useState } from 'react';
import {
  Banknote,
  ChevronRight,
  CreditCard,
  Heart,
  Plus,
  Smartphone,
  Sparkles,
} from 'lucide-react';
import {newId, formatCurrency, formatSignedCurrency } from '../ledger/ledger';
import {
  MemberId,
  PeterReceiptItem,
  PeterWalletState,
  RealAccount,
  WalletProfile,
} from '../types/ledger';
import {
  PeterActionSheet,
  PeterSheetActionMode, receiptLabel,
} from './PeterWalletSheets';
import { MinimalSpiderMark, SilkHeartMark } from './SpiderMotifs';

interface WalletPageProps {
  activeMember: MemberId;
  onChangeMember?: (member: MemberId) => void;
  lanWallet: WalletProfile;
  accounts: RealAccount[];
  peterWalletState: PeterWalletState;
  apiLink?: React.ReactNode;
  onPeterAction: (payload: {
    mode: PeterSheetActionMode;
    amount: number;
    title: string;
  }) => Promise<boolean>;
  onSelectReceipt: (receipt: PeterReceiptItem) => void;
  onAddAccount: (account: RealAccount) => Promise<boolean>;
  onDeleteAccount:(account: RealAccount)=>Promise<boolean>;
}

const accountKinds = {
  bank: {name: '银行卡', Icon: CreditCard},
  wechat: {name: '微信', Icon: Smartphone},
  alipay: {name: '支付宝', Icon: Smartphone},
  cash: {name: '现金', Icon: Banknote},
};
const inputClass = 'w-full h-11 rounded-[14px] bg-ledger-shell-solid border border-ledger-border px-3.5 text-[13px]';

function AccountEditor({initial, onClose, onAddAccount, onDeleteAccount}:
  Pick<WalletPageProps, 'onAddAccount' | 'onDeleteAccount'> & {initial: RealAccount; onClose: () => void}) {
  const [account, setAccount] = useState(initial);
  const [amount, setAmount] = useState(String(initial.balance));
  const [saving, setSaving] = useState(false);
  const isNew = !initial.original;
  const title = isNew ? '新增账户' : '编辑账户';
  const fixed = initial.id === 'alipay';
  const close = () => { if (!saving) onClose(); };

  async function save(remove: boolean) {
    if (saving || (remove && !confirm('删除此账户？'))) return;
    if (!remove && (!account.name.trim() || !amount.trim() || !Number.isFinite(Number(amount)))) return;
    setSaving(true);
    try {
      const ok = remove ? await onDeleteAccount(initial) : await onAddAccount({...account, balance: Number(amount)});
      if (ok) onClose();
    } finally {
      setSaving(false);
    }
  }

  return (
    <BottomSheet label={title} onClose={close}>
      <form className={sheetPanelClass} onSubmit={e => { e.preventDefault(); void save(false); }}>
        <div className="w-9 h-1 rounded-full bg-ledger-border mx-auto mb-3.5" />
        <div className="flex items-center justify-between mb-4">
          <h3 className="text-[16px] font-semibold">{title}</h3>
          <SheetClose onClose={close} />
        </div>
        <fieldset className="space-y-2.5" disabled={saving}>
          <input aria-label="账户名称" required maxLength={24} value={account.name} className={inputClass}
            onChange={e => setAccount({...account, name: e.target.value})} placeholder="账户名称（如：信用卡、外币卡）" />
          <select aria-label="账户类型" disabled={fixed} value={account.kind} className={inputClass}
            onChange={e => setAccount({...account, kind: e.target.value as RealAccount['kind']})}>
            {Object.entries(accountKinds).map(([id, kind]) => <option key={id} value={id}>{kind.name}</option>)}
          </select>
          <label className={inputClass + ' flex items-center gap-1.5'}>
            <span className="text-sm text-ledger-ink-muted">余额 ¥</span>
            <input aria-label="余额" required type="number" step=".01" placeholder="0.00" value={amount}
              onChange={e => setAmount(e.target.value)} className="flex-1 bg-transparent font-serif-num text-[16px]" />
          </label>
          <button disabled={!account.name.trim()} type="submit"
            className="w-full h-11 rounded-[14px] bg-ledger-ink text-ledger-surface-strong text-[13.5px] font-medium">
            {isNew ? '添加账户' : '保存余额'}
          </button>
          {!isNew && !fixed && <button type="button" className="w-full text-[#C8645E] text-sm py-2"
            onClick={() => void save(true)}>删除账户</button>}
        </fieldset>
      </form>
    </BottomSheet>
  );
}

export const WalletPage: React.FC<WalletPageProps> = ({
  activeMember,
  onChangeMember,
  lanWallet,
  accounts,
  peterWalletState,
  apiLink,
  onPeterAction,
  onSelectReceipt,
  onAddAccount,
  onDeleteAccount,
}) => {
  const [peterActionMode, setPeterActionMode] = useState<PeterSheetActionMode | null>(null);
  const names = useMemberNames();
  const [editingAccount, setEditingAccount] = useState<RealAccount | null>(null);

  const totalGap = peterWalletState.goalRemaining;
  const goalProgress =
    peterWalletState.goalAmount > 0
      ? Math.max(0, Math.round((1-totalGap/peterWalletState.goalAmount)*100))
      : 0;
  const isGoalAchieved = peterWalletState.goalAmount > 0 && totalGap === 0;

  function action(mode: PeterSheetActionMode, label: string) {
    const pocket = mode === 'reward' || mode === 'expense' || mode === 'fine';
    const base = pocket ? 'h-9 rounded-full bg-ledger-surface-strong shadow-xs' : 'h-8 px-3.5 rounded-[10px] bg-ledger-shell-solid';
    return (
      <button type="button" onClick={() => setPeterActionMode(mode)}
        disabled={mode === 'withdraw' && peterWalletState.piggyBalance <= 0}
        className={base + ' border border-ledger-border text-xs font-medium hover:bg-ledger-surface-muted disabled:opacity-40 ' +
          (mode === 'fine' ? 'text-[#C8645E]' : 'text-ledger-ink')}>
        {label}
      </button>
    );
  }
  const newAccount = () => setEditingAccount({
    id: newId(), name: '', subtitle: '自定义账户', kind: 'bank', accentColor: '#95779E', balance: 0,
  });
  return (
    <div className={onChangeMember ? 'px-4 pt-2 pb-6 space-y-4' : 'space-y-4'}>
      {onChangeMember && (
        <Segmented label="钱包成员" value={activeMember} onChange={onChangeMember}
          className="grid grid-cols-2 gap-1 p-1 rounded-[14px] bg-ledger-surface-muted"
          buttonClass="h-9 rounded-[11px] text-[12.5px] inline-flex items-center justify-center gap-1.5"
          options={[
            {id: 'peter', label: <><MinimalSpiderMark className="size-3.5 text-[#537391]" />{names.peter} 的小钱包</>},
            {id: 'lan', label: <><SilkHeartMark className="size-3.5 text-[#C8645E]" />{names.lan} 的账户</>},
          ]} />
      )}

      {activeMember === 'peter' ? (
        <div className="space-y-4">
          <section
            aria-label={names.peter + " 的口袋零花钱"}
            className="rounded-[24px] bookkeeping-linen border border-[#E0D5C5] px-5 pt-4 pb-3.5 shadow-[0_10px_28px_-16px_rgba(61,51,42,0.16)]"
          >
            <div className="flex items-center justify-between">
              <span className="text-[15px] font-semibold text-ledger-ink">{names.peter} 的小钱包</span>
              <MinimalSpiderMark className="w-6 h-6 text-ledger-ink" />
            </div>

            <div className="mt-3 text-[11.5px] text-ledger-ink-muted">总余额 · 口袋里的零花钱</div>
            <div className="mt-1 font-serif-num text-[38px] leading-[1.08] font-semibold tracking-[-0.02em] text-ledger-ink">
              {formatSignedCurrency(peterWalletState.pocketBalance)}
            </div>

            <div className="mt-4 grid grid-cols-3 gap-2">
              {action('reward', '+ 奖励')}
              {action('expense', '− 支出')}
              {action('fine', '− 罚款')}
            </div>
          </section>

          <section aria-label="储蓄罐与目标" className="warm-card rounded-[22px] px-4 py-4">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                <Heart className="w-4 h-4 text-[#C8645E] stroke-[1.8]" />
                <span className="text-[14.5px] font-semibold text-ledger-ink">储蓄罐</span>
                {isGoalAchieved && (
                  <span className="ml-1 inline-flex items-center gap-0.5 px-2 py-0.5 rounded-full bg-[#EDF5F0] text-[#4E8A74] text-[10px] font-medium">
                    <Sparkles className="w-2.5 h-2.5" />
                    <span>目标达成</span>
                  </span>
                )}
              </div>
              <span className="font-serif-num text-[17px] font-semibold text-ledger-ink">
                ¥{formatCurrency(peterWalletState.piggyBalance)}
              </span>
            </div>

            <div className="mt-2 text-[12px] leading-relaxed text-ledger-ink-secondary">
              {peterWalletState.goalAmount > 0 ? (
                <>
                  <span className="text-ledger-ink-secondary">{peterWalletState.goalTitle}</span>
                  <span> · </span>
                  <span className="tabular-nums">
                    ¥{formatCurrency(peterWalletState.piggyBalance)} / ¥
                    {formatCurrency(peterWalletState.goalAmount)}
                  </span>
                  {!isGoalAchieved && (
                    <span className="tabular-nums">
                      ，还差{' '}
                      <span className="font-medium text-ledger-ink">
                        ¥{formatCurrency(totalGap)}
                      </span>
                      {peterWalletState.pocketBalance < 0 ? '（含欠款）' : ''}
                    </span>
                  )}
                </>
              ) : (
                <span className="text-ledger-ink-muted">还没有设储蓄目标，给 {names.peter} 定一个小愿望吧</span>
              )}
            </div>

            <div className="mt-3 h-[6px] w-full rounded-full bg-ledger-surface-muted overflow-hidden">
              <div
                className="h-full rounded-full transition-all duration-300"
                style={{
                  width: `${isGoalAchieved ? 100 : goalProgress}%`,
                  backgroundColor: isGoalAchieved ? '#4E8A74' : '#C8645E',
                }}
              />
            </div>

            <div className="mt-3.5 flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                {action('save', '存一点')}
                {action('withdraw', '取一点')}
              </div>
              {action('goal', '设置目标')}
            </div>
          </section>

          <section
            aria-label="零花钱小票"
            className="bg-ledger-surface-strong rounded-[22px] border border-ledger-border shadow-[0_6px_20px_-14px_rgba(61,51,42,0.14)] px-4 pt-4 pb-2"
          >
            <h3 className="text-center text-[13.5px] font-semibold text-ledger-ink-secondary pb-3 border-b border-dashed border-ledger-border">
              零花钱小票
            </h3>

            {peterWalletState.receipts.length === 0 ? (
              <div className="py-10 text-center text-[12px] text-ledger-ink-muted">
                暂无小票
              </div>
            ) : (
              <div className="divide-y divide-dashed divide-ledger-surface-muted">
                {peterWalletState.receipts.map((item) => {
                  const isPlus = ['reward', 'owed', 'withdraw'].includes(item.actionType);
                  const isMinus = !isPlus && item.actionType !== 'goal';

                  return (
                    <button
                      key={item.id}
                      type="button"
                      onClick={() => onSelectReceipt(item)}
                      className="w-full py-3.5 flex items-start justify-between gap-3 text-left hover:bg-ledger-shell-solid/70 active:bg-[#F4EDE3] rounded-lg px-1 -mx-1 transition-colors"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="text-[13px] leading-snug text-ledger-ink break-words">
                          {item.title}
                        </div>
                        <div className="mt-1.5 text-[10.5px] text-ledger-ink-muted tabular-nums">
                          {names[item.actor === 'user' ? 'lan' : 'peter']} · {receiptLabel(item)} · {item.timestamp}
                        </div>
                      </div>

                      <div className={'shrink-0 font-serif-num text-[14.5px] font-semibold tabular-nums pt-0.5 ' +
                        (isPlus ? 'text-[#4E8A74]' : isMinus ? 'text-[#C8645E]' : 'text-ledger-ink')}>
                        {isPlus ? '+' : isMinus ? '−' : ''}¥{formatCurrency(item.amount)}
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
          </section>
        </div>
      ) : (
        <div className="space-y-4">
          <section
            aria-label={names.lan + " 的小钱包"}
            className="rounded-[24px] bookkeeping-linen border border-[#E0D5C5] px-5 pt-4 pb-4 shadow-[0_10px_28px_-16px_rgba(61,51,42,0.16)]"
          >
            <div className="flex items-center justify-between">
              <span className="text-[15px] font-semibold text-ledger-ink">{names.lan} 的小钱包</span>
              <SilkHeartMark className="w-5 h-5 text-[#C8645E]" />
            </div>

            <div className="mt-3 text-[11.5px] text-ledger-ink-muted">总余额 · 名下账户汇总</div>
            <div className="mt-1 font-serif-num text-[38px] leading-[1.08] font-semibold tracking-[-0.02em] text-ledger-ink">
              {formatSignedCurrency(lanWallet.balance)}
            </div>

            <div className="mt-3.5 pt-3 border-t border-[#E3D9CA] flex items-center justify-between text-[11.5px] text-ledger-ink-secondary tabular-nums">
              <span>本月收入 <strong className="font-medium text-[#4E8A74]">¥{formatCurrency(lanWallet.monthlyIncome)}</strong></span>
              <span>本月支出 <strong className="font-medium">¥{formatCurrency(lanWallet.monthlyExpense)}</strong></span>
            </div>
          </section>

          <section aria-label="账户列表">
            <div className="px-1.5 mb-1.5 flex items-center justify-between">
              <span className="text-[11px] font-medium text-ledger-ink-muted">
                名下账户
              </span>
              <button
                type="button"
                onClick={newAccount}
                className="inline-flex items-center gap-0.5 text-[11px] font-medium text-[#C8645E] hover:underline"
              >
                <Plus className="w-3 h-3 stroke-[2.2]" />
                <span>新增</span>
              </button>
            </div>

            <div className="warm-card rounded-[20px] overflow-hidden divide-y divide-ledger-surface-muted">
              {accounts.map(acc => {
                const Icon = accountKinds[acc.kind].Icon;
                return (
                  <button key={acc.id} type="button" onClick={() => setEditingAccount(acc)}
                    className="w-full min-h-[60px] px-4 py-3 flex items-center gap-3 text-left hover:bg-ledger-shell-solid">
                    <div className="size-9 rounded-[11px] grid place-items-center text-[#FFFDF9] shrink-0"
                      style={{backgroundColor: acc.accentColor}}>
                      <Icon className="size-4 stroke-[1.8]" />
                    </div>
                    <div className="min-w-0 flex-1">
                      <div className="text-[13.5px] font-medium truncate">{acc.name}</div>
                      <div className="text-[11px] text-ledger-ink-muted truncate">{acc.subtitle}</div>
                    </div>
                    <span className="font-serif-num text-[15px] font-semibold tabular-nums">¥{formatCurrency(acc.balance)}</span>
                    <ChevronRight className="size-4 text-ledger-ink-faint stroke-[1.7]" />
                  </button>
                );
              })}
            </div>
          </section>

          {apiLink}
        </div>
      )}

      <PeterActionSheet
        mode={peterActionMode}
        currentGoalTitle={peterWalletState.goalTitle}
        currentGoalAmount={peterWalletState.goalAmount}
        pocketBalance={peterWalletState.pocketBalance}
        piggyBalance={peterWalletState.piggyBalance}
        onClose={() => setPeterActionMode(null)}
        onConfirm={onPeterAction}
      />

      {editingAccount && <AccountEditor initial={editingAccount} onClose={() => setEditingAccount(null)}
        onAddAccount={onAddAccount} onDeleteAccount={onDeleteAccount} />}
    </div>
  );
};
