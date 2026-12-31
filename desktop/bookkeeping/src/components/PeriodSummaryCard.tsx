import React, { useMemo } from 'react';
import { formatCurrency, localDate, periodFilter, weekStart, totals } from '../ledger/ledger';
import { TransactionItem } from '../types/ledger';

interface PeriodSummaryCardProps {
  year: string;
  transactions: TransactionItem[];
  onSelectPeriod: (periodId: 'today' | 'week' | 'year') => void;
}


export const PeriodSummaryCard: React.FC<PeriodSummaryCardProps> = ({
  year, transactions,
  onSelectPeriod,
}) => {
  const summaries = useMemo(() => {
    const periods = [
      ['today', '今日', localDate().slice(5)],
      ['week', '本周', weekStart().slice(5) + '起'],
      ['year', '本年', year + '年'],
    ] as const;
    return periods.map(([id, label, subLabel]) => ({
      id, label, subLabel, ...totals(transactions.filter(periodFilter(id === 'year' ? year : id))),
    }));
  }, [transactions, year]);

  return (
    <section
      aria-label="双人周期收支汇总"
      className="warm-card rounded-[22px] px-2.5 py-3.5"
    >
      <div className="grid grid-cols-3 divide-x divide-ledger-surface-muted">
        {summaries.map((item) => (
          <button
            key={item.id}
            type="button"
            onClick={() => onSelectPeriod(item.id)}
            className="px-2.5 py-0.5 text-left rounded-[12px] hover:bg-ledger-shell-solid active:bg-ledger-surface-muted transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#C8645E]/25"
          >
            <div className="flex items-baseline justify-between gap-1">
              <span className="text-[11.5px] font-medium text-ledger-ink">
                {item.label}
              </span>
              <span className="text-[10px] text-ledger-ink-muted tabular-nums truncate">
                {item.subLabel}
              </span>
            </div>

            <div className="mt-1.5 font-serif-num text-[14px] font-semibold text-ledger-ink tracking-[-0.01em] truncate">
              -¥{formatCurrency(item.expense)}
            </div>

            <div className="mt-0.5 text-[10.5px] text-[#4E8A74] tabular-nums truncate">
              +¥{formatCurrency(item.income)}
            </div>
          </button>
        ))}
      </div>
    </section>
  );
};
