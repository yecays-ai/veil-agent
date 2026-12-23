import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Calendar, ChevronLeft, ChevronRight, X } from 'lucide-react';
import {
  currentMonthKey,
  formatCurrency,
  getCategoryMeta, categoryTotals,
} from '../ledger/ledger';
import {
  CategoryMeta,
  TransactionCategory,
  TransactionItem,
} from '../types/ledger';
import { WarmCategoryIcon } from './HandDrawnIcons';

interface ReportsPageProps {
  categories: CategoryMeta[];
  transactions: TransactionItem[];
  onDrillDownCategory: (
    monthKey: string,
    category: TransactionCategory,
    type: 'expense' | 'income'
  ) => void;
  onSelectTransaction: (item: TransactionItem) => void;
}

interface BarBucket {
  key: string;
  shortLabel: string;
  fullLabel: string;
  lan: number;
  peter: number;
}

type ReportPeriodMode = 'month' | 'year';

const PICKER_YEARS=Array.from({length:20},(_,i)=>new Date().getFullYear()-15+i);
const PICKER_MONTHS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12];
const WHEEL_ITEM_HEIGHT = 44;

interface WheelColumnProps {
  items: { value: number; label: string }[];
  selectedValue: number;
  onChange: (value: number) => void;
  ariaLabel: string;
}

const WheelColumn: React.FC<WheelColumnProps> = ({
  items,
  selectedValue,
  onChange,
  ariaLabel,
}) => {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const settleTimerRef = useRef<number | null>(null);
  const selectedIndex = Math.max(
    0,
    items.findIndex((item) => item.value === selectedValue)
  );

  // Sync scroll position on mount or when mode switches
  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const targetTop = selectedIndex * WHEEL_ITEM_HEIGHT;
    if (Math.abs(el.scrollTop - targetTop) > 2) {
      el.scrollTop = targetTop;
    }
  }, [selectedIndex]);

  useEffect(() => {
    return () => {
      if (settleTimerRef.current) window.clearTimeout(settleTimerRef.current);
    };
  }, []);

  const handleScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const idx = Math.min(
      items.length - 1,
      Math.max(0, Math.round(el.scrollTop / WHEEL_ITEM_HEIGHT))
    );
    const nextItem = items[idx];
    if (nextItem && nextItem.value !== selectedValue) {
      onChange(nextItem.value);
    }
    if (settleTimerRef.current) window.clearTimeout(settleTimerRef.current);
    settleTimerRef.current = window.setTimeout(() => {
      if (!scrollRef.current) return;
      const snappedIdx = Math.min(
        items.length - 1,
        Math.max(0, Math.round(scrollRef.current.scrollTop / WHEEL_ITEM_HEIGHT))
      );
      scrollRef.current.scrollTo({
        top: snappedIdx * WHEEL_ITEM_HEIGHT,
        behavior: 'smooth',
      });
    }, 90);
  };

  const handleClickItem = (idx: number, value: number) => {
    onChange(value);
    scrollRef.current?.scrollTo({
      top: idx * WHEEL_ITEM_HEIGHT,
      behavior: 'smooth',
    });
  };

  return (
    <div
      ref={scrollRef}
      onScroll={handleScroll}
      aria-label={ariaLabel}
      className="relative z-10 h-[220px] flex-1 overflow-y-auto snap-y snap-mandatory no-scrollbar overscroll-contain"
    >
      {/* Top & bottom spacers so first/last item can rest inside the centered band */}
      <div style={{ height: `${WHEEL_ITEM_HEIGHT * 2}px` }} />
      {items.map((item, idx) => {
        const dist = Math.abs(idx - selectedIndex);
        const textStyle =
          dist === 0
            ? 'text-[20px] font-semibold text-[#332B25] opacity-100'
            : dist === 1
            ? 'text-[16px] font-medium text-[#7D7268] opacity-75'
            : dist === 2
            ? 'text-[13.5px] font-normal text-[#A89E94] opacity-55'
            : 'text-[12px] font-normal text-[#C6BEB5] opacity-35';

        return (
          <button
            key={item.value}
            type="button"
            onClick={() => handleClickItem(idx, item.value)}
            style={{ height: `${WHEEL_ITEM_HEIGHT}px` }}
            className={`w-full snap-center flex items-center justify-center tabular-nums transition-all duration-150 select-none ${textStyle}`}
          >
            {item.label}
          </button>
        );
      })}
      <div style={{ height: `${WHEEL_ITEM_HEIGHT * 2}px` }} />
    </div>
  );
};

export const ReportsPage: React.FC<ReportsPageProps> = ({
  categories,
  transactions,
  onDrillDownCategory,
  onSelectTransaction,
}) => {
  const [periodMode, setPeriodMode] = useState<ReportPeriodMode>('month');
  const [selectedYear, setSelectedYear] = useState<number>(Number(currentMonthKey().slice(0,4)));
  const [selectedMonth, setSelectedMonth] = useState<number>(Number(currentMonthKey().slice(5)));
  const [reportType, setReportType] = useState<'expense' | 'income'>('expense');
  const [selectedSliceIndex, setSelectedSliceIndex] = useState<number>(0);
  const [selectedBarIndex, setSelectedBarIndex] = useState<number>(-1);

  // Time Picker Sheet state
  const [isTimeSheetOpen, setIsTimeSheetOpen] = useState<boolean>(false);
  const [draftMode, setDraftMode] = useState<ReportPeriodMode>('month');
  const [draftYear, setDraftYear] = useState<number>(Number(currentMonthKey().slice(0,4)));
  const [draftMonth, setDraftMonth] = useState<number>(Number(currentMonthKey().slice(5)));

  const pad2 = (n: number) => String(n).padStart(2, '0');
  const activeMonthKey = `${selectedYear}-${pad2(selectedMonth)}`;
  const periodLabel =
    periodMode === 'month' ? `${selectedYear}年${selectedMonth}月` : `${selectedYear}年`;

  const minYear = PICKER_YEARS[0];
  const maxYear = PICKER_YEARS[PICKER_YEARS.length - 1];

  const canPrev =
    periodMode === 'year'
      ? selectedYear > minYear
      : selectedYear > minYear || selectedMonth > 1;
  const canNext =
    periodMode === 'year'
      ? selectedYear < maxYear
      : selectedYear < maxYear || selectedMonth < 12;

  const handleStepPeriod = (delta: -1 | 1) => {
    if (delta === -1 && !canPrev) return;
    if (delta === 1 && !canNext) return;

    if (periodMode === 'year') {
      setSelectedYear((y) => y + delta);
    } else {
      let nextM = selectedMonth + delta;
      let nextY = selectedYear;
      if (nextM < 1) {
        nextM = 12;
        nextY -= 1;
      } else if (nextM > 12) {
        nextM = 1;
        nextY += 1;
      }
      setSelectedYear(nextY);
      setSelectedMonth(nextM);
    }
    setSelectedSliceIndex(0);
    setSelectedBarIndex(-1);
  };

  const openTimePicker = () => {
    setDraftMode(periodMode);
    setDraftYear(selectedYear);
    setDraftMonth(selectedMonth);
    setIsTimeSheetOpen(true);
  };

  const confirmTimePicker = () => {
    setPeriodMode(draftMode);
    setSelectedYear(draftYear);
    setSelectedMonth(draftMonth);
    setSelectedSliceIndex(0);
    setSelectedBarIndex(-1);
    setIsTimeSheetOpen(false);
  };

  const {
    totalAmount,
    txCount,
    lanTotal,
    peterTotal,
    sharedTotal,
    slices,
    barBuckets,
    topItems,
    latestDrillMonthKey,
  } = useMemo(() => {
    const list = transactions.filter((tx) => {
      if (tx.type !== reportType) return false;
      if (periodMode === 'month') {
        return tx.monthKey === activeMonthKey;
      }
      return tx.monthKey.startsWith(`${selectedYear}-`);
    });

    let total = 0;
    let lan = 0;
    let peter = 0;
    let shared = 0;

    const bucketMap = new Map<string, BarBucket>();

    for (const tx of list) {
      total += tx.amount;
      if (tx.memberId === 'lan') lan += tx.amount;
      else peter += tx.amount;
      if (tx.isShared) shared += tx.amount;

      if (periodMode === 'month') {
        const b = bucketMap.get(tx.dateKey) ?? {
          key: tx.dateKey,
          shortLabel: `${Number(tx.dateKey.slice(8))}日`,
          fullLabel: tx.dateGroupLabel,
          lan: 0,
          peter: 0,
        };
        if (tx.memberId === 'lan') b.lan += tx.amount;
        else b.peter += tx.amount;
        bucketMap.set(tx.dateKey, b);
      } else {
        const mNum = Number(tx.monthKey.slice(5, 7));
        const b = bucketMap.get(tx.monthKey) ?? {
          key: tx.monthKey,
          shortLabel: `${mNum}月`,
          fullLabel: `${selectedYear}年${mNum}月`,
          lan: 0,
          peter: 0,
        };
        if (tx.memberId === 'lan') b.lan += tx.amount;
        else b.peter += tx.amount;
        bucketMap.set(tx.monthKey, b);
      }
    }

    const sortedSlices=categoryTotals(categories,list);

    const sortedBuckets = Array.from(bucketMap.values()).sort((a, b) =>
      a.key.localeCompare(b.key)
    );

    const top3 = [...list].sort((a, b) => b.amount - a.amount).slice(0, 3);

    const drillKey=periodMode==="year"?String(selectedYear):activeMonthKey;
    return {
      totalAmount: total,
      txCount: list.length,
      lanTotal: lan,
      peterTotal: peter,
      sharedTotal: shared,
      slices: sortedSlices,
      barBuckets: sortedBuckets,
      topItems: top3,
      latestDrillMonthKey: drillKey,
    };
  }, [categories, transactions, periodMode, activeMonthKey, selectedYear, reportType]);

  const safeSliceIdx = slices.length > 0 ? Math.min(selectedSliceIndex, slices.length - 1) : 0;
  const activeSlice = slices[safeSliceIdx] ?? null;

  const activeBarIdx =
    barBuckets.length === 0
      ? -1
      : selectedBarIndex >= 0 && selectedBarIndex < barBuckets.length
      ? selectedBarIndex
      : barBuckets.length - 1;
  const activeBar = activeBarIdx >= 0 ? barBuckets[activeBarIdx] : null;

  const lanPct = totalAmount > 0 ? Math.round((lanTotal / totalAmount) * 100) : 0;
  const peterPct = totalAmount > 0 ? 100 - lanPct : 0;
  const sharedPct = totalAmount > 0 ? Math.round((sharedTotal / totalAmount) * 100) : 0;

  const radius = 54;
  const circumference = 2 * Math.PI * radius;
  let cumulativeFraction = 0;

  const maxBarTotal = Math.max(...barBuckets.map((d) => d.lan + d.peter), 1);

  const yearWheelItems = useMemo(
    () => PICKER_YEARS.map((y) => ({ value: y, label: `${y}年` })),
    []
  );
  const monthWheelItems = useMemo(
    () => PICKER_MONTHS.map((m) => ({ value: m, label: `${m}月` })),
    []
  );

  return (
    <div className="px-4 pt-1.5 pb-6 space-y-3.5">
      {/* Top Bar: < [Calendar] 月份 / 年份 >  +  支出|收入 */}
      <div className="flex items-center justify-between gap-2">
        <div className="inline-flex items-center gap-0.5">
          <button
            type="button"
            disabled={!canPrev}
            onClick={() => handleStepPeriod(-1)}
            aria-label={periodMode === 'year' ? '上一年' : '上一个月'}
            className="w-7 h-7 rounded-full flex items-center justify-center text-[#6E645C] hover:bg-[#EFE8DD] disabled:opacity-30 transition-colors"
          >
            <ChevronLeft className="w-4 h-4 stroke-[1.9]" />
          </button>

          <button
            type="button"
            onClick={openTimePicker}
            aria-label="选择报表时间"
            className="h-8 px-2.5 rounded-[10px] inline-flex items-center gap-1.5 text-[14px] font-semibold text-[#332B25] tabular-nums hover:bg-[#EFE8DD]/80 active:scale-[0.98] transition-all"
          >
            <Calendar className="w-[15px] h-[15px] text-[#7D7268] stroke-[1.8]" />
            <span>{periodLabel}</span>
          </button>

          <button
            type="button"
            disabled={!canNext}
            onClick={() => handleStepPeriod(1)}
            aria-label={periodMode === 'year' ? '下一年' : '下一个月'}
            className="w-7 h-7 rounded-full flex items-center justify-center text-[#6E645C] hover:bg-[#EFE8DD] disabled:opacity-30 transition-colors"
          >
            <ChevronRight className="w-4 h-4 stroke-[1.9]" />
          </button>
        </div>

        <div className="inline-flex items-center p-0.5 rounded-[10px] bg-[#EFE8DD]">
          {(
            [
              { id: 'expense', label: '支出' },
              { id: 'income', label: '收入' },
            ] as const
          ).map((opt) => (
            <button
              key={opt.id}
              type="button"
              onClick={() => {
                setReportType(opt.id);
                setSelectedSliceIndex(0);
                setSelectedBarIndex(-1);
              }}
              className={`px-3 py-1 text-[11.5px] font-medium rounded-[8px] transition-all whitespace-nowrap ${
                reportType === opt.id
                  ? 'bg-[#FFFDF9] text-[#332B25] shadow-[0_1px_2px_rgba(61,51,42,0.08)]'
                  : 'text-[#8C8279] hover:text-[#332B25]'
              }`}
            >
              {opt.label}
            </button>
          ))}
        </div>
      </div>

      {/* Card 1: Period Total + Dual Person Proportion Bar */}
      <section aria-label="双人收支占比" className="warm-card rounded-[22px] px-4 py-4">
        <div className="flex items-baseline justify-between gap-2">
          <div>
            <div className="text-[11px] text-[#968B81]">
              {periodMode === 'year' ? `${selectedYear}年` : '本月'}
              {reportType === 'expense' ? '两人总支出' : '两人总收入'}
            </div>
            <div className="mt-0.5 flex items-baseline gap-1">
              <span className="text-[15px] font-medium text-[#7D7268]">¥</span>
              <span
                className={`font-serif-num text-[28px] leading-tight font-semibold tracking-[-0.02em] ${
                  reportType === 'income' ? 'text-[#4E8A74]' : 'text-[#332B25]'
                }`}
              >
                {formatCurrency(totalAmount)}
              </span>
            </div>
          </div>

          <div className="text-right text-[11px] text-[#968B81] tabular-nums space-y-0.5">
            <div>共 {txCount} 笔</div>
            {reportType === 'expense' && txCount > 0 && <div>共同占比 {sharedPct}%</div>}
          </div>
        </div>

        <div className="mt-4 pt-3.5 border-t border-[#F1EAE0]">
          <div className="h-[7px] w-full rounded-full bg-[#F2ECE3] overflow-hidden flex gap-[2px]">
            {lanPct > 0 && (
              <div
                className="h-full bg-[#C8645E] rounded-l-full transition-all duration-300"
                style={{ width: `${lanPct}%` }}
              />
            )}
            {peterPct > 0 && (
              <div
                className="h-full bg-[#537391] rounded-r-full transition-all duration-300"
                style={{ width: `${peterPct}%` }}
              />
            )}
          </div>

          <div className="mt-2 flex items-center justify-between text-[11.5px] tabular-nums">
            <div className="flex items-center gap-1.5">
              <span className="w-2 h-2 rounded-full bg-[#C8645E]" />
              <span className="text-[#332B25] font-medium">Lan</span>
              <span className="text-[#968B81]">{lanPct}%</span>
              <span className="text-[#6E645C]">¥{formatCurrency(lanTotal)}</span>
            </div>

            <div className="flex items-center gap-1.5">
              <span className="text-[#6E645C]">¥{formatCurrency(peterTotal)}</span>
              <span className="text-[#968B81]">{peterPct}%</span>
              <span className="text-[#332B25] font-medium">Peter</span>
              <span className="w-2 h-2 rounded-full bg-[#537391]" />
            </div>
          </div>
        </div>
      </section>

      {/* Empty State for Selected Period */}
      {txCount === 0 && (
        <section className="warm-card rounded-[22px] px-5 py-10 text-center">
          <div className="text-[13.5px] font-medium text-[#5C5249]">
            {periodLabel} 还没有{reportType === 'expense' ? '支出' : '收入'}记录
          </div>
          <div className="mt-1 text-[11.5px] text-[#9A8F85]">
            点上方日期可以切换到其它年份或月份看看
          </div>
          <button
            type="button"
            onClick={() => {
              setPeriodMode('month');
              setSelectedYear(Number(currentMonthKey().slice(0,4)));
              setSelectedMonth(Number(currentMonthKey().slice(5)));
              setSelectedSliceIndex(0);
              setSelectedBarIndex(-1);
            }}
            className="mt-4 h-8 px-4 rounded-full bg-[#EFE8DD] text-[12px] font-medium text-[#5C5249] hover:bg-[#E5DBCE] transition-colors"
          >
            回到本月
          </button>
        </section>
      )}

      {/* Card 2: Interactive Donut Chart + Category Split */}
      {slices.length > 0 && (
        <section aria-label="分类占比环图" className="warm-card rounded-[22px] px-4 py-4">
          <div className="flex items-center justify-between mb-3">
            <h2 className="text-[13.5px] font-semibold text-[#332B25]">
              {reportType === 'expense' ? '支出分类统计' : '收入分类统计'}
            </h2>
            {activeSlice && (
              <button
                type="button"
                onClick={() =>
                  onDrillDownCategory(latestDrillMonthKey, activeSlice.category, reportType)
                }
                className="text-[11px] font-medium text-[#7D7268] hover:text-[#332B25] inline-flex items-center gap-0.5"
              >
                <span>看{activeSlice.label}明细</span>
                <ChevronRight className="w-3 h-3 stroke-[2]" />
              </button>
            )}
          </div>

          <div className="flex items-center justify-center py-1">
            <div className="relative w-[148px] h-[148px]">
              <svg viewBox="0 0 140 140" className="w-full h-full -rotate-90">
                <circle
                  cx="70"
                  cy="70"
                  r={radius}
                  fill="none"
                  stroke="#F2ECE3"
                  strokeWidth="14"
                />
                {slices.map((slice, idx) => {
                  const frac = slice.percent / 100;
                  const segLength = Math.max(
                    0,
                    frac * circumference - (slices.length > 1 ? 3 : 0)
                  );
                  const dashOffset = -cumulativeFraction * circumference;
                  cumulativeFraction += frac;
                  const isActive = idx === safeSliceIdx;

                  return (
                    <circle
                      key={slice.category}
                      cx="70"
                      cy="70"
                      r={radius}
                      fill="none"
                      stroke={slice.color}
                      strokeWidth={isActive ? '17' : '13'}
                      strokeDasharray={`${segLength} ${circumference}`}
                      strokeDashoffset={dashOffset}
                      strokeLinecap="butt"
                      onClick={() => setSelectedSliceIndex(idx)}
                      className="cursor-pointer transition-all duration-200"
                      opacity={isActive ? 1 : 0.62}
                    />
                  );
                })}
              </svg>

              {activeSlice && (
                <div className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center text-center px-3">
                  <span className="text-[11px] text-[#8E8379] truncate max-w-[92px]">
                    {activeSlice.label}
                  </span>
                  <span className="mt-0.5 font-serif-num text-[17px] font-semibold text-[#332B25]">
                    {activeSlice.percent.toFixed(1)}%
                  </span>
                  <span className="text-[10.5px] text-[#968B81] tabular-nums">
                    ¥{formatCurrency(activeSlice.amount)}
                  </span>
                </div>
              )}
            </div>
          </div>

          <div className="mt-3 divide-y divide-[#F4EFE7]">
            {slices.map((slice, idx) => {
              const isActive = idx === safeSliceIdx;
              return (
                <button
                  key={slice.category}
                  type="button"
                  onClick={() => setSelectedSliceIndex(idx)}
                  className={`w-full py-2.5 px-2 -mx-2 rounded-[13px] flex items-center justify-between gap-2 text-left transition-colors ${
                    isActive ? 'bg-[#FAF5EE]' : 'hover:bg-[#FAF6F0]'
                  }`}
                >
                  <div className="flex items-center gap-2.5 min-w-0">
                    <span
                      className="w-2.5 h-2.5 rounded-full shrink-0"
                      style={{ backgroundColor: slice.color }}
                    />
                    <div className="min-w-0">
                      <div className="text-[12.5px] font-medium text-[#332B25] truncate">
                        {slice.label}
                        <span className="ml-1.5 text-[10.5px] font-normal text-[#968B81] tabular-nums">
                          {slice.count}笔
                        </span>
                      </div>
                      <div className="text-[10.5px] text-[#988E84] tabular-nums">
                        Lan ¥{formatCurrency(slice.lanAmount)} · Peter ¥
                        {formatCurrency(slice.peterAmount)}
                      </div>
                    </div>
                  </div>

                  <div className="text-right shrink-0 tabular-nums">
                    <div className="font-serif-num text-[13.5px] font-semibold text-[#332B25]">
                      ¥{formatCurrency(slice.amount)}
                    </div>
                    <div className="text-[10.5px] text-[#968B81]">
                      {slice.percent.toFixed(1)}%
                    </div>
                  </div>
                </button>
              );
            })}
          </div>
        </section>
      )}

      {/* Card 3: Daily (Month Mode) or Monthly (Year Mode) Stacked Bar Chart */}
      {barBuckets.length > 0 && activeBar && (
        <section
          aria-label={periodMode === 'year' ? '年度各月柱状图' : '当月每日柱状图'}
          className="warm-card rounded-[22px] px-4 py-4"
        >
          <div className="flex items-end justify-between gap-2 pb-3 border-b border-[#F1EAE0]">
            <div>
              <div className="text-[11px] text-[#968B81]">{activeBar.fullLabel}</div>
              <div className="mt-0.5 font-serif-num text-[19px] font-semibold text-[#332B25]">
                ¥{formatCurrency(activeBar.lan + activeBar.peter)}
              </div>
            </div>

            <div className="flex items-center gap-3 text-[11px] tabular-nums text-[#6E645C] pb-0.5">
              <span className="inline-flex items-center gap-1">
                <span className="w-1.5 h-1.5 rounded-full bg-[#C8645E]" />
                Lan ¥{formatCurrency(activeBar.lan)}
              </span>
              <span className="inline-flex items-center gap-1">
                <span className="w-1.5 h-1.5 rounded-full bg-[#537391]" />
                Peter ¥{formatCurrency(activeBar.peter)}
              </span>
            </div>
          </div>

          <div className="mt-3.5 flex items-end gap-1.5 overflow-x-auto no-scrollbar h-[112px] pt-2">
            {barBuckets.map((b, idx) => {
              const total = b.lan + b.peter;
              const isSelected = idx === activeBarIdx;
              const h = Math.max(12, Math.round((total / maxBarTotal) * 80));
              const lanH = b.lan > 0 ? Math.max(5, Math.round((b.lan / total) * h)) : 0;
              const peterH = b.peter > 0 ? Math.max(5, h - lanH) : 0;

              return (
                <button
                  key={b.key}
                  type="button"
                  onClick={() => setSelectedBarIndex(idx)}
                  aria-label={`${b.fullLabel} ${formatCurrency(total)}元`}
                  className={`flex-1 min-w-[34px] h-full flex flex-col items-center justify-end pt-1 pb-0.5 rounded-[10px] transition-colors ${
                    isSelected ? 'bg-[#F5EFE6]' : 'hover:bg-[#FAF6F0]'
                  }`}
                >
                  <div
                    className={`flex flex-col items-center justify-end gap-[2px] transition-opacity ${
                      isSelected ? 'opacity-100' : 'opacity-52'
                    }`}
                  >
                    {lanH > 0 && (
                      <div
                        className={`w-[12px] bg-[#C8645E] ${
                          peterH > 0 ? 'rounded-t-[4px] rounded-b-[1.5px]' : 'rounded-[4px]'
                        }`}
                        style={{ height: `${lanH}px` }}
                      />
                    )}
                    {peterH > 0 && (
                      <div
                        className={`w-[12px] bg-[#537391] ${
                          lanH > 0 ? 'rounded-b-[4px] rounded-t-[1.5px]' : 'rounded-[4px]'
                        }`}
                        style={{ height: `${peterH}px` }}
                      />
                    )}
                  </div>
                  <span
                    className={`mt-1.5 text-[10px] tabular-nums whitespace-nowrap ${
                      isSelected ? 'text-[#332B25] font-semibold' : 'text-[#988E84]'
                    }`}
                  >
                    {b.shortLabel}
                  </span>
                </button>
              );
            })}
          </div>
        </section>
      )}

      {/* Card 4: Top 3 Largest Records */}
      {topItems.length > 0 && (
        <section aria-label="大额排行" className="warm-card rounded-[22px] px-4 pt-3.5 pb-2">
          <div className="pb-2 border-b border-[#F1EAE0] text-[13.5px] font-semibold text-[#332B25]">
            {periodMode === 'year' ? `${selectedYear}年` : ''}
            {reportType === 'expense' ? '大额支出排行' : '主要收入来源'}
          </div>
          <div className="divide-y divide-[#F4EFE7]">
            {topItems.map((tx, idx) => {
              const meta = getCategoryMeta(categories, tx.category);
              const isPeter = tx.memberId === 'peter';
              return (
                <button
                  key={tx.id}
                  type="button"
                  onClick={() => onSelectTransaction(tx)}
                  className="w-full py-2.5 px-2 -mx-2 rounded-[13px] flex items-center justify-between gap-3 text-left hover:bg-[#FAF6F0] active:bg-[#F3ECE2] transition-colors"
                >
                  <div className="flex items-center gap-2.5 min-w-0">
                    <span className="w-3.5 text-[11px] text-[#ABA096] tabular-nums text-center shrink-0">
                      {idx + 1}
                    </span>
                    <div
                      className={`w-8 h-8 rounded-[10px] ${meta.tintBg} flex items-center justify-center shrink-0`}
                    >
                      <WarmCategoryIcon iconId={meta.iconId} className="w-[19px] h-[19px]" />
                    </div>
                    <div className="min-w-0">
                      <div className="text-[12.5px] font-medium text-[#332B25] truncate">
                        {tx.title}
                      </div>
                      <div className="text-[10.5px] text-[#968B81]">
                        {isPeter ? 'Peter' : 'Lan'} · {tx.dateLabel}
                      </div>
                    </div>
                  </div>

                  <span
                    className={`font-serif-num text-[13.5px] font-semibold shrink-0 ${
                      reportType === 'income' ? 'text-[#4E8A74]' : 'text-[#332B25]'
                    }`}
                  >
                    ¥{formatCurrency(tx.amount)}
                  </span>
                </button>
              );
            })}
          </div>
        </section>
      )}

      {/* === iOS-Style Month / Year Time Picker Bottom Sheet === */}
      {isTimeSheetOpen && (
        <div
          className="fixed inset-0 z-50 flex items-end justify-center"
          role="dialog"
          aria-modal="true"
          aria-label="选择时间"
        >
          <div
            className="absolute inset-0 bg-[#231D19]/35 backdrop-blur-[2px] animate-backdrop"
            onClick={() => setIsTimeSheetOpen(false)}
          />

          <div className="relative z-10 w-full max-w-[460px] bg-[#FFFDF9] rounded-t-[28px] px-5 pt-4 pb-[calc(20px+env(safe-area-inset-bottom))] shadow-[0_-18px_48px_-14px_rgba(35,29,25,0.22)] animate-sheet-up">
            {/* Sheet Title + Close */}
            <div className="relative flex items-center justify-center pb-4">
              <h3 className="text-[16px] font-semibold text-[#332B25]">选择时间</h3>
              <button
                type="button"
                onClick={() => setIsTimeSheetOpen(false)}
                aria-label="关闭选择时间"
                className="absolute right-0 w-8 h-8 rounded-full flex items-center justify-center text-[#7D7268] hover:bg-[#F3ECE2] transition-colors"
              >
                <X className="w-4.5 h-4.5 stroke-[1.9]" />
              </button>
            </div>

            {/* Segmented Mode Switch: 月 | 年 */}
            <div className="grid grid-cols-2 gap-3 px-4 mb-4">
              {(
                [
                  { id: 'month', label: '月' },
                  { id: 'year', label: '年' },
                ] as const
              ).map((tab) => {
                const active = draftMode === tab.id;
                return (
                  <button
                    key={tab.id}
                    type="button"
                    onClick={() => setDraftMode(tab.id)}
                    className={`h-10 rounded-[11px] text-[13.5px] font-medium transition-all ${
                      active
                        ? 'bg-[#FBF1E6] text-[#C87D44] font-semibold ring-1 ring-[#F1DAC2]'
                        : 'bg-[#F5F0E8] text-[#8E8379] hover:text-[#5C5249]'
                    }`}
                  >
                    {tab.label}
                  </button>
                );
              })}
            </div>

            {/* iOS Wheel Picker Area */}
            <div className="relative my-2 px-2">
              {/* Highlighted Center Selection Band */}
              <div
                aria-hidden="true"
                className="pointer-events-none absolute inset-x-0 top-1/2 -translate-y-1/2 h-[44px] rounded-[12px] bg-[#FAF6F0] border-y border-[#EFE6DA]"
              />

              {/* Top & Bottom Soft Fade Masks */}
              <div
                aria-hidden="true"
                className="pointer-events-none absolute inset-x-0 top-0 h-[76px] z-20 bg-gradient-to-b from-[#FFFDF9] via-[#FFFDF9]/85 to-transparent"
              />
              <div
                aria-hidden="true"
                className="pointer-events-none absolute inset-x-0 bottom-0 h-[76px] z-20 bg-gradient-to-t from-[#FFFDF9] via-[#FFFDF9]/85 to-transparent"
              />

              <div className="relative flex items-center justify-center gap-2">
                <WheelColumn
                  items={yearWheelItems}
                  selectedValue={draftYear}
                  onChange={setDraftYear}
                  ariaLabel="选择年份"
                />
                {draftMode === 'month' && (
                  <WheelColumn
                    items={monthWheelItems}
                    selectedValue={draftMonth}
                    onChange={setDraftMonth}
                    ariaLabel="选择月份"
                  />
                )}
              </div>
            </div>

            {/* Confirm CTA */}
            <button
              type="button"
              onClick={confirmTimePicker}
              className="mt-5 w-full h-12 rounded-full bg-[#DE9B5C] hover:bg-[#D18B4A] active:scale-[0.98] text-[#FFFDF9] text-[15px] font-semibold shadow-[0_8px_20px_-6px_rgba(222,155,92,0.55)] transition-all"
            >
              确定
            </button>
          </div>
        </div>
      )}
    </div>
  );
};
