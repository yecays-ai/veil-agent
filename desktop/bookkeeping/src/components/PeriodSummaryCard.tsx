import React, { useMemo } from 'react';
import { formatCurrency, localDate, periodMatches, weekStart } from '../ledger/ledger';
import { PeriodSummaryItem, TransactionItem } from '../types/ledger';

interface PeriodSummaryCardProps {
  transactions: TransactionItem[];
  onSelectPeriod?: (periodId: 'today' | 'week' | 'year') => void;
}


export const PeriodSummaryCard: React.FC<PeriodSummaryCardProps> = ({
  transactions,
  onSelectPeriod,
}) => {
  const summaries = useMemo<PeriodSummaryItem[]>(() => {
    const today=localDate();
    return ([['today','今日',today.slice(5)],['week','本周',weekStart().slice(5)+'起'],['year','本年',today.slice(0,4)+'年']] as const).map(([id,label,subLabel])=>{
      const totals={income:0,expense:0};
      for(const tx of transactions)if(periodMatches(tx,id))totals[tx.type]+=Math.round(tx.amount*100);
      return {id,label,subLabel,income:totals.income/100,expense:totals.expense/100};
    });
  }, [transactions]);

  return (
    <section
      aria-label="双人周期收支汇总"
      className="warm-card rounded-[22px] px-2.5 py-3.5"
    >
      <div className="grid grid-cols-3 divide-x divide-[#EFE7DC]">
        {summaries.map((item) => (
          <button
            key={item.id}
            type="button"
            onClick={() => onSelectPeriod?.(item.id)}
            className="px-2.5 py-0.5 text-left rounded-[12px] hover:bg-[#FAF6F0] active:bg-[#F3ECE2] transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#C8645E]/25"
          >
            <div className="flex items-baseline justify-between gap-1">
              <span className="text-[11.5px] font-medium text-[#332B25]">
                {item.label}
              </span>
              <span className="text-[10px] text-[#9E9388] tabular-nums truncate">
                {item.subLabel}
              </span>
            </div>

            <div className="mt-1.5 font-serif-num text-[14px] font-semibold text-[#332B25] tracking-[-0.01em] truncate">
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
