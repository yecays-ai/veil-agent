import {BottomSheet,sheetPanelClass} from './BottomSheet';
import React, { useEffect, useState } from 'react';
import { X } from 'lucide-react';
import { formatCurrency } from '../ledger/ledger';
import { WalletProfile } from '../types/ledger';

interface BudgetEditSheetProps {
  wallet: WalletProfile | null;
  onClose: () => void;
  onSaveBudget: (newBudget: number) => Promise<boolean>;
}

export const BudgetEditSheet: React.FC<BudgetEditSheetProps> = ({
  wallet,
  onClose,
  onSaveBudget,
}) => {
  const [inputValue, setInputValue] = useState('');

  useEffect(() => {
    if (wallet) {
      setInputValue(String(wallet.monthlyBudget));
    }
  }, [wallet]);

  if (!wallet) return null;

  const handleInputChange = (raw: string) => {
    // Allow any digits and at most one decimal point with up to 2 decimal places
    const cleaned = raw.replace(/[^\d.]/g, '');
    const parts = cleaned.split('.');
    if (parts.length > 2) return;
    if (parts[1] && parts[1].length > 2) return;
    setInputValue(cleaned);
  };

  const parsedValue = Number(inputValue);
  const isValid =
    inputValue.trim().length > 0 &&
    Number.isFinite(parsedValue) &&
    parsedValue >= 0 &&
    parsedValue <= 9999999;

  const quickPresets =
    wallet.id === 'lan'
      ? [
          { label: '¥200', value: 200 },
          { label: '¥450', value: 450 },
          { label: '¥1000', value: 1000 },
        ]
      : [
          { label: '¥600', value: 600 },
          { label: '¥1000', value: 1000 },
          { label: '¥2000', value: 2000 },
        ];

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!isValid) return;
    if(await onSaveBudget(Math.round(parsedValue * 100) / 100))onClose();
  };

  return (
    <BottomSheet label={`调整 ${wallet.displayName} 本月预算`} onClose={onClose}>

      <form
        onSubmit={handleSubmit}
        noValidate
        className={sheetPanelClass}
      >
        <div className="w-9 h-1 rounded-full bg-ledger-border mx-auto mb-3.5" />

        <div className="flex items-center justify-between mb-3.5">
          <div>
            <h3 className="text-[15px] font-semibold text-ledger-ink">
              调整 {wallet.displayName} 本月预算
            </h3>
            <p className="text-[11.5px] text-ledger-ink-muted mt-0.5 tabular-nums">
              本月已支出 ¥{formatCurrency(wallet.monthlyExpense)}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭"
            className="w-9 h-9 -mr-1.5 flex items-center justify-center rounded-full text-ledger-ink-muted hover:bg-ledger-surface-muted transition-colors"
          >
            <X className="w-4.5 h-4.5 stroke-[1.8]" />
          </button>
        </div>

        <div className="flex items-center rounded-[14px] bg-ledger-surface-muted px-3.5 h-12 border border-[#E7DDD0] focus-within:ring-2 focus-within:ring-[#C8645E]/25">
          <span className="text-[16px] font-medium text-ledger-ink-muted mr-1.5">¥</span>
          <input
            type="text"
            inputMode="decimal"
            value={inputValue}
            onChange={(e) => handleInputChange(e.target.value)}
            className="w-full bg-transparent font-serif-num text-[21px] font-semibold text-ledger-ink focus:outline-none"
            placeholder="任意输入预算金额"
          />
        </div>

        <div className="mt-3 flex items-center gap-2">
          {quickPresets.map((item) => (
            <button
              key={item.value}
              type="button"
              onClick={() => setInputValue(String(item.value))}
              className={`flex-1 h-9 rounded-[10px] text-[11.5px] font-medium transition-colors whitespace-nowrap ${
                Number(inputValue) === item.value
                  ? 'bg-ledger-ink text-ledger-surface-strong'
                  : 'bg-ledger-surface-muted text-ledger-ink-secondary hover:bg-ledger-border'
              }`}
            >
              {item.label}
            </button>
          ))}
        </div>

        <button
          type="submit"
          disabled={!isValid}
          className="mt-4 w-full h-11 rounded-[14px] bg-ledger-ink text-ledger-surface-strong text-[13.5px] font-medium hover:bg-ledger-ink-secondary active:scale-[0.99] transition-all disabled:opacity-40"
        >
          保存预算
        </button>
      </form>
    </BottomSheet>
  );
};
