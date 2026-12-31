import {BottomSheet,sheetPanelClass,SheetClose} from './BottomSheet';
import { useState, type FormEvent } from 'react';
import { Trash2 } from 'lucide-react';
import { amountInput, formatCurrency, toCents } from '../ledger/ledger';
import { MemberId, PeterReceiptActionType, PeterReceiptItem, PeterWalletState } from '../types/ledger';
import { useMemberNames } from '../ledger/memberNames';

export type PeterSheetActionMode = keyof ReturnType<typeof modeMeta>;
type ReceiptFields = {amount_cents: number; reason: string};
export type PeterAction = ReceiptFields & {action: PeterSheetActionMode};
type ReceiptChange = {target_id: string; target_revision: string} &
  ({action: 'delete'} | ({action: 'edit'} & ReceiptFields));

interface PeterActionSheetProps {
  mode: PeterSheetActionMode;
  wallet: PeterWalletState;
  onClose: () => void;
  onConfirm: (payload: PeterAction) => Promise<boolean>;
}

const modeMeta = (names: Record<MemberId, string>) => ({
  reward: {
    heading: '给 ' + names.peter + ' 发奖励',
    subtitle: '将计入 ' + names.peter + ' 口袋零花钱与小票，不直接付款',
    amountLabel: '奖励金额',
    placeholder: '比如：乖乖提醒喝水、哄睡满分...',
    defaultTitle: names.lan + ' 的小奖励',
    presets: [1, 2, 5, 10],
    buttonLabel: '确认发奖励',
    accentClass: 'text-[#FFFDF9] bg-[#4E8A74] hover:bg-[#427864]',
  },
  expense: {
    heading: '记一笔 ' + names.peter + ' 支出',
    subtitle: '从口袋零花钱扣除，余额不足时记为欠款',
    amountLabel: '支出金额',
    placeholder: '比如：买贴纸、热可可...',
    defaultTitle: '零花钱支出',
    presets: [1, 2.79, 5, 10],
    buttonLabel: '确认扣除',
  },
  fine: {
    heading: '记一笔小罚款',
    subtitle: '独立罚款记录，直接扣除零花钱并印上小票',
    amountLabel: '罚款金额',
    placeholder: '比如：哼哼、巡逻不报备...',
    defaultTitle: '哼哼',
    presets: [0.5, 1, 2, 5],
    buttonLabel: '确认罚款',
    accentClass: 'text-[#FFFDF9] bg-[#C8645E] hover:bg-[#B45650]',
  },
  save: {
    heading: '往储蓄罐存一点',
    subtitle: '从口袋零花钱转入储蓄罐',
    amountLabel: '存入金额',
    placeholder: '留空默认“往储蓄罐存了一点”',
    defaultTitle: '往储蓄罐存了一点',
    presets: [1, 2, 5, 10],
    buttonLabel: '存进储蓄罐',
    accentClass: 'text-[#FFFDF9] bg-[#537391] hover:bg-[#46637E]',
  },
  withdraw: {
    heading: '从储蓄罐取一点',
    subtitle: '从储蓄罐取出回到口袋零花钱',
    amountLabel: '取出金额',
    placeholder: '留空默认“从储蓄罐取了一点”',
    defaultTitle: '从储蓄罐取了一点',
    presets: [1, 2, 5, 10],
    buttonLabel: '取出到口袋',
  },
  goal: {
    heading: '设置储蓄目标',
    subtitle: '设定目标名称和金额，欠款会自动计入还差额度',
    amountLabel: '目标金额',
    placeholder: '写下 ' + names.peter + ' 想攒钱买什么...',
    defaultTitle: '新储蓄目标',
    presets: [2.79, 10, 25, 50],
    buttonLabel: '保存目标',
  },
});

interface PeterReceiptEditSheetProps {
  receipt: PeterReceiptItem;
  onClose: () => void;
  onAction: (change: ReceiptChange) => Promise<boolean>;
}

const RECEIPT_TYPE_LABEL: Record<PeterReceiptActionType, string> = {
  reward: '奖励',
  expense: '支出',
  fine: '罚款',
  gift: '赠送',
  owe: '欠款',
  owed: '应收',
  goal: '储蓄目标',
  save: '存入储蓄罐',
  withdraw: '取出储蓄罐',
};

export function receiptCaption(receipt: PeterReceiptItem, names: Record<MemberId, string>) {
  const author = names[receipt.actor === 'user' ? 'lan' : 'peter'];
  const label = receipt.isTransfer ? '转账卡 · 已接收' : RECEIPT_TYPE_LABEL[receipt.actionType];
  return [author, label, receipt.timestamp].join(' · ');
}

export function PeterActionSheet({mode, wallet, onClose, onConfirm}: PeterActionSheetProps) {
  const names = useMemberNames();
  const {goalTitle, goalAmount, piggyBalance, pocketBalance} = wallet;
  const balanceHint = mode === 'withdraw' ? '储蓄罐当前 ¥' + formatCurrency(piggyBalance)
    : mode === 'save' ? '口袋当前 ¥' + formatCurrency(pocketBalance) : undefined;
  return <ReceiptForm key={mode} {...modeMeta(names)[mode]}
    initialTitle={mode === 'goal' ? goalTitle : ''} initialAmount={mode === 'goal' ? goalAmount : 0}
    available={mode === 'withdraw' ? piggyBalance : undefined} balanceHint={balanceHint}
    onClose={onClose} onSubmit={fields => onConfirm({action: mode, ...fields})} />;
}

export function PeterReceiptEditSheet({receipt, onClose, onAction}: PeterReceiptEditSheetProps) {
  const target = {target_id: receipt.id, target_revision: receipt.revision};
  const names = useMemberNames();
  return <ReceiptForm key={receipt.id} heading="编辑小票记录" subtitle={receiptCaption(receipt, names)}
    amountLabel="金额" initialTitle={receipt.title} initialAmount={receipt.amount}
    buttonLabel="保存修改"
    requireTitle={receipt.actionType === 'goal'} onClose={onClose}
    onSubmit={fields => onAction({action: 'edit', ...target, ...fields})}
    onDelete={() => onAction({action: 'delete', ...target})} />;
}

interface ReceiptFormProps {
  heading: string;
  subtitle: string;
  amountLabel: string;
  placeholder?: string;
  defaultTitle?: string;
  initialTitle: string;
  initialAmount: number;
  presets?: number[];
  accentClass?: string;
  buttonLabel: string;
  available?: number;
  balanceHint?: string;
  requireTitle?: boolean;
  onClose: () => void;
  onSubmit: (fields: ReceiptFields) => Promise<boolean>;
  onDelete?: () => Promise<boolean>;
}

function ReceiptForm({
  heading, subtitle, amountLabel, placeholder, defaultTitle, initialTitle, initialAmount,
  presets = [], accentClass = 'bg-ledger-ink hover:bg-ledger-ink-secondary text-ledger-surface-strong',
  buttonLabel, available, balanceHint, requireTitle, onClose, onSubmit, onDelete,
}: ReceiptFormProps) {
  const [saving, setSaving] = useState(false);
  const [amountText, setAmountText] = useState(initialAmount ? String(initialAmount) : '');
  const [titleText, setTitleText] = useState(initialTitle);
  const parsed = Number(amountText);
  const limit = Math.min(available ?? Infinity, onDelete ? Infinity : 99999);
  const isValid = Number.isFinite(parsed) && parsed > 0 && parsed <= limit && (!requireTitle || !!titleText.trim());

  async function save(action: () => Promise<boolean>) {
    if (saving) return;
    setSaving(true);
    try {
      if (await action()) onClose();
    } finally {
      setSaving(false);
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    if (isValid) void save(() => onSubmit({amount_cents: toCents(parsed), reason: titleText.trim() || defaultTitle || ''}));
  }

  const disabled = saving || !isValid;
  const submitColor = disabled ? 'bg-[#E7DFD3] text-[#A49A90] cursor-not-allowed' : accentClass;
  const titleClass = 'w-full rounded-[14px] bg-ledger-shell-solid border border-ledger-border px-3.5 text-[13px] text-ledger-ink focus:outline-none focus:border-[#C8645E]/50';

  return (
    <BottomSheet label={onDelete ? '编辑零花钱小票' : heading} onClose={onClose}>
      <form onSubmit={submit} noValidate className={sheetPanelClass}>
        <div className="w-9 h-1 rounded-full bg-ledger-border mx-auto mb-3.5" />
        <div className="flex items-start justify-between gap-3 mb-4">
          <div>
            <h3 className="text-[16px] font-semibold text-ledger-ink">{heading}</h3>
            <p className="mt-0.5 text-[11.5px] text-ledger-ink-muted">{subtitle}</p>
          </div>
          <SheetClose onClose={onClose} raised />
        </div>
        <div className="rounded-[16px] bg-ledger-shell-solid border border-ledger-border px-4 py-2.5">
          <div className="text-[11px] text-ledger-ink-muted mb-1 flex justify-between">
            <span>{amountLabel}</span>
            {balanceHint && <span className="tabular-nums">{balanceHint}</span>}
          </div>
          <div className="flex items-baseline gap-1.5">
            <span className="text-[18px] font-medium text-ledger-ink-muted">¥</span>
            <input aria-label={amountLabel} type="text" inputMode="decimal" value={amountText} placeholder="0.00" autoFocus
              onChange={e => setAmountText(amountInput(e.target.value) ?? amountText)}
              className={'w-full bg-transparent font-serif-num font-semibold text-ledger-ink placeholder:text-[#CFC5B9] focus:outline-none ' +
                (onDelete ? 'text-[26px]' : 'text-[28px]')} />
          </div>
        </div>
        {presets.length > 0 && (
          <div className="mt-2.5 flex items-center gap-1.5">
            {presets.map(value => (
              <button key={value} type="button" onClick={() => setAmountText(String(value))}
                className="flex-1 h-8 rounded-[10px] bg-ledger-surface-muted text-[11.5px] font-medium text-[#6B6158] hover:bg-ledger-border active:scale-95 transition-all">
                ¥{value}
              </button>
            ))}
          </div>
        )}
        <div className="mt-3">
          {onDelete ? (
            <label>
              <span className="block text-[11px] text-ledger-ink-muted mb-1 px-0.5">备注内容</span>
              <textarea rows={2} maxLength={120} value={titleText} onChange={e => setTitleText(e.target.value)}
                className={titleClass + ' py-2.5 leading-relaxed resize-none'} />
            </label>
          ) : (
            <input type="text" maxLength={90} value={titleText} onChange={e => setTitleText(e.target.value)}
              placeholder={placeholder} className={titleClass + ' h-11 placeholder:text-[#B0A69B]'} />
          )}
        </div>
        {available !== undefined && parsed > available && (
          <p className="mt-2 text-[11px] text-[#C8645E]">不能超过储蓄罐当前余额</p>
        )}
        <div className="mt-4 flex items-center gap-2.5">
          {onDelete && (
            <button type="button" disabled={saving} onClick={() => save(onDelete)}
              className="h-11 px-4 rounded-[14px] bg-[#FAEEEE] text-[#C8645E] text-[13px] font-medium inline-flex items-center gap-1.5 hover:bg-[#F4DFDF] active:scale-[0.98] transition-all">
              <Trash2 className="w-4 h-4 stroke-[1.8]" />删除
            </button>
          )}
          <button type="submit" disabled={disabled}
            className={'flex-1 h-11 rounded-[14px] text-[13.5px] font-medium transition-all active:scale-[0.99] ' + submitColor}>
            {buttonLabel}
          </button>
        </div>
      </form>
    </BottomSheet>
  );
}
