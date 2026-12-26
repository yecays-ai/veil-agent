import { useEffect, useState } from "react";
import { ChevronLeft, ChevronRight } from "lucide-react";

export const WEEKDAYS = ["一", "二", "三", "四", "五", "六", "日"] as const;
export const MONTH_EN = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"] as const;
export const MONTH_CN = ["一月", "二月", "三月", "四月", "五月", "六月", "七月", "八月", "九月", "十月", "十一月", "十二月"] as const;

export const dateKey = (date: Date) =>
  `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
export const today = () => dateKey(new Date());
export const dayDifference = (a: string, b: string) => Math.round((Date.parse(a) - Date.parse(b)) / 86400000);

export function parseDateKey(key: string) {
  const [year, month, day] = key.split("-").map(Number);
  return { year, monthIndex: month - 1, day };
}

export function getWeekdayLabel(key: string) {
  const { year, monthIndex, day } = parseDateKey(key);
  return ["星期日", "星期一", "星期二", "星期三", "星期四", "星期五", "星期六"][new Date(year, monthIndex, day).getDay()] ?? "星期四";
}

export function formatChineseDate(key: string) {
  const { monthIndex, day } = parseDateKey(key);
  return `${monthIndex + 1}月${day}日`;
}

interface CalendarCell {
  key: string;
  day: number;
  inMonth: boolean;
}

export function buildMonthCells(year: number, monthIndex: number): CalendarCell[] {
  const offset = (new Date(year, monthIndex, 1).getDay() + 6) % 7;
  const days = new Date(year, monthIndex + 1, 0).getDate();
  return Array.from({ length: Math.ceil((offset + days) / 7) * 7 }, (_, i) => {
    const date = new Date(year, monthIndex, i - offset + 1);
    return { key: dateKey(date), day: date.getDate(), inMonth: date.getMonth() === monthIndex };
  });
}

export const HEAT_BG = [
  "transparent",
  "color-mix(in srgb, var(--veil-accent) 7%, var(--veil-surface))",
  "color-mix(in srgb, var(--veil-accent) 16%, var(--veil-surface))",
  "color-mix(in srgb, var(--veil-accent) 28%, var(--veil-surface))",
  "color-mix(in srgb, var(--veil-accent) 44%, var(--veil-surface))",
] as const;

export function chatHeatTier(activity: Record<string, number>) {
  const active = Object.values(activity).filter((count) => count > 0).sort((a, b) => a - b);
  const cuts = [.25, .5, .75].map((q) => active[Math.floor((active.length - 1) * q)]);
  return (count: number) => count > 0 ? 1 + cuts.filter((cut) => count > cut).length : 0;
}

export function CalendarMonth({
  selected,
  onSelect,
  activity = {},
}: {
  selected: string;
  onSelect: (day: string) => void;
  activity?: Record<string, number>;
}) {
  const [month, setMonth] = useState(() => new Date(selected + "T12:00:00"));
  useEffect(() => {
    setMonth(new Date(selected + "T12:00:00"));
  }, [selected]);
  const year = month.getFullYear(), mon = month.getMonth();
  const move = (delta: number) => setMonth(new Date(year, mon + delta, 1));
  const cells = buildMonthCells(year, mon);
  const heatTier = chatHeatTier(activity);

  return (
    <>
      <div className="flex items-center justify-between mb-3">
        <button type="button" aria-label="上个月" onClick={() => move(-1)}><ChevronLeft size={17} /></button>
        <span className="font-editorial text-xl">{`${year}年 ${mon + 1}月`}</span>
        <button type="button" aria-label="下个月" onClick={() => move(1)}><ChevronRight size={17} /></button>
      </div>
      <div className="grid grid-cols-7 text-center gap-1">
        {WEEKDAYS.map((label) => (
          <span key={label} className="text-xs py-1" style={{ color: "var(--veil-ink-muted)" }}>{label}</span>
        ))}
        {cells.map((cell) => {
          const count = activity[cell.key] || 0;
          const active = selected === cell.key;
          return (
            <button
              type="button"
              key={cell.key}
              disabled={!cell.inMonth}
              onClick={() => onSelect(cell.key)}
              className="h-10 rounded-[13px] flex flex-col items-center justify-center gap-1 text-xs disabled:opacity-30 cursor-pointer"
              style={
                active
                  ? { background: "var(--veil-accent)", color: "var(--veil-accent-ink)" }
                  : { background: HEAT_BG[heatTier(count)], color: "var(--veil-ink)" }
              }
              title={count ? `${cell.key} · ${count} 条消息` : cell.key}
            >
              {cell.day}
              {count > 0 && <i className="w-1 h-1 rounded-full bg-current" />}
            </button>
          );
        })}
      </div>
    </>
  );
}
