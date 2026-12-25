import React, { useMemo } from 'react';
import { currentMonthKey, formatCurrency, categoryTotals } from '../ledger/ledger';
import {
  CategoryMeta,
  TransactionCategory,
  TransactionItem,
} from '../types/ledger';
import { WarmCategoryIcon } from './HandDrawnIcons';

interface MonthlyCategorySectionProps {
  categories: CategoryMeta[];
  transactions: TransactionItem[];
  onDrillDownCategory: (category: TransactionCategory, type: 'expense' | 'income') => void;
}

export const MonthlyCategorySection: React.FC<MonthlyCategorySectionProps> = ({
  categories,
  transactions,
  onDrillDownCategory,
}) => {
  const month = currentMonthKey();
  const groups=useMemo(()=> (['expense','income'] as const).map(type=>{
    const rows=transactions.filter(tx=>tx.monthKey===month&&tx.type===type);
    return {type,rows:categoryTotals(categories,rows),total:rows.reduce((sum,tx)=>sum+Math.round(tx.amount*100),0)/100,count:rows.length};
  }),[categories,transactions,month]);
  return (
    <div className="space-y-3.5">
      {groups.map(({type,rows,total,count})=>{
        const label=type==='expense'?'支出':'收入',title='本月分类'+label,color=type==='expense'?'#4E8A74':'#C8645E';
        return (
      <section key={type} aria-label={title} className="warm-card rounded-[22px] px-4 pt-3.5 pb-2.5">
        <div className="flex items-baseline justify-between gap-2 pb-2.5 border-b border-ledger-surface-muted">
          <h2 className="text-[13.5px] font-semibold text-ledger-ink whitespace-nowrap">
            {title}
          </h2>
          <div className="flex items-baseline gap-3 text-[11px] tabular-nums">
            <span className="text-ledger-ink-muted">
              笔数 <span className="text-[#4C423A] font-medium">{count}</span>
            </span>
            <span className="text-ledger-ink-muted">
              总{label}{' '}
              <span className="font-serif-num text-[13px] font-semibold " style={{color}}>
                {formatCurrency(total)}
              </span>
            </span>
          </div>
        </div>

        {type==='expense' ? (
        <div className="divide-y divide-ledger-surface-muted">
          {rows.map((row, index) => (
            <button
              key={row.category}
              type="button"
              onClick={() => onDrillDownCategory(row.category, 'expense')}
              className="w-full py-3 flex items-center gap-3 text-left hover:bg-ledger-shell-solid active:bg-ledger-surface-muted -mx-2 px-2 rounded-[14px] transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#C8645E]/25"
            >
              <span className="w-3.5 text-[11px] text-ledger-ink-faint tabular-nums text-center shrink-0">
                {index + 1}
              </span>

              <div
                className={`w-9 h-9 rounded-[12px] ${row.tintBg} flex items-center justify-center shrink-0`}
              >
                <WarmCategoryIcon iconId={row.iconId} className="w-[22px] h-[22px]" />
              </div>

              <div className="flex-1 min-w-0">
                <div className="flex items-baseline justify-between gap-2">
                  <span className="text-[13px] font-medium text-ledger-ink truncate">
                    {row.label}
                  </span>
                  <div className="flex items-baseline gap-1.5 shrink-0 tabular-nums">
                    <span className="text-[11px] text-ledger-ink-muted">
                      {row.percent.toFixed(1)}%
                    </span>
                    <span className="text-[10px] text-[#D2C8BC]" aria-hidden="true">
                      ·
                    </span>
                    <span className="font-serif-num text-[13.5px] font-semibold text-ledger-ink">
                      {formatCurrency(row.amount)}
                    </span>
                  </div>
                </div>

                <div className="mt-1.5 h-[4px] w-full rounded-full bg-ledger-surface-muted overflow-hidden">
                  <div
                    className="h-full rounded-full transition-all duration-300"
                    style={{
                      width: `${Math.max(5, row.percent)}%`,
                      backgroundColor: row.barColor,
                    }}
                  />
                </div>
              </div>
            </button>
          ))}
        </div>
        ) : (
        <div className="divide-y divide-ledger-surface-muted">
          {rows.map((row) => (
            <button
              key={row.category}
              type="button"
              onClick={() => onDrillDownCategory(row.category, 'income')}
              className="w-full py-3 flex items-center justify-between gap-3 text-left hover:bg-ledger-shell-solid active:bg-ledger-surface-muted -mx-2 px-2 rounded-[14px] transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#C8645E]/25"
            >
              <div className="flex items-center gap-3 min-w-0">
                <div
                  className={`w-9 h-9 rounded-[12px] ${row.tintBg} flex items-center justify-center shrink-0`}
                >
                  <WarmCategoryIcon iconId={row.iconId} className="w-[22px] h-[22px]" />
                </div>
                <span className="text-[13px] font-medium text-ledger-ink truncate">
                  {row.label}
                </span>
              </div>

              <div className="text-right shrink-0 tabular-nums">
                <div className="text-[10.5px] text-ledger-ink-muted">
                  收入笔数 <span className="text-[#4C423A] font-medium">{row.count}</span>
                </div>
                <div className="mt-0.5 text-[11px] text-ledger-ink-muted">
                  总收入{' '}
                  <span className="font-serif-num text-[13.5px] font-semibold text-[#C8645E]">
                    {formatCurrency(row.amount)}
                  </span>
                </div>
              </div>
            </button>
          ))}
        </div>
        )}
      </section>);})}
    </div>
  );
};
