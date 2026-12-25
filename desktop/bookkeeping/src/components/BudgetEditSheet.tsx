import {BottomSheet,sheetPanelClass,SheetClose} from './BottomSheet';
import React, { useState } from 'react';
import { formatCurrency } from '../ledger/ledger';
import { WalletProfile } from '../types/ledger';

interface BudgetEditSheetProps {
  wallet: WalletProfile;
  onClose: () => void;
  onSaveBudget: (newBudget: number) => Promise<boolean>;
}

export const BudgetEditSheet: React.FC<BudgetEditSheetProps> = ({
  wallet,
  onClose,
  onSaveBudget,
}) => {
  const [draft, setInputValue] = useState<string>();
  const inputValue = draft ?? String(wallet.monthlyBudget);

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

  const quickPresets = wallet.id === 'lan' ? [200,450,1000] : [600,1000,2000];

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!isValid) return;
    if(draft === undefined || await onSaveBudget(Math.round(parsedValue * 100) / 100))onClose();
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
          <SheetClose onClose={onClose} />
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
          {quickPresets.map((amount) => (
            <button
              key={amount}
              type="button"
              onClick={() => setInputValue(String(amount))}
              className={`flex-1 h-9 rounded-[10px] text-[11.5px] font-medium transition-colors whitespace-nowrap ${
                Number(inputValue) === amount
                  ? 'bg-ledger-ink text-ledger-surface-strong'
                  : 'bg-ledger-surface-muted text-ledger-ink-secondary hover:bg-ledger-border'
              }`}
            >
              ¥{amount}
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
