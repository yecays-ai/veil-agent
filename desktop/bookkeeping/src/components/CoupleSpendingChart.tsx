import React, { useMemo, useState } from 'react';
import { currentMonthKey, localDate, monthBounds, formatCurrency } from '../ledger/ledger';
import { ChartPoint, TransactionItem } from '../types/ledger';

type ChartRange = '7d' | 'month';

interface CoupleSpendingChartProps {
  transactions: TransactionItem[];
}

function last7Days(){return Array.from({length:7},(_,i)=>{const d=new Date();d.setDate(d.getDate()-6+i);return{dateKey:localDate(d),shortLabel:i===6?'今日':String(d.getDate()),fullLabel:d.toLocaleDateString('zh-CN',{month:'long',day:'numeric',weekday:'short'})}})}
function monthWeeks(){const [start,end]=monthBounds();const rows=[];for(let d=new Date(start),i=0;d<end;i++){
 const first=new Date(d);d.setDate(d.getDate()+7);const last=new Date(Math.min(d.getTime(),end.getTime()));last.setDate(last.getDate()-1);
 rows.push({id:String(i),shortLabel:'第'+(i+1)+'周',fullLabel:localDate(first)+' – '+localDate(last),start:localDate(first),end:localDate(last)});
 }return rows;}
export const CoupleSpendingChart: React.FC<CoupleSpendingChartProps> = ({
  transactions,
}) => {
  const [range, setRange] = useState<ChartRange>('7d');
  const [selectedIndex, setSelectedIndex] = useState<number>(6);

  const series = useMemo<ChartPoint[]>(() => {
    const monthExpenses = transactions.filter(
      (tx) => tx.type === 'expense' && (range === '7d' || tx.monthKey === currentMonthKey())
    );

    if (range === '7d') {
      return last7Days().map((day) => {
        let lanAmount = 0;
        let peterAmount = 0;
        for (const tx of monthExpenses) {
          if (tx.dateKey === day.dateKey) {
            if (tx.memberId === 'lan') lanAmount += tx.amount;
            else peterAmount += tx.amount;
          }
        }
        return {
          id: day.dateKey,
          shortLabel: day.shortLabel,
          fullLabel: day.fullLabel,
          lanAmount,
          peterAmount,
        };
      });
    }

    return monthWeeks().map((wk) => {
      let lanAmount = 0;
      let peterAmount = 0;
      for (const tx of monthExpenses) {
        if (tx.dateKey >= wk.start && tx.dateKey <= wk.end) {
          if (tx.memberId === 'lan') lanAmount += tx.amount;
          else peterAmount += tx.amount;
        }
      }
      return {
        id: wk.id,
        shortLabel: wk.shortLabel,
        fullLabel: wk.fullLabel,
        lanAmount,
        peterAmount,
      };
    });
  }, [transactions, range]);

  const safeIndex = Math.min(selectedIndex, series.length - 1);
  const selectedPoint = series[safeIndex];

  const { maxTotal, avgTotal } = useMemo(() => {
    const totals = series.map((item) => item.lanAmount + item.peterAmount);
    const max = Math.max(...totals, 1);
    const avg = totals.reduce((sum, v) => sum + v, 0) / totals.length;
    return { maxTotal: max, avgTotal: avg };
  }, [series]);

  const handleRangeChange = (next: ChartRange) => {
    setRange(next);
    setSelectedIndex(next === '7d' ? 6 : monthWeeks().length - 1);
  };

  const selectedTotal = selectedPoint.lanAmount + selectedPoint.peterAmount;
  const avgLineBottomPct = Math.min(84, Math.max(16, (avgTotal / maxTotal) * 100));

  return (
    <section
      aria-label="双人支出柱状图"
      className="warm-card rounded-[22px] px-4 pt-3.5 pb-4"
    >
      {/* Top Row: Clean Title + Compact Segmented Switch */}
      <div className="flex items-center justify-between gap-2">
        <h2 className="text-[13.5px] font-semibold text-[#332B25] whitespace-nowrap">
          支出趋势
        </h2>

        <div
          className="inline-flex items-center p-0.5 rounded-[10px] bg-[#F3EEE6] shrink-0"
          role="tablist"
          aria-label="图表周期切换"
        >
          <button
            type="button"
            role="tab"
            aria-selected={range === '7d'}
            onClick={() => handleRangeChange('7d')}
            className={`px-2.5 py-1 text-[11px] font-medium rounded-[8px] transition-all whitespace-nowrap ${
              range === '7d'
                ? 'bg-[#FFFDF9] text-[#332B25] shadow-[0_1px_3px_rgba(61,51,42,0.08)]'
                : 'text-[#8C8279] hover:text-[#332B25]'
            }`}
          >
            近7天
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={range === 'month'}
            onClick={() => handleRangeChange('month')}
            className={`px-2.5 py-1 text-[11px] font-medium rounded-[8px] transition-all whitespace-nowrap ${
              range === 'month'
                ? 'bg-[#FFFDF9] text-[#332B25] shadow-[0_1px_3px_rgba(61,51,42,0.08)]'
                : 'text-[#8C8279] hover:text-[#332B25]'
            }`}
          >
            本月周
          </button>
        </div>
      </div>

      {/* Concise Selected Point Readout */}
      <div className="mt-3 flex items-end justify-between gap-2 pb-3 border-b border-[#EFE8DD]">
        <div>
          <div className="text-[11px] text-[#988E84] tabular-nums">
            {selectedPoint.fullLabel}
          </div>
          <div className="mt-0.5 flex items-baseline gap-0.5">
            <span className="text-[12.5px] font-medium text-[#7D7268]">¥</span>
            <span className="font-serif-num text-[21px] leading-tight font-semibold text-[#332B25] tracking-[-0.015em]">
              {formatCurrency(selectedTotal)}
            </span>
          </div>
        </div>

        <div className="flex items-center gap-3 text-[11px] tabular-nums shrink-0 pb-0.5">
          <span className="inline-flex items-center gap-1.5 text-[#665C54]">
            <span className="w-[6px] h-[6px] rounded-full bg-[#C8645E]" />
            <span>Lan ¥{formatCurrency(selectedPoint.lanAmount)}</span>
          </span>
          <span className="inline-flex items-center gap-1.5 text-[#665C54]">
            <span className="w-[6px] h-[6px] rounded-full bg-[#537391]" />
            <span>Peter ¥{formatCurrency(selectedPoint.peterAmount)}</span>
          </span>
        </div>
      </div>

      {/* Stacked Columns */}
      <div className="relative mt-3.5 pt-2">
        {/* Subtle Average Hairline */}
        <div
          className="pointer-events-none absolute left-0 right-0 flex items-center"
          style={{ bottom: `calc(24px + ${avgLineBottomPct * 0.92}px)` }}
        >
          <div className="w-full border-t border-dashed border-[#DFD6C9]" />
          <span className="ml-1.5 text-[9.5px] text-[#A2978C] bg-[#FFFDF9] pl-1 whitespace-nowrap tabular-nums">
            {range === '7d' ? '日均' : '周均'} ¥{Math.round(avgTotal)}
          </span>
        </div>

        <div className="relative z-10 flex items-end justify-between gap-1.5 h-[120px]">
          {series.map((item, idx) => {
            const total = item.lanAmount + item.peterAmount;
            const isSelected = idx === safeIndex;
            const hasSpend = total > 0;
            const totalHeightPx = hasSpend ? Math.max(14, Math.round((total / maxTotal) * 88)) : 4;
            const lanHeightPx =
              item.lanAmount > 0
                ? Math.max(5, Math.round((item.lanAmount / total) * totalHeightPx))
                : 0;
            const peterHeightPx =
              item.peterAmount > 0
                ? Math.max(5, totalHeightPx - lanHeightPx)
                : 0;

            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setSelectedIndex(idx)}
                aria-label={`${item.fullLabel}，共支出 ${formatCurrency(total)} 元`}
                aria-pressed={isSelected}
                className={`group flex-1 h-full flex flex-col items-center justify-end pt-1 pb-0.5 rounded-[12px] transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#C8645E]/25 ${
                  isSelected ? 'bg-[#F5EFE6]/90' : 'hover:bg-[#FAF6F0]'
                }`}
              >
                <div
                  className={`flex flex-col items-center justify-end gap-[2px] transition-opacity duration-200 ${
                    isSelected ? 'opacity-100' : 'opacity-52 group-hover:opacity-82'
                  }`}
                >
                  {!hasSpend ? (
                    <div
                      className={`${
                        range === '7d' ? 'w-[14px]' : 'w-[24px]'
                      } h-[4px] rounded-full bg-[#E5DDD1]`}
                    />
                  ) : (
                    <>
                      {lanHeightPx > 0 && (
                        <div
                          className={`${
                            range === '7d' ? 'w-[14px]' : 'w-[24px]'
                          } ${
                            peterHeightPx > 0 ? 'rounded-t-[5px] rounded-b-[2px]' : 'rounded-[5px]'
                          } bg-[#C8645E] transition-all duration-300`}
                          style={{ height: `${lanHeightPx}px` }}
                        />
                      )}
                      {peterHeightPx > 0 && (
                        <div
                          className={`${
                            range === '7d' ? 'w-[14px]' : 'w-[24px]'
                          } ${
                            lanHeightPx > 0 ? 'rounded-b-[5px] rounded-t-[2px]' : 'rounded-[5px]'
                          } bg-[#537391] transition-all duration-300`}
                          style={{ height: `${peterHeightPx}px` }}
                        />
                      )}
                    </>
                  )}
                </div>

                <span
                  className={`mt-2 text-[10.5px] leading-none tabular-nums whitespace-nowrap transition-colors ${
                    isSelected ? 'text-[#332B25] font-semibold' : 'text-[#968B81]'
                  }`}
                >
                  {item.shortLabel}
                </span>
              </button>
            );
          })}
        </div>
      </div>
    </section>
  );
};
