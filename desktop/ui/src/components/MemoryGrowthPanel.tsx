import { useState } from "react";
import { api } from "../liveChat";
import {
  errorText,
  field,
  format as stamp,
  hairlineBottom,
  MemoryButton,
  MemoryMarkdownReport,
  muted,
  surface,
  useLatestSeq,
} from "./MemoryUi";

export type Growth = {
  days?: { date: string; added?: number; updated?: number }[];
  summary?: {
    from_date?: string;
    to_date?: string;
    last_updated_at?: string;
    history_incomplete?: boolean;
    history_incomplete_reason?: string;
  };
};
type DayChanges = {
  date: string;
  changes?: { kind_label?: string; title?: string; memory_id?: string; time?: string; summary?: string }[];
  maintenance_logs?: { time?: string; operation?: string; status?: string }[];
};

const RANGE_LABELS = { today: "今天", "7d": "7 天", "30d": "30 天", custom: "自定义" } as const;

export function MemoryGrowthPanel({ initialGrowth, restricted = false }: { initialGrowth?: Growth | null; restricted?: boolean }) {
  const [range, setRange] = useState<"today" | "7d" | "30d" | "custom">("7d");
  const [growth, setGrowth] = useState<Growth | null | undefined>(undefined);
  const [growthLoading, setGrowthLoading] = useState(false);
  const [dayDetails, setDayDetails] = useState<DayChanges | null>(null);
  const [growthReport, setGrowthReport] = useState("");
  const [growthFrom, setGrowthFrom] = useState("");
  const [growthTo, setGrowthTo] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const growthSeq = useLatestSeq();
  const daySeq = useLatestSeq();
  const reportSeq = useLatestSeq();

  async function loadGrowth(key: typeof range) {
    if (restricted) return;
    setRange(key);
    setGrowthReport("");
    reportSeq.invalidate();
    setDayDetails(null);
    daySeq.invalidate();
    const seq = growthSeq.next();
    setGrowth(null);
    if (key === "custom" && (!growthFrom || !growthTo || growthFrom > growthTo)) return setGrowthLoading(false);
    setGrowthLoading(true);
    setError("");
    try {
      const params = new URLSearchParams({ range: key });
      if (key === "custom") { params.set("from_date", growthFrom); params.set("to_date", growthTo); }
      const data = await api<Growth>("/api/brain/growth?" + params);
      if (growthSeq.isCurrent(seq)) setGrowth(data || null);
    } catch (e) {
      if (growthSeq.isCurrent(seq)) setError(errorText(e));
    } finally {
      if (growthSeq.isCurrent(seq)) setGrowthLoading(false);
    }
  }

  async function openDay(date: string) {
    if (restricted) return;
    const seq = daySeq.next();
    setDayDetails(null);
    try {
      const data = await api<DayChanges>("/api/brain/day-changes?" + new URLSearchParams({ date }));
      if (daySeq.isCurrent(seq)) setDayDetails(data);
    } catch (e) {
      if (daySeq.isCurrent(seq)) setError(errorText(e));
    }
  }

  async function makeGrowthReport(fmt = "full") {
    const period = currentGrowth?.summary;
    if (restricted || !period?.from_date || !period.to_date) return;
    const seq = reportSeq.next();
    setGrowthReport("");
    try {
      const data = await api<{ markdown: string }>(
        "/api/brain/growth-report?" + new URLSearchParams({ from_date: period.from_date, to_date: period.to_date, format: fmt, include_content: "1", include_health: "0" }),
      );
      if (reportSeq.isCurrent(seq)) setGrowthReport(data.markdown || "");
    } catch (e) {
      if (reportSeq.isCurrent(seq)) setError(errorText(e));
    }
  }

  const currentGrowth = growth === undefined && range === "7d" ? initialGrowth : growth;
  const shown = currentGrowth?.days || [];
  const dayTotal = (day: NonNullable<Growth["days"]>[number]) =>
    typeof day.added === "number" && typeof day.updated === "number" ? day.added + day.updated : undefined;
  const high = Math.max(1, ...shown.map((day) => dayTotal(day) ?? 0));

  return (
    <section>
      {(error || notice) && <p className="text-xs" style={muted} role={error ? "alert" : "status"}>{error || notice}</p>}
      <div className="flex items-center justify-between">
        <h2 className="font-editorial text-[20px]">记忆变化</h2>
        <div className="flex gap-1">
          {(restricted ? (["7d"] as const) : (["today", "7d", "30d", "custom"] as const)).map((r) => (
            <MemoryButton key={r} active={range === r} onClick={() => void loadGrowth(r)}>{RANGE_LABELS[r]}</MemoryButton>
          ))}
        </div>
      </div>

      {!restricted && range === "custom" && (
        <div className="flex flex-wrap gap-2 mt-3">
          <input type="date" aria-label="增长开始日期" className={field} style={surface} value={growthFrom} onChange={(e) => setGrowthFrom(e.target.value)} />
          <input type="date" aria-label="增长结束日期" className={field} style={surface} value={growthTo} onChange={(e) => setGrowthTo(e.target.value)} />
          <MemoryButton onClick={() => void loadGrowth("custom")}>查看范围</MemoryButton>
        </div>
      )}

      {currentGrowth?.summary?.history_incomplete && (
        <p className="text-xs mt-2" role="status" style={muted}>
          历史记录不完整：{currentGrowth.summary.history_incomplete_reason || "部分变化无法精确重建"}
        </p>
      )}
      <p className="text-xs mt-2" style={muted}>
        {growthLoading
          ? "读取更新记录中…"
          : !currentGrowth
            ? "无法读取更新记录"
            : currentGrowth.summary?.last_updated_at
              ? `最后更新 ${stamp(currentGrowth.summary.last_updated_at)}`
              : "暂无更新记录"}
      </p>

      {growthLoading ? null : !currentGrowth ? (
        <p className="text-xs py-4" style={muted}>无法读取记忆增长数据</p>
      ) : shown.length ? (
        <div className="mt-5 flex items-end gap-1.5 h-24" aria-label="记忆变化图">
          {shown.map((day) => {
            const total = dayTotal(day);
            return (
              <button
                type="button"
                disabled={restricted}
                onClick={() => void openDay(day.date)}
                key={day.date}
                title={`${day.date} 新增 ${day.added ?? "未知"} 修订 ${day.updated ?? "未知"}`}
                className="flex-1 rounded-t-md"
                style={{
                  height: total === undefined ? "3%" : Math.max(3, (total / high) * 100) + "%",
                  background: "var(--veil-accent)",
                  opacity: total === undefined ? 0.15 : 0.65,
                }}
              />
            );
          })}
        </div>
      ) : (
        <p className="text-xs py-4" style={muted}>暂无记录</p>
      )}

      {!restricted && (
        <div className="mt-4 space-y-2">
          {([
            ["full", "生成增长报告"],
            ["summary", "生成摘要报告"],
          ] as const).map(([fmt, label]) => (
            <MemoryButton
              key={fmt}
              className={fmt === "summary" ? "ml-2" : ""}
              disabled={growthLoading || !currentGrowth?.summary?.from_date || !currentGrowth?.summary?.to_date}
              onClick={() => void makeGrowthReport(fmt)}
            >
              {label}
            </MemoryButton>
          ))}
          {growthReport && (
            <MemoryMarkdownReport
              title="增长报告"
              markdown={growthReport}
              defaultOpen
              surfaceWrap={false}
              onNotice={setNotice}
              onError={setError}
            />
          )}
          {dayDetails && (
            <div className="mt-3 rounded-[20px] p-4 sm:p-5 space-y-3" style={surface}>
              <div className="flex items-center justify-between gap-2 pb-2.5" style={hairlineBottom}>
                <div className="flex items-baseline gap-2">
                  <span className="font-mono-num text-[13.5px] font-semibold">{dayDetails.date}</span>
                  <span className="text-[12px]" style={muted}>实际变更{dayDetails.changes?.length ? ` · ${dayDetails.changes.length} 条` : ""}</span>
                </div>
                <button type="button" onClick={() => setDayDetails(null)} className="px-2.5 py-1 rounded-full text-[11.5px] cursor-pointer hover:bg-black/[0.04]" style={muted}>
                  收起
                </button>
              </div>
              {dayDetails.changes?.length ? (
                <div className="divide-y max-h-[300px] overflow-y-auto veil-scroll pr-1" style={{ borderColor: "var(--veil-hairline)" }}>
                  {dayDetails.changes.map((ch, i) => (
                    <div key={i} className="py-2.5 first:pt-0 last:pb-0 space-y-1">
                      <div className="flex items-center justify-between gap-2 flex-wrap">
                        <div className="flex items-center gap-2 min-w-0">
                          {ch.kind_label && (
                            <span className="px-2 py-0.5 rounded-full text-[11px] font-medium shrink-0" style={{ backgroundColor: "var(--veil-accent-soft)", color: "var(--veil-accent)" }}>
                              {ch.kind_label}
                            </span>
                          )}
                          <span className="text-[13px] font-medium break-words min-w-0">{ch.title || ch.memory_id || "记忆记录"}</span>
                        </div>
                        {ch.time && <span className="font-mono-num text-[11px] shrink-0" style={muted}>{stamp(ch.time)}</span>}
                      </div>
                      {ch.summary && <p className="text-[12px] leading-relaxed break-words pl-0.5" style={{ color: "var(--veil-ink-secondary)" }}>{ch.summary}</p>}
                    </div>
                  ))}
                </div>
              ) : (
                <p className="text-[12.5px]" style={muted}>当天没有记忆变更记录</p>
              )}
              {!!dayDetails.maintenance_logs?.length && (
                <details className="pt-2" style={{ borderTop: "1px solid var(--veil-hairline)" }}>
                  <summary className="text-[12px] cursor-pointer select-none" style={muted}>系统维护日志（{dayDetails.maintenance_logs.length}）</summary>
                  <div className="mt-2 space-y-1 text-[11.5px]" style={muted}>
                    {dayDetails.maintenance_logs.map((m, i) => (
                      <p key={i} className="break-words">{[stamp(m.time), m.operation, m.status].filter(Boolean).join(" · ")}</p>
                    ))}
                  </div>
                </details>
              )}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
