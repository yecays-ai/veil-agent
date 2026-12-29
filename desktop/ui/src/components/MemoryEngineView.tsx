import { useEffect, useState } from "react";
import { AlertCircle, AlertTriangle, CheckCircle2, RefreshCw, Search } from "lucide-react";
import { api } from "../liveChat";
import {
  field,
  format as stamp,
  MemoryButton,
  MemoryMarkdownReport,
  MemoryPagination,
  MemorySplitPane,
  MemoryViewHeader,
  pill,
  surface,
  tonePill,
  useMemoryRequest,
  useMemoryRead,
} from "./MemoryUi";
import { HairlineSwitch, useAsyncTask } from "./uiPrimitives";
import { MemoryGrowthPanel, type Growth } from "./MemoryGrowthPanel";
import { MemoryReviewDialog } from "./MemoryReviewDialog";

type Counts = { active?: number; archived?: number; events_total?: number; week_added?: number; week_updated?: number };
type Layer = {
  id: string;
  name: string;
  status_text?: string;
  tone?: string;
  detail?: string;
  toggle_key?: string;
  protected?: boolean;
  enabled: boolean;
};
type Overview = {
  counts: Counts;
  consolidation?: DreamStatus;
  layers?: Layer[];
  growth?: Growth | null;
  health_summary?: { warn_count?: number; error_count?: number; status_label?: string };
  activities?: { title?: string; time?: string; source?: string; detail?: string }[];
};
type Turn = {
  request_id: string;
  time?: string;
  summary?: string;
  model?: string;
  purpose_label?: string;
  purpose?: string;
  cost_cny?: number;
  recall_evidence_state?: string;
  tokens?: { estimated?: number; actual_input?: number; actual_output?: number; cache_hit?: number; cache_hit_rate?: number; memory_tokens?: number };
  recall_chain?: { key: string; label: string; state: string; count?: number }[];
  injected?: { memory_id?: string; id?: string; title?: string; layer?: string }[];
  dropped_candidates?: { memory_id?: string; id?: string; title?: string; drop_reason?: string }[];
};
type HealthCheck = {
  name?: string;
  label?: string;
  status?: string;
  severity?: string;
  title?: string;
  impact?: string;
  status_label?: string;
  detail?: string;
  message?: string;
  source?: string;
  basis?: string;
  object?: string;
  confidence?: string;
  scope?: string;
  evidences?: { label?: string; note?: string; basis?: string; memId?: string; eventId?: string }[];
};
type Health = {
  report?: {
    summary?: { status_label?: string; warn_count?: number; error_count?: number };
    period?: { requested?: boolean; status?: string; historical_state?: { delta_known?: boolean; limit?: string } };
    scanned_at?: string;
    from_date?: string;
    to_date?: string;
    scope?: { label?: string };
    checks?: HealthCheck[];
  };
  markdown?: string;
  period_lines?: string[];
  settings?: { enabled: boolean; schedule: string };
};
type DreamStatus = {
  available?: boolean;
  error?: string;
  settings?: { enabled: boolean; interval_hours: number };
  settings_revision?: number;
  effective?: { status_text?: string; last_run_at?: string; last_status?: string; last_reason?: string;
    model: string; effort?: string; follow_chat: boolean; running: boolean; code: string;
    pending_memories: number; pending_autonomy: number; oldest?: string };
  budget?: { pending_cny?: string; spent_cny?: string | null; remaining_cny?: string; unavailable?: boolean };
  recent_runs?: {
    cost_cny: number;
    note?: string;
    inputs?: { new_memory_ids?: string[]; autonomy_ids?: string[] };
    changes?: { tool: string; summary?: string; result?: string }[];
    results?: { cognition_updates?: { governance_outcome: string; section: string }[] };
  }[];
};
type EngineTab = "overview" | "recall" | "health";

const dreamResult: Record<string, string> = {
  completed: "本次整理已完成",
  no_pending_progress: "已自主结束，本晚不再自动整理",
  empty_response: "模型未返回整理结果，材料已保留",
  incomplete_read: "长记忆尚未读完，仍在待整理列表中",
  output_truncated: "整理输出被截断",
  reasoning_exhausted: "推理用完了可用输出额度",
  settings_changed: "设置已变化，将使用新配置",
  stopped: "已停止，本晚不再自动整理",
  timeout: "模型连接超时",
  context_limit: "上下文容量不足",
  budget_exhausted: "共享预算不足",
  already_running: "正在整理中",
  no_new_material: "没有新材料",
  model_unavailable: "模型线路不可用",
  provider_error: "模型请求失败",
};

function HealthIssueCard({ check }: { check: HealthCheck }) {
  const isErr = check.severity === "error";
  const tone = isErr ? "var(--veil-danger)" : "#C07F2A";
  const metaLine = [check.object, check.basis, check.source, check.confidence, check.scope].filter(Boolean).join(" · ");
  return (
    <article className="rounded-[18px] p-4 space-y-2" style={{ ...surface, borderLeft: `3.5px solid ${tone}` }}>
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <div className="flex items-center gap-2 min-w-0">
          <span className="px-2 py-0.5 rounded-full text-[11px] font-medium shrink-0" style={tonePill(tone)}>
            {isErr ? "异常" : "提醒"}
          </span>
          <strong className="text-[14px] font-semibold">{check.title || check.label || check.name || "检查项"}</strong>
        </div>
        {check.status_label && <span className="text-[11.5px] text-ink-muted">{check.status_label}</span>}
      </div>
      {(check.impact || check.detail || check.message) && (
        <p className="text-[13px] leading-relaxed whitespace-pre-wrap text-ink-secondary">
          {check.impact || check.detail || check.message}
        </p>
      )}
      {(check.source || check.basis || check.evidences?.length) && (
        <details className="pt-1">
          <summary className="text-[12px] cursor-pointer select-none text-accent">查看依据与证据</summary>
          <div className="mt-2 p-3 rounded-[14px] text-[12px] space-y-1.5 leading-relaxed bg-surface-muted text-ink-secondary">
            {metaLine && <p className="whitespace-pre-wrap">{metaLine}</p>}
            {check.evidences?.map((e, j) => (
              <p key={j} className="pt-1" style={{ borderTop: j ? "1px solid var(--veil-hairline)" : "none" }}>
                {[e.label, e.note, e.basis, e.memId, e.eventId].filter(Boolean).join(" · ")}
              </p>
            ))}
          </div>
        </details>
      )}
    </article>
  );
}

function HealthSummary({ health, locked, onScan }: { health: Health; locked: boolean; onScan: () => void }) {
  const allChecks = health.report?.checks || [];
  const errorChecks = allChecks.filter((c) => c.severity === "error");
  const warnChecks = allChecks.filter((c) => c.severity === "warn");
  const issueChecks = [...errorChecks, ...warnChecks];
  const okChecks = allChecks.filter((c) => !["warn", "error"].includes(c.severity || ""));
  const hasReport = Boolean(health.report);
  const statusTone = !hasReport
    ? "var(--veil-ink-muted)"
    : errorChecks.length ? "var(--veil-danger)" : warnChecks.length ? "#C07F2A" : "var(--veil-positive)";
  const heading = !hasReport
    ? "尚无检查结果"
    : errorChecks.length
      ? `发现 ${errorChecks.length} 项异常${warnChecks.length ? ` · ${warnChecks.length} 项提醒` : ""}`
      : warnChecks.length ? `${warnChecks.length} 项需要留意` : "记忆库状态健康";

  return (
    <>
      <div className="rounded-[22px] p-5 flex flex-wrap items-center justify-between gap-4 veil-card-strong text-ink">
        <div className="flex items-start gap-3.5 min-w-0">
          <span className="w-10 h-10 rounded-2xl flex items-center justify-center shrink-0 mt-0.5" style={tonePill(statusTone)}>
            {errorChecks.length ? <AlertCircle className="w-5 h-5" /> : warnChecks.length || !hasReport ? <AlertTriangle className="w-5 h-5" /> : <CheckCircle2 className="w-5 h-5" />}
          </span>
          <div className="min-w-0">
            <div className="flex items-center gap-2.5 flex-wrap">
              <h2 className="font-editorial text-[22px] leading-tight font-medium">{heading}</h2>
              {health.report?.summary?.status_label && (
                <span className="px-2.5 py-0.5 rounded-full text-[11px] font-medium" style={tonePill(statusTone)}>
                  {health.report.summary.status_label}
                </span>
              )}
            </div>
            <p className="text-[12px] mt-1 text-ink-muted">
              {health.report?.scanned_at
                ? `上次检查 ${stamp(health.report.scanned_at)} · ${health.report.scope?.label || [health.report.from_date, health.report.to_date].filter(Boolean).join(" — ") || "全库当前状态"}`
                : "尚未执行过巡检"}
            </p>
          </div>
        </div>
        <MemoryButton active disabled={locked} onClick={onScan}>立即检查</MemoryButton>
      </div>

      {issueChecks.length > 0 ? (
        <section className="space-y-3" aria-label="异常与提醒项">
          <h3 className="text-[13.5px] font-semibold px-1">需要关注的问题（{issueChecks.length}）</h3>
          {issueChecks.map((c, i) => <HealthIssueCard key={i} check={c} />)}
        </section>
      ) : allChecks.length > 0 ? (
        <div
          className="rounded-[18px] px-4 py-3.5 text-[13px] flex items-center gap-2"
          style={{
            backgroundColor: "color-mix(in srgb, var(--veil-positive) 9%, var(--veil-surface))",
            border: "1px solid color-mix(in srgb, var(--veil-positive) 25%, transparent)",
            color: "var(--veil-positive)",
          }}
        >
          <CheckCircle2 className="w-4 h-4 shrink-0" />
          <span>本次共检查 {allChecks.length} 项，全部通过，没有发现异常。</span>
        </div>
      ) : null}

      {okChecks.length > 0 && issueChecks.length > 0 && (
        <div className="rounded-[18px] px-4 py-3 bg-surface border border-hairline">
          <div className="text-[12px] mb-2 text-ink-muted">以下 {okChecks.length} 项检查正常</div>
          <div className="flex flex-wrap gap-1.5">
            {okChecks.map((c, i) => (
              <span key={i} className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full text-[11.5px] bg-surface-muted text-ink-secondary">
                <span className="w-1.5 h-1.5 rounded-full" style={{ backgroundColor: "var(--veil-positive)" }} />
                {c.title || c.label || c.name}
              </span>
            ))}
          </div>
        </div>
      )}

      {health.report?.period?.requested && (
        <article className="rounded-[18px] p-4 veil-card-strong text-ink">
          <h3 className="text-sm font-medium">指定期间变化与异常</h3>
          <p className="text-xs mt-2 whitespace-pre-wrap leading-relaxed text-ink-muted">
            {health.period_lines?.length
              ? health.period_lines.join("\n")
              : health.report.period.status === "incomplete" ? "指定期间检查未完成，计数未统计。" : "本次报告没有返回期间明细。"}
          </p>
          {health.report.period.historical_state?.delta_known === false && (
            <p className="text-xs mt-1 text-ink-muted">{health.report.period.historical_state.limit || "历史快照变化未知"}</p>
          )}
        </article>
      )}
    </>
  );
}

function RecallDetails({ turn, setError }: { turn: Turn; setError: (message: string) => void }) {
  const [report, setReport] = useState("");
  const reportRequest = useMemoryRequest<{ markdown: string }>(data => setReport(data.markdown || ""), setError);
  function openReport() {
    setReport("");
    void reportRequest.load("/api/brain/recall-report?" + new URLSearchParams({ request_id: turn.request_id }));
  }

  return (
    <>
      <h2 className="font-editorial text-[20px]">{turn.summary || "召回详情"}</h2>
      <p className="text-xs mt-1 text-ink-muted">{stamp(turn.time)} · {turn.model || "—"} · {turn.purpose_label || turn.purpose}</p>
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 my-5">
        {([
          ["预估 Token", turn.tokens?.estimated],
          ["实际输入", turn.tokens?.actual_input],
          ["缓存命中", turn.tokens?.cache_hit],
          ["记忆注入", turn.tokens?.memory_tokens],
        ] as const).map(([label, value]) => (
          <div key={label}>
            <p className="text-xs text-ink-muted">{label}</p>
            <p className="text-sm mt-1">{value ?? "未记录"}</p>
          </div>
        ))}
      </div>
      <h3 className="text-sm font-medium">召回链路</h3>
      {turn.recall_evidence_state === "missing" ? (
        <p className="text-xs mt-2 text-ink-muted">这轮没有记录召回追踪证据。</p>
      ) : (
        <div className="mt-2 flex flex-wrap gap-2">
          {(turn.recall_chain || []).map((s) => (
            <span className={pill} style={surface} key={s.key}>
              {s.label} · {s.state === "missing" ? "证据缺失" : s.state === "not_run" ? "未执行" : s.state === "hit" ? "命中 " + (s.count ?? "") : "未命中"}
            </span>
          ))}
        </div>
      )}
      {([
        ["已注入", turn.injected],
        ["未选中", turn.dropped_candidates],
      ] as const).map(([label, rows]) => (
        <div key={label} className="mt-5">
          <h3 className="text-sm font-medium">{label}</h3>
          {rows?.length ? (
            rows.map((m, i) => {
              const isObj = typeof m === "object" && m !== null;
              const labelText = isObj ? m.title || m.memory_id || m.id || "—" : String(m);
              const reason = isObj && "drop_reason" in m && m.drop_reason ? " · " + m.drop_reason : "";
              return <p key={isObj ? m.memory_id || m.id || i : String(m) || i} className="text-xs mt-2 text-ink-muted">{labelText}{reason}</p>;
            })
          ) : (
            <p className="text-xs mt-2 text-ink-muted">暂无记录</p>
          )}
        </div>
      ))}
      <MemoryButton className="mt-5" onClick={openReport}>查看完整报告</MemoryButton>
      {report && <pre className="whitespace-pre-wrap break-words text-xs mt-3 leading-6">{report}</pre>}
    </>
  );
}

export function MemoryEngineView({
  mode,
  onOpenVault,
  tab,
  setTab,
  reviewAllowed = true,
}: {
  tab: EngineTab;
  setTab: (tab: EngineTab) => void;
  reviewAllowed?: boolean;
  mode: "desktop" | "mobile";
  onOpenVault?: () => void;
}) {
  const [overview, setOverview] = useState<Overview | null>(null);
  const [health, setHealth] = useState<Health | null>(null);
  const dream = overview?.consolidation;
  const lastDream = dream?.effective?.last_reason || dream?.effective?.last_status || "";
  const [turns, setTurns] = useState<Turn[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [turn, setTurn] = useState<Turn | null>(null);
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [filters, setFilters] = useState({ date: "", purpose: "", model: "", status: "" });
  const [draft, setDraft] = useState(filters);
  const filterField = (key: keyof typeof draft) => ({
    className: field,
    style: surface,
    value: draft[key],
    onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setDraft({ ...draft, [key]: event.target.value }),
  });
  const [schedule, setSchedule] = useState("");
  const [notice, setNotice] = useState("");
  const { busy, error, setError, run } = useAsyncTask();

  const { loading, reload } = useMemoryRead(
    tab === "overview"
      ? "/api/brain/overview"
      : tab === "health"
        ? "/api/brain/health?format=markdown"
        : "/api/brain/recall-turns?" +
          new URLSearchParams({ page: String(page), limit: "20", ...Object.fromEntries(Object.entries(filters).filter(([, v]) => v)) }),
    (data: Overview | Health | { items: Turn[]; total: number }) => {
      if (tab === "overview") setOverview(data as Overview);
      else if (tab === "health") {
        const h = data as Health;
        setHealth(h);
        setSchedule(h.settings?.enabled ? h.settings.schedule : "manual_only");
      } else {
        const list = data as { items: Turn[]; total: number };
        setTurns(list.items || []);
        setTotal(list.total || 0);
        setTurn((old) => list.items?.find((x) => x.request_id === old?.request_id) || null);
      }
    },
    setError,
  );

  const locked = busy || loading;

  const state = dream?.effective, last = dream?.recent_runs?.[0];
  useEffect(() => {
    if (!state?.running || tab !== "overview") return;
    const id = window.setTimeout(reload, 3000);
    return () => window.clearTimeout(id);
  }, [state, tab, reload]);
  const saveDream = (values: Record<string, boolean | number>) => run(async () => {
    await api("/api/brain/consolidation/settings", { values, expected_revision: dream?.settings_revision });
    setNotice("");
    reload();
  });
  const runDream = (action: string) => {
    if (busy) return;
    setNotice("");
    void run(async () => {
      const { status } = await api<{ status: string }>("/api/brain/consolidation/run", { action });
      if (status !== "running") setNotice(dreamResult[status] || status);
      reload();
    });
  };
  const layerToggle = (layer: Layer) => {
    if (busy || layer.protected || !layer.toggle_key) return;
    void run(async () => {
      await api("/api/brain/layer-toggle", { layer_id: layer.id, enabled: !layer.enabled });
      reload();
    });
  };
  const healthScan = (range = false) => {
    if (locked) return;
    if (range && (!from || !to || from > to)) return setError("请选择有效的起止日期");
    void run(async () => {
      const res = await api<Health>("/api/brain/health/scan", { from: range ? from : "", to: range ? to : "", format: "markdown" });
      if (!res.report) throw Error("未返回巡检报告");
      setHealth((old) => ({ ...old, ...res, markdown: res.markdown, period_lines: res.period_lines }));
      setNotice("检查完成");
    });
  };
  const saveSchedule = () => {
    if (locked) return;
    void run(async () => {
      const data = await api<{ settings: Health["settings"] }>("/api/brain/health/settings", { enabled: schedule !== "manual_only", schedule });
      if (!data.settings) throw Error("未返回巡检配置");
      setHealth((old) => ({ ...old, settings: data.settings }));
      setSchedule(data.settings.enabled ? data.settings.schedule : "manual_only");
      setNotice("已保存");
    });
  };

  const tabs = [
    ["overview", "运行与健康"],
    ["recall", "召回链路"],
    ["health", "健康检查"],
  ] as const;
  const counts = overview?.counts;

  return (
    <div
      className={"flex-1 h-full min-h-0 flex flex-col w-full mx-auto overflow-hidden " + (mode === "mobile" ? "px-4 pt-3 pb-4" : "px-8 lg:px-12 pt-4 pb-6 max-w-[1320px]")}
      style={{ color: "var(--veil-ink)" }}
    >
      <MemoryViewHeader
        title="记忆引擎"
        titleClassName="font-editorial text-[32px] leading-none font-medium tracking-tight"
        tabs={tabs}
        activeTab={tab}
        tabDisabled={busy}
        mb="mb-6"
        error={error}
        notice={notice}
        onSelectTab={(key) => {
          if (busy) return;
          setTurn(null);
          setTab(key);
          setError("");
          setNotice("");
        }}
        rightAction={
          onOpenVault && (
            <button type="button" onClick={onOpenVault} className="text-[12.5px] cursor-pointer hover:opacity-80 whitespace-nowrap text-ink-muted">
              ← 记忆库
            </button>
          )
        }
      />

      <div
        className="flex-1 min-h-0 overflow-y-auto pb-10 veil-scroll"
        style={mode === "mobile" ? { paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 32px)" } : undefined}
      >
        {loading && <p className="text-xs text-ink-muted">读取中…</p>}
        {error && (
          <MemoryButton disabled={locked} onClick={() => { if (!locked) reload(); }}>
            <RefreshCw size={14} className="inline mr-1" />重试
          </MemoryButton>
        )}

        {tab === "overview" && overview && (
          <div className="space-y-10">
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-6 pb-7 border-b border-hairline">
              {([
                ["活跃记忆", counts?.active],
                ["共同经历", counts?.events_total],
                ["本周新增", counts?.week_added],
                ["本周修订", counts?.week_updated],
              ] as const).map(([label, value]) => (
                <div key={label}>
                  <p className="text-xs text-ink-muted">{label}</p>
                  <p className="font-editorial text-[34px] leading-none font-medium tabular-nums mt-1">{value ?? "—"}</p>
                </div>
              ))}
            </div>
            <div className="grid grid-cols-1 lg:grid-cols-12 gap-10 lg:gap-12 items-start">
              <section className="lg:col-span-5 space-y-2" aria-label="六层记忆引擎">
                <div className="flex items-baseline justify-between pb-2.5 border-b border-hairline">
                  <h2 className="text-[14.5px] font-semibold">六层记忆引擎</h2>
                </div>
                <div className="divide-y border-hairline">
                  {(overview.layers || []).map((layer) => (
                    <div key={layer.id} className="py-3.5 border-hairline">
                      <div className="flex items-center justify-between gap-3">
                        <span className="text-[13.5px] font-medium">{layer.name}</span>
                        {layer.toggle_key && !layer.protected ? (
                          <div className="flex items-center gap-2">
                            {layer.tone === "warn" && <span className="text-xs text-danger">{layer.status_text}</span>}
                            <HairlineSwitch checked={layer.enabled} disabled={busy} ariaLabel={layer.name} onChange={() => layerToggle(layer)} />
                          </div>
                        ) : (
                          <span className="text-xs text-ink-muted">{layer.status_text || "—"}</span>
                        )}
                      </div>
                      {layer.detail && <p className="text-xs leading-5 mt-2 text-ink-muted">{layer.detail}</p>}
                    </div>
                  ))}
                </div>
              </section>
              <div className="lg:col-span-7 space-y-8">
                <MemoryGrowthPanel initialGrowth={overview.growth} />
                <section>
                  <div className="flex justify-between items-center">
                    <h2 className="font-editorial text-[20px]">认知整理</h2>
                    <MemoryButton disabled={busy || dream?.available === false || !dream} onClick={() => runDream(state?.running ? "stop" : "start")}>
                      {state?.running ? "停止" : state?.code === "skipped_night" ? "继续整理" : "整理一次"}
                    </MemoryButton>
                  </div>
                  {dream?.available === false ? (
                    <p className="text-xs mt-2" role="alert">{dream.error || "暂时无法读取整理状态"}</p>
                  ) : dream?.available && (
                    <div className="text-xs mt-2 leading-6 text-ink-muted">
                      <p>{state?.status_text} · {state?.model} · {state?.follow_chat ? "跟随聊天" : "独立模型"} · 推理 {state?.effort || "模型默认"}</p>
                      <p>待整理 {state?.pending_memories} 条记忆、{state?.pending_autonomy} 次自主活动 {state?.oldest && `· 最早 ${stamp(state.oldest)}`}</p>
                      <p>{dream.budget?.spent_cny == null ? "今日账本暂不可读" : `今日 ¥${dream.budget.spent_cny} · 共享余额 ¥${dream.budget.remaining_cny}`}</p>
                      {Number(dream.budget?.pending_cny) > 0 && <p>在途预留 ¥{dream.budget?.pending_cny}，停止后按回执结算</p>}
                      {last && lastDream !== "no_new_material" && (() => {
                        const changed = last.changes ? last.changes.length : (last.results?.cognition_updates?.filter(u => u.governance_outcome === "accepted").length || 0);
                        return <p>上批送出 {last.inputs?.new_memory_ids?.length || 0} 条记忆、{last.inputs?.autonomy_ids?.length || 0} 次活动 · 实际修改 {changed} 项 · ¥{last.cost_cny}</p>;
                      })()}
                      <div className="flex flex-wrap gap-4">
                        <select aria-label="自动整理间隔" disabled={busy} value={Math.ceil((dream.settings?.interval_hours || 24) / 24)}
                          onChange={e => saveDream({ interval_hours: Number(e.target.value) * 24 })}>
                          {[1, 2, 3, 4, 5, 6, 7].map(n => <option key={n} value={n}>{n === 1 ? "每晚" : `每 ${n} 晚`}</option>)}
                        </select>
                        <button disabled={busy} onClick={() => saveDream({ enabled: !dream.settings?.enabled })}>{dream.settings?.enabled ? "暂停自动整理" : "开启自动整理"}</button>
                        {dream.settings?.enabled && !state?.running && state?.code !== "skipped_night" && <button disabled={busy} onClick={() => runDream("skip")}>跳过今晚</button>}
                      </div>
                      {dream.effective?.last_run_at && (
                        <p role="status">上次 {stamp(dream.effective.last_run_at)} · {dreamResult[lastDream] || lastDream}</p>
                      )}
                    </div>
                  )}
                </section>
                <section>
                  <div className="flex justify-between">
                    <h2 className="font-editorial text-[20px]">健康检查</h2>
                    <button className="text-xs underline cursor-pointer" onClick={() => setTab("health")}>查看</button>
                  </div>
                  <p className="text-sm mt-2 text-ink-muted">
                    {overview.health_summary?.status_label || (overview.health_summary?.warn_count || overview.health_summary?.error_count ? "有待关注项" : "查看最近检查")}
                  </p>
                </section>
                {!!overview.activities?.length && (
                  <section>
                    <h2 className="font-editorial text-[20px] mb-3">最近的记忆</h2>
                    <div className="space-y-2">
                      {overview.activities.slice(0, 6).map((a, i) => (
                        <div key={i} className="rounded-[18px] p-4 veil-card-strong text-ink">
                          <div className="flex justify-between text-sm">
                            <span>{a.title || "记忆变更"}</span>
                            <span className="text-xs text-ink-muted">{stamp(a.time)}</span>
                          </div>
                          {a.detail && <p className="text-xs mt-1 text-ink-muted">{a.detail}</p>}
                        </div>
                      ))}
                    </div>
                  </section>
                )}
              </div>
            </div>
          </div>
        )}

        {tab === "recall" && (
          <div className="space-y-4">
            <form
              className="flex flex-wrap gap-2"
              onSubmit={(e) => {
                e.preventDefault();
                setPage(1);
                setTurn(null);
                setFilters(draft);
                reload();
              }}
            >
              <input type="date" {...filterField("date")} aria-label="日期" />
              <select {...filterField("purpose")} aria-label="用途">
                <option value="">全部用途</option>
                <option value="chat">聊天</option>
                <option value="experience">经历整理</option>
                <option value="judge">想起判官</option>
              </select>
              <input {...filterField("model")} placeholder="模型" />
              <select {...filterField("status")} aria-label="召回状态">
                <option value="">全部结果</option>
                <option value="hit">实际命中</option>
                <option value="miss">未命中</option>
              </select>
              <MemoryButton><Search size={14} /></MemoryButton>
            </form>
            <MemorySplitPane
              mobile={mode === "mobile"}
              selected={!!turn}
              className="flex gap-4 min-h-0"
              onBack={() => setTurn(null)}
              emptyText="选择一轮对话"
              list={
                <>
                  {turns.map((t) => (
                    <button
                      key={t.request_id}
                      className="w-full text-left rounded-[18px] p-4 veil-card-strong text-ink"
                      onClick={() => setTurn(t)}
                    >
                      <span className="text-sm">{t.summary || "对话轮次"}</span>
                      <span className="block text-xs mt-1 text-ink-muted">{stamp(t.time)} · {t.model || "—"}</span>
                    </button>
                  ))}
                  {!turns.length && !loading && !error && <p className="text-sm text-ink-muted">暂无召回记录</p>}
                  <MemoryPagination
                    canPrev={page > 1}
                    canNext={page * 20 < total}
                    onPrev={() => { setTurn(null); setPage((p) => Math.max(1, p - 1)); }}
                    onNext={() => { setTurn(null); setPage((p) => p + 1); }}
                    label={`${page} / ${Math.max(1, Math.ceil(total / 20))}`}
                  />
                </>
              }
            >
              {turn && <RecallDetails key={turn.request_id} turn={turn} setError={setError} />}
            </MemorySplitPane>
          </div>
        )}

        {tab === "health" && reviewAllowed && <MemoryReviewDialog />}
        {tab === "health" && health && (
          <div className="space-y-5 max-w-[920px]">
            <HealthSummary health={health} locked={locked} onScan={() => healthScan()} />
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              {health.settings && (
                <div className="rounded-[18px] p-4 flex items-center justify-between gap-2 flex-wrap veil-card-strong text-ink">
                  <label className="text-[13px] flex items-center gap-2.5">
                    <span>巡检频率</span>
                    <select
                      className={field}
                      style={surface}
                      aria-label="检查频率"
                      disabled={locked}
                      value={schedule}
                      onChange={(e) => { if (!locked) setSchedule(e.target.value); }}
                    >
                      <option value="daily_night">每日夜间</option>
                      <option value="every_6h">每 6 小时</option>
                      <option value="manual_only">仅手动</option>
                    </select>
                  </label>
                  <MemoryButton disabled={locked} onClick={saveSchedule}>保存</MemoryButton>
                </div>
              )}
              <details className="rounded-[18px] p-4 text-[13px] veil-card-strong text-ink">
                <summary className="cursor-pointer select-none font-medium">按日期范围巡检</summary>
                <div className="flex flex-wrap gap-2 mt-3 items-center">
                  <input type="date" className={field} style={surface} aria-label="巡检开始日期" value={from} onChange={(e) => setFrom(e.target.value)} />
                  <span className="text-xs text-ink-muted">至</span>
                  <input type="date" className={field} style={surface} aria-label="巡检结束日期" value={to} onChange={(e) => setTo(e.target.value)} />
                  <MemoryButton active disabled={locked} onClick={() => healthScan(true)}>检查日期范围</MemoryButton>
                </div>
              </details>
            </div>

            {health.markdown && (
              <MemoryMarkdownReport
                title="查看完整 Markdown 报告"
                markdown={health.markdown}
                downloadName="veil-brain-health.md"
                onNotice={setNotice}
                onError={setError}
              />
            )}
          </div>
        )}
      </div>
    </div>
  );
}
