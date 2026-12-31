import { useEffect, useRef, useState } from "react";
import { ChevronLeft, ChevronRight, Plus, RefreshCw, Plug, X, Pencil, Trash2 } from "lucide-react";
import { api } from "../liveChat";
import {
  CatalogForm,
  Field,
  HairlineSwitch,
  UnderlineTabs,
  VEIL_BUTTON,
  VEIL_INPUT,
  draftField,
  errorMessage,
  selectField,
  useAsyncTask,
} from "./uiPrimitives";

type Service = {
  id: string;
  builtin?: boolean;
  adapter?: string;
  managed?: string;
  direct_grant?: boolean;
  command?: string;
  args?: string[];
  cwd?: string | null;
  enabled: boolean;
  permission?: string;
  status?: string;
  error?: string;
  tools?: string[];
  trusted_reads?: Record<string, string>;
  read_candidates?: Record<string, string>;
  observer_url?: string;
  package?: { name: string; version: string; description: string; sha256?: string };
  source?: string;
};
type Journey = {
  state?: { pos?: number[]; path?: { lat: number; lon: number }[]; last_text?: string };
  postcards?: { text?: string; stamp?: { place?: string } }[];
};
type View = { enabled: boolean; services: Service[]; revision: number; error?: string };
type Props = { mode?: "desktop" | "mobile" };

const GARDEN_URL = "https://galatea.abysslumina.com/";

function projectConfig(view: View, mode: Props["mode"]): { enabled: boolean; services: Service[] } {
  return {
    enabled: view.enabled,
    services: view.services.map(({ id, builtin, adapter, managed, direct_grant, command, args, cwd, enabled, permission, package: metadata, trusted_reads }) =>
      builtin
        ? { id, builtin: true, adapter, enabled }
        : { id, managed, direct_grant, command, args, cwd, enabled, permission, ...(mode === "desktop" ? { ...(metadata ? { package: metadata } : {}), ...(trusted_reads ? { trusted_reads } : {}) } : {}) },
    ),
  };
}

const blankForm = () => ({ id: "", command: "", args: "", cwd: "", permission: "ask", enabled: true });
const serviceForm = (s: Service) => ({
  id: s.id, command: s.command || "", args: (s.args || []).join("\n"),
  cwd: s.cwd || "", permission: s.permission || "ask", enabled: s.enabled,
});

function permissionLabel(s: Service) {
  if (s.managed === "nowhere") return s.direct_grant ? "已授权直接调用（停用即撤销）" : "直接调用授权已撤销";
  if (s.builtin) return "VEIL 内置";
  if (s.managed) return "按具体操作确认";
  return s.permission === "ask" ? "每次询问" : "直接调用";
}

function statusLabel(s: Service, masterEnabled: boolean) {
  if (s.error) return "连接失败";
  if (!masterEnabled) return "总开关关闭";
  if (!s.enabled) return "已停用";
  if (s.status === "connected") return s.builtin ? "已启用" : "已连接";
  return s.status === "connecting" ? "连接中" : "未连接";
}

export function McpToolsView({ mode = "desktop" }: Props) {
  const [view, setView] = useState<View | null>(null);
  const [selected, setSelected] = useState("");
  const [mobileDetailOpen, setMobileDetailOpen] = useState(false);
  const [filter, setFilter] = useState<"all" | "active" | "disabled">("all");
  const [loading, setLoading] = useState(false);
  const [form, setForm] = useState<ReturnType<typeof blankForm> | null>(null);
  const [editing, setEditing] = useState(false);
  const formBase = useRef<View | null>(null);
  const [journey, setJourney] = useState<Journey | null>(null);
  const saveTask = useAsyncTask(true);

  async function openJourney(service: Service) {
    try {
      if (mode === "desktop" && service.observer_url) {
        if ((await window.veilDesktop.openMcpPage?.(service.observer_url)) === false) saveTask.setError("打不开旅程地图");
        return;
      }
      saveTask.setError("");
      setJourney(await api<Journey>("/api/mobile/nowhere"));
    } catch (e) {
      saveTask.setError(errorMessage(e));
    }
  }

  async function load(retry = false) {
    setLoading(true);
    saveTask.setError("");
    try {
      const data = await api<View>(retry ? "/api/mcp?retry=1" : "/api/mcp");
      setView(data);
      setSelected((old) => (data.services.some((s) => s.id === old) ? old : data.services[0]?.id || ""));
      return data;
    } catch (e) {
      saveTask.setError(errorMessage(e));
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void load();
  }, []);

  async function save(change: (current: ReturnType<typeof projectConfig>) => ReturnType<typeof projectConfig> | { manifest: unknown }, base = view) {
    if (!base || loading) return false;
    return Boolean(
      await saveTask.run(async () => {
        try {
          const result = await api<View>("/api/mcp", { ...change(projectConfig(base, mode)), revision: base.revision });
          setView(result);
          return true;
        } catch (e) {
          if ((e as {status?: number}).status === 409) {
            const fresh = await load();
            if (fresh && formBase.current === base) {
              formBase.current = fresh;
              setForm(draft => {
                if (!draft) return draft;
                const old = base.services.find(s => s.id === draft.id);
                const current = fresh.services.find(s => s.id === draft.id);
                if (!old || !current) return draft;
                const previous = serviceForm(old);
                const changes = Object.fromEntries(Object.entries(draft).filter(([key, value]) => value !== previous[key as keyof typeof previous]));
                return { ...serviceForm(current), ...changes };
              });
            }
          }
          throw e;
        }
      }),
    );
  }

  const isMobile = mode === "mobile";
  const mobilePad = isMobile ? { paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 28px)" } : undefined;
  const services = view?.services || [];
  const active = services.find((s) => s.id === selected);
  const activeCount = services.filter((s) => s.enabled).length;
  const activeToolsCount = view?.enabled ? services.reduce((n, s) => n + (s.enabled ? s.tools?.length || 0 : 0), 0) : 0;
  const shown = services.filter((s) => filter === "all" || s.enabled === (filter === "active"));
  const switchDisabled = !view?.enabled || loading || saveTask.busy;

  const serviceSwitchDisabled = (s: Service) => switchDisabled || (isMobile && !!s.package && !s.enabled);

  function edit(service?: Service) {
    formBase.current = view;
    setEditing(!!service);
    setForm(service ? serviceForm(service) : blankForm());
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!form || !formBase.current) return;
    const item = {
      id: form.id.trim(),
      command: form.command.trim(),
      args: form.args.split(/\r?\n/).filter(Boolean),
      cwd: form.cwd.trim() || null,
      enabled: form.enabled,
      permission: form.permission,
    };
    if (editing && !formBase.current.services.some(s => s.id === item.id)) {
      saveTask.setError("该服务已被移除，无法保存此修改。");
      return;
    }
    const ok = await save((current) => ({
      ...current,
      services: editing
        ? current.services.map((s) => (s.id === item.id ? { ...s, ...item, enabled: s.enabled } : s))
        : [...current.services, item],
    }), formBase.current);
    if (ok) {
      setSelected(item.id);
      setForm(null);
    }
  }

  async function importPackage(file: File) {
    if (!view || loading || file.size > 16_384) { saveTask.setError("请选择小于 16 KB 的 JSON 扩展清单。"); return; }
    try {
      const manifest = JSON.parse(await file.text());
      if (view?.services.some(s => s.id === manifest?.id && s.enabled) && !window.confirm("更新会停用当前扩展，请确认。")) return;
      if (await save(() => ({ manifest }))) { setSelected(manifest.id); setForm(null); }
    } catch (e) { saveTask.setError(errorMessage(e)); }
  }

  async function toggle(s: Service) {
    const enabled = !s.enabled;
    if (s.package && enabled && (mode !== "desktop" || !window.confirm("仅启用你已审阅并信任的当前角色本地源码。此操作会启动程序；工具调用仍每次询问。"))) return;
    if (s.managed === "nowhere" && enabled && mode === "desktop" && !window.confirm("允许直接调用此服务并更改旅程，停用时撤销。继续？")) {
      return;
    }
    await save((current) => ({
      ...current,
      services: current.services.map((item) =>
        item.id === s.id
          ? {
              ...item,
              enabled,
              ...(s.managed === "nowhere" && (mode === "desktop" || !enabled) ? { direct_grant: enabled } : {}),
            }
          : item,
      ),
    }));
  }

  async function toggleTrustedRead(service: Service, tool: string) {
    const signature = service.read_candidates?.[tool];
    const granted = service.trusted_reads?.[tool];
    const revoke = !!granted && (!signature || granted === signature);
    if (!revoke && (!signature || !window.confirm(`确认 ${service.id} / ${tool} 是可信的纯读取工具？它将可直接反复调用，不允许借此写入或改变外部状态。`))) return;
    await save(current => ({ ...current, services: current.services.map(s => {
      if (s.id !== service.id) return s;
      const trusted_reads = { ...s.trusted_reads };
      if (revoke) delete trusted_reads[tool];
      else trusted_reads[tool] = signature!;
      return { ...s, trusted_reads };
    }) }));
  }

  async function remove(s: Service) {
    if (!window.confirm(`移除 MCP 服务「${s.id}」？`)) return;
    if (await save((current) => ({ ...current, services: current.services.filter((item) => item.id !== s.id) }))) {
      setSelected("");
      setForm(null);
    }
  }

  const filterTabs = [
    ["all", `全部 ${services.length}`],
    ["active", `运行中 ${activeCount}`],
    ["disabled", `已停用 ${services.length - activeCount}`],
  ] as const;

  return (
    <section className="flex-1 min-h-0 flex flex-col overflow-hidden text-ink">
      <header className="shrink-0 px-4 md:px-8 pt-5 pb-4 flex items-center justify-between gap-4 flex-wrap border-b border-hairline">
        <div className="flex items-baseline gap-3.5 flex-wrap">
          <h1 className="font-editorial text-[26px] font-medium leading-none">工具与 MCP</h1>
          {view && (
            <span className="font-mono-num text-[12px] text-ink-muted">
              {activeCount} / {services.length} 运行中 · {activeToolsCount} 个工具可用
            </span>
          )}
        </div>
        <div className="flex items-center gap-3">
          <div className="inline-flex items-center gap-2.5 px-3.5 py-1.5 rounded-full bg-surface border border-border">
            <span className="text-[12.5px] text-ink-secondary">MCP 服务</span>
            <HairlineSwitch
              checked={!!view?.enabled}
              disabled={!view || loading || saveTask.busy}
              ariaLabel="MCP 服务"
              onChange={() => void save((current) => ({ ...current, enabled: !current.enabled }))}
            />
          </div>
          <button
            type="button"
            className="w-9 h-9 rounded-full flex items-center justify-center cursor-pointer transition-colors hover:bg-black/[0.04] border border-border text-ink-secondary"
            disabled={loading || saveTask.busy}
            onClick={() => void load(true)}
            aria-label="刷新 MCP"
            title="刷新连接状态"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
          </button>
          {mode === "desktop" && (
            <>
            <label className={VEIL_BUTTON + " veil-card-strong"}>
              导入 / 更新扩展
              <input type="file" className="sr-only" accept=".json,application/json" aria-label="导入扩展清单" disabled={!view || loading || saveTask.busy}
                onChange={(e) => { const file = e.currentTarget.files?.[0]; e.currentTarget.value = ""; if (file) void importPackage(file); }} />
            </label>
            <button
              type="button"
              onClick={() => edit()}
              className="inline-flex items-center gap-1.5 px-4 py-2 rounded-full text-[12.5px] font-medium cursor-pointer transition-transform active:scale-95 bg-accent text-accent-ink"
            >
              <Plus className="w-3.5 h-3.5" />
              添加服务
            </button>
            </>
          )}
        </div>
      </header>

      {[saveTask.error, view?.error].map(
        (message, index) => message && <p key={index} role="alert" className="px-4 md:px-8 text-sm text-danger">{message}</p>,
      )}
      {!view && !saveTask.error && <p className="px-4 md:px-8 py-4 text-sm text-ink-muted">读取中…</p>}

      {view && (
        <div className="flex-1 flex flex-col md:flex-row min-h-0 overflow-hidden">
          <aside
            className={`${isMobile ? (mobileDetailOpen ? "hidden" : "flex-1 w-full") : "md:w-[304px] lg:w-[330px] max-md:max-h-[42%] shrink-0 md:border-r max-md:border-b"} flex flex-col min-h-0`}
            style={{ borderColor: "var(--veil-hairline)" }}
          >
            <div className="px-4 md:px-6 pt-2.5 shrink-0 border-b border-hairline">
              <UnderlineTabs tabs={filterTabs} active={filter} onSelect={setFilter} className="flex items-center gap-5" />
            </div>
            <div className="flex-1 overflow-y-auto veil-scroll px-3 py-2.5 space-y-1.5" style={mobilePad}>
              {shown.map((s) => (
                <div
                  key={s.id}
                  className="group relative flex items-center justify-between gap-3 px-3.5 py-3 rounded-[16px] transition-colors"
                  style={{
                    backgroundColor: isMobile || (selected === s.id && !form) ? "var(--veil-surface)" : "transparent",
                    border: isMobile ? "1px solid var(--veil-border)" : undefined,
                  }}
                >
                  {!isMobile && selected === s.id && !form && (
                    <span className="absolute left-0 top-3 bottom-3 w-[2.5px] rounded-full bg-accent" />
                  )}
                  <button
                    type="button"
                    className="flex flex-1 items-center gap-3 min-w-0 text-left cursor-pointer"
                    onClick={() => {
                      setSelected(s.id);
                      setForm(null);
                      setJourney(null);
                      if (isMobile) setMobileDetailOpen(true);
                    }}
                  >
                    <span
                      className="w-9 h-9 rounded-[12px] flex items-center justify-center shrink-0 transition-colors"
                      style={{
                        backgroundColor: view.enabled && s.enabled ? "var(--veil-accent-soft)" : "var(--veil-surface-muted)",
                        color: view.enabled && s.enabled ? "var(--veil-accent)" : "var(--veil-ink-faint)",
                      }}
                    >
                      <Plug className="w-4 h-4" />
                    </span>
                    <span className="min-w-0">
                      <strong className="block font-mono-num text-[13.5px] font-semibold truncate">{s.package?.name || s.id}</strong>
                      <span className="mt-0.5 flex items-center gap-2 text-[11px] text-ink-faint">
                        <span className="inline-flex items-center gap-1">
                          <span
                            className="w-1.5 h-1.5 rounded-full"
                            style={{
                              backgroundColor: s.error
                                ? "var(--veil-danger)"
                                : view.enabled && s.enabled && s.status === "connected"
                                  ? "var(--veil-positive)"
                                  : "var(--veil-ink-faint)",
                            }}
                          />
                          {statusLabel(s, view.enabled)}
                        </span>
                        · {s.tools?.length || 0} 工具
                      </span>
                    </span>
                    {isMobile && <ChevronRight className="absolute right-3 w-4 h-4 opacity-45" aria-hidden="true" />}
                  </button>
                  <div className={`flex items-center gap-2 shrink-0 ${isMobile ? "mr-6" : ""}`}>
                    <HairlineSwitch checked={s.enabled} disabled={serviceSwitchDisabled(s)} ariaLabel={`开关 ${s.id}`} stopPropagation onChange={() => void toggle(s)} />
                  </div>
                </div>
              ))}
              {!shown.length && <p className="py-8 text-center text-[13.5px] text-ink-muted">暂无服务</p>}
            </div>
          </aside>

          <div
            className={`${isMobile && !mobileDetailOpen ? "hidden" : "flex-1"} min-h-0 overflow-y-auto veil-scroll px-4 md:px-9 py-5 md:py-7 min-w-0`}
            style={mobilePad}
          >
            <div className="max-w-[740px] space-y-4">
              {isMobile && (
                <button
                  type="button"
                  onClick={() => setMobileDetailOpen(false)}
                  className="inline-flex items-center gap-1 text-[13.5px] font-medium cursor-pointer -ml-1 text-accent"
                >
                  <ChevronLeft className="w-4 h-4" />
                  <span>返回服务列表</span>
                </button>
              )}
              {form ? (
                <CatalogForm title={editing ? "编辑服务" : "添加本地服务"} busy={loading || saveTask.busy} onSubmit={submit} onClose={() => setForm(null)}>
                  {draftField("服务标识", form, setForm, "id", { required: true, readOnly: editing }, true)}
                  {draftField("启动命令", form, setForm, "command", { required: true }, true)}
                  <Field label="参数（每行一个）" plain>
                    <textarea
                      className={VEIL_INPUT}
                      rows={3}
                      value={form.args}
                      onChange={(e) => setForm({ ...form, args: e.target.value })}
                    />
                  </Field>
                  {draftField("工作目录", form, setForm, "cwd", {}, true)}
                  {selectField("调用权限", form, setForm, "permission", [["ask", "每次询问"], ["direct", "直接调用"]], true)}
                </CatalogForm>
              ) : active ? (
                <>
                  <div className="flex items-center justify-between gap-3">
                    <div>
                      <h2 className="text-lg font-medium">{active.package?.name || active.id}</h2>
                      <p className="text-xs mt-1 text-ink-muted">{statusLabel(active, view.enabled)}</p>
                    </div>
                    <div className="inline-flex gap-2.5 items-center text-sm">
                      <span className="text-ink-secondary">启用</span>
                      <HairlineSwitch checked={active.enabled} disabled={serviceSwitchDisabled(active)} ariaLabel={`启用 ${active.id}`} onChange={() => void toggle(active)} />
                    </div>
                  </div>
                  {active.package && <div className="space-y-1 text-sm">
                    <p className="text-xs text-ink-muted">{active.id} · {active.package.version} · {active.source || "角色本地源码"}</p>
                    <p>{active.package.description}</p>
                  </div>}
                  {active.error && <p role="alert" className="text-sm text-danger">{active.error}</p>}
                  <p className="text-xs text-ink-muted">
                    {permissionLabel(active)} · {active.tools?.length || 0} 个工具
                  </p>
                  <h3 className="text-[14px] font-semibold">可用工具</h3>
                  <div className="flex flex-wrap gap-1.5">
                    {[...new Set([...(active.tools || []), ...Object.keys(active.trusted_reads || {})])].map(t => {
                      const signature = active.read_candidates?.[t];
                      const granted = active.trusted_reads?.[t];
                      const trusted = !!granted && (!signature || granted === signature);
                      return mode === "desktop" && (signature || granted) ? (
                        <button type="button" key={t} className={`rounded-full px-2 py-1 text-xs ${trusted ? "bg-accent-soft text-accent" : "bg-surface-muted"}`}
                          aria-label={`${trusted ? "撤销可信只读" : "确认为可信只读"} ${t}`} disabled={loading || saveTask.busy}
                          onClick={() => void toggleTrustedRead(active, t)}>{t}{trusted ? " · 只读" : ""}</button>
                      ) : <span key={t} className="rounded-full px-2 py-1 text-xs bg-surface-muted">{t}</span>;
                    })}
                  </div>
                  {active.id === "galatea_garden" && (
                    <a
                      className={VEIL_BUTTON + " veil-card-strong"}
                      href={GARDEN_URL}
                      onClick={(e) => {
                        if (!window.veilDesktop.openMcpPage) return;
                        e.preventDefault();
                        void window.veilDesktop
                          .openMcpPage(GARDEN_URL)
                          .then((ok) => {
                            if (ok === false) saveTask.setError("打不开花园");
                          })
                          .catch(() => saveTask.setError("打不开花园"));
                      }}
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      打开花园
                    </a>
                  )}
                  {active.managed === "nowhere" && (
                    <>
                      <p className="text-xs text-ink-muted">
                        旋复 / 乌有乡 ·{" "}
                        <a href="https://github.com/yuyixuanfu/nowhere" target="_blank" rel="noopener noreferrer">原项目</a> ·{" "}
                        <a href="https://creativecommons.org/licenses/by-nc/4.0/" target="_blank" rel="noopener noreferrer">CC BY-NC 4.0</a>
                      </p>
                      {(mode === "mobile" || active.observer_url) && (
                        <button type="button" className={VEIL_BUTTON + " veil-card-strong"} onClick={() => void openJourney(active)}>
                          查看旅程地图
                        </button>
                      )}
                      {journey && (
                        <section className="space-y-3 rounded-xl p-4 veil-card-strong">
                          <div className="flex justify-between items-center">
                            <h3>乌有乡旅程</h3>
                            <button type="button" aria-label="关闭旅程" onClick={() => setJourney(null)}>
                              <X size={16} />
                            </button>
                          </div>
                          <p className="text-sm">
                            {journey.state?.pos?.length === 2 && journey.state.pos.every(Number.isFinite)
                              ? `当前位置：${journey.state.pos.map((n) => n.toFixed(3)).join("，")}`
                              : "还没有当前位置。"}
                          </p>
                          {(journey.state?.path?.length || 0) > 1 && (
                            <svg
                              viewBox="-180 -90 360 180"
                              role="img"
                              aria-label="本次旅程的经纬度路线"
                              className="w-full rounded-lg bg-surface-muted"
                            >
                              <polyline
                                points={journey.state!.path!
                                  .filter((p) => Number.isFinite(p.lat) && Number.isFinite(p.lon))
                                  .map((p) => `${p.lon},${-p.lat}`)
                                  .join(" ")}
                                fill="none"
                                stroke="currentColor"
                              />
                            </svg>
                          )}
                          {journey.state?.last_text && <p className="text-sm whitespace-pre-wrap">{journey.state.last_text}</p>}
                          <h4 className="text-sm font-medium">明信片</h4>
                          {journey.postcards?.length ? (
                            journey.postcards.map((card, i) => (
                              <div key={i} className="rounded-lg p-3 text-sm bg-surface-muted">
                                <strong>{card.stamp?.place}</strong>
                                <p className="whitespace-pre-wrap">{card.text}</p>
                              </div>
                            ))
                          ) : (
                            <p className="text-sm">还没有明信片。</p>
                          )}
                        </section>
                      )}
                    </>
                  )}
                  {mode === "desktop" && !active.builtin && !active.managed && (
                    <div className="flex gap-2">
                      {!active.package && <button type="button" className={`${VEIL_BUTTON} flex items-center gap-1 veil-card-strong`} onClick={() => edit(active)}>
                        <Pencil size={13} />
                        编辑
                      </button>}
                      <button
                        type="button"
                        className={`${VEIL_BUTTON} flex items-center gap-1 veil-card-strong text-danger`}
                        onClick={() => void remove(active)}
                      >
                        <Trash2 size={13} />
                        移除
                      </button>
                    </div>
                  )}
                </>
              ) : (
                <p className="text-sm text-ink-muted">选择一个服务</p>
              )}
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
