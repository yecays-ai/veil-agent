import {BottomSheet,sheetPanelClass} from './BottomSheet';
import React, { useEffect, useState } from 'react';
import { Trash2, X } from 'lucide-react';
import { formatCurrency } from '../ledger/ledger';
import { PeterReceiptActionType, PeterReceiptItem } from '../types/ledger';

export type PeterSheetActionMode =
  | 'reward'
  | 'spend'
  | 'fine'
  | 'piggy_in'
  | 'piggy_out'
  | 'goal';

interface PeterActionSheetProps {
  mode: PeterSheetActionMode | null;
  currentGoalTitle: string;
  currentGoalAmount: number;
  pocketBalance: number;
  piggyBalance: number;
  onClose: () => void;
  onConfirm: (payload: {
    mode: PeterSheetActionMode;
    amount: number;
    title: string;
  }) => Promise<boolean>;
}

const MODE_META: Record<
  PeterSheetActionMode,
  {
    heading: string;
    subtitle: string;
    amountLabel: string;
    placeholder: string;
    defaultTitle: string;
    presets: number[];
    buttonLabel: string;
    accentClass: string;
  }
> = {
  reward: {
    heading: '给 Peter 发奖励',
    subtitle: '将计入 Peter 口袋零花钱与小票（虚拟金额）',
    amountLabel: '奖励金额',
    placeholder: '比如：乖乖提醒喝水、哄睡满分...',
    defaultTitle: 'Lan 的小奖励',
    presets: [1, 2, 5, 10],
    buttonLabel: '确认发奖励',
    accentClass: 'bg-[#4E8A74] hover:bg-[#427864]',
  },
  spend: {
    heading: '记一笔 Peter 支出',
    subtitle: '从口袋零花钱扣除，余额不足时记为欠款',
    amountLabel: '支出金额',
    placeholder: '比如：买贴纸、热可可...',
    defaultTitle: '零花钱支出',
    presets: [1, 2.79, 5, 10],
    buttonLabel: '确认扣除',
    accentClass: 'bg-[#3A312B] hover:bg-[#4D423A]',
  },
  fine: {
    heading: '记一笔小罚款',
    subtitle: '独立罚款记录，直接扣除零花钱并印上小票',
    amountLabel: '罚款金额',
    placeholder: '比如：哼哼、巡逻不报备...',
    defaultTitle: '哼哼',
    presets: [0.5, 1, 2, 5],
    buttonLabel: '确认罚款',
    accentClass: 'bg-[#C8645E] hover:bg-[#B45650]',
  },
  piggy_in: {
    heading: '往储蓄罐存一点',
    subtitle: '从口袋零花钱转入储蓄罐',
    amountLabel: '存入金额',
    placeholder: '留空默认“往储蓄罐存了一点”',
    defaultTitle: '往储蓄罐存了一点',
    presets: [1, 2, 5, 10],
    buttonLabel: '存进储蓄罐',
    accentClass: 'bg-[#537391] hover:bg-[#46637E]',
  },
  piggy_out: {
    heading: '从储蓄罐取一点',
    subtitle: '从储蓄罐取出回到口袋零花钱',
    amountLabel: '取出金额',
    placeholder: '留空默认“从储蓄罐取了一点”',
    defaultTitle: '从储蓄罐取了一点',
    presets: [1, 2, 5, 10],
    buttonLabel: '取出到口袋',
    accentClass: 'bg-[#3A312B] hover:bg-[#4D423A]',
  },
  goal: {
    heading: '设置储蓄目标',
    subtitle: '设定目标名称和金额，欠款会自动计入还差额度',
    amountLabel: '目标金额',
    placeholder: '写下 Peter 想攒钱买什么...',
    defaultTitle: '新储蓄目标',
    presets: [2.79, 10, 25, 50],
    buttonLabel: '保存目标',
    accentClass: 'bg-[#3A312B] hover:bg-[#4D423A]',
  },
};

export const PeterActionSheet: React.FC<PeterActionSheetProps> = ({
  mode,
  currentGoalTitle,
  currentGoalAmount,
  pocketBalance,
  piggyBalance,
  onClose,
  onConfirm,
}) => {
  const [saving,setSaving]=useState(false);
  const [amountText, setAmountText] = useState('');
  const [titleText, setTitleText] = useState('');

  useEffect(() => {
    if (!mode) return;
    if (mode === 'goal') {
      setAmountText(currentGoalAmount > 0 ? String(currentGoalAmount) : '');
      setTitleText(currentGoalTitle);
    } else {
      setAmountText('');
      setTitleText('');
    }
  }, [mode, currentGoalTitle, currentGoalAmount]);

  if (!mode) return null;

  const meta = MODE_META[mode];
  const parsed = Number(amountText);
  const maxWithdraw = mode === 'piggy_out' ? piggyBalance : Infinity;
  const isValid =
    Number.isFinite(parsed) && parsed > 0 && parsed <= 99999 && parsed <= maxWithdraw;

  const handleAmountChange = (raw: string) => {
    const cleaned = raw.replace(/[^0-9.]/g, '');
    const parts = cleaned.split('.');
    if (parts.length > 2) return;
    if (parts[1] && parts[1].length > 2) return;
    setAmountText(cleaned);
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!isValid||saving) return;
    setSaving(true);try {
    if(await onConfirm({
      mode,
      amount: Math.round(parsed * 100) / 100,
      title: titleText.trim() || meta.defaultTitle,
    }))onClose();
    }finally{setSaving(false)}
  };

  return (
    <BottomSheet label={meta.heading} onClose={onClose}>

      <form
        onSubmit={handleSubmit}
        noValidate
        className={sheetPanelClass}
      >
        <div className="w-9 h-1 rounded-full bg-[#DFD7CB] mx-auto mb-3.5" />

        <div className="flex items-start justify-between gap-3 mb-4">
          <div>
            <h3 className="text-[16px] font-semibold text-[#332B25]">{meta.heading}</h3>
            <p className="mt-0.5 text-[11.5px] text-[#8E8379]">{meta.subtitle}</p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭"
            className="w-9 h-9 -mr-1.5 -mt-1 flex items-center justify-center rounded-full text-[#8C8279] hover:bg-[#F3EEE6] transition-colors"
          >
            <X className="w-4.5 h-4.5 stroke-[1.8]" />
          </button>
        </div>

        {/* Amount Input */}
        <div className="rounded-[16px] bg-[#FAF6F0] border border-[#EAE0D2] px-4 py-3">
          <div className="flex items-center justify-between text-[11px] text-[#968B81] mb-1">
            <span>{meta.amountLabel}</span>
            {mode === 'piggy_out' && (
              <span className="tabular-nums">储蓄罐当前 ¥{formatCurrency(piggyBalance)}</span>
            )}
            {mode === 'piggy_in' && (
              <span className="tabular-nums">
                口袋当前 {pocketBalance < 0 ? '-' : ''}¥{formatCurrency(Math.abs(pocketBalance))}
              </span>
            )}
          </div>
          <div className="flex items-baseline gap-1.5">
            <span className="text-[18px] font-medium text-[#8C8279]">¥</span>
            <input
              type="text"
              inputMode="decimal"
              value={amountText}
              onChange={(e) => handleAmountChange(e.target.value)}
              placeholder="0.00"
              autoFocus
              className="w-full bg-transparent font-serif-num text-[28px] font-semibold text-[#332B25] placeholder:text-[#CFC5B9] focus:outline-none"
            />
          </div>
        </div>

        {/* Quick Preset Chips */}
        <div className="mt-2.5 flex items-center gap-1.5">
          {meta.presets.map((val) => (
            <button
              key={val}
              type="button"
              onClick={() => setAmountText(String(val))}
              className="flex-1 h-8 rounded-[10px] bg-[#F5EFE6] text-[11.5px] font-medium text-[#6B6158] tabular-nums hover:bg-[#ECE3D6] active:scale-95 transition-all"
            >
              ¥{val}
            </button>
          ))}
        </div>

        {/* Note / Goal Title */}
        <div className="mt-3">
          <input
            type="text"
            maxLength={90}
            value={titleText}
            onChange={(e) => setTitleText(e.target.value)}
            placeholder={meta.placeholder}
            className="w-full h-11 rounded-[14px] bg-[#FAF6F0] border border-[#EAE0D2] px-3.5 text-[13px] text-[#332B25] placeholder:text-[#B0A69B] focus:outline-none focus:border-[#C8645E]/50"
          />
        </div>

        {mode === 'piggy_out' && parsed > piggyBalance && (
          <div className="mt-2 text-[11px] text-[#C8645E]">
            取出金额不能超过储蓄罐余额（¥{formatCurrency(piggyBalance)}）
          </div>
        )}

        <button
          type="submit"
          disabled={!isValid}
          className={`mt-4 w-full h-11 rounded-[14px] text-[13.5px] font-medium text-[#FFFDF9] transition-all active:scale-[0.99] ${
            isValid ? meta.accentClass : 'bg-[#E7DFD3] text-[#A49A90] cursor-not-allowed'
          }`}
        >
          {meta.buttonLabel}
        </button>
      </form>
    </BottomSheet>
  );
};

interface PeterReceiptEditSheetProps {
  receipt: PeterReceiptItem | null;
  onClose: () => void;
  onSave: (updated: PeterReceiptItem) => Promise<boolean>;
  onDelete: (id: string) => Promise<boolean>;
}

export const RECEIPT_TYPE_LABEL: Record<PeterReceiptActionType, string> = {
  reward: '奖励',
  spend: '支出',
  fine: '罚款',
  debt: '欠款',
  goal: '储蓄目标',
  piggy_in: '存入储蓄罐',
  piggy_out: '取出储蓄罐',
  chat_transfer: '转账卡 · 已接收',
};

export const PeterReceiptEditSheet: React.FC<PeterReceiptEditSheetProps> = ({
  receipt,
  onClose,
  onSave,
  onDelete,
}) => {
  const [saving,setSaving]=useState(false);
  const [amountText, setAmountText] = useState('');
  const [titleText, setTitleText] = useState('');

  useEffect(() => {
    if (!receipt) return;
    setAmountText(String(receipt.amount));
    setTitleText(receipt.title);
  }, [receipt]);

  if (!receipt) return null;

  const parsed = Number(amountText);
  const isValid = Number.isFinite(parsed) && parsed > 0 && titleText.trim().length > 0;

  const handleAmountChange = (raw: string) => {
    const cleaned = raw.replace(/[^0-9.]/g, '');
    const parts = cleaned.split('.');
    if (parts.length > 2) return;
    if (parts[1] && parts[1].length > 2) return;
    setAmountText(cleaned);
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!isValid||saving) return;
    setSaving(true);try {
    if(await onSave({
      ...receipt,
      amount: Math.round(parsed * 100) / 100,
      title: titleText.trim(),
    }))onClose();
    }finally{setSaving(false)}
  };

  return (
    <BottomSheet label="编辑零花钱小票" onClose={onClose}>

      <form
        onSubmit={handleSubmit}
        noValidate
        className={sheetPanelClass}
      >
        <div className="w-9 h-1 rounded-full bg-[#DFD7CB] mx-auto mb-3.5" />

        <div className="flex items-start justify-between gap-3 mb-4">
          <div>
            <h3 className="text-[16px] font-semibold text-[#332B25]">编辑小票记录</h3>
            <p className="mt-0.5 text-[11.5px] text-[#8E8379] tabular-nums">
              {receipt.actor} · {RECEIPT_TYPE_LABEL[receipt.actionType]} · {receipt.timestamp}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭"
            className="w-9 h-9 -mr-1.5 -mt-1 flex items-center justify-center rounded-full text-[#8C8279] hover:bg-[#F3EEE6] transition-colors"
          >
            <X className="w-4.5 h-4.5 stroke-[1.8]" />
          </button>
        </div>

        <div className="rounded-[16px] bg-[#FAF6F0] border border-[#EAE0D2] px-4 py-2.5">
          <div className="text-[11px] text-[#968B81] mb-1">金额</div>
          <div className="flex items-baseline gap-1.5">
            <span className="text-[18px] font-medium text-[#8C8279]">¥</span>
            <input
              type="text"
              inputMode="decimal"
              value={amountText}
              onChange={(e) => handleAmountChange(e.target.value)}
              className="w-full bg-transparent font-serif-num text-[26px] font-semibold text-[#332B25] focus:outline-none"
            />
          </div>
        </div>

        <div className="mt-3">
          <div className="text-[11px] text-[#968B81] mb-1 px-0.5">备注内容</div>
          <textarea
            rows={2}
            maxLength={120}
            value={titleText}
            onChange={(e) => setTitleText(e.target.value)}
            className="w-full rounded-[14px] bg-[#FAF6F0] border border-[#EAE0D2] px-3.5 py-2.5 text-[13px] text-[#332B25] leading-relaxed focus:outline-none focus:border-[#C8645E]/50 resize-none"
          />
        </div>

        <div className="mt-4 flex items-center gap-2.5">
          <button
            type="button"
            onClick={async() => {if(!saving&&await onDelete(receipt.id))onClose()}}
            className="h-11 px-4 rounded-[14px] bg-[#FAEEEE] text-[#C8645E] text-[13px] font-medium inline-flex items-center gap-1.5 hover:bg-[#F4DFDF] active:scale-[0.98] transition-all"
          >
            <Trash2 className="w-4 h-4 stroke-[1.8]" />
            <span>删除</span>
          </button>

          <button
            type="submit"
            disabled={!isValid}
            className={`flex-1 h-11 rounded-[14px] text-[13.5px] font-medium transition-all active:scale-[0.99] ${
              isValid
                ? 'bg-[#3A312B] text-[#FFFDF9] hover:bg-[#4D423A]'
                : 'bg-[#E7DFD3] text-[#A49A90] cursor-not-allowed'
            }`}
          >
            保存修改
          </button>
        </div>
      </form>
    </BottomSheet>
  );
};
