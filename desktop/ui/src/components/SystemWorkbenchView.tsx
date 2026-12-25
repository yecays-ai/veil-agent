import { ContextOverview, type LiveContext } from "./ContextOverview";
import { MemoryReviewDialog } from "./MemoryReviewDialog";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { ChevronLeft, Copy, FileCode2, Layers, RefreshCw, RotateCcw, Search, Terminal } from "lucide-react";
import { api, copyText } from "../liveChat";
import {
  VEIL_ACCENT_STYLE,
  VEIL_BUTTON,
  VEIL_MUTED,
  VEIL_PANEL_STYLE,
  formatShortTime,
  useAsyncTask,
} from "./uiPrimitives";

interface Props {
  mode: "desktop" | "mobile";
  scope?: "context" | "instructions" | "diagnostics";
  targetInstructionId?: string;
  readContext?: () => Promise<LiveContext | undefined>;
  openReview?: boolean;
  onCloseReview?: () => void;
  onBackMobile?: () => void;
}
type Instruction = {
  id: string;
  title: string;
  site?: string;
  note?: string;
  source?: string;
  text?: string;
  kind: string;
  kind_label?: string;
  editable?: boolean;
  overridden?: boolean;
  default_changed?: boolean;
};
type InstructionPage = { categories: { id?: string; title: string; entries: Instruction[] }[]; generated_at?: string };
type RequestSummary = {
  request_id: string;
  kind?: string;
  created_at?: string;
  model?: string;
  steps?: number;
  unsent?: number;
  estimated_tokens?: number;
  redacted?: number;
  truncated_blocks?: number;
};
type Block = {
  title?: string;
  role?: string;
  text?: string;
  source?: string;
  label?: string;
  chars?: number;
  original_chars?: number;
  bytes?: number;
  truncated?: boolean;
};
type RequestStep = {
  kind?: string;
  created_at?: string;
  model?: string;
  estimated_tokens?: number;
  sent?: boolean;
  cache_prefix?: number;
  blocks?: Block[];
  tools?: { name?: string; source?: string; description?: string; parameters?: unknown }[];
};
type RequestDetail = { steps: RequestStep[] };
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

function WorkbenchRow({
  active,
  showRail,
  extraClass = "",
  onClick,
  children,
}: {
  active: boolean;
  showRail: boolean;
  extraClass?: string;
  onClick: () => void;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={`relative w-full text-left px-3.5 py-2.5 rounded-[14px] cursor-pointer transition-colors ${extraClass}`}
      style={{ background: active ? "var(--veil-surface)" : "transparent" }}
    >
      {active && showRail && (
        <span className="absolute left-0 top-2.5 bottom-2.5 w-[2.5px] rounded-full" style={{ backgroundColor: "var(--veil-accent)" }} />
      )}
      {children}
    </button>
  );
}

export function SystemWorkbenchView({
  mode,
  scope,
  targetInstructionId,
  readContext,
  openReview,
  onCloseReview,
  onBackMobile,
}: Props) {
  const [selectedTab, setTab] = useState<"instructions" | "snapshots" | "diagnostics">(
    scope === "context" ? "snapshots" : scope || "instructions",
  );
  const tab = scope === "context" ? "snapshots" : selectedTab;
  useEffect(() => {
    if (openReview && scope !== "context") setTab("diagnostics");
  }, [openReview]);

  const isMobile = mode === "mobile";
  const [instructions, setInstructions] = useState<InstructionPage | null>(null);
  const [search, setSearch] = useState("");
  const [group, setGroup] = useState("");
  const [onlyModified, setOnlyModified] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const [snapshots, setSnapshots] = useState<RequestSummary[]>([]);
  const [selectedRequest, setSelectedRequest] = useState("");
  const [request, setRequest] = useState<RequestDetail | null>(null);
  const [step, setStep] = useState(0);
  const [overview, setOverview] = useState<Overview | null>(null);
  const [issues, setIssues] = useState<Issue[]>([]);
  const [hours, setHours] = useState("72");
  const [trace, setTrace] = useState<{ id: string; data: Trace } | null>(null);
  const task = useAsyncTask();
  const loadVersion = useRef(0);
  const requestVersion = useRef(0);
  const traceVersion = useRef(0);
  const selectedRef = useRef(selected);
  selectedRef.current = selected;

  const entries = useMemo(
    () => instructions?.categories?.flatMap((g) => g.entries.map((e) => ({ ...e, group: g.title }))) || [],
    [instructions],
  );
  const filtered = entries.filter(
    (e) =>
      (!group || e.group === group) &&
      (!onlyModified || e.overridden) &&
      [e.title, e.text, e.site, e.note].some((t) => t?.toLocaleLowerCase().includes(search.toLocaleLowerCase())),
  );
  const chosen = entries.find((e) => e.id === selected);
  const current = request?.steps?.[step];

  useEffect(() => {
    if (targetInstructionId && scope !== "context") {
      setTab("instructions");
      setSelected(targetInstructionId);
      setEditing(false);
    }
  }, [scope, targetInstructionId]);

  const load = () => {
    const version = ++loadVersion.current;
    return task.run(async () => {
      try {
        if (tab === "instructions") {
          const data = await api<InstructionPage>("/api/instructions");
          if (version === loadVersion.current) setInstructions(data);
        }
        if (tab === "snapshots") {
          const data = await api<{ items: RequestSummary[] }>("/api/request-snapshots?limit=12");
          if (version === loadVersion.current) setSnapshots(data.items || []);
        }
        if (tab === "diagnostics") {
          const [data, found] = await Promise.all([
            api<Overview>("/api/diagnostics/overview?failures=1"),
            api<{ items: Issue[] }>(`/api/diagnostics/issues?failures=1&hours=${encodeURIComponent(hours)}&limit=120`),
          ]);
          if (version !== loadVersion.current) return;
          setOverview(data);
          setIssues(found.items || []);
        }
      } catch (e) {
        if (version === loadVersion.current) throw e;
      }
    });
  };

  useEffect(() => { void load(); }, [tab, hours]);
  useEffect(() => {
    ++traceVersion.current;
    setTrace(null);
  }, [hours]);

  const selectRequest = (id: string) => {
    const version = ++requestVersion.current;
    setSelectedRequest(id);
    setRequest(null);
    return task.run(async () => {
      try {
        const data = await api<RequestDetail>(`/api/request-snapshot?id=${encodeURIComponent(id)}`);
        if (version !== requestVersion.current) return;
        setRequest(data);
        setStep(Math.max(0, (data.steps || []).length - 1));
      } catch (e) {
        if (version === requestVersion.current) throw e;
      }
    });
  };

  async function saveInstruction(reset = false) {
    if (!chosen || !chosen.editable) return;
    if (reset && !window.confirm("恢复这一条的默认内容？")) return;
    await task.run(async () => {
      const data = await api<{ page: InstructionPage }>(
        "/api/instructions",
        reset ? { id: chosen.id, action: "reset" } : { id: chosen.id, text: draft },
      );
      setInstructions(data.page);
      if (selectedRef.current === chosen.id) setEditing(false);
    });
  }

  async function showTrace(issue: Issue) {
    const key = issue.request_id ? "request_id" : issue.run_id ? "run_id" : "call_id";
    const value = issue.request_id || issue.run_id || issue.call_id;
    if (!value) return;
    const version = ++traceVersion.current;
    setTrace(null);
    await task.run(async () => {
      try {
        const response = await api<{ chain: Trace }>(`/api/diagnostics/trace?${new URLSearchParams({ [key]: value })}`);
        if (version === traceVersion.current) setTrace({ id: issue.id, data: response.chain });
      } catch (e) {
        if (version === traceVersion.current) throw e;
      }
    });
  }

  const copyIssue = (issue: Issue) =>
    task.run(async () => {
      const response = await api<{ text: string }>(
        `/api/diagnostics/report?scope=issue&failures=1&id=${encodeURIComponent(issue.id)}&hours=${encodeURIComponent(hours)}`,
      );
      await copyText(response.text);
    });

  const svc = overview?.service;
  const serviceCards = svc
    ? [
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
      ]
    : [];

  const splitClass = isMobile ? "flex-1 overflow-y-auto veil-scroll px-4 py-4 space-y-5" : "flex-1 flex min-h-0 overflow-hidden";

  const showInstructions = (
    <div className={splitClass}>
      <section className={isMobile ? "space-y-4" : "w-[340px] lg:w-[370px] shrink-0 flex flex-col min-h-0"} style={isMobile ? undefined : { borderRight: "1px solid var(--veil-hairline)" }}>
        <div className={isMobile ? "space-y-3" : "px-5 pt-4 pb-3 space-y-3 shrink-0"}>
          <label className="flex items-center gap-2 rounded-full px-3 py-2" style={VEIL_PANEL_STYLE}>
            <Search size={15} />
            <input value={search} onChange={(e) => setSearch(e.target.value)} className="bg-transparent min-w-0 flex-1 text-sm outline-none" placeholder="搜名称或原文…" />
          </label>
          <div className="flex flex-wrap items-center gap-1.5">
            {["", ...new Set(entries.map((e) => e.group))].map((g) => (
              <button
                type="button"
                key={g}
                onClick={() => setGroup(g)}
                className="px-2.5 py-1 rounded-full text-[12px] cursor-pointer"
                style={{ backgroundColor: group === g ? "var(--veil-accent-soft)" : "transparent", color: group === g ? "var(--veil-accent)" : "var(--veil-ink-muted)" }}
              >
                {g || "全部"}
              </button>
            ))}
            <button
              type="button"
              onClick={() => setOnlyModified((v) => !v)}
              className="px-2.5 py-1 rounded-full text-[12px] cursor-pointer"
              style={{ backgroundColor: onlyModified ? "var(--veil-accent-soft)" : "transparent", color: onlyModified ? "var(--veil-accent)" : "var(--veil-ink-muted)" }}
            >
              已改 · {entries.filter((e) => e.overridden).length}
            </button>
          </div>
        </div>
        <div className={isMobile ? "divide-y" : "flex-1 overflow-y-auto veil-scroll px-3 py-2 space-y-0.5"} style={{ borderColor: "var(--veil-hairline)" }}>
          {filtered.map((e) => (
            <WorkbenchRow key={e.id} active={selected === e.id} showRail={!isMobile} onClick={() => { setSelected(e.id); setEditing(false); }}>
              <div className="text-[13.5px] font-medium truncate">{e.title}</div>
              <div className="text-[11px] mt-1" style={VEIL_MUTED}>
                {e.group}{e.overridden ? " · 已修改" : ""}{e.default_changed ? " · 默认有更新" : ""}
              </div>
            </WorkbenchRow>
          ))}
          {!filtered.length && !task.busy && <p className="p-4 text-sm" style={VEIL_MUTED}>没有匹配的指令</p>}
        </div>
      </section>
      <section className={isMobile ? "pt-4 space-y-5" : "flex-1 overflow-y-auto veil-scroll px-9 py-7 min-w-0"}>
        <div className="max-w-[740px] space-y-5">
          {!chosen ? (
            <p className="text-sm" style={VEIL_MUTED}>选择一条指令</p>
          ) : (
            <>
              <h2 className="text-[19px] font-semibold">{chosen.title}</h2>
              <p className="text-xs mt-1" style={VEIL_MUTED}>
                {[chosen.kind_label, chosen.site, chosen.source].filter(Boolean).join(" · ")}
              </p>
              {editing ? (
                <textarea
                  autoFocus
                  rows={10}
                  className="w-full rounded-[20px] px-4.5 py-4 font-mono-num text-[13px] leading-[1.85] focus:outline-none resize-y"
                  style={{ background: "var(--veil-surface)", border: "1px solid var(--veil-border)" }}
                  value={draft}
                  onChange={(e) => setDraft(e.target.value)}
                />
              ) : (
                <pre className="pl-4 py-1 font-mono-num text-[13px] leading-[1.85] whitespace-pre-wrap break-words" style={{ borderLeft: "2px solid var(--veil-hairline)" }}>
                  {chosen.text || "（空）"}
                </pre>
              )}
              {chosen.editable && (
                <div className="flex gap-2 mt-4">
                  {editing ? (
                    <>
                      <button type="button" className={VEIL_BUTTON} style={VEIL_ACCENT_STYLE} disabled={task.busy} onClick={() => void saveInstruction()}>保存</button>
                      <button type="button" className={VEIL_BUTTON} onClick={() => setEditing(false)}>取消</button>
                    </>
                  ) : (
                    <button type="button" className={VEIL_BUTTON} style={VEIL_PANEL_STYLE} onClick={() => { setDraft(chosen.text || ""); setEditing(true); }}>
                      修改
                    </button>
                  )}
                  {chosen.overridden && !editing && (
                    <button type="button" className={VEIL_BUTTON} style={VEIL_PANEL_STYLE} disabled={task.busy} onClick={() => void saveInstruction(true)}>
                      <RotateCcw size={13} className="inline mr-1" />恢复默认
                    </button>
                  )}
                </div>
              )}
            </>
          )}
        </div>
      </section>
    </div>
  );

  const showSnapshots = (
    <div className={splitClass}>
      <section className={isMobile ? "flex gap-2 overflow-x-auto pb-1" : "w-[300px] lg:w-[324px] shrink-0 overflow-y-auto veil-scroll px-3 py-2 space-y-1"} style={isMobile ? undefined : { borderRight: "1px solid var(--veil-hairline)" }}>
        {!snapshots.length && !task.busy && <p className="text-sm p-3">暂无请求快照</p>}
        {snapshots.map((r) => (
          <WorkbenchRow
            key={r.request_id}
            active={selectedRequest === r.request_id}
            showRail={!isMobile}
            extraClass={isMobile ? "shrink-0 min-w-[160px] !w-auto" : ""}
            onClick={() => void selectRequest(r.request_id)}
          >
            <strong className="text-[13px]">{r.kind || "请求"} · {formatShortTime(r.created_at)}</strong>
            <div className="text-xs mt-1" style={VEIL_MUTED}>
              {r.model} · {r.steps || 1} 次 · 约 {r.estimated_tokens ?? "—"} tokens
            </div>
          </WorkbenchRow>
        ))}
      </section>
      <section className={isMobile ? "space-y-5" : "flex-1 overflow-y-auto veil-scroll px-9 py-7 min-w-0"}>
        <div className="max-w-[780px] space-y-6">
          {!current ? (
            <p className="text-sm" style={VEIL_MUTED}>选择一轮请求</p>
          ) : (
            <>
              <div className="flex items-center justify-between gap-3">
                <h2 className="text-[19px] font-semibold">{current.model || "请求快照"}</h2>
                {request && request.steps.length > 1 && (
                  <div aria-label="选择请求轮次" className="flex items-center gap-2 flex-wrap">
                    {request.steps.map((_, i) => (
                      <button
                        key={i}
                        type="button"
                        onClick={() => setStep(i)}
                        className="px-3 py-1 rounded-full text-[12px] font-medium cursor-pointer transition-colors"
                        style={
                          step === i
                            ? VEIL_ACCENT_STYLE
                            : { backgroundColor: "var(--veil-surface)", color: "var(--veil-ink-secondary)", border: "1px solid var(--veil-border)" }
                        }
                      >
                        第 {i + 1} 轮
                      </button>
                    ))}
                  </div>
                )}
              </div>
              <p className="text-xs mt-1" style={VEIL_MUTED}>
                {formatShortTime(current.created_at)} · {current.sent === false ? "未发送" : "已发起"} · 约 {current.estimated_tokens ?? "—"} tokens
              </p>
              {!!current.tools?.length && (
                <details className="mt-4">
                  <summary className="cursor-pointer text-sm">工具定义 · {current.tools.length}</summary>
                  {current.tools.map((t, i) => (
                    <details key={i} className="mt-2 text-xs">
                      <summary>{t.name}</summary>
                      <pre className={PRE_CLASS}>{[t.source, t.description, JSON.stringify(t.parameters || {}, null, 2)].filter(Boolean).join("\n")}</pre>
                    </details>
                  ))}
                </details>
              )}
              {(current.blocks || []).map((block, i) => (
                <details key={i} className="py-3" style={{ borderBottom: "1px solid var(--veil-hairline)" }}>
                  <summary className="cursor-pointer text-sm">
                    {block.title || block.label || block.role || "内容"}{" "}
                    <span className="text-xs" style={VEIL_MUTED}>
                      · {block.original_chars ?? block.chars ?? 0} 字符{block.truncated ? " · 已截断" : ""}
                    </span>
                  </summary>
                  <p className="text-xs mt-2" style={VEIL_MUTED}>{block.source}</p>
                  <pre className={`${PRE_CLASS} mt-2`}>{block.text || "（空）"}</pre>
                </details>
              ))}
            </>
          )}
        </div>
      </section>
    </div>
  );

  const showDiagnostics = (
    <div className="overflow-y-auto veil-scroll flex-1">
      <div className={isMobile ? "px-4 py-4 space-y-5" : "max-w-[960px] mx-auto px-8 py-5 space-y-6"}>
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
            <select value={hours} onChange={(e) => setHours(e.target.value)} className="rounded-full px-3 py-1.5 text-xs outline-none cursor-pointer" style={VEIL_PANEL_STYLE}>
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
                <pre className={`${PRE_CLASS} px-3 py-2 rounded-[12px]`} style={{ backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-secondary)" }}>
                  {issue.detail}
                </pre>
              )}
              <div className="flex items-center gap-2 pt-0.5">
                <button type="button" className={`${VEIL_BUTTON} inline-flex items-center gap-1.5 hover:brightness-95`} style={VEIL_PANEL_STYLE} onClick={() => void copyIssue(issue)}>
                  <Copy size={12} /><span>复制</span>
                </button>
                {(issue.request_id || issue.run_id || issue.call_id) && (
                  <button type="button" className={`${VEIL_BUTTON} hover:brightness-95`} style={VEIL_PANEL_STYLE} onClick={() => void showTrace(issue)}>
                    查看这一轮
                  </button>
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
  );

  const updated = tab === "instructions" ? instructions?.generated_at : tab === "diagnostics" ? overview?.generated_at : snapshots[0]?.created_at;
  const tabs = [
    ["instructions", "指令集", FileCode2, instructions ? entries.length : undefined],
    ["snapshots", "实时上下文", Layers, snapshots.length || undefined],
    ["diagnostics", "系统诊断", Terminal, overview ? issues.length : undefined],
  ] as const;

  return (
    <div className="flex-1 flex flex-col min-h-0 overflow-hidden relative z-10">
      <div className={isMobile ? "px-4 pt-3 shrink-0" : "px-8 pt-5 shrink-0"} style={{ borderBottom: "1px solid var(--veil-hairline)" }}>
        {(!isMobile || onBackMobile) && (
          <div className="flex items-center justify-between gap-4 mb-4">
            <div className="flex items-baseline gap-3">
              {isMobile && <button type="button" onClick={onBackMobile} aria-label="返回"><ChevronLeft size={20} /></button>}
              <h1 className="font-editorial text-[26px] font-medium leading-none" style={{ color: "var(--veil-ink)" }}>指令与诊断</h1>
              {!isMobile && updated && (
                <span className="font-mono-num text-[12px]" style={VEIL_MUTED}>
                  {tab === "snapshots" ? "最近请求于" : "更新于"} {formatShortTime(updated)}
                </span>
              )}
            </div>
            <button
              type="button"
              onClick={() => void load()}
              disabled={task.busy}
              aria-label="刷新"
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-full text-[12px] cursor-pointer hover:bg-black/[0.04]"
              style={{ border: "1px solid var(--veil-border)", color: "var(--veil-ink-secondary)" }}
            >
              <RefreshCw className={`w-3.5 h-3.5 ${task.busy ? "animate-spin" : ""}`} />
              <span>刷新</span>
            </button>
          </div>
        )}
        <div role="tablist" className="flex items-center gap-7 overflow-x-auto">
          {tabs.filter(([id]) => scope !== "context" || id === "snapshots").map(([id, label, Icon, count]) => (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={tab === id}
              onClick={() => setTab(id)}
              className="relative pb-3 inline-flex items-center gap-1.5 text-[13.5px] font-medium cursor-pointer transition-colors shrink-0"
              style={{ color: tab === id ? "var(--veil-ink)" : "var(--veil-ink-muted)" }}
            >
              <Icon className="w-3.5 h-3.5" />
              {label}
              {id === "snapshots" && <span className="sr-only">请求快照</span>}
              {count != null && <span className="font-mono-num text-[11px]" style={{ color: tab === id ? "var(--veil-accent)" : "var(--veil-ink-faint)" }}>{count}</span>}
              {tab === id && <span className="absolute left-0 right-0 bottom-0 h-[2px] rounded-full" style={{ backgroundColor: "var(--veil-accent)" }} />}
            </button>
          ))}
          {isMobile && !onBackMobile && (
            <button type="button" onClick={() => void load()} disabled={task.busy} aria-label="刷新" className="ml-auto pb-3">
              <RefreshCw size={14} />
            </button>
          )}
        </div>
      </div>

      <div key={tab} className="flex-1 flex flex-col min-h-0 overflow-hidden veil-stage-enter">
        {tab === "diagnostics" && (!scope || scope === "diagnostics") && (
          <div className="px-5 pt-3"><MemoryReviewDialog autoOpen={openReview} onClose={onCloseReview} /></div>
        )}
        {task.error && <p role="alert" className="text-sm px-5 py-2" style={{ color: "var(--veil-danger)" }}>{task.error}</p>}
        {task.busy && !instructions && !snapshots.length && !overview && <p className="text-sm px-5 py-2">读取中…</p>}
        {tab === "snapshots" && readContext && <ContextOverview read={readContext} readOnly={!!scope} />}
        {tab === "instructions" ? showInstructions : tab === "snapshots" ? showSnapshots : showDiagnostics}
      </div>
    </div>
  );
}
