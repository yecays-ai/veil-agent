import { useMemberNames } from '../ledger/memberNames';
import {Segmented} from './Segmented';
import React, { useMemo, useState } from 'react';
import { ChevronLeft, ChevronRight, Search, X } from 'lucide-react';
import {
  shiftMonth, periodFilter,
  formatCurrency,
  getCategoryMeta, groupRecords, totals,
} from '../ledger/ledger';
import {
  CategoryMeta,
  RecordsFilterState,
  TransactionItem,
} from '../types/ledger';
import { WarmCategoryIcon } from './HandDrawnIcons';

interface RecordsPageProps {
  currentMonth: string;
  categories: CategoryMeta[];
  transactions: TransactionItem[];
  filter: RecordsFilterState;
  onChangeFilter: (next: RecordsFilterState) => void;
  onSelectTransaction: (item: TransactionItem) => void;
}

export const RecordsPage: React.FC<RecordsPageProps> = ({
  currentMonth: current,
  categories,
  transactions,
  filter,
  onChangeFilter,
  onSelectTransaction,
}) => {
  const [searchOpen, setSearchOpen] = useState(false);
  const names = useMemberNames();
  const [query, setQuery] = useState('');

  const period = filter.monthKey === 'current' ? current
    : filter.monthKey === 'year' ? current.slice(0, 4) : filter.monthKey;
  const fixedLabel = period === 'today' ? '今日' : period === 'week' ? '本周' : null;
  const annual = /^\d{4}$/.test(period);
  const label = fixedLabel ?? (annual ? period + '年' : shiftMonth(period).label);
  const earliest = transactions.reduce((key, t) => t.monthKey < key ? t.monthKey : key, shiftMonth(current, -119).key);
  const latest = transactions.reduce((key, t) => t.monthKey > key ? t.monthKey : key, current);
  const arrow = (delta: number) => {
    if (fixedLabel) return null;
    const back = delta < 0;
    const Icon = back ? ChevronLeft : ChevronRight;
    const next = annual ? String(Number(period) + delta).padStart(4, '0') : shiftMonth(period, delta).key;
    return (
      <button type="button" aria-label={(back ? '上' : '下') + (annual ? '一年' : '一个月')}
        disabled={back ? period <= earliest.slice(0, period.length) : period >= latest.slice(0, period.length)}
        onClick={() => onChangeFilter({...filter, monthKey: next})}
        className="w-7 h-7 rounded-full flex items-center justify-center text-ledger-ink-secondary hover:bg-ledger-surface-muted disabled:opacity-30 transition-colors">
        <Icon className="w-4 h-4 stroke-[1.9]" />
      </button>
    );
  };
  const filteredList = useMemo(() => {
    const q = query.trim().toLowerCase();
    const matchesPeriod = periodFilter(period);
    return transactions.filter((tx) => {
      if (!matchesPeriod(tx)) return false;
      if (filter.member !== 'all' && tx.memberId !== filter.member) return false;
      if (filter.type !== 'all' && tx.type !== filter.type) return false;
      if (filter.category !== 'all' && tx.category !== filter.category) return false;
      if (q) {
        const meta = getCategoryMeta(categories, tx.category);
        if (
          !tx.title.toLowerCase().includes(q) &&
          !tx.note.toLowerCase().includes(q) &&
          !tx.comment?.toLowerCase().includes(q) &&
          !meta.label.toLowerCase().includes(q)
        ) {
          return false;
        }
      }
      return true;
    });
  }, [categories, transactions, filter, period, query]);

  const {expense:totalExpense,income:totalIncome}=useMemo(()=>totals(filteredList),[filteredList]);
  const groupedByDate=useMemo(()=>groupRecords(filteredList),[filteredList]);

  const visibleCategories = useMemo(() => {
    if (filter.type === 'all') return categories;
    return categories.filter((cat) => cat.type === filter.type);
  }, [categories, filter.type]);

  const hasActiveFilters =
    filter.member !== 'all' ||
    filter.type !== 'all' ||
    filter.category !== 'all' ||
    query.trim().length > 0;

  const handleResetFilters = (monthKey=filter.monthKey) => {
    setQuery('');
    onChangeFilter({
      monthKey,
      member: 'all',
      type: 'all',
      category: 'all',
    });
  };

  return (
    <div className="px-4 pt-1.5 pb-6 space-y-3.5">
      <div className="warm-card rounded-[20px] px-3.5 py-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="inline-flex items-center gap-1 whitespace-nowrap">
            {arrow(-1)}
            <span className="text-[13.5px] font-semibold text-ledger-ink tabular-nums px-1">{label}</span>
            {arrow(1)}
          </div>

          <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 text-[11px] tabular-nums whitespace-nowrap">
            <span className="text-ledger-ink-muted">
              支{' '}
              <span className="font-serif-num text-[13px] font-semibold text-ledger-ink">
                {formatCurrency(totalExpense)}
              </span>
            </span>
            <span className="text-ledger-ink-muted">
              收{' '}
              <span className="font-serif-num text-[13px] font-semibold text-[#4E8A74]">
                {formatCurrency(totalIncome)}
              </span>
            </span>
          </div>
        </div>

        <div className="mt-3 pt-2.5 border-t border-ledger-surface-muted flex flex-wrap items-center justify-between gap-2">
          <Segmented label="按成员筛选" value={filter.member} options={[{id:'all',label:'两人'},{id:'lan',label:names.lan},{id:'peter',label:names.peter}]} onChange={(member)=>onChangeFilter({...filter,member})}/>
          <div className="flex items-center gap-1.5">
            <Segmented label="按收支筛选" buttonClass="px-2 py-1 text-[11px] rounded-[8px]" value={filter.type}
              options={[{id:'all',label:'全部'},{id:'expense',label:'支出'},{id:'income',label:'收入'}]}
              onChange={type=>onChangeFilter({...filter,type,category:type==='all'||filter.category==='all'||getCategoryMeta(categories,filter.category).type===type?filter.category:'all'})}/>
            <button
              type="button"
              onClick={() => {
                setSearchOpen((prev) => !prev);
                if (searchOpen) setQuery('');
              }}
              aria-label="搜索账单"
              className={`w-7 h-7 rounded-[9px] flex items-center justify-center transition-colors ${
                searchOpen || query
                  ? 'bg-ledger-ink text-ledger-surface-strong'
                  : 'bg-ledger-surface-muted text-ledger-ink-secondary hover:text-ledger-ink'
              }`}
            >
              <Search className="w-3.5 h-3.5 stroke-[1.9]" />
            </button>
          </div>
        </div>

        {searchOpen && (
          <div className="mt-2.5 flex items-center gap-2 rounded-[11px] bg-ledger-surface-muted px-3 h-9 border border-ledger-border">
            <Search className="w-3.5 h-3.5 text-ledger-ink-muted shrink-0" />
            <input
              type="text"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="搜索披萨、咖啡、电影..."
              autoFocus
              className="w-full bg-transparent text-[12px] text-ledger-ink placeholder:text-[#A89E94] focus:outline-none"
            />
            {query && (
              <button
                type="button"
                onClick={() => setQuery('')}
                aria-label="清空搜索"
                className="text-ledger-ink-muted hover:text-ledger-ink"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            )}
          </div>
        )}
      </div>

      <div className="flex items-center gap-1.5 overflow-x-auto no-scrollbar pb-0.5 -mx-1 px-1">
        <button
          type="button"
          onClick={() => onChangeFilter({ ...filter, category: 'all' })}
          className={`h-8 px-3 rounded-[11px] text-[11.5px] font-medium whitespace-nowrap shrink-0 transition-all ${
            filter.category === 'all'
              ? 'bg-ledger-ink text-ledger-surface-strong'
              : 'bg-ledger-surface-strong text-ledger-ink-secondary border border-ledger-border hover:text-ledger-ink'
          }`}
        >
          全部分类
        </button>

        {visibleCategories.map((meta) => {
          const isSelected = filter.category === meta.id;
          return (
            <button
              key={meta.id}
              type="button"
              onClick={() =>
                onChangeFilter({
                  ...filter,
                  category: isSelected ? 'all' : meta.id,
                  type: isSelected ? filter.type : meta.type,
                })
              }
              className={`h-8 px-2.5 rounded-[11px] text-[11.5px] font-medium whitespace-nowrap shrink-0 inline-flex items-center gap-1.5 transition-all ${
                isSelected
                  ? 'bg-ledger-ink text-ledger-surface-strong'
                  : 'bg-ledger-surface-strong text-ledger-ink-secondary border border-ledger-border hover:text-ledger-ink'
              }`}
            >
              <span
                className="w-1.5 h-1.5 rounded-full shrink-0"
                style={{ backgroundColor: isSelected ? '#FFFDF9' : meta.barColor }}
              />
              <span>{meta.label}</span>
            </button>
          );
        })}
      </div>

      {(hasActiveFilters || fixedLabel || annual) && (
        <div className="px-1 flex items-center justify-between text-[11px] text-ledger-ink-muted">
          <span className="tabular-nums">
            {filter.category !== 'all'
              ? `${getCategoryMeta(categories, filter.category).label} · `
              : ''}
            共 {filteredList.length} 笔
          </span>
          <div className="flex gap-3 text-[#C8645E] font-medium">
            {hasActiveFilters && <button type="button" onClick={() => handleResetFilters()}>重置筛选</button>}
            {(fixedLabel || annual) && <button type="button" onClick={() => onChangeFilter({...filter, monthKey: 'current'})}>回到本月</button>}
          </div>
        </div>
      )}

      {groupedByDate.length === 0 ? (
        <div className="warm-card rounded-[22px] px-5 py-10 text-center">
          <div className="text-[13px] text-ledger-ink-muted">这一条件下还没有账单</div>
          <button
            type="button"
            onClick={() => handleResetFilters('current')}
            className="mt-3 h-8 px-3.5 rounded-[10px] bg-ledger-surface-muted text-ledger-ink text-[11.5px] font-medium hover:bg-ledger-border transition-colors"
          >
            查看本月全部
          </button>
        </div>
      ) : (
        <div className="space-y-3.5">
          {groupedByDate.map((group) => (
            <section key={group.dateKey} aria-label={group.label}>
              <div className="px-1 mb-1.5 flex items-baseline justify-between text-[11px] text-ledger-ink-muted tabular-nums">
                <span className="font-medium text-ledger-ink-secondary">{group.label}</span>
                <div className="flex items-center gap-2.5">
                  {group.dayExpense > 0 && <span>支 {formatCurrency(group.dayExpense)}</span>}
                  {group.dayIncome > 0 && (
                    <span className="text-[#4E8A74]">收 {formatCurrency(group.dayIncome)}</span>
                  )}
                </div>
              </div>

              <div className="warm-card rounded-[20px] overflow-hidden divide-y divide-ledger-surface-muted">
                {group.items.map((tx) => {
                  const isIncome = tx.type === 'income';
                  const isPeter = tx.memberId === 'peter';
                  const meta = getCategoryMeta(categories, tx.category);

                  return (
                    <button
                      key={tx.id}
                      type="button"
                      onClick={() => onSelectTransaction(tx)}
                      className="w-full min-h-[60px] px-3.5 py-2.5 flex items-center justify-between gap-3 text-left hover:bg-ledger-shell-solid active:bg-ledger-surface-muted transition-colors focus-visible:outline-none focus-visible:bg-ledger-shell-solid"
                    >
                      <div className="flex items-center gap-3 min-w-0">
                        <div className="relative shrink-0">
                          <div
                            className={`w-9 h-9 rounded-[12px] ${meta.tintBg} flex items-center justify-center`}
                          >
                            <WarmCategoryIcon
                              iconId={meta.iconId}
                              className="w-[21px] h-[21px]"
                            />
                          </div>
                          <span
                            aria-hidden="true"
                            className={`absolute -bottom-1 -right-1 w-[15px] h-[15px] rounded-full text-[8px] font-semibold text-[#FFFDF9] flex items-center justify-center ring-[1.6px] ring-ledger-surface-strong ${
                              isPeter ? 'bg-[#537391]' : 'bg-[#C8645E]'
                            }`}
                          >
                            {Array.from(names[tx.memberId].trim())[0]?.toUpperCase() || '?'}
                          </span>
                        </div>

                        <div className="min-w-0">
                          <div className="text-[13px] font-medium text-ledger-ink truncate">
                            {tx.title}
                          </div>
                          {tx.comment && <div className="truncate text-[12px] text-[#537391]">{names.peter} · {tx.comment}</div>}
                          <div className="mt-0.5 flex items-center gap-1 text-[10.5px] text-ledger-ink-muted truncate">
                            <span>{names[tx.memberId]}</span>
                            <span aria-hidden="true">·</span>
                            <span>{meta.label}</span>
                            {tx.accountName && (
                              <>
                                <span aria-hidden="true">·</span>
                                <span>{tx.accountName}</span>
                              </>
                            )}
                            <span aria-hidden="true">·</span>
                            <span className="tabular-nums">{tx.timeLabel}</span>
                          </div>
                        </div>
                      </div>

                      <div className="text-right shrink-0">
                        <div
                          className={`font-serif-num text-[14px] font-semibold tracking-[-0.01em] ${
                            isIncome ? 'text-[#4E8A74]' : 'text-ledger-ink'
                          }`}
                        >
                          {isIncome ? '+' : '-'}¥{formatCurrency(tx.amount_cents / 100)}
                        </div>
                        <div className="mt-0.5 text-[10px] text-ledger-ink-muted">
                          {tx.linkedReceiptId ? '零花钱小票' : tx.isShared ? '共同' : '个人'}
                        </div>
                      </div>
                    </button>
                  );
                })}
              </div>
            </section>
          ))}
        </div>
      )}
    </div>
  );
};
