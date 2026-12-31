import { useMemberNames } from '../ledger/memberNames';
import {Segmented} from './Segmented';
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Calendar, ChevronLeft, ChevronRight, X } from 'lucide-react';
import {BottomSheet, sheetPanelClass} from './BottomSheet';
import {SpendingBars} from './CoupleSpendingChart';
import {
  shiftMonth, periodFilter, dateLabel,
  formatCurrency,
  getCategoryMeta, categoryTotals,
} from '../ledger/ledger';
import {
  CategoryMeta, ChartPoint,
  TransactionCategory,
  TransactionItem,
} from '../types/ledger';
import { WarmCategoryIcon } from './HandDrawnIcons';

interface ReportsPageProps {
  currentMonth: string;
  categories: CategoryMeta[];
  transactions: TransactionItem[];
  onDrillDownCategory: (
    monthKey: string,
    category: TransactionCategory,
    type: 'expense' | 'income'
  ) => void;
  onSelectTransaction: (item: TransactionItem) => void;
}

type ReportPeriod = {mode: 'month' | 'year'; year: number; month: number};
const currentPeriod = (key: string): ReportPeriod => {
  return {mode: 'month', year: Number(key.slice(0, 4)), month: Number(key.slice(5))};
};

const PICKER_YEARS = Array.from({length: 20}, (_, i) => new Date().getFullYear() - 15 + i);
const yearWheelItems = PICKER_YEARS.map(value => ({value, label: `${value}年`}));
const monthWheelItems = Array.from({length: 12}, (_, i) => ({value: i + 1, label: `${i + 1}月`}));
const WHEEL_ITEM_HEIGHT = 44;

interface WheelColumnProps {
  items: {value: number; label: string}[];
  selectedValue: number;
  onChange: (value: number) => void;
  ariaLabel: string;
}

function WheelColumn({items, selectedValue, onChange, ariaLabel}: WheelColumnProps) {
  const scroll = useRef<HTMLDivElement>(null);
  const index = Math.max(0, items.findIndex(item => item.value === selectedValue));
  const initialized = useRef(false);
  useEffect(() => {
    if (!initialized.current && scroll.current) {
      scroll.current.scrollTop = index * WHEEL_ITEM_HEIGHT;
      initialized.current = true;
    }
  }, [index]);

  return (
    <div ref={scroll} aria-label={ariaLabel}
      onScroll={event => {
        const nearest = Math.round(event.currentTarget.scrollTop / WHEEL_ITEM_HEIGHT);
        const selected = Math.max(0, Math.min(items.length - 1, nearest));
        onChange(items[selected].value);
      }}
      className="relative z-10 h-[220px] flex-1 overflow-y-auto snap-y snap-mandatory no-scrollbar overscroll-contain">
      <div className="h-[88px]" />
      {items.map((item, i) => (
        <button type="button" key={item.value} aria-pressed={item.value === selectedValue}
          onClick={() => {
            scroll.current?.scrollTo({top: i * WHEEL_ITEM_HEIGHT, behavior: 'instant'});
            onChange(item.value);
          }}
          className={'h-[44px] w-full snap-center flex items-center justify-center tabular-nums transition-all duration-150 select-none ' +
            (i === index ? 'text-[20px] font-semibold text-ledger-ink' : Math.abs(i - index) === 1
              ? 'text-[16px] font-medium text-ledger-ink-secondary opacity-75' : 'text-[13.5px] text-[#A89E94] opacity-55')}>
          {item.label}
        </button>
      ))}
      <div className="h-[88px]" />
    </div>
  );
}

function PeriodPicker({period, onSelect, onClose}: {
  period: ReportPeriod;
  onSelect: (period: ReportPeriod) => void;
  onClose: () => void;
}) {
  const [draft, setDraft] = useState(period);
  return (
    <BottomSheet label="选择时间" onClose={onClose}>
      <div className={sheetPanelClass}>
        <div className="relative flex items-center justify-center pb-4">
          <h3 className="text-[16px] font-semibold text-ledger-ink">选择时间</h3>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭选择时间"
            className="absolute right-0 w-8 h-8 rounded-full flex items-center justify-center text-ledger-ink-secondary hover:bg-ledger-surface-muted transition-colors"
          >
            <X className="w-4.5 h-4.5 stroke-[1.9]" />
          </button>
        </div>

        <div className="grid grid-cols-2 gap-3 px-4 mb-4">
          {(['month', 'year'] as const).map(mode => (
            <button type="button" key={mode} onClick={() => setDraft({...draft, mode})} aria-pressed={draft.mode === mode}
              className="h-10 rounded-[11px] text-[13.5px] font-medium bg-[#F5F0E8] text-ledger-ink-muted
                aria-pressed:bg-[#FBF1E6] aria-pressed:text-[#C87D44] aria-pressed:font-semibold aria-pressed:ring-1 aria-pressed:ring-[#F1DAC2]">
              {mode === 'month' ? '月' : '年'}
            </button>
          ))}
        </div>
        <div className="relative my-2 px-2">
          <div
            aria-hidden="true"
            className="pointer-events-none absolute inset-x-0 top-1/2 -translate-y-1/2 h-[44px] rounded-[12px] bg-ledger-shell-solid border-y border-[#EFE6DA]"
          />

          <div
            aria-hidden="true"
            className="pointer-events-none absolute inset-x-0 top-0 h-[76px] z-20 bg-gradient-to-b from-ledger-surface-strong via-ledger-surface-strong/85 to-transparent"
          />
          <div
            aria-hidden="true"
            className="pointer-events-none absolute inset-x-0 bottom-0 h-[76px] z-20 bg-gradient-to-t from-ledger-surface-strong via-ledger-surface-strong/85 to-transparent"
          />

          <div className="relative flex items-center justify-center gap-2">
            <WheelColumn items={yearWheelItems} ariaLabel="选择年份" selectedValue={draft.year}
              onChange={year => setDraft(prev => ({...prev, year}))} />
            {draft.mode === 'month' && (
              <WheelColumn items={monthWheelItems} ariaLabel="选择月份" selectedValue={draft.month}
                onChange={month => setDraft(prev => ({...prev, month}))} />
            )}
          </div>
        </div>

        <button
          type="button"
          onClick={() => onSelect(draft)}
          className="mt-5 w-full h-12 rounded-full bg-[#DE9B5C] hover:bg-[#D18B4A] active:scale-[0.98] text-[#FFFDF9] text-[15px] font-semibold shadow-[0_8px_20px_-6px_rgba(222,155,92,0.55)] transition-all"
        >
          确定
        </button>
      </div>
    </BottomSheet>
  );
}

function CategoryBreakdown({slices, reportType, onDrill}: {
  slices: ReturnType<typeof categoryTotals>['slices'];
  reportType: 'expense' | 'income';
  onDrill: (id: TransactionCategory) => void;
}) {
  const names = useMemberNames();
  const [selected, select] = useState<TransactionCategory>();
  const activeSlice = slices.find(slice => slice.id === selected) ?? slices[0];
  if (!activeSlice) return null;
  const circle = {cx: 70, cy: 70, r: 54, fill: 'none'};
  const circumference = 2 * Math.PI * circle.r;
  let offset = 0;
  return (
    <section aria-label="分类占比环图" className="warm-card rounded-[22px] px-4 py-4">
      <div className="flex items-center justify-between mb-3">
        <h2 className="text-[13.5px] font-semibold text-ledger-ink">
          {reportType === 'expense' ? '支出分类统计' : '收入分类统计'}
        </h2>
        <button type="button" onClick={() => onDrill(activeSlice.id)}
          className="text-[11px] font-medium text-ledger-ink-secondary hover:text-ledger-ink inline-flex items-center gap-0.5"
        >
          <span>看{activeSlice.label}明细</span>
          <ChevronRight className="w-3 h-3 stroke-[2]" />
        </button>
      </div>

      <div className="flex items-center justify-center py-1">
        <div className="relative w-[148px] h-[148px]">
          <svg viewBox="0 0 140 140" className="w-full h-full -rotate-90">
            <circle {...circle} stroke="#F2ECE3" strokeWidth="14" />
            {slices.map(slice => {
              const length = slice.percent / 100 * circumference;
              const dashOffset = -offset;
              offset += length;
              const active = slice.id === activeSlice.id;
              const arc = Math.max(0, length - (slices.length > 1 ? 3 : 0));
              return (
                <circle key={slice.id} {...circle} stroke={slice.barColor} strokeWidth={active ? 17 : 13}
                  strokeDasharray={`${arc} ${circumference}`} strokeDashoffset={dashOffset}
                  onClick={() => select(slice.id)} opacity={active ? 1 : .62} className="cursor-pointer transition-all duration-200" />
              );
            })}
          </svg>
          <div className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center text-center px-3">
            <span className="text-[11px] text-ledger-ink-muted truncate max-w-[92px]">
              {activeSlice.label}
            </span>
            <span className="mt-0.5 font-serif-num text-[17px] font-semibold text-ledger-ink">
              {activeSlice.percent.toFixed(1)}%
            </span>
            <span className="text-[10.5px] text-ledger-ink-muted tabular-nums">
              ¥{formatCurrency(activeSlice.amount)}
            </span>
          </div>
        </div>
      </div>

      <div className="mt-3 divide-y divide-ledger-surface-muted">
        {slices.map(slice => (
          <button key={slice.id} type="button" onClick={() => select(slice.id)} aria-pressed={slice === activeSlice}
            className="w-full py-2.5 px-2 -mx-2 rounded-[13px] flex items-center justify-between gap-2 text-left
              transition-colors hover:bg-ledger-shell-solid aria-pressed:bg-ledger-shell-solid">
            <div className="flex items-center gap-2.5 min-w-0">
              <span className="size-2.5 rounded-full shrink-0" style={{backgroundColor: slice.barColor}} />
              <div className="min-w-0">
                <div className="text-[12.5px] font-medium truncate">
                  {slice.label}<span className="ml-1.5 text-[10.5px] font-normal text-ledger-ink-muted">{slice.count}笔</span>
                </div>
                <div className="text-[10.5px] text-ledger-ink-muted tabular-nums">
                  {names.lan} ¥{formatCurrency(slice.lanAmount)} · {names.peter} ¥{formatCurrency(slice.peterAmount)}
                </div>
              </div>
            </div>
            <div className="text-right shrink-0 tabular-nums">
              <div className="font-serif-num text-[13.5px] font-semibold">¥{formatCurrency(slice.amount)}</div>
              <div className="text-[10.5px] text-ledger-ink-muted">{slice.percent.toFixed(1)}%</div>
            </div>
          </button>
        ))}
      </div>
    </section>
  );
}

export const ReportsPage: React.FC<ReportsPageProps> = (props) => {
  const [selection, setSelection] = useState<ReportPeriod | null>(null);
  const period = selection ?? currentPeriod(props.currentMonth);
  const names = useMemberNames();
  const {mode:periodMode,year:selectedYear,month:selectedMonth} = period;
  const [reportType, setReportType] = useState<'expense' | 'income'>('expense');
  const [picking, setPicking] = useState(false);

  const pad2 = (n: number) => String(n).padStart(2, '0');
  const activeMonthKey = `${selectedYear}-${pad2(selectedMonth)}`;
  const drillKey = periodMode === 'year' ? String(selectedYear) : activeMonthKey;
  const periodLabel =
    periodMode === 'month' ? `${selectedYear}年${selectedMonth}月` : `${selectedYear}年`;

  const canPrev = selectedYear > PICKER_YEARS[0] || (periodMode === 'month' && selectedMonth > 1);
  const canNext = selectedYear < PICKER_YEARS[PICKER_YEARS.length - 1] || (periodMode === 'month' && selectedMonth < 12);
  const selectPeriod = (next: ReportPeriod | null) => {
    setSelection(next);
    setPicking(false);
  };

  const handleStepPeriod = (delta: -1 | 1) => {
    if ((delta === -1 && !canPrev) || (delta === 1 && !canNext)) return;
    if (periodMode === 'year') selectPeriod({...period,year:selectedYear+delta});
    else {
      const next = shiftMonth(activeMonthKey, delta).key;
      selectPeriod({...period,year:Number(next.slice(0,4)),month:Number(next.slice(5))});
    }
  };

  const {totalAmount, txCount, lanTotal, peterTotal, sharedTotal, slices, barBuckets, topItems} = useMemo(() => {
    const matchesPeriod = periodFilter(drillKey);
    const list = props.transactions.filter(tx => tx.type === reportType && matchesPeriod(tx));
    const bucketMap = new Map<string, ChartPoint>();

    for (const tx of list) {
      const monthly = periodMode === 'month';
      const key = monthly ? tx.dateKey : tx.monthKey;
      const month = Number(tx.monthKey.slice(5,7));
      const b = bucketMap.get(key) ?? {
        id: key,
        shortLabel: monthly ? `${Number(tx.dateKey.slice(8))}日` : `${month}月`,
        fullLabel: monthly ? dateLabel(tx.dateKey, true) : `${selectedYear}年${month}月`,
        cents: {lan: 0, peter: 0},
      };
      b.cents[tx.memberId] += tx.amount_cents;
      bucketMap.set(key, b);
    }

    return {
      ...categoryTotals(props.categories, list),
      barBuckets: Array.from(bucketMap.values()).sort((a, b) => a.id.localeCompare(b.id)),
      topItems: list.sort((a, b) => b.amount_cents - a.amount_cents).slice(0, 3),
    };
  }, [props.categories, props.transactions, periodMode, drillKey, selectedYear, reportType]);

  const lanPct = totalAmount > 0 ? Math.round((lanTotal / totalAmount) * 100) : 0;
  const peterPct = totalAmount > 0 ? 100 - lanPct : 0;
  const sharedPct = totalAmount > 0 ? Math.round((sharedTotal / totalAmount) * 100) : 0;

  const chartKey = drillKey + reportType;
  function step(delta: -1 | 1) {
    const Icon = delta < 0 ? ChevronLeft : ChevronRight;
    const label = (delta < 0 ? '上一' : '下一') + (periodMode === 'year' ? '年' : '个月');
    return (
      <button type="button" aria-label={label} disabled={delta < 0 ? !canPrev : !canNext}
        onClick={() => handleStepPeriod(delta)}
        className="w-7 h-7 rounded-full flex items-center justify-center text-ledger-ink-secondary hover:bg-ledger-surface-muted disabled:opacity-30 transition-colors"
      >
        <Icon className="size-4 stroke-[1.9]" />
      </button>
    );
  }

  return (
    <div className="px-4 pt-1.5 pb-6 space-y-3.5">
      <div className="flex items-center justify-between gap-2">
        <div className="inline-flex items-center gap-0.5">
          {step(-1)}
          <button
            type="button"
            onClick={() => setPicking(true)}
            aria-label="选择报表时间"
            className="h-8 px-2.5 rounded-[10px] inline-flex items-center gap-1.5 text-[14px] font-semibold text-ledger-ink tabular-nums hover:bg-ledger-surface-muted/80 active:scale-[0.98] transition-all"
          >
            <Calendar className="w-[15px] h-[15px] text-ledger-ink-secondary stroke-[1.8]" />
            <span>{periodLabel}</span>
          </button>
          {step(1)}
        </div>

        <Segmented label="收支类型" className="inline-flex items-center p-0.5 rounded-[10px] bg-ledger-surface-muted" buttonClass="px-3 py-1 text-[11.5px] rounded-[8px]" value={reportType}
          options={[{id:'expense',label:'支出'},{id:'income',label:'收入'}]} onChange={setReportType}/>
      </div>

      <section aria-label="双人收支占比" className="warm-card rounded-[22px] px-4 py-4">
        <div className="flex items-baseline justify-between gap-2">
          <div>
            <div className="text-[11px] text-ledger-ink-muted">
              {periodLabel}
              {reportType === 'expense' ? '两人总支出' : '两人总收入'}
            </div>
            <div className="mt-0.5 flex items-baseline gap-1">
              <span className="text-[15px] font-medium text-ledger-ink-secondary">¥</span>
              <span
                className={`font-serif-num text-[28px] leading-tight font-semibold tracking-[-0.02em] ${
                  reportType === 'income' ? 'text-[#4E8A74]' : 'text-ledger-ink'
                }`}
              >
                {formatCurrency(totalAmount)}
              </span>
            </div>
          </div>

          <div className="text-right text-[11px] text-ledger-ink-muted tabular-nums space-y-0.5">
            <div>共 {txCount} 笔</div>
            {reportType === 'expense' && txCount > 0 && <div>共同占比 {sharedPct}%</div>}
          </div>
        </div>

        <div className="mt-4 pt-3.5 border-t border-ledger-surface-muted">
          <div className="h-[7px] w-full rounded-full bg-ledger-surface-muted overflow-hidden flex gap-[2px]">
            {lanPct > 0 && <div className="bg-[#C8645E] rounded-l-full transition-all" style={{width: lanPct + '%'}} />}
            {peterPct > 0 && <div className="bg-[#537391] rounded-r-full transition-all" style={{width: peterPct + '%'}} />}
          </div>

          <div className="mt-2 flex items-center justify-between text-[11.5px] tabular-nums">
            <div className="flex items-center gap-1.5">
              <span className="w-2 h-2 rounded-full bg-[#C8645E]" />
              <span className="text-ledger-ink font-medium">{names.lan}</span>
              <span className="text-ledger-ink-muted">{lanPct}%</span>
              <span className="text-ledger-ink-secondary">¥{formatCurrency(lanTotal)}</span>
            </div>

            <div className="flex items-center gap-1.5">
              <span className="text-ledger-ink-secondary">¥{formatCurrency(peterTotal)}</span>
              <span className="text-ledger-ink-muted">{peterPct}%</span>
              <span className="text-ledger-ink font-medium">{names.peter}</span>
              <span className="w-2 h-2 rounded-full bg-[#537391]" />
            </div>
          </div>
        </div>
      </section>

      {txCount === 0 && (
        <section className="warm-card rounded-[22px] px-5 py-10 text-center">
          <div className="text-[13.5px] font-medium text-ledger-ink-secondary">
            {periodLabel} 还没有{reportType === 'expense' ? '支出' : '收入'}记录
          </div>
          <button
            type="button"
            onClick={() => selectPeriod(null)}
            className="mt-4 h-8 px-4 rounded-full bg-ledger-surface-muted text-[12px] font-medium text-ledger-ink-secondary hover:bg-[#E5DBCE] transition-colors"
          >
            回到本月
          </button>
        </section>
      )}

      <CategoryBreakdown key={chartKey} slices={slices} reportType={reportType}
        onDrill={id => props.onDrillDownCategory(drillKey, id, reportType)} />
      {barBuckets.length > 0 && (
        <section aria-label={periodMode === 'year' ? '年度各月柱状图' : '当月每日柱状图'} className="warm-card rounded-[22px] p-4">
          <SpendingBars key={chartKey} series={barBuckets} />
        </section>
      )}

      {topItems.length > 0 && (
        <section aria-label="大额排行" className="warm-card rounded-[22px] px-4 pt-3.5 pb-2">
          <div className="pb-2 border-b border-ledger-surface-muted text-[13.5px] font-semibold text-ledger-ink">
            {periodMode === 'year' ? `${selectedYear}年` : ''}
            {reportType === 'expense' ? '大额支出排行' : '主要收入来源'}
          </div>
          <div className="divide-y divide-ledger-surface-muted">
            {topItems.map((tx, idx) => {
              const meta = getCategoryMeta(props.categories, tx.category);
              return (
                <button
                  key={tx.id}
                  type="button"
                  onClick={() => props.onSelectTransaction(tx)}
                  className="w-full py-2.5 px-2 -mx-2 rounded-[13px] flex items-center justify-between gap-3 text-left hover:bg-ledger-shell-solid active:bg-ledger-surface-muted transition-colors"
                >
                  <div className="flex items-center gap-2.5 min-w-0">
                    <span className="w-3.5 text-[11px] text-ledger-ink-faint tabular-nums text-center shrink-0">
                      {idx + 1}
                    </span>
                    <div
                      className={`w-8 h-8 rounded-[10px] ${meta.tintBg} flex items-center justify-center shrink-0`}
                    >
                      <WarmCategoryIcon iconId={meta.iconId} className="w-[19px] h-[19px]" />
                    </div>
                    <div className="min-w-0">
                      <div className="text-[12.5px] font-medium text-ledger-ink truncate">
                        {tx.title}
                      </div>
                      <div className="text-[10.5px] text-ledger-ink-muted">
                        {names[tx.memberId]} · {dateLabel(tx.dateKey)}
                      </div>
                    </div>
                  </div>

                  <span
                    className={`font-serif-num text-[13.5px] font-semibold shrink-0 ${
                      reportType === 'income' ? 'text-[#4E8A74]' : 'text-ledger-ink'
                    }`}
                  >
                    ¥{formatCurrency(tx.amount_cents / 100)}
                  </span>
                </button>
              );
            })}
          </div>
        </section>
      )}

      {picking && <PeriodPicker period={period} onSelect={selectPeriod} onClose={() => setPicking(false)} />}
    </div>
  );
};
