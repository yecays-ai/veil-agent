import { useMemberNames } from '../ledger/memberNames';
import {Segmented} from './Segmented';
import React, { useMemo, useState } from 'react';
import { currentMonthKey, localDate, monthBounds, formatCurrency } from '../ledger/ledger';
import { ChartPoint, TransactionItem } from '../types/ledger';

type ChartRange = '7d' | 'month';

interface CoupleSpendingChartProps {
  transactions: TransactionItem[];
}

function last7Days() {
  return Array.from({length: 7}, (_, i) => {
    const day = new Date();
    day.setDate(day.getDate() - 6 + i);
    const id = localDate(day);
    const fullLabel = day.toLocaleDateString('zh-CN', {month: 'long', day: 'numeric', weekday: 'short'});
    return {id, start: id, end: id, shortLabel: i === 6 ? '今日' : String(day.getDate()), fullLabel};
  });
}

function monthWeeks() {
  const [start, end] = monthBounds();
  const weeks = [];
  for (const day = new Date(start); day < end;) {
    const first = localDate(day);
    day.setDate(day.getDate() + 7);
    const last = new Date(Math.min(day.getTime(), end.getTime()));
    last.setDate(last.getDate() - 1);
    weeks.push({id: first, shortLabel: `第${weeks.length + 1}周`, fullLabel: first + ' – ' + localDate(last),
      start: first, end: localDate(last)});
  }
  return weeks;
}

export const CoupleSpendingChart: React.FC<CoupleSpendingChartProps> = ({
  transactions,
}) => {
  const [range, setRange] = useState<ChartRange>('7d');

  const series = useMemo<ChartPoint[]>(() => {
    const month = currentMonthKey();
    const expenses = transactions.filter(
      tx => tx.type === 'expense' && (range === '7d' || tx.monthKey === month)
    );
    return (range === '7d' ? last7Days() : monthWeeks()).map(({start, end, ...point}) => {
      let lanAmount = 0;
      let peterAmount = 0;
      for (const tx of expenses) {
        if (tx.dateKey < start || tx.dateKey > end) continue;
        if (tx.memberId === 'lan') lanAmount += tx.amount;
        else peterAmount += tx.amount;
      }
      return {...point, lanAmount, peterAmount};
    });
  }, [transactions, range]);

  return (
    <section
      aria-label="双人支出柱状图"
      className="warm-card rounded-[22px] px-4 pt-3.5 pb-4"
    >
      <div className="mb-3 flex items-center justify-between gap-2">
        <h2 className="text-[13.5px] font-semibold text-ledger-ink whitespace-nowrap">
          支出趋势
        </h2>

        <Segmented label="图表周期切换" value={range} options={[{id:'7d',label:'近7天'},{id:'month',label:'本月周'}]} onChange={setRange}/>
      </div>

      <SpendingBars key={range} series={series} range={range} />
    </section>
  );
};

export function SpendingBars({series, range}: {series: ChartPoint[]; range?: ChartRange}) {
  const names = useMemberNames();
  const [selectedId, select] = useState<string>();
  const point = series.find(item => item.id === selectedId) ?? series[series.length - 1];
  if (!point) return null;
  const totals = series.map(item => item.lanAmount + item.peterAmount);
  const max = Math.max(...totals, 1);
  const average = totals.reduce((sum, value) => sum + value, 0) / totals.length;
  const line = Math.min(84, Math.max(16, average / max * 100));
  const width = range === '7d' ? 14 : range === 'month' ? 24 : 12;
  return (
    <>
      <div className="flex items-end justify-between gap-2 pb-3 border-b border-ledger-surface-muted">
        <div>
          <div className="text-[11px] text-ledger-ink-muted">{point.fullLabel}</div>
          <div className="mt-0.5 font-serif-num text-[19px] font-semibold">
            ¥{formatCurrency(point.lanAmount + point.peterAmount)}
          </div>
        </div>
        <div className="flex gap-3 text-[11px] tabular-nums text-ledger-ink-secondary pb-0.5">
          <span><i className="inline-block size-1.5 rounded-full bg-[#C8645E]" /> {names.lan} ¥{formatCurrency(point.lanAmount)}</span>
          <span><i className="inline-block size-1.5 rounded-full bg-[#537391]" /> {names.peter} ¥{formatCurrency(point.peterAmount)}</span>
        </div>
      </div>
      <div className="relative mt-3.5 pt-2">
        {range && (
          <div className="pointer-events-none absolute inset-x-0 flex items-center" style={{bottom: 24 + line * .92}}>
            <div className="w-full border-t border-dashed border-[#DFD6C9]" />
            <span className="ml-1.5 text-[9.5px] text-ledger-ink-muted whitespace-nowrap">
              {range === '7d' ? '日均' : '周均'} ¥{Math.round(average)}
            </span>
          </div>
        )}
        <div className="relative flex items-end gap-1.5 overflow-x-auto no-scrollbar h-[120px]">
          {series.map((item, index) => {
            const total = totals[index];
            const selected = point.id === item.id;
            const height = Math.max(14, Math.round(total / max * 88));
            const lan = item.lanAmount > 0 ? Math.max(5, Math.round(item.lanAmount / total * height)) : 0;
            const peter = item.peterAmount > 0 ? Math.max(5, height - lan) : 0;
            const amount = range ? `，共支出 ${formatCurrency(total)} 元` : ` ${formatCurrency(total)}元`;
            return (
              <button key={item.id} type="button" aria-pressed={selected} aria-label={item.fullLabel + amount}
                onClick={() => select(item.id)}
                className="group flex-1 min-w-[28px] h-full flex flex-col items-center justify-end pb-0.5 rounded-xl
                  transition-colors hover:bg-ledger-shell-solid aria-pressed:bg-ledger-surface-muted">
                <div style={{width}} className="flex flex-col gap-0.5 transition-opacity opacity-55 group-aria-pressed:opacity-100">
                  {!total && <div className="h-1 rounded-full bg-[#E5DDD1]" />}
                  {lan > 0 && <div style={{height: lan}} className="rounded-t-[5px] last:rounded-b-[5px] bg-[#C8645E] transition-all" />}
                  {peter > 0 && <div style={{height: peter}} className="rounded-b-[5px] first:rounded-t-[5px] bg-[#537391] transition-all" />}
                </div>
                <span className="mt-2 text-[10.5px] tabular-nums whitespace-nowrap text-ledger-ink-muted
                  group-aria-pressed:text-ledger-ink group-aria-pressed:font-semibold">{item.shortLabel}</span>
              </button>
            );
          })}
        </div>
      </div>
    </>
  );
}
