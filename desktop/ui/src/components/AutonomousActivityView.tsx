import { useEffect, useMemo, useRef, useState } from "react";
import { ChevronLeft, RefreshCw, Square, Terminal } from "lucide-react";
import { api } from "../liveChat";
import { parse as parseNowhere } from "./nowhereActivity.js";
import {
  HairlineSwitch,
  VEIL_ACCENT_STYLE,
  VEIL_MUTED,
  VEIL_PANEL_STYLE,
  errorMessage,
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

export type Approval = {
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
  onRefreshApprovals?: () => void;
  onDecideApproval?: (id: string, decision: "approved" | "denied") => Promise<void>;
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
      onRefreshApprovals?.();
    });

  const choose = (row: ToolActivity) => {
    setSelected(activityKey(row));
    if (mode === "mobile") setMobileTab("terminal");
  };

  const refresh = () => {
    setSelected(null);
    setFrozenRows(null);
    onRefreshApprovals?.();
  };

  const toggleExpand = (key: string) => setExpandedTerminal((s) => ({ ...s, [key]: !s[key] }));
  const runStatus = (enabled?: boolean, next?: string | null) =>
    enabled ? (next ? `下次 ${when(next)}` : "已开启") : "已关闭";

  const toggleRows = [
    ["自主活动", "/api/activity", snapshot?.activity_enabled, runStatus(snapshot?.activity_enabled, snapshot?.next_wake_at)],
    ["主动瞄一眼", "/api/glance", snapshot?.glance_enabled, runStatus(snapshot?.glance_enabled, snapshot?.glance_next_at)],
    ["夜间安静", "/api/quiet-hours", snapshot?.quiet_enabled, snapshot?.quiet_hours || null],
  ] as const;

  const rhythm = (
    <section aria-label="自主活动设置">
      {toggleRows.map(([label, path, enabled, detail]) => (
        <div key={path} className="flex items-center justify-between gap-4 py-3.5" style={{ borderBottom: "1px solid var(--veil-hairline)" }}>
          <div className="min-w-0 flex items-baseline gap-3">
            <span className="text-[14px] font-medium" style={{ color: "var(--veil-ink)" }}>{label}</span>
            {detail && <span className="text-[12px] truncate" style={VEIL_MUTED}>{detail}</span>}
          </div>
          <HairlineSwitch
            checked={!!enabled}
            disabled={!snapshot || task.busy || !!snapshot.stopped || (path === "/api/quiet-hours" && !snapshot.quiet_hours)}
            ariaLabel={label}
            onChange={() => void change(path, { enabled: !enabled })}
          />
        </div>
      ))}
      <div className="pt-3 flex items-center justify-between text-[12px]" style={VEIL_MUTED}>
        <span>
          {snapshot?.stopped ? "服务已停止" : snapshot?.ready ? "服务运行中" : "连接中"}
          {snapshot?.wakes_today != null && snapshot.daily_max_runs != null && ` · ${snapshot.wakes_today}/${snapshot.daily_max_runs}`}
        </span>
        {!detached &&
          (snapshot?.busy || snapshot?.autonomy_busy || (snapshot?.active_background_jobs || 0) > 0 || (snapshot?.active_subagents || 0) > 0) && (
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

  const terminal = (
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

  const timeline = (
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

  return (
    <div
      className={
        mode === "mobile"
          ? "flex-1 flex flex-col min-h-0 px-4 py-3"
          : "flex-1 min-h-0 flex flex-col px-8 lg:px-12 pt-4 pb-8 max-w-[1320px] w-full mx-auto overflow-hidden"
      }
    >
      <header className="flex items-center justify-between gap-4 pb-5 shrink-0">
        <div className="flex items-center gap-2">
          {mode === "mobile" && (
            <button type="button" onClick={onBackMobile} aria-label="返回"><ChevronLeft size={20} /></button>
          )}
          <h1 className="font-editorial text-[28px] font-medium" style={{ color: "var(--veil-ink)" }}>自主活动</h1>
        </div>
        <button type="button" onClick={refresh} aria-label="刷新申请列表" style={VEIL_MUTED} className="cursor-pointer">
          <RefreshCw size={17} />
        </button>
      </header>
      {task.error && (
        <div role="alert" className="text-sm py-2" style={{ color: "var(--veil-danger)" }}>
          读取或操作失败：{task.error}
        </div>
      )}
      <PendingApprovalCards
        approvals={approvals}
        error={approvalError}
        onDecide={onDecideApproval || (async (id, decision) => { await change("/api/pending-approvals", { id, decision }); })}
      />
      {mode === "mobile" ? (
        <>
          <div className="flex gap-4 pb-3">
            <button onClick={() => setMobileTab("timeline")}>轨迹</button>
            <button onClick={() => setMobileTab("terminal")}><Terminal size={14} className="inline" /> 终端</button>
          </div>
          {mobileTab === "timeline" ? <div className="flex-1 overflow-auto">{rhythm}{timeline}</div> : terminal}
        </>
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
    } catch (e) {
      if (seq === approvalSequence.current) setApprovalError(errorMessage(e, "没能读取最新申请，请重试") && "没能读取最新申请，请重试");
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
