import React, { useMemo, useState } from 'react';
import { ChevronLeft, ChevronRight, Search, X } from 'lucide-react';
import {
  availableMonths, periodMatches, currentMonthKey,
  formatCurrency,
  getCategoryMeta,
} from '../ledger/ledger';
import {
  CategoryMeta,
  MemberId,
  RecordsFilterState,
  TransactionItem,
  TransactionType,
} from '../types/ledger';
import { WarmCategoryIcon } from './HandDrawnIcons';

interface RecordsPageProps {
  categories: CategoryMeta[];
  transactions: TransactionItem[];
  filter: RecordsFilterState;
  onChangeFilter: (next: RecordsFilterState) => void;
  onSelectTransaction: (item: TransactionItem) => void;
}

export const RecordsPage: React.FC<RecordsPageProps> = ({
  categories,
  transactions,
  filter,
  onChangeFilter,
  onSelectTransaction,
}) => {
  const [searchOpen, setSearchOpen] = useState(false);
  const [query, setQuery] = useState('');

  const monthIdx = Math.max(
    0,
    availableMonths().findIndex((m) => m.key === (filter.monthKey.length===7?filter.monthKey:currentMonthKey()))
  );
  const currentMonth = availableMonths()[monthIdx] ?? availableMonths()[availableMonths().length - 1];
  const canPrevMonth = monthIdx > 0;
  const canNextMonth = monthIdx < availableMonths().length - 1;

  const filteredList = useMemo(() => {
    const q = query.trim().toLowerCase();
    return transactions.filter((tx) => {
      if (!periodMatches(tx,filter.monthKey)) return false;
      if (filter.member !== 'all' && tx.memberId !== filter.member) return false;
      if (filter.type !== 'all' && tx.type !== filter.type) return false;
      if (filter.category !== 'all' && tx.category !== filter.category) return false;
      if (q) {
        const meta = getCategoryMeta(categories, tx.category);
        if (
          !tx.title.toLowerCase().includes(q) &&
          !tx.note.toLowerCase().includes(q) &&
          !meta.label.toLowerCase().includes(q)
        ) {
          return false;
        }
      }
      return true;
    });
  }, [categories, transactions, filter, query]);

  const { totalExpense, totalIncome, groupedByDate } = useMemo(() => {
    let exp = 0;
    let inc = 0;
    const map = new Map<
      string,
      {
        dateKey: string;
        label: string;
        dayExpense: number;
        dayIncome: number;
        items: TransactionItem[];
      }
    >();

    for (const tx of filteredList) {
      if (tx.type === 'expense') exp += tx.amount;
      else if (tx.type === 'income') inc += tx.amount;

      let group = map.get(tx.dateKey);
      if (!group) {
        group = {
          dateKey: tx.dateKey,
          label: tx.dateGroupLabel,
          dayExpense: 0,
          dayIncome: 0,
          items: [],
        };
        map.set(tx.dateKey, group);
      }
      if (tx.type === 'expense') group.dayExpense += tx.amount;
      else if (tx.type === 'income') group.dayIncome += tx.amount;
      group.items.push(tx);
    }

    return {
      totalExpense: exp,
      totalIncome: inc,
      groupedByDate: Array.from(map.values()),
    };
  }, [filteredList]);

  const visibleCategories = useMemo(() => {
    if (filter.type === 'all') return categories;
    return categories.filter((cat) => cat.type === filter.type);
  }, [categories, filter.type]);

  const hasActiveFilters =
    filter.member !== 'all' ||
    filter.type !== 'all' ||
    filter.category !== 'all' ||
    query.trim().length > 0;

  const handleResetFilters = () => {
    setQuery('');
    onChangeFilter({
      ...filter,
      member: 'all',
      type: 'all',
      category: 'all',
    });
  };

  return (
    <div className="px-4 pt-1.5 pb-6 space-y-3.5">
      {/* 1. Month Switcher + Live Combined Totals */}
      <div className="warm-card rounded-[20px] px-3.5 py-3">
        <div className="flex items-center justify-between gap-2">
          <div className="inline-flex items-center gap-1">
            <button
              type="button"
              disabled={!canPrevMonth}
              onClick={() =>
                canPrevMonth &&
                onChangeFilter({
                  ...filter,
                  monthKey: availableMonths()[monthIdx - 1].key,
                })
              }
              aria-label="上一个月"
              className="w-7 h-7 rounded-full flex items-center justify-center text-[#6E645C] hover:bg-[#F3EEE6] disabled:opacity-30 transition-colors"
            >
              <ChevronLeft className="w-4 h-4 stroke-[1.9]" />
            </button>

            <span className="text-[13.5px] font-semibold text-[#332B25] tabular-nums px-1">
              {({today:'今日',week:'本周',year:'本年'} as Record<string,string>)[filter.monthKey]||(filter.monthKey.length===4?filter.monthKey+'年':currentMonth.label)}
            </span>

            <button
              type="button"
              disabled={!canNextMonth}
              onClick={() =>
                canNextMonth &&
                onChangeFilter({
                  ...filter,
                  monthKey: availableMonths()[monthIdx + 1].key,
                })
              }
              aria-label="下一个月"
              className="w-7 h-7 rounded-full flex items-center justify-center text-[#6E645C] hover:bg-[#F3EEE6] disabled:opacity-30 transition-colors"
            >
              <ChevronRight className="w-4 h-4 stroke-[1.9]" />
            </button>
          </div>

          <div className="flex items-baseline gap-3 text-[11px] tabular-nums">
            <span className="text-[#968B81]">
              支{' '}
              <span className="font-serif-num text-[13px] font-semibold text-[#332B25]">
                {formatCurrency(totalExpense)}
              </span>
            </span>
            <span className="text-[#968B81]">
              收{' '}
              <span className="font-serif-num text-[13px] font-semibold text-[#4E8A74]">
                {formatCurrency(totalIncome)}
              </span>
            </span>
          </div>
        </div>

        {/* Row 2: Member Filter + Type Filter + Search Toggle */}
        <div className="mt-3 pt-2.5 border-t border-[#F1EAE0] flex items-center justify-between gap-2">
          <div
            className="inline-flex items-center p-0.5 rounded-[10px] bg-[#F3EEE6]"
            role="tablist"
            aria-label="按成员筛选"
          >
            {(
              [
                { id: 'all', label: '两人' },
                { id: 'lan', label: 'Lan' },
                { id: 'peter', label: 'Peter' },
              ] as { id: 'all' | MemberId; label: string }[]
            ).map((opt) => (
              <button
                key={opt.id}
                type="button"
                role="tab"
                aria-selected={filter.member === opt.id}
                onClick={() => onChangeFilter({ ...filter, member: opt.id })}
                className={`px-2.5 py-1 text-[11px] font-medium rounded-[8px] transition-all whitespace-nowrap ${
                  filter.member === opt.id
                    ? 'bg-[#FFFDF9] text-[#332B25] shadow-[0_1px_2px_rgba(61,51,42,0.08)]'
                    : 'text-[#8C8279] hover:text-[#332B25]'
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>

          <div className="flex items-center gap-1.5">
            <div
              className="inline-flex items-center p-0.5 rounded-[10px] bg-[#F3EEE6]"
              role="tablist"
              aria-label="按收支筛选"
            >
              {(
                [
                  { id: 'all', label: '全部' },
                  { id: 'expense', label: '支出' },
                  { id: 'income', label: '收入' },
                ] as { id: 'all' | TransactionType; label: string }[]
              ).map((opt) => (
                <button
                  key={opt.id}
                  type="button"
                  role="tab"
                  aria-selected={filter.type === opt.id}
                  onClick={() => {
                    const activeCatMeta =
                      filter.category !== 'all'
                        ? getCategoryMeta(categories, filter.category)
                        : null;
                    onChangeFilter({
                      ...filter,
                      type: opt.id,
                      category:
                        activeCatMeta && opt.id !== 'all' && activeCatMeta.type !== opt.id
                          ? 'all'
                          : filter.category,
                    });
                  }}
                  className={`px-2 py-1 text-[11px] font-medium rounded-[8px] transition-all whitespace-nowrap ${
                    filter.type === opt.id
                      ? 'bg-[#FFFDF9] text-[#332B25] shadow-[0_1px_2px_rgba(61,51,42,0.08)]'
                      : 'text-[#8C8279] hover:text-[#332B25]'
                  }`}
                >
                  {opt.label}
                </button>
              ))}
            </div>

            <button
              type="button"
              onClick={() => {
                setSearchOpen((prev) => !prev);
                if (searchOpen) setQuery('');
              }}
              aria-label="搜索账单"
              className={`w-7 h-7 rounded-[9px] flex items-center justify-center transition-colors ${
                searchOpen || query
                  ? 'bg-[#3A312B] text-[#FFFDF9]'
                  : 'bg-[#F3EEE6] text-[#7D7268] hover:text-[#332B25]'
              }`}
            >
              <Search className="w-3.5 h-3.5 stroke-[1.9]" />
            </button>
          </div>
        </div>

        {searchOpen && (
          <div className="mt-2.5 flex items-center gap-2 rounded-[11px] bg-[#F5EFE6] px-3 h-9 border border-[#EAE0D2]">
            <Search className="w-3.5 h-3.5 text-[#968B81] shrink-0" />
            <input
              type="text"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="搜索披萨、咖啡、电影..."
              autoFocus
              className="w-full bg-transparent text-[12px] text-[#332B25] placeholder:text-[#A89E94] focus:outline-none"
            />
            {query && (
              <button
                type="button"
                onClick={() => setQuery('')}
                aria-label="清空搜索"
                className="text-[#968B81] hover:text-[#332B25]"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            )}
          </div>
        )}
      </div>

      {/* 2. Dynamic Horizontal Category Filter Strip */}
      <div className="flex items-center gap-1.5 overflow-x-auto no-scrollbar pb-0.5 -mx-1 px-1">
        <button
          type="button"
          onClick={() => onChangeFilter({ ...filter, category: 'all' })}
          className={`h-8 px-3 rounded-[11px] text-[11.5px] font-medium whitespace-nowrap shrink-0 transition-all ${
            filter.category === 'all'
              ? 'bg-[#3A312B] text-[#FFFDF9]'
              : 'bg-[#FFFDF9] text-[#7D7268] border border-[#EAE0D2] hover:text-[#332B25]'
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
                  ? 'bg-[#3A312B] text-[#FFFDF9]'
                  : 'bg-[#FFFDF9] text-[#6E645C] border border-[#EAE0D2] hover:text-[#332B25]'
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

      {hasActiveFilters && (
        <div className="px-1 flex items-center justify-between text-[11px] text-[#8E8379]">
          <span className="tabular-nums">
            {filter.category !== 'all'
              ? `${getCategoryMeta(categories, filter.category).label} · `
              : ''}
            共 {filteredList.length} 笔
          </span>
          <button
            type="button"
            onClick={handleResetFilters}
            className="inline-flex items-center gap-0.5 text-[#C8645E] font-medium hover:underline"
          >
            <span>重置筛选</span>
          </button>
        </div>
      )}

      {/* 3. Date-Grouped Transactions */}
      {groupedByDate.length === 0 ? (
        <div className="warm-card rounded-[22px] px-5 py-10 text-center">
          <div className="text-[13px] text-[#8E8379]">这一条件下还没有账单</div>
          <button
            type="button"
            onClick={handleResetFilters}
            className="mt-3 h-8 px-3.5 rounded-[10px] bg-[#F3EEE6] text-[#332B25] text-[11.5px] font-medium hover:bg-[#EAE1D4] transition-colors"
          >
            查看本月全部
          </button>
        </div>
      ) : (
        <div className="space-y-3.5">
          {groupedByDate.map((group) => (
            <section key={group.dateKey} aria-label={group.label}>
              <div className="px-1 mb-1.5 flex items-baseline justify-between text-[11px] text-[#968B81] tabular-nums">
                <span className="font-medium text-[#756A60]">{group.label}</span>
                <div className="flex items-center gap-2.5">
                  {group.dayExpense > 0 && <span>支 {formatCurrency(group.dayExpense)}</span>}
                  {group.dayIncome > 0 && (
                    <span className="text-[#4E8A74]">收 {formatCurrency(group.dayIncome)}</span>
                  )}
                </div>
              </div>

              <div className="warm-card rounded-[20px] overflow-hidden divide-y divide-[#F2ECE2]">
                {group.items.map((tx) => {
                  const isIncome = tx.type === 'income';
                  const isPeter = tx.memberId === 'peter';
                  const meta = getCategoryMeta(categories, tx.category);

                  return (
                    <button
                      key={tx.id}
                      type="button"
                      onClick={() => onSelectTransaction(tx)}
                      className="w-full min-h-[60px] px-3.5 py-2.5 flex items-center justify-between gap-3 text-left hover:bg-[#FAF6F0] active:bg-[#F3ECE2] transition-colors focus-visible:outline-none focus-visible:bg-[#FAF6F0]"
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
                            className={`absolute -bottom-1 -right-1 w-[15px] h-[15px] rounded-full text-[8px] font-semibold text-[#FFFDF9] flex items-center justify-center ring-[1.6px] ring-[#FFFDF9] ${
                              isPeter ? 'bg-[#537391]' : 'bg-[#C8645E]'
                            }`}
                          >
                            {isPeter ? 'P' : 'L'}
                          </span>
                        </div>

                        <div className="min-w-0">
                          <div className="text-[13px] font-medium text-[#332B25] truncate">
                            {tx.title}
                          </div>
                          <div className="mt-0.5 flex items-center gap-1 text-[10.5px] text-[#968B81] truncate">
                            <span>{tx.memberName}</span>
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
                            isIncome ? 'text-[#4E8A74]' : 'text-[#332B25]'
                          }`}
                        >
                          {isIncome ? '+' : '-'}¥{formatCurrency(tx.amount)}
                        </div>
                        <div className="mt-0.5 text-[10px] text-[#A2978C]">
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
