import React, { useMemo } from 'react';
import { currentMonthKey, formatCurrency, categoryTotals, totals } from '../ledger/ledger';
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
  const groups = useMemo(() => (['expense', 'income'] as const).map(type => {
    const rows = transactions.filter(tx => tx.monthKey === month && tx.type === type);
    return {type, rows: categoryTotals(categories, rows), total: totals(rows)[type], count: rows.length};
  }), [categories, transactions, month]);
  return (
    <div className="space-y-3.5">
      {groups.map(({type, rows, total, count}) => {
        const expense = type === 'expense';
        const label = expense ? '支出' : '收入';
        const title = '本月分类' + label;
        const color = expense ? '#4E8A74' : '#C8645E';
        return (
          <section key={type} aria-label={title} className="warm-card rounded-[22px] px-4 pt-3.5 pb-2.5">
            <div className="flex items-baseline justify-between gap-2 pb-2.5 border-b border-ledger-surface-muted">
              <h2 className="text-[13.5px] font-semibold text-ledger-ink whitespace-nowrap">{title}</h2>
              <div className="flex gap-3 text-[11px] tabular-nums text-ledger-ink-muted">
                <span>笔数 <span className="text-ledger-ink-secondary font-medium">{count}</span></span>
                <span>总{label} <span className="font-serif-num text-[13px] font-semibold" style={{color}}>{formatCurrency(total)}</span></span>
              </div>
            </div>
            <div className="divide-y divide-ledger-surface-muted">
              {rows.map((row, index) => (
                <button key={row.id} type="button" onClick={() => onDrillDownCategory(row.id, type)}
                  className="w-full py-3 flex items-center gap-3 text-left hover:bg-ledger-shell-solid active:bg-ledger-surface-muted
                    -mx-2 px-2 rounded-xl transition-colors">
                  {expense && <span className="w-3.5 text-[11px] text-ledger-ink-faint tabular-nums shrink-0">{index + 1}</span>}
                  <div className={`size-9 rounded-xl grid place-items-center shrink-0 ${row.tintBg}`}>
                    <WarmCategoryIcon iconId={row.iconId} className="size-[22px]" />
                  </div>
                  <div className="flex-1 min-w-0">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-[13px] font-medium text-ledger-ink truncate">{row.label}</span>
                      <div className="text-right shrink-0 tabular-nums text-[11px] text-ledger-ink-muted">
                        {expense ? <span>{row.percent.toFixed(1)}% · </span> : <div>收入笔数 {row.count}</div>}
                        {!expense && '总收入 '}
                        <span className={`font-serif-num text-[13.5px] font-semibold ${expense ? 'text-ledger-ink' : 'text-[#C8645E]'}`}>
                          {formatCurrency(row.amount)}
                        </span>
                      </div>
                    </div>
                    {expense && (
                      <div className="mt-1.5 h-1 rounded-full bg-ledger-surface-muted overflow-hidden">
                        <div className="h-full rounded-full transition-all duration-300"
                          style={{width: `${Math.max(5, row.percent)}%`, backgroundColor: row.barColor}} />
                      </div>
                    )}
                  </div>
                </button>
              ))}
            </div>
          </section>
        );
      })}
    </div>
  );
};
