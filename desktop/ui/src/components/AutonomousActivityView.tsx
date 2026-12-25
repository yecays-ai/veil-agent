import { useEffect, useMemo, useRef, useState } from "react";
import { ChevronLeft, RefreshCw, Square, Terminal } from "lucide-react";
import { api } from "../liveChat";
import { parse as parseNowhere } from "./nowhereActivity.js";
import {
  HairlineSwitch,
  VEIL_ACCENT_STYLE,
  VEIL_MUTED,
  VEIL_PANEL_STYLE,
  formatShortTime,
  useAsyncTask,
} from "./uiPrimitives";

type ToolActivity = {
  call_id: string;
  request_id?: string;
  canonical_tool?: string;
  autonomy_run_id?: string;
  tool: string;
  tool_input?: string;
  detail?: string;
  state?: string;
  result_state?: string;
  source?: string;
  category?: string;
  started_at?: string;
  finished_at?: string;
  tool_input_truncated?: boolean;
  path?: string;
  screen_pop_state?: string;
};

type ActivityRun = {
  started_at?: string;
  finished_at?: string;
  result?: string;
  result_reason?: string;
  decision?: string;
  note?: string;
  deferred_thought?: string;
  current_focus?: string;
  next_step?: string;
  lab_files_changed?: string[];
  cost_cny?: number | string;
  foreground?: { application?: string; title?: string };
};

type Snapshot = {
  activity_enabled?: boolean;
  glance_enabled?: boolean;
  quiet_enabled?: boolean;
  quiet_hours?: string | null;
  next_wake_at?: string | null;
  glance_next_at?: string | null;
  wakes_today?: number;
  daily_max_runs?: number;
  autonomy_busy?: boolean;
  busy?: boolean;
  ready?: boolean;
  stopped?: boolean;
  tool_activity?: ToolActivity[];
  activity_history?: ActivityRun[];
  glance_activity?: ActivityRun[];
  active_background_jobs?: number;
  active_subagents?: number;
};

type Approval = {
  id: string;
  status: string;
  kind: string;
  prompt: string;
  created_at?: string;
  expires_at?: string;
  amount_cny?: string;
};

interface Props {
  mode: "desktop" | "mobile";
  snapshot?: Snapshot | null;
  detached?: boolean;
  approvals?: Approval[];
  approvalError?: string;
  onRefreshApprovals: () => void;
  onDecideApproval: (id: string, decision: "approved" | "denied") => Promise<void>;
  onBackMobile?: () => void;
}

const when = (s?: string | null) => formatShortTime(s || undefined, true);

const FILTERS = [
  ["all", "全部"],
  ["autonomy", "自主"],
  ["tool", "工具"],
  ["memory", "记忆"],
  ["glance", "瞄一眼"],
  ["long_task", "长期"],
] as const;

function runRows(items: ActivityRun[] = [], category: "autonomy" | "glance"): ToolActivity[] {
  const title = category === "autonomy" ? "自主活动" : "瞄一眼";
  return items.map((r, i) => ({
    call_id: `${category}:${r.started_at || i}`,
    tool: title,
    category,
    source: title,
    started_at: r.started_at,
    finished_at: r.finished_at,
    state: r.result === "完成" ? "成功" : r.result,
    detail: [
      r.foreground && [r.foreground.application, r.foreground.title].filter(Boolean).join(" · "),
      r.result_reason,
      r.note || r.decision,
      r.deferred_thought,
      r.current_focus,
      r.next_step,
      r.lab_files_changed?.join("\n"),
      r.cost_cny != null ? `¥${r.cost_cny}` : "",
    ]
      .filter(Boolean)
      .join("\n"),
  }));
}

const activityKey = (row: ToolActivity) => `${row.request_id || ""}:${row.call_id}`;
const activityFailed = (row: ToolActivity) => row.state === "被拒绝" || row.state === "失败";
const activityStatus = (row: ToolActivity) => row.screen_pop_state || row.state || row.result_state || "进行中";
const pillButton = "rounded-full px-3 py-1.5 text-[12px] cursor-pointer transition-colors";
const darkButton = "rounded-lg p-2 hover:bg-white/10 cursor-pointer";

function ExpandablePre({
  text,
  max,
  expanded,
  onToggle,
  color,
  truncatedSuffix = false,
}: {
  text: string;
  max: number;
  expanded: boolean;
  onToggle: () => void;
  color: string;
  truncatedSuffix?: boolean;
}) {
  const clipped = text.length > max && !expanded;
  return (
    <div>
      <pre className="whitespace-pre-wrap break-all" style={{ color }}>
        {clipped ? `${text.slice(0, max).trimEnd()} …` : text}
        {!clipped && truncatedSuffix ? " …" : ""}
      </pre>
      {(clipped || expanded) && (
        <button
          type="button"
          onClick={onToggle}
          className="text-[11px] underline cursor-pointer mt-0.5"
          style={{ color: "#D4B176" }}
        >
          {expanded ? "收起" : "展开全部"}
        </button>
      )}
    </div>
  );
}

export function AutonomousActivityView({
  mode,
  snapshot,
  detached = false,
  approvals = [],
  approvalError,
  onRefreshApprovals,
  onDecideApproval,
  onBackMobile,
}: Props) {
  const [filter, setFilter] = useState("all");
  const [selected, setSelected] = useState<string | null>(null);
  const [mobileTab, setMobileTab] = useState<"timeline" | "terminal">("timeline");
  const [frozenRows, setFrozenRows] = useState<ToolActivity[] | null>(null);
  const [expandedTerminal, setExpandedTerminal] = useState<Record<string, boolean>>({});
  const task = useAsyncTask();

  const rows = useMemo(
    () =>
      [
        ...(snapshot?.tool_activity || []),
        ...runRows(snapshot?.activity_history, "autonomy"),
        ...runRows(snapshot?.glance_activity, "glance"),
      ].sort((a, b) => (b.started_at || b.finished_at || "").localeCompare(a.started_at || a.finished_at || "")),
    [snapshot?.tool_activity, snapshot?.activity_history, snapshot?.glance_activity],
  );

  const visible =
    filter === "all"
      ? rows
      : rows.filter((r) => r.category === filter || (filter === "autonomy" && r.source === "自主活动"));
  const liveRows = frozenRows ?? rows;
  const chosen = selected ? liveRows.find((r) => activityKey(r) === selected) : null;
  const terminalRows = chosen ? [chosen] : liveRows;

  const change = (path: string, body: unknown) =>
    task.run(async () => {
      await api(path, body);
      onRefreshApprovals();
    });

  const choose = (row: ToolActivity) => {
    setSelected(activityKey(row));
    if (mode === "mobile") setMobileTab("terminal");
  };

  const refresh = () => {
    setSelected(null);
    setFrozenRows(null);
    onRefreshApprovals();
  };

  const toggleExpand = (key: string) => setExpandedTerminal((s) => ({ ...s, [key]: !s[key] }));
  const runStatus = (enabled?: boolean, next?: string | null) =>
    enabled ? (next ? `下次 ${when(next)}` : "已开启") : "已关闭";

  const toggleRows = [
    ["自主活动", "/api/activity", snapshot?.activity_enabled, runStatus(snapshot?.activity_enabled, snapshot?.next_wake_at)],
    ["主动瞄一眼", "/api/glance", snapshot?.glance_enabled, runStatus(snapshot?.glance_enabled, snapshot?.glance_next_at)],
    ["夜间安静", "/api/quiet-hours", snapshot?.quiet_enabled, snapshot?.quiet_hours || null],
  ] as const;
  const serviceStateText = snapshot?.stopped ? "服务已停止" : snapshot?.ready ? "服务运行中" : "连接中";
  const canStop = !detached && Boolean(
    snapshot?.busy || snapshot?.autonomy_busy ||
    (snapshot?.active_background_jobs || 0) > 0 || (snapshot?.active_subagents || 0) > 0
  );
  const compact = mode === "mobile";
  const toggleList = toggleRows.map(([label, path, enabled, detail]) => (
    <div
      key={path}
      className={`flex items-center justify-between ${compact ? "gap-3 py-3" : "gap-4 py-3.5"}`}
      style={compact ? { borderColor: "var(--veil-hairline)" } : { borderBottom: "1px solid var(--veil-hairline)" }}
    >
      <div className={`min-w-0 flex items-baseline ${compact ? "gap-2" : "gap-3"}`}>
        <span className={`${compact ? "text-[13.5px]" : "text-[14px]"} font-medium`} style={{ color: "var(--veil-ink)" }}>{label}</span>
        {detail && <span className={`${compact ? "text-[11.5px]" : "text-[12px]"} truncate`} style={VEIL_MUTED}>{detail}</span>}
      </div>
      <HairlineSwitch
        checked={!!enabled}
        disabled={!snapshot || task.busy || !!snapshot.stopped || (path === "/api/quiet-hours" && !snapshot.quiet_hours)}
        ariaLabel={label}
        onChange={() => void change(path, { enabled: !enabled })}
      />
    </div>
  ));

  const rhythm = !compact && (
    <section aria-label="自主活动设置">
      {toggleList}
      <div className="pt-3 flex items-center justify-between text-[12px]" style={VEIL_MUTED}>
        <span>
          {serviceStateText}
          {snapshot?.wakes_today != null && snapshot.daily_max_runs != null && ` · ${snapshot.wakes_today}/${snapshot.daily_max_runs}`}
        </span>
        {canStop && (
          <button
            type="button"
            className={pillButton}
            style={{ color: "var(--veil-danger)" }}
            disabled={task.busy}
            onClick={() => void change("/api/stop", {})}
          >
            <Square size={12} className="inline mr-1" />
            停止本轮
          </button>
        )}
      </div>
    </section>
  );

  const terminal = (!compact || mobileTab === "terminal") && (
    <section className="veil-terminal rounded-[22px] flex flex-col overflow-hidden flex-1 min-h-[290px]" aria-label="工具执行记录">
      <div className="veil-terminal-head px-4 py-2.5 flex items-center justify-between gap-2 shrink-0">
        <div className="flex items-center gap-2.5 min-w-0">
          <div className="flex gap-1.5" aria-hidden="true">
            {["#D4857A", "#DFBA82", "#8FB39A"].map((bg) => (
              <span key={bg} className="w-2.5 h-2.5 rounded-full" style={{ background: bg }} />
            ))}
          </div>
          <span className="font-mono-num text-[11.5px]" style={{ color: "#E8DFD2" }}>工具执行记录</span>
        </div>
        <div className="flex items-center" style={{ color: "#CFC4B6" }}>
          <button type="button" className={darkButton} onClick={() => setFrozenRows((c) => (c ? null : rows))}>
            {frozenRows ? "继续" : "暂停"}
          </button>
          <button type="button" className={darkButton} onClick={refresh} aria-label="返回最新记录">
            <RefreshCw size={14} />
          </button>
        </div>
      </div>
      <div className="flex-1 overflow-y-auto veil-scroll px-4 py-4 font-mono-num text-[11.5px] leading-[1.78] select-text" role="log">
        {terminalRows.length === 0 ? (
          <span style={{ color: "#8B8177" }}>暂无工具记录</span>
        ) : (
          terminalRows.slice(0, 60).map((row) => {
            const key = activityKey(row);
            const parsed = parseNowhere(row, liveRows);
            return (
              <div key={key} className="mb-4">
                <div style={{ color: "#E4BF85" }}>{when(row.started_at)} · {row.tool}</div>
                {row.path && <div style={{ color: "#C7BEB3" }}>{row.path}</div>}
                {parsed?.kind === "say" && (
                  <blockquote className="py-1 whitespace-pre-wrap" style={{ color: "#F0E8DC" }}>
                    {parsed.text}{parsed.truncated ? " …" : ""}
                  </blockquote>
                )}
                {parsed?.kind === "quotes" &&
                  parsed.quotes?.map((quote, i) => (
                    <blockquote key={i} className="my-2 pl-2 border-l border-current whitespace-pre-wrap" style={{ color: "#F0E8DC" }}>
                      {quote.text}
                      <small className="block" style={{ color: "#C7BEB3" }}>
                        {[quote.place, quote.sim_time].filter(Boolean).join(" · ")}
                      </small>
                    </blockquote>
                  ))}
                {parsed?.kind === "quotes" && !!parsed.duplicateCount && (
                  <small>已略过 {parsed.duplicateCount} 条本次已展示的原话</small>
                )}
                {parsed?.kind === "bury" && (
                  <div className="my-2 whitespace-pre-wrap" style={{ color: "#F0E8DC" }}>
                    {[parsed.name, parsed.description, parsed.note, parsed.source, parsed.buried_at].filter(Boolean).join("\n")}
                  </div>
                )}
                {!parsed && row.tool_input && (
                  <ExpandablePre
                    text={row.tool_input}
                    max={220}
                    expanded={!!expandedTerminal[`${key}:in`]}
                    onToggle={() => toggleExpand(`${key}:in`)}
                    color="#F0E8DC"
                    truncatedSuffix={row.tool_input_truncated}
                  />
                )}
                {parsed && row.detail && (
                  <details>
                    <summary className="cursor-pointer" style={{ color: "#9C9287" }}>原始工具结果</summary>
                    <pre className="whitespace-pre-wrap break-words max-h-[180px] overflow-y-auto veil-scroll">{row.detail}</pre>
                  </details>
                )}
                {!parsed && row.detail && (
                  <ExpandablePre
                    text={row.detail}
                    max={280}
                    expanded={!!expandedTerminal[`${key}:out`]}
                    onToggle={() => toggleExpand(`${key}:out`)}
                    color={activityFailed(row) ? "#E58E87" : "#C7BEB3"}
                  />
                )}
                <div style={{ color: "#98C7A6" }}>{activityStatus(row)}</div>
              </div>
            );
          })
        )}
      </div>
    </section>
  );

  const timeline = !compact && (
    <section className="flex flex-col min-h-0 flex-1" aria-label="近期轨迹">
      <div className="flex items-center justify-between gap-4 pb-3 shrink-0" style={{ borderBottom: "1px solid var(--veil-hairline)" }}>
        <div className="flex gap-4 overflow-x-auto veil-no-scrollbar">
          {FILTERS.map(([key, label]) => (
            <button
              type="button"
              key={key}
              onClick={() => setFilter(key)}
              className="pb-1 text-[13px] whitespace-nowrap cursor-pointer"
              style={{
                color: filter === key ? "var(--veil-ink)" : "var(--veil-ink-muted)",
                fontWeight: filter === key ? 600 : 400,
              }}
            >
              {label}
            </button>
          ))}
        </div>
        <span className="text-[12px] shrink-0" style={{ color: "var(--veil-ink-faint)" }}>{visible.length}</span>
      </div>
      <div className="flex-1 overflow-y-auto veil-scroll pt-2 pr-1">
        {!visible.length ? (
          <p className="py-16 text-center text-[13px]" style={VEIL_MUTED}>暂无记录</p>
        ) : (
          visible.map((row) => {
            const key = activityKey(row);
            return (
              <button
                key={key}
                type="button"
                onClick={() => choose(row)}
                className="w-full text-left rounded-[14px] px-3.5 py-4 hover:bg-black/[.025] cursor-pointer"
                style={{
                  borderBottom: "1px solid var(--veil-hairline)",
                  background: selected === key ? "var(--veil-surface)" : "transparent",
                }}
              >
                <div className="flex items-baseline justify-between gap-3">
                  <span className="text-[11.5px] shrink-0" style={{ color: "var(--veil-ink-faint)" }}>{when(row.started_at)}</span>
                  <strong className="text-[14px] min-w-0 flex-1 truncate" style={{ color: "var(--veil-ink)" }}>{row.tool}</strong>
                  <span className="text-[11.5px]" style={{ color: activityFailed(row) ? "var(--veil-danger)" : "var(--veil-accent)" }}>
                    {activityStatus(row)}
                  </span>
                </div>
                <div className="text-[12px] mt-1" style={VEIL_MUTED}>{row.source}</div>
              </button>
            );
          })
        )}
      </div>
    </section>
  );

  const mobileGroups = useMemo(() => {
    if (!compact) return [];
    const todayIso = new Date().toISOString().slice(0, 10);
    const map = new Map<string, { dayKey: string; label: string; isToday: boolean; items: ToolActivity[] }>();
    for (const row of visible) {
      const iso = (row.started_at || row.finished_at || "").slice(0, 10);
      const dayKey = /^\d{4}-\d{2}-\d{2}$/.test(iso) ? iso : "recent";
      let bucket = map.get(dayKey);
      if (!bucket) {
        const isToday = dayKey === todayIso;
        const label =
          dayKey === "recent"
            ? "最近"
            : isToday
              ? `今天 · ${dayKey.slice(5).replace("-", ".")}`
              : `${Number(dayKey.slice(5, 7))}月${Number(dayKey.slice(8, 10))}日`;
        bucket = { dayKey, label, isToday, items: [] };
        map.set(dayKey, bucket);
      }
      bucket.items.push(row);
    }
    return [...map.values()];
  }, [visible, compact]);

  const mobileTimeline = compact && mobileTab === "timeline" && (
    <div
      className="flex-1 min-h-0 overflow-y-auto veil-scroll space-y-4 pt-1"
      style={{ paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 28px)" }}
    >
      {/* Editorial Hero Summary Card (deepened theme accent across all 4 themes) */}
      <section className="veil-accent-hero rounded-[24px] px-5 py-4.5 flex items-center justify-between gap-4">
        <div>
          <div className="flex items-center gap-1.5 text-[11px] opacity-80">
            <span className="w-1.5 h-1.5 rounded-full" style={{ backgroundColor: snapshot?.stopped ? "#F2A89D" : snapshot?.ready ? "#C8E8C5" : "currentColor" }} />
            <span>{serviceStateText}</span>
          </div>
          <div className="mt-1.5 flex items-baseline gap-1.5">
            <span className="font-editorial text-[36px] leading-none font-semibold tabular-nums">{rows.length}</span>
            <span className="text-[12px] opacity-80">条轨迹</span>
          </div>
        </div>
        <div className="text-right space-y-1.5">
          <div className={snapshot?.wakes_today != null && snapshot.daily_max_runs != null ? "font-mono-num text-[12px] opacity-90" : "text-[12px] opacity-90"}>
            {snapshot?.wakes_today != null && snapshot.daily_max_runs != null
              ? `今日唤醒 ${snapshot.wakes_today} / ${snapshot.daily_max_runs}`
              : snapshot?.activity_enabled ? "自主陪伴已开启" : "静默陪伴中"}
          </div>
          <div className="text-[11px] opacity-72">
            {snapshot?.next_wake_at ? `下次 ${when(snapshot.next_wake_at)}` : "点击轨迹卡片查看详情"}
          </div>
          {canStop && (
            <button
              type="button"
              disabled={task.busy}
              onClick={() => void change("/api/stop", {})}
              className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full text-[11px] font-medium cursor-pointer"
              style={{ backgroundColor: "rgba(255, 255, 255, 0.18)", color: "inherit" }}
            >
              <Square size={10} />
              <span>停止本轮</span>
            </button>
          )}
        </div>
      </section>

      {/* Compact Grouped Switch Card */}
      <section className="veil-card-strong rounded-[20px] px-4 divide-y" style={{ borderColor: "var(--veil-hairline)" }} aria-label="自主活动设置">
        {toggleList}
      </section>

      {/* Filter Pills */}
      <div className="flex items-center gap-1.5 overflow-x-auto veil-no-scrollbar pb-0.5">
        {FILTERS.map(([key, label]) => {
          const active = filter === key;
          return (
            <button
              type="button"
              key={key}
              onClick={() => setFilter(key)}
              className="px-3 h-7 rounded-full text-[12px] font-medium whitespace-nowrap shrink-0 cursor-pointer transition-colors"
              style={{
                backgroundColor: active ? "var(--veil-accent)" : "var(--veil-surface-strong)",
                color: active ? "var(--veil-accent-ink)" : "var(--veil-ink-secondary)",
                border: active ? "1px solid transparent" : "1px solid var(--veil-border)",
              }}
            >
              {label}
            </button>
          );
        })}
      </div>

      {/* Editorial Vertical Timeline */}
      {!mobileGroups.length ? (
        <p className="py-14 text-center text-[13px]" style={VEIL_MUTED}>暂无轨迹记录</p>
      ) : (
        <div className="relative pl-5 space-y-5">
          <span
            aria-hidden="true"
            className="absolute left-[7px] top-2 bottom-4 w-px"
            style={{ backgroundColor: "var(--veil-border-strong)" }}
          />
          {mobileGroups.map((grp, gIdx) => (
            <div key={grp.dayKey} className="space-y-3">
              <div className="relative flex items-center gap-2.5">
                <span
                  aria-hidden="true"
                  className="absolute -left-5 w-3.5 h-3.5 rounded-full flex items-center justify-center"
                  style={{
                    backgroundColor: grp.isToday ? "var(--veil-accent)" : "var(--veil-ink)",
                    boxShadow: grp.isToday ? "0 0 0 3px var(--veil-accent-soft)" : "none",
                  }}
                >
                  {grp.isToday && <span className="w-1.5 h-1.5 rounded-full bg-white" />}
                </span>
                <span
                  className={
                    grp.isToday
                      ? "px-2.5 py-0.5 rounded-full text-[11.5px] font-medium"
                      : "font-editorial text-[16px] font-semibold"
                  }
                  style={grp.isToday ? VEIL_ACCENT_STYLE : { color: "var(--veil-ink)" }}
                >
                  {grp.label}
                </span>
                <span className="flex-1 border-t border-dashed" style={{ borderColor: "var(--veil-hairline)" }} />
                <span className="font-mono-num text-[11px]" style={{ color: "var(--veil-ink-faint)" }}>{grp.items.length}</span>
              </div>

              <div className="space-y-2.5">
                {grp.items.map((row, rIdx) => {
                  const key = activityKey(row);
                  const failed = activityFailed(row);
                  const status = activityStatus(row);
                  const isFeatured = gIdx === 0 && rIdx === 0;
                  const timeText = when(row.started_at);
                  const snippet = row.detail?.split("\n")[0]?.trim();
                  return (
                    <div key={key} className="relative">
                      <span
                        aria-hidden="true"
                        className="absolute -left-[16.5px] top-4 w-2 h-2 rounded-full"
                        style={{ backgroundColor: failed ? "var(--veil-danger)" : isFeatured ? "var(--veil-accent)" : "var(--veil-ink-muted)" }}
                      />
                      <button
                        type="button"
                        onClick={() => choose(row)}
                        className={`w-full text-left rounded-[20px] px-4 py-3 cursor-pointer veil-press transition-all ${isFeatured ? "veil-accent-hero" : ""}`}
                        style={isFeatured ? undefined : { ...VEIL_PANEL_STYLE, boxShadow: "var(--veil-shadow-bubble)", color: "var(--veil-ink)" }}
                      >
                        <div className="flex items-center justify-between gap-2 text-[11px]">
                          <span className={`font-mono-num truncate ${isFeatured ? "opacity-80" : ""}`} style={isFeatured ? undefined : VEIL_MUTED}>
                            {timeText}{row.source ? ` · ${row.source}` : ""}
                          </span>
                          <span
                            className="px-2 py-0.5 rounded-full text-[10.5px] font-medium shrink-0"
                            style={{
                              backgroundColor: failed ? "rgba(184, 75, 67, 0.16)" : isFeatured ? "rgba(255, 255, 255, 0.18)" : "var(--veil-accent-soft)",
                              color: failed ? "var(--veil-danger)" : isFeatured ? "inherit" : "var(--veil-accent)",
                            }}
                          >
                            {status}
                          </span>
                        </div>
                        <div className="mt-1 text-[14.5px] font-semibold truncate">{row.tool}</div>
                        {snippet && (
                          <p className={`mt-1 text-[12px] line-clamp-2 leading-relaxed ${isFeatured ? "opacity-85" : ""}`} style={isFeatured ? undefined : { color: "var(--veil-ink-secondary)" }}>
                            {snippet}
                          </p>
                        )}
                      </button>
                    </div>
                  );
                })}
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );

  return (
    <div
      className={
        mode === "mobile"
          ? "flex-1 flex flex-col min-h-0 px-4 pt-1.5 pb-2"
          : "flex-1 min-h-0 flex flex-col px-8 lg:px-12 pt-4 pb-8 max-w-[1320px] w-full mx-auto overflow-hidden"
      }
    >
      <header className={`flex items-center justify-between gap-2 shrink-0 ${mode === "mobile" ? "pb-2.5" : "pb-5"}`}>
        <div className="flex items-center gap-1 min-w-0">
          {mode === "mobile" && onBackMobile && (
            <button
              type="button"
              onClick={onBackMobile}
              aria-label="返回主页"
              className="w-8 h-8 -ml-1.5 rounded-full inline-flex items-center justify-center cursor-pointer veil-press"
              style={{ color: "var(--veil-accent)" }}
            >
              <ChevronLeft size={21} strokeWidth={2.1} />
            </button>
          )}
          <h1 className={mode === "mobile" ? "font-editorial text-[22px] font-semibold truncate" : "font-editorial text-[28px] font-medium"} style={{ color: "var(--veil-ink)" }}>
            自主活动
          </h1>
        </div>
        <div className="flex items-center gap-1.5 shrink-0">
          {mode === "mobile" && (
            <div className="inline-flex items-center p-0.5 rounded-full" style={{ backgroundColor: "var(--veil-surface-muted)", border: "1px solid var(--veil-hairline)" }}>
              {([["timeline", "时间线"], ["terminal", "终端"]] as const).map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  onClick={() => setMobileTab(id)}
                  className="px-2.5 h-7 rounded-full text-[11.5px] font-medium cursor-pointer transition-all inline-flex items-center gap-1"
                  style={mobileTab === id ? VEIL_ACCENT_STYLE : { backgroundColor: "transparent", color: "var(--veil-ink-muted)" }}
                >
                  {id === "terminal" && <Terminal size={11} />}
                  <span>{label}</span>
                </button>
              ))}
            </div>
          )}
          <button
            type="button"
            onClick={refresh}
            aria-label="刷新申请列表"
            className="w-8 h-8 rounded-full inline-flex items-center justify-center cursor-pointer veil-press"
            style={{ backgroundColor: "var(--veil-surface-strong)", border: "1px solid var(--veil-border)", color: "var(--veil-ink-secondary)" }}
          >
            <RefreshCw size={14} />
          </button>
        </div>
      </header>
      {task.error && (
        <div role="alert" className="text-sm py-2" style={{ color: "var(--veil-danger)" }}>
          读取或操作失败：{task.error}
        </div>
      )}
      <PendingApprovalCards
        approvals={approvals}
        error={approvalError}
        onDecide={onDecideApproval}
      />
      {mode === "mobile" ? (
        mobileTab === "timeline" ? (
          mobileTimeline
        ) : (
          <div
            className="flex-1 min-h-0 flex flex-col pt-1"
            style={{ paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 16px)" }}
          >
            {terminal}
          </div>
        )
      ) : (
        <div className="flex-1 min-h-0 grid grid-cols-1 lg:grid-cols-12 gap-10">
          <div className="lg:col-span-5 flex flex-col gap-6 min-h-0">
            {rhythm}
            {terminal}
          </div>
          <div className="lg:col-span-7 flex flex-col min-h-0">{timeline}</div>
        </div>
      )}
    </div>
  );
}

export function PendingApprovalCards({
  approvals,
  error,
  onDecide,
  target,
}: {
  approvals: Approval[];
  error?: string;
  onDecide: (id: string, decision: "approved" | "denied") => Promise<void>;
  target?: string | null;
}) {
  const decisionTask = useAsyncTask(true);

  useEffect(() => {
    if (target) {
      document.querySelector<HTMLElement>(`[data-approval-id="${CSS.escape(target)}"]`)?.scrollIntoView({ block: "nearest" });
    }
  }, [target, approvals.length]);

  if (!approvals.length && !error && !decisionTask.error) return null;

  return (
    <div className="shrink-0 max-h-[35vh] overflow-y-auto veil-scroll space-y-2 px-2">
      {(error || decisionTask.error) && (
        <p className="text-xs" style={{ color: "var(--veil-danger)" }}>{decisionTask.error || error}</p>
      )}
      {approvals.map((approval) => (
        <article key={approval.id} data-approval-id={approval.id} className="p-3 rounded-2xl" style={VEIL_PANEL_STYLE}>
          <div className="text-xs" style={VEIL_MUTED}>
            {approval.kind === "budget"
              ? `预算申请 ¥${approval.amount_cny || ""}`
              : approval.kind === "enable"
                ? "申请开启"
                : "待你决定"}{" "}
            · {when(approval.expires_at)} 到期
          </div>
          <p className="text-sm mt-1 whitespace-pre-wrap">{approval.prompt}</p>
          <div className="flex justify-end gap-2 mt-2">
            {(["denied", "approved"] as const).map((decision) => (
              <button
                key={decision}
                disabled={decisionTask.busy}
                className="px-3 py-1.5 rounded-full text-xs cursor-pointer"
                style={decision === "approved" ? VEIL_ACCENT_STYLE : { background: "var(--veil-surface-muted)", color: "var(--veil-ink)" }}
                onClick={() => void decisionTask.run(() => onDecide(approval.id, decision))}
              >
                {decision === "approved" ? (approval.kind === "enable" ? "同意开启" : "同意一次") : "拒绝"}
              </button>
            ))}
          </div>
        </article>
      ))}
    </div>
  );
}

// One approval owner for chat and activity, including notifications outside the active window.
export function usePendingApprovals(enabled: boolean, notify: boolean) {
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [approvalError, setApprovalError] = useState("");
  const primed = useRef(false);
  const seenApprovals = useRef(new Set<string>());
  const approvalSequence = useRef(0);

  async function refreshApprovals() {
    const seq = ++approvalSequence.current;
    try {
      const { items } = await api<{ items: Approval[] }>("/api/pending-approvals");
      if (seq !== approvalSequence.current) return;
      const pending = items.filter((item) => item.status === "pending");
      const fresh = pending.filter((item) => !seenApprovals.current.has(item.id));
      if (notify && primed.current && fresh.length && !document.hasFocus()) {
        void window.veilDesktop.notifyApproval?.(fresh[0]);
      }
      primed.current = true;
      seenApprovals.current = new Set(pending.map((item) => item.id));
      setApprovals(pending);
      setApprovalError("");
    } catch {
      if (seq === approvalSequence.current) setApprovalError("没能读取最新申请，请重试");
    }
  }

  useEffect(() => {
    if (!enabled) return;
    void refreshApprovals();
    const timer = setInterval(refreshApprovals, 10000);
    return () => {
      clearInterval(timer);
      approvalSequence.current++;
    };
  }, [enabled]);

  async function decideApproval(id: string, decision: "approved" | "denied") {
    await api("/api/pending-approvals", { id, decision });
    setApprovals((old) => old.filter((item) => item.id !== id));
    void refreshApprovals();
  }

  return { approvals, approvalError, refreshApprovals, decideApproval };
}
