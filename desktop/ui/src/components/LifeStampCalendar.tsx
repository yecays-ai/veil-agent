import { useState } from "react";
import { ChevronDown, ChevronLeft, ChevronRight, ChevronUp, Droplets } from "lucide-react";
import type { Life, OwnerFilter } from "./lifeRecordsModel";
import { buildMonthCells, formatChineseDate, MONTH_CN, parseDateKey, WEEKDAYS } from "./CalendarMonth";
import { VEIL_MUTED } from "./uiPrimitives";

const HEAT_BG = [
  "transparent",
  "color-mix(in srgb, var(--veil-accent) 7%, var(--veil-surface))",
  "color-mix(in srgb, var(--veil-accent) 16%, var(--veil-surface))",
  "color-mix(in srgb, var(--veil-accent) 28%, var(--veil-surface))",
  "color-mix(in srgb, var(--veil-accent) 44%, var(--veil-surface))",
] as const;

const heatTier = (count: number) => (count <= 0 ? 0 : count < 30 ? 1 : count < 100 ? 2 : count < 300 ? 3 : 4);

export function LifeStampCalendar({
  isMobile,
  selectedDate,
  month,
  setMonth,
  setSelectedDate,
  owner,
  userName,
  peterName,
  today: todayKey,
  moods,
  chatDailyCounts,
  periodContains,
  hasEventOnDate,
  openMoodStamper,
  onPeriod,
}: {
  isMobile: boolean;
  selectedDate: string;
  month: Date;
  setMonth: (month: Date) => void;
  setSelectedDate: (date: string) => void;
  owner: OwnerFilter;
  userName: string;
  peterName: string;
  today: string;
  moods: Life["moods"];
  chatDailyCounts: Record<string, number>;
  periodContains: (date: string) => boolean;
  hasEventOnDate: (date: string) => boolean;
  openMoodStamper: (date: string) => void;
  onPeriod: () => void;
}) {
  const viewYear = month.getFullYear(), viewMonth = month.getMonth();
  const [weekCompact, setWeekCompact] = useState(false);
  const [showChatHeatmap, setShowChatHeatmap] = useState(true);
  const monthCells = buildMonthCells(viewYear, viewMonth);
  const weekIndex = Math.max(0, Math.floor(monthCells.findIndex((c) => c.key === selectedDate) / 7));
  const cells = isMobile && weekCompact ? monthCells.slice(weekIndex * 7, weekIndex * 7 + 7) : monthCells;
  const isSelectedPeriod = periodContains(selectedDate);
  const prefix = `${viewYear}-${String(viewMonth + 1).padStart(2, "0")}-`;
  const constellation = Object.entries(moods)
    .filter(([key]) => key.startsWith(prefix))
    .sort(([a], [b]) => a.localeCompare(b))
    .flatMap(([key, pair]) =>
      (["user", "character"] as const)
        .filter((role) => pair[role] && (owner === "all" || owner === role))
        .map((role) => ({ key, role, emoji: pair[role]!.emoji })),
    );
  const shiftMonth = (delta: number) => setMonth(new Date(viewYear, viewMonth + delta, 1));
  const jumpToToday = () => {
    setSelectedDate(todayKey);
    const d = parseDateKey(todayKey);
    setMonth(new Date(d.year, d.monthIndex, 1));
  };

  return (
    <div className={isMobile ? "" : "h-full flex flex-col justify-between"}>
      <div>
        <div className="flex items-center justify-between gap-2 mb-2.5 px-1">
          <div className={`flex items-center ${isMobile ? "gap-1" : "gap-2"} min-w-0`}>
            <button
              type="button"
              onClick={() => shiftMonth(-1)}
              className="w-7 h-7 rounded-full flex items-center justify-center cursor-pointer hover:bg-black/[0.04]"
              style={{ color: "var(--veil-ink-secondary)" }}
              aria-label="上个月"
            >
              <ChevronLeft className="w-4 h-4" />
            </button>
            <span
              className={isMobile ? "font-editorial text-[19px] font-semibold" : "font-mono-num text-[12px] tracking-wide"}
              style={{ color: isMobile ? "var(--veil-ink)" : "var(--veil-ink-muted)" }}
            >
              {isMobile ? `${viewYear}年 ${viewMonth + 1}月` : `${viewYear} · ${MONTH_CN[viewMonth]}`}
            </span>
            <button
              type="button"
              onClick={() => shiftMonth(1)}
              className="w-7 h-7 rounded-full flex items-center justify-center cursor-pointer hover:bg-black/[0.04]"
              style={{ color: "var(--veil-ink-secondary)" }}
              aria-label="下个月"
            >
              <ChevronRight className="w-4 h-4" />
            </button>
            {!isMobile && selectedDate !== todayKey && (
              <button type="button" onClick={jumpToToday} className="text-[11.5px] underline decoration-dotted underline-offset-4 cursor-pointer ml-1" style={{ color: "var(--veil-accent)" }}>
                回到今天
              </button>
            )}
          </div>

          <div className="flex items-center gap-1.5 shrink-0">
            <button
              type="button"
              onClick={onPeriod}
              className="inline-flex items-center gap-1 px-2.5 h-7 rounded-full text-[11.5px] font-medium cursor-pointer transition-colors"
              style={{
                backgroundColor: isSelectedPeriod ? "rgba(181, 102, 102, 0.14)" : "var(--veil-surface)",
                border: isSelectedPeriod ? "1px solid rgba(181, 102, 102, 0.35)" : "1px solid var(--veil-hairline)",
                color: isSelectedPeriod ? "var(--veil-danger)" : "var(--veil-ink-muted)",
              }}
            >
              <Droplets className="w-3 h-3" />
              <span>{isSelectedPeriod ? "已记经期" : "记经期"}</span>
            </button>
            {isMobile && (
              <button
                type="button"
                onClick={() => setWeekCompact((v) => !v)}
                className="w-7 h-7 rounded-full flex items-center justify-center cursor-pointer"
                style={{ backgroundColor: "var(--veil-surface)", border: "1px solid var(--veil-hairline)", color: "var(--veil-ink-muted)" }}
                aria-label={weekCompact ? "展开月历" : "收成周历"}
              >
                {weekCompact ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronUp className="w-3.5 h-3.5" />}
              </button>
            )}
          </div>
        </div>

        <div className="grid grid-cols-7 gap-1.5 mb-1.5">
          {WEEKDAYS.map((dayName) => (
            <div key={dayName} className="text-center text-[11px] font-medium py-0.5 select-none" style={{ color: "var(--veil-ink-faint)" }}>
              {dayName}
            </div>
          ))}
        </div>

        <div className={`grid grid-cols-7 ${isMobile ? "gap-1.5" : "gap-2.5"}`}>
          {cells.map((cell) => {
            const isSelected = cell.key === selectedDate;
            const isToday = cell.key === todayKey;
            const pair = moods[cell.key];
            const showUser = pair?.user && (owner === "all" || owner === "user");
            const showChar = pair?.character && (owner === "all" || owner === "character");
            const chatCount = cell.inMonth ? chatDailyCounts[cell.key] ?? 0 : 0;
            const tier = showChatHeatmap ? heatTier(chatCount) : 0;

            return (
              <button
                key={cell.key}
                type="button"
                onClick={() => {
                  if (isSelected && cell.key <= todayKey) return openMoodStamper(cell.key);
                  setSelectedDate(cell.key);
                  const parsed = parseDateKey(cell.key);
                  if (parsed.monthIndex !== viewMonth || parsed.year !== viewYear) setMonth(new Date(parsed.year, parsed.monthIndex, 1));
                }}
                className={`group relative flex flex-col justify-between text-left transition-all duration-200 cursor-pointer select-none overflow-hidden ${
                  isMobile ? "min-h-[54px] rounded-[15px] p-1.5" : "min-h-[72px] rounded-[18px] p-2"
                } ${isSelected ? "scale-[1.03] z-10" : "hover:scale-[1.02] hover:bg-black/[0.02]"}`}
                style={{
                  backgroundColor: tier > 0 ? HEAT_BG[tier] : isSelected ? "var(--veil-surface-strong)" : showUser || showChar ? "var(--veil-surface)" : "transparent",
                  border: isSelected ? "1.5px solid var(--veil-accent)" : tier >= 3 ? "1px solid color-mix(in srgb, var(--veil-accent) 28%, transparent)" : "1px solid transparent",
                  boxShadow: isSelected ? "var(--veil-shadow-bubble)" : "none",
                  opacity: cell.inMonth ? 1 : 0.28,
                }}
                title={
                  chatCount > 0
                    ? `${formatChineseDate(cell.key)} · 聊了 ${chatCount} 条消息${isSelected && cell.key <= todayKey ? " · 再点一下贴心情" : ""}`
                    : isSelected && cell.key <= todayKey ? "再次点击为这天贴心情" : formatChineseDate(cell.key)
                }
              >
                {periodContains(cell.key) && (
                  <span className="pointer-events-none absolute -top-2 -right-2 w-6 h-6 rounded-full" style={{ backgroundColor: "rgba(181, 102, 102, 0.22)" }} aria-hidden="true" />
                )}
                <div className="flex items-center justify-between w-full gap-0.5">
                  <span
                    className={`font-mono-num leading-none flex items-center justify-center rounded-full shrink-0 ${isMobile ? "text-[11px] w-5 h-5" : "text-[11.5px] w-5.5 h-5.5"}`}
                    style={{
                      backgroundColor: isToday ? "var(--veil-accent)" : "transparent",
                      color: isToday ? "var(--veil-accent-ink)" : isSelected ? "var(--veil-accent)" : "var(--veil-ink-secondary)",
                      fontWeight: isToday || isSelected || tier >= 4 ? 600 : 400,
                    }}
                  >
                    {cell.day}
                  </span>
                  <div className="flex items-center gap-1 min-w-0">
                    {!isMobile && chatCount > 0 && (
                      <span
                        className={`font-mono-num text-[9.5px] leading-none transition-opacity ${isSelected || tier >= 4 ? "opacity-75" : "opacity-0 group-hover:opacity-75"}`}
                        style={{ color: "var(--veil-ink-secondary)" }}
                      >
                        {chatCount}
                      </span>
                    )}
                    {hasEventOnDate(cell.key) && <span className="w-1.5 h-1.5 rounded-full shrink-0" style={{ backgroundColor: "var(--veil-accent)" }} aria-hidden="true" />}
                  </div>
                </div>

                <div className="flex items-end justify-center gap-0.5 min-h-[22px] leading-none pt-1">
                  {([
                    [showUser, pair?.user?.emoji, "-rotate-6"],
                    [showChar, pair?.character?.emoji, "rotate-6"],
                  ] as const).map(([show, emoji, rot], idx) =>
                    show ? (
                      <span key={idx} className={`${isMobile ? "text-[13.5px]" : "text-[17px]"} ${rot} transition-transform group-hover:rotate-0 group-hover:scale-110`}>
                        {emoji}
                      </span>
                    ) : null,
                  )}
                  {!showUser && !showChar && isSelected && <span className="text-[10px] font-medium" style={{ color: "var(--veil-accent)" }}>+ 贴心情</span>}
                </div>
              </button>
            );
          })}
        </div>
      </div>

      <div className="mt-4 pt-3 flex flex-wrap items-center justify-between gap-3" style={{ borderTop: "1px solid var(--veil-hairline)" }}>
        {constellation.length > 0 && (
          <div className="flex-1 min-w-0 flex items-center gap-2 overflow-x-auto veil-no-scrollbar">
            <span className="text-[11px] shrink-0 whitespace-nowrap" style={{ color: "var(--veil-ink-faint)" }}>本月心情</span>
            <div className="flex items-center gap-1">
              {constellation.map((item, idx) => {
                const active = item.key === selectedDate;
                return (
                  <button
                    key={`${item.key}-${item.role}-${idx}`}
                    type="button"
                    onClick={() => setSelectedDate(item.key)}
                    className={`w-7 h-7 rounded-full flex items-center justify-center text-[14px] cursor-pointer transition-transform hover:scale-125 shrink-0 ${active ? "scale-115" : ""}`}
                    style={{ backgroundColor: active ? "var(--veil-accent-soft)" : "transparent" }}
                    title={`${formatChineseDate(item.key)} · ${item.role === "user" ? userName : peterName}`}
                  >
                    {item.emoji}
                  </button>
                );
              })}
            </div>
          </div>
        )}
        <button
          type="button"
          onClick={() => setShowChatHeatmap((v) => !v)}
          className="inline-flex items-center gap-1.5 text-[11px] cursor-pointer transition-opacity shrink-0 hover:opacity-90"
          style={{ ...VEIL_MUTED, opacity: showChatHeatmap ? 1 : 0.45 }}
        >
          <span>少</span>
          <span className="inline-flex items-center gap-1">
            {[1, 2, 3, 4].map((t) => <span key={t} className="w-2.5 h-2.5 rounded-[4px]" style={{ backgroundColor: HEAT_BG[t] }} />)}
          </span>
          <span>多</span>
        </button>
      </div>
    </div>
  );
}
