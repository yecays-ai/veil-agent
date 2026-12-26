import { useEffect, useRef, useState } from "react";
import { Copy } from "lucide-react";
import { MemoryReviewDialog } from "./MemoryReviewDialog";
import type { WorkbenchPaneStatus } from "./WorkbenchInstructionsPane";
import { api, copyText } from "../liveChat";
import { VEIL_BUTTON, VEIL_MUTED, VEIL_PANEL_STYLE, formatShortTime, useAsyncTask } from "./uiPrimitives";

type Issue = {
  id: string;
  time?: string;
  title?: string;
  detail?: string;
  severity?: string;
  module_label?: string;
  request_id?: string;
  run_id?: string;
  call_id?: string;
  confirmed?: boolean;
  recovery?: string;
};

type Overview = {
  generated_at?: string;
  service?: {
    ready?: boolean;
    stopped?: boolean;
    commit?: string;
    branch?: string;
    model?: string;
    platform?: string;
    python?: string;
    uptime_seconds?: number;
    memory?: { percent?: number };
  };
  issues?: Issue[];
  counts?: { issues?: number };
};

type Trace = {
  note?: string;
  confirmed?: boolean;
  request_id?: string;
  run_id?: string;
  autonomy?: unknown;
  tools?: unknown[];
  model_calls?: unknown[];
  recall?: unknown;
};

const PRE_CLASS = "whitespace-pre-wrap break-words text-[12px] leading-relaxed select-text";
const HAIRLINE_CARD = { backgroundColor: "var(--veil-surface)", border: "1px solid var(--veil-hairline)" };

export function WorkbenchDiagnosticsPane({
  active,
  isMobile,
  refreshTick,
  showReviewDialog,
  openReview,
  onCloseReview,
  onStatus,
}: {
  active: boolean;
  isMobile: boolean;
  refreshTick: number;
  showReviewDialog: boolean;
  openReview?: boolean;
  onCloseReview?: () => void;
  onStatus: (status: WorkbenchPaneStatus) => void;
}) {
  const [overview, setOverview] = useState<Overview | null>(null);
  const [issues, setIssues] = useState<Issue[]>([]);
  const [hours, setHours] = useState("72");
  const [trace, setTrace] = useState<{ id: string; data: Trace } | null>(null);
  const task = useAsyncTask();
  const loadVersion = useRef(0);
  const traceVersion = useRef(0);

  useEffect(() => {
    if (!active) return;
    void task.runLatest(
      loadVersion,
      () => Promise.all([
        api<Overview>("/api/diagnostics/overview?failures=1"),
        api<{ items: Issue[] }>(`/api/diagnostics/issues?failures=1&hours=${encodeURIComponent(hours)}&limit=120`),
      ]),
      ([data, found]) => {
        setOverview(data);
        setIssues(found.items || []);
      },
    );
    return () => { ++loadVersion.current; };
  }, [active, hours, refreshTick]);

  useEffect(() => {
    ++traceVersion.current;
    setTrace(null);
  }, [hours]);

  useEffect(() => {
    if (!active && openReview) onCloseReview?.();
  }, [active, openReview, onCloseReview]);

  useEffect(() => {
    onStatus({ count: overview ? issues.length : undefined, updatedAt: overview?.generated_at, busy: task.busy });
  }, [issues.length, onStatus, overview, task.busy]);

  async function showTrace(issue: Issue) {
    const key = issue.request_id ? "request_id" : issue.run_id ? "run_id" : "call_id";
    const value = issue.request_id || issue.run_id || issue.call_id;
    if (!value) return;
    setTrace(null);
    await task.runLatest(
      traceVersion,
      () => api<{ chain: Trace }>(`/api/diagnostics/trace?${new URLSearchParams({ [key]: value })}`),
      (res) => setTrace({ id: issue.id, data: res.chain }),
    );
  }

  const copyIssue = (issue: Issue) =>
    task.run(async () => {
      const response = await api<{ text: string }>(
        `/api/diagnostics/report?scope=issue&failures=1&id=${encodeURIComponent(issue.id)}&hours=${encodeURIComponent(hours)}`,
      );
      await copyText(response.text);
    });

  const svc = overview?.service;
  const serviceCards = svc ? [
    {
      label: "运行状态",
      body: (
        <div className="mt-1.5 flex items-center gap-2">
          <span className="w-2 h-2 rounded-full shrink-0" style={{ backgroundColor: svc.ready && !svc.stopped ? "#4F8A65" : "var(--veil-ink-muted)" }} />
          <span className="font-mono-num text-[18px] font-semibold">{svc.stopped ? "已停止" : svc.ready ? "运行中" : "未就绪"}</span>
        </div>
      ),
      foot: svc.uptime_seconds != null ? `运行 ${Math.floor(svc.uptime_seconds / 60)} 分钟` : null,
    },
    {
      label: "版本与模型",
      body: <div className="mt-1.5 font-mono-num text-[16px] font-semibold truncate">{[svc.branch, svc.commit].filter(Boolean).join(" · ") || "—"}</div>,
      foot: svc.model || null,
    },
    {
      label: "内存",
      body: <div className="mt-1.5 font-mono-num text-[18px] font-semibold">{svc.memory?.percent != null ? `${svc.memory.percent}%` : "—"}</div>,
      extra: svc.memory?.percent != null && (
        <div className="mt-2 h-[4px] w-full max-w-[140px] rounded-full overflow-hidden" style={{ backgroundColor: "var(--veil-surface-muted)" }}>
          <div className="h-full rounded-full transition-all duration-300" style={{ width: `${svc.memory.percent}%`, backgroundColor: "var(--veil-accent)" }} />
        </div>
      ),
    },
    {
      label: "运行环境",
      body: <div className="mt-1.5 font-mono-num text-[16px] font-semibold truncate">{svc.platform || "—"}</div>,
      foot: svc.python ? `Python ${svc.python}` : null,
    },
  ] : [];

  return (
    <div hidden={!active} className={active ? "flex-1 flex flex-col min-h-0 overflow-hidden veil-stage-enter" : "hidden"}>
      {active && showReviewDialog && <div className="px-5 pt-3"><MemoryReviewDialog autoOpen={openReview} onClose={onCloseReview} /></div>}
      {task.error && <p role="alert" className="text-sm px-5 py-2" style={{ color: "var(--veil-danger)" }}>{task.error}</p>}
      {task.busy && !overview && <p className="text-sm px-5 py-2">读取中…</p>}
      <div className="overflow-y-auto veil-scroll flex-1">
        <div className={isMobile ? "px-4 pt-4 space-y-5" : "max-w-[960px] mx-auto px-8 py-5 space-y-6"}
          style={isMobile ? { paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 28px)" } : undefined}>
          {!!serviceCards.length && (
            <section className="rounded-[22px] px-5 py-4.5 grid grid-cols-2 lg:grid-cols-4 gap-x-6 gap-y-4" style={HAIRLINE_CARD}>
              {serviceCards.map((card) => (
                <div key={card.label}>
                  <div className="text-[11.5px]" style={{ color: "var(--veil-ink-faint)" }}>{card.label}</div>
                  {card.body}
                  {card.foot && <div className="font-mono-num text-[11px] mt-1 truncate" style={VEIL_MUTED}>{card.foot}</div>}
                  {card.extra}
                </div>
              ))}
            </section>
          )}
          <div className="flex items-center justify-between gap-3">
            <h2 className="text-[15px] font-semibold">近期异常</h2>
            <label className="inline-flex items-center gap-2 text-xs" style={VEIL_MUTED}>
              <span>时间范围</span>
              <select value={hours} onChange={(e) => setHours(e.target.value)}
                className="rounded-full px-3 py-1.5 text-xs outline-none cursor-pointer" style={VEIL_PANEL_STYLE}>
                <option value="24">24 小时</option>
                <option value="72">72 小时</option>
                <option value="168">7 天</option>
              </select>
            </label>
          </div>
          {!issues.length && !task.busy && <p className="text-sm py-4" style={VEIL_MUTED}>这段时间没有匹配的失败</p>}
          <div className="space-y-3">
            {issues.map((issue) => (
              <article key={issue.id} className="rounded-[18px] px-4 py-3.5 space-y-2" style={HAIRLINE_CARD}>
                <div className="flex items-baseline justify-between gap-3">
                  <div className="flex items-center gap-2 min-w-0 flex-wrap">
                    <strong className="text-[13.5px] font-semibold">{issue.title || issue.module_label}</strong>
                    <span className="text-[11.5px]" style={VEIL_MUTED}>
                      {issue.module_label}{issue.confirmed === false ? " · 可能关联" : ""}{issue.recovery === "confirmed" ? " · 已恢复" : ""}
                    </span>
                  </div>
                  <time className="font-mono-num text-[11.5px] shrink-0" style={VEIL_MUTED}>{formatShortTime(issue.time)}</time>
                </div>
                {issue.detail && (
                  <pre className={`${PRE_CLASS} px-3 py-2 rounded-[12px]`}
                    style={{ backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-secondary)" }}>{issue.detail}</pre>
                )}
                <div className="flex items-center gap-2 pt-0.5">
                  <button type="button" className={`${VEIL_BUTTON} inline-flex items-center gap-1.5 hover:brightness-95`}
                    style={VEIL_PANEL_STYLE} onClick={() => void copyIssue(issue)}>
                    <Copy size={12} /><span>复制</span>
                  </button>
                  {(issue.request_id || issue.run_id || issue.call_id) && (
                    <button type="button" className={`${VEIL_BUTTON} hover:brightness-95`}
                      style={VEIL_PANEL_STYLE} onClick={() => void showTrace(issue)}>查看这一轮</button>
                  )}
                </div>
                {trace?.id === issue.id && (
                  <pre className={`${PRE_CLASS} mt-2 p-3 rounded-xl max-h-[260px] overflow-y-auto veil-scroll`} style={VEIL_PANEL_STYLE}>
                    {JSON.stringify(trace.data, null, 2)}
                  </pre>
                )}
              </article>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
