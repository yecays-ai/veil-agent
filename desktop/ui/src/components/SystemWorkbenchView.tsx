import { ContextOverview, type LiveContext } from "./ContextOverview";
import { RequestStepDetails, type RequestDetail } from "./RequestStepDetails";
import { MemoryReviewDialog } from "./MemoryReviewDialog";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { ChevronLeft, ChevronRight, Copy, FileCode2, Layers, Pencil, RefreshCw, RotateCcw, Search, Terminal, X } from "lucide-react";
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
  const [mobileDetailOpen, setMobileDetailOpen] = useState(false);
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
      setMobileDetailOpen(true);
      setEditing(false);
    }
  }, [scope, targetInstructionId]);

  const runLatest = <T,>(ref: { current: number }, read: () => Promise<T>, apply: (data: T) => void) => {
    const version = ++ref.current;
    return task.run(async () => {
      try {
        const data = await read();
        if (version === ref.current) apply(data);
      } catch (e) {
        if (version === ref.current) throw e;
      }
    });
  };

  const load = () => {
    if (tab === "instructions") {
      return runLatest(loadVersion, () => api<InstructionPage>("/api/instructions"), setInstructions);
    }
    if (tab === "snapshots") {
      return runLatest(
        loadVersion,
        () => api<{ items: RequestSummary[] }>("/api/request-snapshots?limit=12"),
        ({ items }) => setSnapshots(items || []),
      );
    }
    return runLatest(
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
  };

  useEffect(() => { void load(); }, [tab, hours]);
  useEffect(() => {
    ++traceVersion.current;
    setTrace(null);
  }, [hours]);

  const selectRequest = (id: string) => {
    setSelectedRequest(id);
    setRequest(null);
    return runLatest(
      requestVersion,
      () => api<RequestDetail>(`/api/request-snapshot?id=${encodeURIComponent(id)}`),
      (data) => {
        setRequest(data);
        setStep(Math.max(0, (data.steps || []).length - 1));
      },
    );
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
    setTrace(null);
    await runLatest(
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


  const splitClass = isMobile
    ? "flex-1 overflow-y-auto veil-scroll px-4 pt-4 pb-[calc(env(safe-area-inset-bottom,0px)+28px)] space-y-5"
    : "flex-1 flex min-h-0 overflow-hidden";

  const instructionGroups = ["", ...new Set(entries.map((e) => e.group))];
  const modifiedCount = entries.filter((e) => e.overridden).length;
  const openInstruction = (id: string) => {
    setSelected(id);
    setEditing(false);
    if (isMobile) setMobileDetailOpen(true);
  };
  const pillStyle = (active: boolean) => ({
    backgroundColor: active ? "var(--veil-accent-soft)" : isMobile ? "var(--veil-surface-muted)" : "transparent",
    color: active ? "var(--veil-accent)" : isMobile ? "var(--veil-ink-secondary)" : "var(--veil-ink-muted)",
    border: isMobile ? (active ? "1px solid var(--veil-accent)" : "1px solid transparent") : undefined,
  });

  const pillClass = isMobile
    ? "px-3 h-7 rounded-full text-[12px] font-medium whitespace-nowrap shrink-0 cursor-pointer transition-colors"
    : "px-2.5 py-1 rounded-full text-[12px] cursor-pointer";
  const instructionFilters = () => (
    <div
      className={isMobile ? "shrink-0 px-4 pt-3 pb-2.5 space-y-2.5" : "px-5 pt-4 pb-3 space-y-3 shrink-0"}
      style={isMobile ? { borderBottom: "1px solid var(--veil-hairline)" } : undefined}>
      <label
        className={isMobile ? "veil-card-strong flex items-center gap-2 rounded-full px-3.5 h-10" : "flex items-center gap-2 rounded-full px-3 py-2"}
        style={isMobile ? undefined : VEIL_PANEL_STYLE}>
        <Search size={15} style={isMobile ? VEIL_MUTED : undefined} />
        <input
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          className="bg-transparent min-w-0 flex-1 text-sm outline-none"
          placeholder={isMobile ? "搜索指令名称或原文…" : "搜名称或原文…"} />
        {isMobile && search && (
          <button type="button" aria-label="清空搜索" onClick={() => setSearch("")} className="p-1" style={VEIL_MUTED}><X size={14} /></button>
        )}
      </label>
      <div className={isMobile ? "flex items-center gap-1.5 overflow-x-auto veil-no-scrollbar pb-0.5" : "flex flex-wrap items-center gap-1.5"}>
        {instructionGroups.map((g) => (
          <button type="button" key={g} onClick={() => setGroup(g)} className={pillClass} style={pillStyle(group === g)}>
            {g || "全部"}
          </button>
        ))}
        <button type="button" onClick={() => setOnlyModified((v) => !v)} className={pillClass} style={pillStyle(onlyModified)}>
          已改 · {modifiedCount}
        </button>
      </div>
    </div>
  );

  const instructionDetailBody = () => chosen ? (
    <>
      <div className={isMobile ? "space-y-1.5" : undefined}>
        {isMobile && (
          <div className="flex items-center gap-1.5 flex-wrap">
            <span
              className="px-2.5 py-0.5 rounded-full text-[11px] font-medium"
              style={{ backgroundColor: "var(--veil-accent-soft)", color: "var(--veil-accent)" }}>{chosen.group}</span>
            {chosen.overridden && <span
              className="px-2 py-0.5 rounded-full text-[11px] font-medium"
              style={{ backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-secondary)" }}>已修改</span>}
            {chosen.editable && <span
              className="px-2 py-0.5 rounded-full text-[11px]"
              style={{ backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-muted)" }}>可编辑</span>}
          </div>
        )}
        <h2 className="text-[19px] font-semibold leading-snug">{chosen.title}</h2>
        {(chosen.kind_label || chosen.site || chosen.source) && (
          <p className={isMobile ? "text-[11.5px] leading-relaxed break-all" : "text-xs mt-1"} style={VEIL_MUTED}>
            {[chosen.kind_label, chosen.site, chosen.source].filter(Boolean).join(" · ")}
          </p>
        )}
        {isMobile && chosen.note && <p
          className="text-[12.5px] leading-relaxed"
          style={{ color: "var(--veil-ink-secondary)" }}>{chosen.note}</p>}
      </div>
      {editing ? (
        <textarea
          autoFocus
          rows={isMobile ? 14 : 10}
          className={isMobile
            ? "veil-card-strong w-full rounded-[20px] p-4 font-mono-num text-[14px] leading-[1.8] focus:outline-none resize-y"
            : "w-full rounded-[20px] px-4.5 py-4 font-mono-num text-[13px] leading-[1.85] focus:outline-none resize-y"}
          style={isMobile ? { borderColor: "var(--veil-accent)" } : { background: "var(--veil-surface)", border: "1px solid var(--veil-border)" }}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
        />
      ) : isMobile ? (
        <div className="veil-card-strong rounded-[20px] p-4 space-y-3">
          <div className="flex items-center justify-between gap-2 pb-2" style={{ borderBottom: "1px solid var(--veil-hairline)" }}>
            <span className="text-[11.5px] font-medium" style={VEIL_MUTED}>指令原文</span>
            {chosen.text && (
              <button
                type="button"
                onClick={() => void task.run(() => copyText(chosen.text || ""))}
                className="inline-flex items-center gap-1 text-[11.5px] cursor-pointer"
                style={{ color: "var(--veil-accent)" }}>
                <Copy className="w-3 h-3" /><span>复制</span>
              </button>
            )}
          </div>
          <pre
            className="font-mono-num text-[13px] leading-[1.8] whitespace-pre-wrap break-words select-text"
            style={{ color: "var(--veil-ink)" }}>
            {chosen.text || "（空）"}
          </pre>
        </div>
      ) : (
        <pre
          className="pl-4 py-1 font-mono-num text-[13px] leading-[1.85] whitespace-pre-wrap break-words"
          style={{ borderLeft: "2px solid var(--veil-hairline)" }}>
          {chosen.text || "（空）"}
        </pre>
      )}
      {isMobile ? (
        chosen.editable && chosen.overridden && !editing && (
          <button
            type="button"
            disabled={task.busy}
            onClick={() => void saveInstruction(true)}
            className="w-full h-10 rounded-full text-[13px] font-medium inline-flex items-center justify-center gap-1.5 cursor-pointer"
            style={{ ...VEIL_PANEL_STYLE, color: "var(--veil-danger)" }}
          >
            <RotateCcw className="w-3.5 h-3.5" /><span>恢复这条指令的默认内容</span>
          </button>
        )
      ) : chosen.editable && (
        <div className="flex gap-2 mt-4">
          {editing ? (
            <>
              <button
                type="button"
                className={VEIL_BUTTON}
                style={VEIL_ACCENT_STYLE}
                disabled={task.busy}
                onClick={() => void saveInstruction()}>保存</button>
              <button type="button" className={VEIL_BUTTON} onClick={() => setEditing(false)}>取消</button>
            </>
          ) : (
            <button
              type="button"
              className={VEIL_BUTTON}
              style={VEIL_PANEL_STYLE}
              onClick={() => {
                setDraft(chosen.text || "");
                setEditing(true);
              }}
            >
              修改
            </button>
          )}
          {chosen.overridden && !editing && (
            <button
              type="button"
              className={VEIL_BUTTON}
              style={VEIL_PANEL_STYLE}
              disabled={task.busy}
              onClick={() => void saveInstruction(true)}>
              <RotateCcw size={13} className="inline mr-1" />恢复默认
            </button>
          )}
        </div>
      )}
    </>
  ) : (
    <p className="text-sm" style={VEIL_MUTED}>选择一条指令</p>
  );

  const showInstructions = () => isMobile ? (
    mobileDetailOpen && chosen ? (
      <div className="flex-1 flex flex-col min-h-0 overflow-hidden veil-stage-enter">
        <div
          className="shrink-0 px-4 py-2.5 flex items-center justify-between gap-2"
          style={{ borderBottom: "1px solid var(--veil-hairline)", backgroundColor: "var(--veil-surface)" }}>
          <button
            type="button"
            onClick={() => {
              setMobileDetailOpen(false);
              setEditing(false);
            }}
            className="inline-flex items-center gap-0.5 h-8 px-1 -ml-1 text-[13.5px] font-medium cursor-pointer veil-press"
            style={{ color: "var(--veil-accent)" }}
          >
            <ChevronLeft className="w-4 h-4" /><span>返回指令集</span>
          </button>
          {chosen.editable && (
            <div className="flex items-center gap-2 shrink-0">
              {editing ? (
                <>
                  <button
                    type="button"
                    onClick={() => setEditing(false)}
                    className="h-8 px-3 rounded-full text-[12.5px] cursor-pointer"
                    style={{ backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-secondary)" }}>取消</button>
                  <button
                    type="button"
                    disabled={task.busy}
                    onClick={() => void saveInstruction()}
                    className="h-8 px-3.5 rounded-full text-[12.5px] font-medium cursor-pointer disabled:opacity-40"
                    style={VEIL_ACCENT_STYLE}>保存</button>
                </>
              ) : (
                <button
                  type="button"
                  onClick={() => {
                    setDraft(chosen.text || "");
                    setEditing(true);
                  }}
                  className="inline-flex items-center gap-1.5 h-8 px-3.5 rounded-full text-[12.5px] font-medium cursor-pointer veil-press"
                  style={VEIL_ACCENT_STYLE}
                >
                  <Pencil className="w-3.5 h-3.5" /><span>修改</span>
                </button>
              )}
            </div>
          )}
        </div>
        <div
          className="flex-1 min-h-0 overflow-y-auto veil-scroll px-4 pt-4 space-y-4"
          style={{ paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 32px)" }}>
          {instructionDetailBody()}
        </div>
      </div>
    ) : (
      <div className="flex-1 flex flex-col min-h-0 overflow-hidden">
        {instructionFilters()}
        <div
          className="flex-1 min-h-0 overflow-y-auto veil-scroll px-4 pt-3 space-y-2.5"
          style={{ paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 28px)" }}>
          <div className="flex items-center justify-between px-1 text-[11.5px]" style={VEIL_MUTED}>
            <span>{group || "全部指令"} · {filtered.length} 条</span>
            <span>轻点卡片查看与修改</span>
          </div>
          {filtered.map((e) => (
            <button
              key={e.id}
              type="button"
              onClick={() => openInstruction(e.id)}
              className="veil-card-strong w-full text-left rounded-[18px] px-4 py-3.5 flex items-center gap-3 cursor-pointer veil-press"
              style={{ boxShadow: "var(--veil-shadow-bubble)" }}>
              <div className="flex-1 min-w-0 space-y-1">
                <div className="flex items-center gap-1.5 min-w-0">
                  <span className="text-[14px] font-semibold truncate">{e.title}</span>
                  {e.overridden && <span
                    className="px-1.5 py-0.5 rounded-full text-[10px] font-medium shrink-0"
                    style={{ backgroundColor: "var(--veil-accent-soft)", color: "var(--veil-accent)" }}>已改</span>}
                </div>
                {e.text && <p className="text-[12px] leading-[1.5] line-clamp-2" style={{ color: "var(--veil-ink-secondary)" }}>{e.text}</p>}
                <div className="flex items-center gap-2 text-[11px]" style={{ color: "var(--veil-ink-faint)" }}>
                  <span>{e.group}</span>
                  {e.editable && <span>· 可编辑</span>}
                  {e.default_changed && <span style={{ color: "var(--veil-accent)" }}>· 默认有更新</span>}
                </div>
              </div>
              <ChevronRight className="w-4 h-4 shrink-0 opacity-45" aria-hidden="true" />
            </button>
          ))}
          {!filtered.length && !task.busy && <p className="py-10 text-center text-sm" style={VEIL_MUTED}>没有匹配的指令</p>}
        </div>
      </div>
    )
  ) : (
    <div className={splitClass}>
      <section className="w-[340px] lg:w-[370px] shrink-0 flex flex-col min-h-0" style={{ borderRight: "1px solid var(--veil-hairline)" }}>
        {instructionFilters()}
        <div className="flex-1 overflow-y-auto veil-scroll px-3 py-2 space-y-0.5" style={{ borderColor: "var(--veil-hairline)" }}>
          {filtered.map((e) => (
            <WorkbenchRow key={e.id} active={selected === e.id} showRail onClick={() => openInstruction(e.id)}>
              <div className="text-[13.5px] font-medium truncate">{e.title}</div>
              <div className="text-[11px] mt-1" style={VEIL_MUTED}>
                {e.group}{e.overridden ? " · 已修改" : ""}{e.default_changed ? " · 默认有更新" : ""}
              </div>
            </WorkbenchRow>
          ))}
          {!filtered.length && !task.busy && <p className="p-4 text-sm" style={VEIL_MUTED}>没有匹配的指令</p>}
        </div>
      </section>
      <section className="flex-1 overflow-y-auto veil-scroll px-9 py-7 min-w-0">
        <div className="max-w-[740px] space-y-5">{instructionDetailBody()}</div>
      </section>
    </div>
  );

  const showSnapshots = () => (
    <div className={splitClass}>
      <section
        className={isMobile ? "flex gap-2 overflow-x-auto pb-1" : "w-[300px] lg:w-[324px] shrink-0 overflow-y-auto veil-scroll px-3 py-2 space-y-1"}
        style={isMobile ? undefined : { borderRight: "1px solid var(--veil-hairline)" }}>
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
          {!request || !current ? (
            <p className="text-sm" style={VEIL_MUTED}>选择一轮请求</p>
          ) : (
            <>
              <div className="flex items-center justify-between gap-3">
                <h2 className="text-[19px] font-semibold">{current.model || "请求快照"}</h2>
                {request.steps.length > 1 && (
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
                {formatShortTime(current.created_at)} · {current.sent === false ? "未发送" : current.sent === true ? "已发起" : "发送状态未记录"} · 约 {current.estimated_tokens ?? "—"} tokens
              </p>
              <RequestStepDetails
                bundle={request}
                current={current}
                onOpenInstruction={window.veilDesktop.openInstruction ? (id) => void window.veilDesktop.openInstruction!(id) : undefined} />
            </>
          )}
        </div>
      </section>
    </div>
  );

  const showDiagnostics = () => {
    const svc = overview?.service;
    const serviceCards = svc
      ? [
          {
            label: "运行状态",
            body: (
              <div className="mt-1.5 flex items-center gap-2">
                <span
                  className="w-2 h-2 rounded-full shrink-0"
                  style={{ backgroundColor: svc.ready && !svc.stopped ? "#4F8A65" : "var(--veil-ink-muted)" }} />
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
              <div
                className="mt-2 h-[4px] w-full max-w-[140px] rounded-full overflow-hidden"
                style={{ backgroundColor: "var(--veil-surface-muted)" }}>
                <div
                  className="h-full rounded-full transition-all duration-300"
                  style={{ width: `${svc.memory.percent}%`, backgroundColor: "var(--veil-accent)" }} />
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

    return (
      <div className="overflow-y-auto veil-scroll flex-1">
        <div
          className={isMobile ? "px-4 pt-4 space-y-5" : "max-w-[960px] mx-auto px-8 py-5 space-y-6"}
          style={isMobile ? { paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 28px)" } : undefined}
        >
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
              <select
                value={hours}
                onChange={(e) => setHours(e.target.value)}
                className="rounded-full px-3 py-1.5 text-xs outline-none cursor-pointer"
                style={VEIL_PANEL_STYLE}>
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
                  <pre
                    className={`${PRE_CLASS} px-3 py-2 rounded-[12px]`}
                    style={{ backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-secondary)" }}>
                    {issue.detail}
                  </pre>
                )}
                <div className="flex items-center gap-2 pt-0.5">
                  <button
                    type="button"
                    className={`${VEIL_BUTTON} inline-flex items-center gap-1.5 hover:brightness-95`}
                    style={VEIL_PANEL_STYLE}
                    onClick={() => void copyIssue(issue)}>
                    <Copy size={12} /><span>复制</span>
                  </button>
                  {(issue.request_id || issue.run_id || issue.call_id) && (
                    <button
                      type="button"
                      className={`${VEIL_BUTTON} hover:brightness-95`}
                      style={VEIL_PANEL_STYLE}
                      onClick={() => void showTrace(issue)}>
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
  };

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
              {count != null && <span
                className="font-mono-num text-[11px]"
                style={{ color: tab === id ? "var(--veil-accent)" : "var(--veil-ink-faint)" }}>{count}</span>}
              {tab === id && <span
                className="absolute left-0 right-0 bottom-0 h-[2px] rounded-full"
                style={{ backgroundColor: "var(--veil-accent)" }} />}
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
        {tab === "instructions" ? showInstructions() : tab === "snapshots" ? showSnapshots() : showDiagnostics()}
      </div>
    </div>
  );
}
