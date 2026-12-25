import type { MobilePushState } from "../mobileTransport";
import { useEffect, useState } from "react";
import { Plus, RefreshCw, ChevronRight, Trash2, Pencil } from "lucide-react";
import { api } from "../liveChat";
import type { ThemeId } from "../types/veil";
import { THEME_OPTIONS, type DesktopAppearance } from "./VeilWallpaperLayer";
import {
  CatalogForm,
  CustomCssSection,
  HairlineSwitch,
  RangeSliders,
  UnderlineTabs,
  VEIL_ACCENT_STYLE,
  VEIL_BUTTON,
  VEIL_INPUT,
  VEIL_INPUT_STYLE,
  VEIL_MUTED,
  VEIL_PANEL,
  VEIL_PANEL_STYLE,
  WallpaperPickerCard,
  draftField,
  errorMessage,
  selectField,
  useAsyncTask,
} from "./uiPrimitives";
import {
  type Model,
  type ModelDraft,
  type BuiltinModelDraft,
  type FetchedModel,
  modelDraft,
  ProtocolOptions,
  protocolField,
  reasoningField,
  maxInputField,
  thinkingField,
  tokenPriceFields,
  customModelConfig,
  builtinModelConfig,
} from "./ModelConfigurationFields";

type Endpoint = { id: string; name: string; base_url: string; key_set: boolean; key_hint?: string };
type View = {
  presets?: Record<string, Record<string, unknown>>;
  endpoints: Endpoint[];
  models: Model[];
  use: Record<string, string>;
  authorized_models: string[];
  request_options: Record<string, Record<string, unknown>>;
  builtin_overrides?: Record<string, unknown>;
  limits?: Record<string, string>;
};
type ConfigObservation = { status?: string; value?: unknown; source?: string | null };
type ConfigOverviewEntry = {
  key: string;
  label: string;
  configured?: ConfigObservation;
  effective?: ConfigObservation;
  apply_mode?: string;
  pending_restart?: boolean | null;
  readiness?: string;
  sensitive?: boolean;
};
type ConfigOverviewResponse = { schema_version?: unknown; entries?: unknown };
type Props = {
  theme?: ThemeId;
  phonePush?: MobilePushState | null;
  onPhonePush?: (enabled: boolean) => void;
  onSelectTheme?: (theme: ThemeId) => void;
  appearance?: DesktopAppearance;
  onChangeAppearance?: (next: DesktopAppearance) => void;
  wallpaperUrl?: string | null;
  onChangeWallpaper?: (dataUrl: string | null) => void;
};
type ProviderDraft = { id?: string; name: string; base_url: string; key: string };

const ROLES = [
  ["peter", "聊天"],
  ["autonomy", "自主活动"],
  ["delegate", "子 Agent"],
  ["background", "记忆后台"],
  ["glance", "瞄一眼"],
  ["image_gen", "生图"],
] as const;

const SETTINGS_TABS = [
  ["models", "模型与中转站"],
  ["routing", "场景分配"],
  ["appearance", "外观与偏好"],
] as const;

const CONFIG_SOURCE: Record<string, string> = {
  runtime: "运行时",
  startup: "启动时",
  saved: "用户选择",
  settings_default: "默认选择",
};

const CONFIG_TIMING: Record<string, string> = {
  immediate: "立即",
  next_request: "下一轮",
  next_task: "下次任务",
  restart: "重启",
  unknown: "未核实",
};

function describeConfigObs(entry: ConfigOverviewEntry, obs?: ConfigObservation) {
  if (entry.sensitive || obs?.status === "redacted") return "不显示";
  if (obs?.status === "known") return `${obs.value}（${CONFIG_SOURCE[obs.source || ""] || "来源未核实"}）`;
  return obs?.status === "unset" ? "未设置" : "无法核实";
}

function formatConfigEntry(entry: ConfigOverviewEntry) {
  const ready = entry.readiness === "configured"
    ? "凭据已配置（未探测）"
    : entry.readiness === "missing" ? "缺少凭据" : "凭据未核实";
  return [
    `配置：${describeConfigObs(entry, entry.configured)}`,
    `实际生效：${describeConfigObs(entry, entry.effective)}`,
    `生效时机：${CONFIG_TIMING[entry.apply_mode || ""] || "未核实"}`,
    entry.readiness && ready,
    entry.pending_restart === true && "待重启",
  ].filter(Boolean).join("；");
}

const pickEndpoint = (old: string, endpoints: Endpoint[]) =>
  old === "builtin" || endpoints.some((e) => e.id === old) ? old : endpoints[0]?.id || "";

function parseJsonObject(raw: string): Record<string, unknown> {
  const parsed = JSON.parse(raw);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw Error("参数应为 JSON 对象");
  return parsed;
}

type WindowsApp = { app_id: string; label: string; text_input?: boolean };
type WindowsAppList = Record<"builtin" | "apps" | "candidates", WindowsApp[]>;

function WindowsAppsCard() {
  const [list, setList] = useState<WindowsAppList | null>(null);
  const { busy, error, run } = useAsyncTask(true);
  const load = (change?: { add: string } | { remove: string }) =>
    void run(async () => setList(await api<WindowsAppList>("/api/windows-apps", change)));
  const button = (label: string, click: () => void) =>
    <button type="button" className={VEIL_BUTTON} disabled={busy} onClick={click}>{label}</button>;
  const headings = { builtin: "内置软件", apps: "已允许", candidates: "当前可添加" };
  return <section className={VEIL_PANEL} style={VEIL_PANEL_STYLE} aria-label="可操作的软件">
    <div className="flex items-center justify-between gap-2">
      <h2 className="text-sm font-medium">可操作的软件</h2>
      {button(list ? "刷新软件列表" : "查看软件列表", () => load())}
    </div>
    <p className="text-xs mt-1" style={VEIL_MUTED}>先在电脑上打开软件，再为它添加或撤销操作权限。</p>
    {error && <p role="alert">{error}</p>}
    {list && (["builtin", "apps", "candidates"] as const).map(group => (
      <div key={group} className="mt-3 text-sm">
        <h3>{headings[group]}</h3>
        {!list[group].length && <p className="text-xs" style={VEIL_MUTED}>暂无</p>}
        {list[group].map(app => <div key={app.app_id} className="flex items-center gap-2 py-1">
          <span className="flex-1">{app.label || app.app_id}</span>
          {group === "apps" && !app.text_input && button("允许普通输入", () => load({add: app.app_id}))}
          {group === "apps" && button("撤销", () => load({remove: app.app_id}))}
          {group === "candidates" && button("允许点击和普通输入", () => load({add: app.app_id}))}
        </div>)}
      </div>))}
  </section>;
}

function ProviderButton({ active, title, subtitle, onClick }: { active: boolean; title: string; subtitle: string; onClick: () => void }) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="px-3 py-1.5 rounded-full text-[12.5px] whitespace-nowrap transition-colors cursor-pointer shrink-0 md:w-full md:py-2.5 md:rounded-[14px] md:text-left md:flex md:items-center md:justify-between md:gap-2"
      style={{ backgroundColor: active ? "var(--veil-accent-soft)" : "transparent", color: active ? "var(--veil-ink)" : "var(--veil-ink-secondary)" }}
    >
      <div className="min-w-0">
        <div className="text-[13.5px] font-medium truncate">{title}</div>
        <div className="hidden md:block font-mono-num text-[11px] mt-0.5 truncate" style={{ color: "var(--veil-ink-faint)" }}>
          {subtitle}
        </div>
      </div>
      {active && <ChevronRight className="hidden md:block w-3.5 h-3.5 shrink-0" style={{ color: "var(--veil-accent)" }} />}
    </button>
  );
}

export function UnifiedSettingsView({
  theme = "parchment",
  phonePush,
  onPhonePush,
  onSelectTheme,
  appearance,
  onChangeAppearance,
  wallpaperUrl,
  onChangeWallpaper,
}: Props) {
  const [view, setView] = useState<View | null>(null);
  const [tab, setTab] = useState<"models" | "routing" | "appearance">("models");
  const [selected, setSelected] = useState("");
  const [form, setForm] = useState<
    | { kind: "endpoint"; draft: ProviderDraft }
    | { kind: "custom"; draft: ModelDraft }
    | { kind: "builtin"; draft: BuiltinModelDraft }
    | null
  >(null);
  const [presetName, setPresetName] = useState("");
  const [fetched, setFetched] = useState<FetchedModel[]>([]);
  const [role, setRole] = useState("peter");
  const [options, setOptions] = useState("");
  const [overview, setOverview] = useState<ConfigOverviewEntry[] | null>(null);
  const task = useAsyncTask();
  const overviewTask = useAsyncTask(true);
  const { busy, error } = task;

  const endpointForm = form?.kind === "endpoint" ? form.draft : null;
  const modelForm = form?.kind === "custom" ? form.draft : null;
  const builtinForm = form?.kind === "builtin" ? form.draft : null;
  const setEndpointForm = (draft: ProviderDraft) => setForm({ kind: "endpoint", draft });
  const setModelForm = (draft: ModelDraft) => setForm({ kind: "custom", draft });
  const setBuiltinForm = (draft: BuiltinModelDraft) => setForm({ kind: "builtin", draft });

  async function load() {
    task.setError("");
    try {
      const data = await api<{ models: View }>("/api/events?after=999999999999&context=none");
      if (!data.models) throw Error("模型设置尚未就绪");
      setView(data.models);
      setSelected((old) => pickEndpoint(old, data.models.endpoints));
    } catch (e) {
      task.setError(errorMessage(e));
    }
  }

  useEffect(() => { void load(); }, []);
  useEffect(() => { setOptions(JSON.stringify(view?.request_options?.[role] || {}, null, 2)); }, [view, role]);

  async function save(change: Record<string, unknown>, path = "/api/models") {
    if (busy) return false;
    return Boolean(
      await task.run(async () => {
        try {
          const data = await api<{ models: View }>(path, change);
          setView(data.models);
          return true;
        } catch (e) {
          const conflict = e as { status?: number; data?: { models?: View } };
          const latest = conflict.data?.models;
          if (conflict.status === 409 && latest) {
            setView(latest);
            setSelected((old) => pickEndpoint(old, latest.endpoints));
            setForm(null);
          }
          throw e;
        }
      }),
    );
  }

  async function loadOverview() {
    await overviewTask.run(async () => {
      try {
        const data = await api<ConfigOverviewResponse>("/api/config/overview");
        if (data?.schema_version !== 1 || !Array.isArray(data.entries)) {
          throw Error("配置总览格式不受支持");
        }
        setOverview(data.entries as ConfigOverviewEntry[]);
      } catch (e) {
        setOverview(null);
        throw e;
      }
    });
  }

  const catalog = (endpoints: Partial<Endpoint>[], models: Model[]) => save({ endpoints, models });
  const models = view?.models || [];
  const custom = models.filter((m) => !m.builtin);
  const endpoint = view?.endpoints.find((e) => e.id === selected);
  const builtinView = selected === "builtin";
  const visibleModels = builtinView
    ? models.filter((m) => m.builtin)
    : custom.filter((m) => m.endpoint === endpoint?.id);

  function editModel(m: Model) {
    if (m.builtin) {
      setBuiltinForm({
        ...modelDraft("", m),
        base_url: m.base_url || "",
        key: "",
        max_output_tokens: String(m.max_output_tokens || ""),
        endpoint_name: m.endpoint_name,
      });
    } else {
      setModelForm(modelDraft(m.endpoint || "", m));
      setFetched([]);
    }
  }

  async function saveEndpoint(e: React.FormEvent) {
    e.preventDefault();
    if (!view || !endpointForm) return;
    const item = {
      ...(endpointForm.id ? { id: endpointForm.id } : {}),
      name: endpointForm.name.trim(),
      base_url: endpointForm.base_url.trim(),
      ...(endpointForm.key.trim() ? { key: endpointForm.key.trim() } : {}),
    };
    const endpoints = endpointForm.id
      ? view.endpoints.map((p) => (p.id === endpointForm.id ? { ...p, ...item } : p))
      : [...view.endpoints, item];
    if (await catalog(endpoints, custom)) {
      setForm(null);
      setFetched([]);
    }
  }

  const fetchModels = (endpointId: string) =>
    task.run(async () => {
      const result = await api<{ models: FetchedModel[] }>("/api/models/fetch", { endpoint_id: endpointId });
      setFetched(result.models);
    });

  async function removeEndpoint(p: Endpoint) {
    if (!view || !window.confirm(`删除「${p.name}」及其模型？`)) return;
    if (await catalog(view.endpoints.filter((e) => e.id !== p.id), custom.filter((m) => m.endpoint !== p.id))) {
      setSelected("");
      setFetched([]);
    }
  }

  async function saveModel(e: React.FormEvent) {
    e.preventDefault();
    if (!view || !modelForm) return;
    const next = customModelConfig(modelForm, custom.find((m) => m.id === modelForm.id), fetched);
    const models = modelForm.id ? custom.map((m) => (m.id === modelForm.id ? next : m)) : [...custom, next];
    if (await catalog(view.endpoints, models)) {
      setForm(null);
      setFetched([]);
    }
  }

  async function saveBuiltin(e: React.FormEvent) {
    e.preventDefault();
    if (!view || !builtinForm) return;
    const original = view.models.find((m) => m.builtin && m.endpoint_name === builtinForm.endpoint_name);
    const previous = view.builtin_overrides?.[builtinForm.endpoint_name] as Record<string, unknown> | undefined;
    const next = builtinModelConfig(builtinForm, original, previous);
    const changes = {
      builtin_overrides: { ...view.builtin_overrides, [builtinForm.endpoint_name]: next },
      ...(builtinForm.key ? { builtin_keys: { [builtinForm.endpoint_name]: builtinForm.key } } : {}),
    };
    if (await save(changes)) setForm(null);
  }

  async function resetBuiltin() {
    if (!view || !builtinForm || !window.confirm("恢复此内置模型的默认配置？")) return;
    const builtin_overrides = { ...view.builtin_overrides };
    delete builtin_overrides[builtinForm.endpoint_name];
    if (await save({ builtin_overrides })) setForm(null);
  }

  async function removeModel(m: Model) {
    if (!view || !window.confirm(`删除模型「${m.label || m.model}」？`)) return;
    await catalog(view.endpoints, custom.filter((x) => x.id !== m.id));
  }

  async function saveJsonOptions(asPreset = false) {
    if (!view) return;
    try {
      const parsed = parseJsonObject(options);
      if (asPreset) {
        if (view.presets?.[presetName] && !window.confirm("覆盖同名预设？")) return;
        if (await save({ presets: { ...view.presets, [presetName]: parsed } })) setPresetName("");
      } else {
        const request_options = { ...view.request_options };
        if (Object.keys(parsed).length) request_options[role] = parsed;
        else delete request_options[role];
        await save({ request_options });
      }
    } catch (e) {
      task.setError(errorMessage(e));
    }
  }

  async function selectModel(purpose: string, value: string, control?: HTMLSelectElement) {
    const restore = control && control.ownerDocument.activeElement === control;
    await save({ role: purpose, model: value }, "/api/models/use");
    if (restore) {
      requestAnimationFrame(() => {
        if (control.isConnected && control.ownerDocument.activeElement === control.ownerDocument.body) control.focus();
      });
    }
  }

  const patchAppearance = (next: Partial<DesktopAppearance>) => {
    if (appearance) onChangeAppearance?.({ ...appearance, ...next });
  };

  const selectProvider = (id: string) => {
    setSelected(id);
    setForm(null);
    setFetched([]);
  };

  return (
    <section className="flex-1 min-h-0 flex flex-col overflow-hidden" style={{ color: "var(--veil-ink)" }}>
      <header className="shrink-0 px-4 pt-3 md:px-10 md:pt-7" style={{ borderBottom: "1px solid var(--veil-hairline)" }}>
        <div className="max-w-[980px] mx-auto">
          <div className="flex items-baseline justify-between gap-4 pb-5">
            <div className="flex items-baseline gap-3 flex-wrap">
              <h1 className="font-editorial text-[28px] leading-none font-medium tracking-tight">统一配置</h1>
              {view && (
                <span className="font-mono-num text-[12px]" style={{ color: "var(--veil-ink-faint)" }}>
                  {view.endpoints.length} 接口 · {view.models.length} 模型
                </span>
              )}
            </div>
            <button type="button" className={VEIL_BUTTON} style={VEIL_PANEL_STYLE} onClick={() => void load()} aria-label="刷新设置">
              <RefreshCw size={16} />
            </button>
          </div>
          <UnderlineTabs tabs={SETTINGS_TABS} active={tab} onSelect={setTab}
            className="flex items-center gap-6 overflow-x-auto veil-no-scrollbar" />
        </div>
      </header>

      <div
        className={`flex-1 min-h-0 ${tab === "models" ? "overflow-hidden flex flex-col" : "overflow-y-auto veil-scroll px-4 md:px-10 py-6"}`}
        style={tab !== "models" ? { paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 32px)" } : undefined}
      >
        <div className={`max-w-[980px] w-full mx-auto ${tab === "models" ? "flex-1 min-h-0 flex flex-col" : "space-y-4"}`}>
          {error && <p role="alert" className="text-sm" style={{ color: "var(--veil-danger)" }}>{error}</p>}
          {!view && !error && <p className="text-sm" style={VEIL_MUTED}>读取中…</p>}

          {view && tab === "models" && (
            <div className="flex-1 max-w-[980px] mx-auto w-full flex flex-col md:flex-row min-h-0">
              <aside
                className="shrink-0 px-4 py-3 flex items-center gap-2 overflow-x-auto veil-no-scrollbar md:w-[236px] md:py-6 md:pr-5 md:pl-0 md:flex-col md:items-stretch md:overflow-y-auto veil-scroll md:border-r max-md:border-b"
                style={{ borderColor: "var(--veil-hairline)" }}
              >
                <div className="flex items-center gap-2 md:block md:space-y-1">
                  {view.endpoints.map((p) => (
                    <ProviderButton
                      key={p.id}
                      active={selected === p.id && !endpointForm}
                      title={p.name}
                      subtitle={`${view.models.filter((m) => m.endpoint === p.id).length} 模型 · ${p.key_set ? "已配置 Key" : "未配置 Key"}`}
                      onClick={() => selectProvider(p.id)}
                    />
                  ))}
                  {view.models.some((m) => m.builtin) && (
                    <ProviderButton
                      active={selected === "builtin" && !endpointForm}
                      title="内置模型"
                      subtitle={`${view.models.filter((m) => m.builtin).length} 模型`}
                      onClick={() => selectProvider("builtin")}
                    />
                  )}
                  <button
                    type="button"
                    onClick={() => setEndpointForm({ name: "", base_url: "", key: "" })}
                    aria-label="添加中转站"
                    className="inline-flex items-center gap-1 px-3 py-1.5 rounded-full text-[12px] whitespace-nowrap cursor-pointer shrink-0 md:w-full md:mt-3 md:py-2.5 md:rounded-[14px] md:gap-2 md:text-[13px] transition-colors hover:bg-black/[0.03]"
                    style={{ border: "1px dashed var(--veil-border-strong)", color: endpointForm ? "var(--veil-accent)" : "var(--veil-ink-muted)" }}
                  >
                    <Plus className="w-3.5 h-3.5" />
                    <span>添加中转站</span>
                  </button>
                </div>
              </aside>

              <div className="flex-1 min-w-0 overflow-y-auto veil-scroll px-4 py-4 veil-safe-bottom md:py-6 md:pl-8 md:pr-0 space-y-4">
                {form ? (
                  <CatalogForm
                    title={
                      builtinForm ? `编辑 ${builtinForm.endpoint_name}`
                        : endpointForm ? (endpointForm.id ? "编辑中转站" : "添加中转站")
                        : modelForm?.id ? "编辑模型" : "添加模型"
                    }
                    busy={busy}
                    onSubmit={builtinForm ? saveBuiltin : endpointForm ? saveEndpoint : saveModel}
                    onClose={() => setForm(null)}
                    extraActions={
                      builtinForm && view.models.find((m) => m.builtin && m.endpoint_name === builtinForm.endpoint_name)?.overridden && (
                        <button type="button" className={VEIL_BUTTON} disabled={busy} onClick={() => void resetBuiltin()}>
                          恢复默认
                        </button>
                      )
                    }
                  >
                    {builtinForm ? (
                      <>
                        {draftField("模型 ID", builtinForm, setBuiltinForm, "model", { required: true })}
                        {draftField("API 地址", builtinForm, setBuiltinForm, "base_url", { required: true, type: "url" })}
                        {draftField("API Key（留空保留原来的）", builtinForm, setBuiltinForm, "key", { type: "password", autoComplete: "off" })}
                        <div className="grid grid-cols-2 gap-2">
                          {maxInputField(builtinForm, setBuiltinForm, false)}
                          {draftField("最大输出 tokens", builtinForm, setBuiltinForm, "max_output_tokens", { type: "number", min: "1" })}
                        </div>
                        {tokenPriceFields(builtinForm, setBuiltinForm, true)}
                        <div className="grid grid-cols-2 gap-2">
                          {protocolField(builtinForm, setBuiltinForm)}
                          {reasoningField(builtinForm, setBuiltinForm)}
                        </div>
                        {thinkingField(builtinForm, setBuiltinForm)}
                        <ProtocolOptions value={builtinForm} onChange={(value) => setBuiltinForm({ ...builtinForm, ...value })} />
                      </>
                    ) : endpointForm ? (
                      <>
                        {draftField("名称", endpointForm, setEndpointForm, "name", { required: true })}
                        {draftField("API 地址", endpointForm, setEndpointForm, "base_url", { required: true, type: "url" })}
                        {draftField(endpointForm.id ? "API Key（留空保留原来的）" : "API Key", endpointForm, setEndpointForm, "key", {
                          type: "password",
                          autoComplete: "off",
                          required: !endpointForm.id,
                        })}
                      </>
                    ) : modelForm && (
                      <>
                        <div className="flex gap-2">
                          <button
                            type="button"
                            disabled={busy}
                            className={VEIL_BUTTON}
                            style={VEIL_PANEL_STYLE}
                            onClick={() => void fetchModels(modelForm.endpoint)}>
                            获取模型列表
                          </button>
                          {fetched.length > 0 && (
                            <select
                              aria-label="选择模型"
                              className="min-w-0 flex-1 rounded-xl px-2 text-sm"
                              style={VEIL_INPUT_STYLE}
                              value=""
                              onChange={(e) => {
                                const item = fetched.find((m) => m.id === e.target.value);
                                if (item) {
                                  setModelForm({
                                    ...modelForm,
                                    model: item.id,
                                    max_input_tokens: String(item.max_input_tokens || modelForm.max_input_tokens),
                                  });
                                }
                              }}
                            >
                              <option value="">选择已获取模型</option>
                              {fetched.map((m) => (
                                <option key={m.id} value={m.id}>{m.id}</option>
                              ))}
                            </select>
                          )}
                        </div>
                        {draftField("模型 ID", modelForm, setModelForm, "model", { required: true })}
                        {draftField("显示名", modelForm, setModelForm, "label")}
                        <div className="grid grid-cols-2 gap-3">
                          {protocolField(modelForm, setModelForm)}
                          {maxInputField(modelForm, setModelForm, true)}
                        </div>
                        <div className="grid grid-cols-2 gap-3">
                          {selectField("计费", modelForm, setModelForm, "billing", [["tokens", "按 token"], ["call", "按次"]])}
                          {reasoningField(modelForm, setModelForm)}
                        </div>
                        {modelForm.billing === "call"
                          ? draftField("每次价格（元）", modelForm, setModelForm, "cny_per_call", { type: "number", min: "0", step: "any", required: true })
                          : tokenPriceFields(modelForm, setModelForm, false)}
                        {thinkingField(modelForm, setModelForm)}
                        <ProtocolOptions value={modelForm} onChange={setModelForm} />
                      </>
                    )}
                  </CatalogForm>
                ) : builtinView || endpoint ? (
                  <>
                    {builtinView ? (
                      <h2 className="font-medium">内置模型</h2>
                    ) : endpoint && (
                      <div className="flex items-center justify-between gap-2">
                        <div className="min-w-0">
                          <h2 className="font-medium">{endpoint.name}</h2>
                          <p className="truncate text-xs mt-1" style={VEIL_MUTED}>
                            {endpoint.base_url} · {endpoint.key_set ? "Key 已保存" : "未配置 Key"}
                          </p>
                        </div>
                        <div className="flex gap-1">
                          <button className={VEIL_BUTTON} type="button" onClick={() => {
                              setModelForm(modelDraft(endpoint.id));
                              setFetched([]);
                            }}
                            aria-label="添加模型">
                            <Plus size={15} />
                          </button>
                          <button
                            className={VEIL_BUTTON}
                            type="button"
                            onClick={() => setEndpointForm({ id: endpoint.id, name: endpoint.name, base_url: endpoint.base_url, key: "" })}
                            aria-label="编辑中转站">
                            <Pencil size={15} />
                          </button>
                          <button className={VEIL_BUTTON} type="button" onClick={() => void removeEndpoint(endpoint)} aria-label="删除中转站">
                            <Trash2 size={15} />
                          </button>
                        </div>
                      </div>
                    )}
                    {visibleModels.map((m) => (
                      <div
                        key={m.id}
                        className={`flex items-center rounded-[16px] px-3 py-3 ${builtinView ? "justify-between" : "gap-2"}`}
                        style={{ background: "var(--veil-surface-muted)" }}
                      >
                        <div className={builtinView ? "min-w-0" : "min-w-0 flex-1"}>
                          <div className="text-sm truncate">{m.label || m.model}</div>
                          <div className={builtinView ? "text-xs truncate" : "text-xs truncate mt-1"} style={VEIL_MUTED}>
                            {builtinView ? `${m.endpoint_name} · ${m.key_set ? "已配置 Key" : "未配置 Key"}` : m.model}
                          </div>
                        </div>
                        <button type="button" className={VEIL_BUTTON} onClick={() => editModel(m)} aria-label={builtinView ? "编辑内置模型" : "编辑模型"}>
                          <Pencil size={14} />
                        </button>
                        {!builtinView && (
                          <button type="button" className={VEIL_BUTTON} onClick={() => void removeModel(m)} aria-label="删除模型">
                            <Trash2 size={14} />
                          </button>
                        )}
                      </div>
                    ))}
                  </>
                ) : (
                  <p className="text-sm" style={VEIL_MUTED}>选择一个中转站</p>
                )}
              </div>
            </div>
          )}

          {view && tab === "routing" && (
            <div className={`${VEIL_PANEL} space-y-4`} style={VEIL_PANEL_STYLE}>
              {ROLES.map(([id, label]) => (
                <div key={id} className="flex items-center justify-between gap-3">
                  <span className="text-sm">{label}</span>
                  <select
                    className="w-1/2 rounded-xl px-3 py-2 text-sm"
                    style={VEIL_INPUT_STYLE}
                    disabled={busy}
                    value={view.use[id] || ""}
                    onChange={(e) => void selectModel(id, e.target.value, e.currentTarget)}
                  >
                    {(id === "delegate" || id === "image_gen") && (
                      <option value="">{id === "image_gen" ? "未配置" : "跟随聊天模型"}</option>
                    )}
                    {(id === "autonomy" || id === "glance") && <option value="follow-chat">跟随聊天模型</option>}
                    {view.models.map((m) => (
                      <option key={m.id} value={m.id}>
                        {m.label || m.model} · {m.endpoint_name}{m.key_set ? "" : "（未配置 Key）"}
                      </option>
                    ))}
                  </select>
                </div>
              ))}

              <div className="pt-3 border-t" style={{ borderColor: "var(--veil-border)" }}>
                <h2 className="text-sm font-medium mb-2">备用模型</h2>
                {view.authorized_models.map((id) => {
                  const m = view.models.find((x) => x.id === id);
                  return (
                    <div key={id} className="flex justify-between text-sm py-1">
                      <span>{m?.label || m?.model || id}</span>
                      <button type="button" className="text-xs" disabled={busy} onClick={() => void save({ fallback: { id, enabled: false } })}>
                        移除
                      </button>
                    </div>
                  );
                })}
                <select
                  aria-label="添加备用模型"
                  className={`${VEIL_INPUT} mt-2`}
                  style={VEIL_INPUT_STYLE}
                  value=""
                  disabled={busy}
                  onChange={(e) => {
                    if (e.target.value) void save({ fallback: { id: e.target.value, enabled: true } });
                  }}
                >
                  <option value="">添加备用模型</option>
                  {view.models
                    .filter((m) => m.key_set && !view.authorized_models.includes(m.id))
                    .map((m) => (
                      <option key={m.id} value={m.id}>{m.label || m.model}</option>
                    ))}
                </select>
              </div>

              <details className="pt-2">
                <summary className="text-sm cursor-pointer">请求参数</summary>
                <div className="mt-3 space-y-2">
                  <select className={VEIL_INPUT} style={VEIL_INPUT_STYLE} value={role} onChange={(e) => setRole(e.target.value)}>
                    {ROLES.map(([id, label]) => (
                      <option key={id} value={id}>{label}</option>
                    ))}
                  </select>
                  <textarea
                    aria-label="请求参数 JSON"
                    rows={6}
                    className={`${VEIL_INPUT} font-mono`}
                    style={VEIL_INPUT_STYLE}
                    value={options}
                    onChange={(e) => setOptions(e.target.value)}
                  />
                  <button
                    type="button"
                    className={VEIL_BUTTON}
                    style={VEIL_PANEL_STYLE}
                    disabled={busy}
                    onClick={() => void saveJsonOptions(false)}>
                    保存参数
                  </button>
                  <button
                    type="button"
                    className={VEIL_BUTTON}
                    style={VEIL_PANEL_STYLE}
                    disabled={busy}
                    onClick={() => {
                      const request_options = { ...view.request_options };
                      delete request_options[role];
                      void save({ request_options });
                    }}
                  >
                    恢复默认参数
                  </button>
                  <div className="flex flex-wrap gap-2">
                    {Object.entries(view.presets || {}).map(([name, preset]) => (
                      <span key={name} className="flex items-center gap-1 rounded-full px-2" style={{ background: "var(--veil-surface-muted)" }}>
                        <button
                          type="button"
                          className="text-xs py-1"
                          disabled={busy}
                          onClick={() => void save({ request_options: { ...view.request_options, [role]: preset } })}>
                          {name}
                        </button>
                        <button
                          type="button"
                          aria-label={`删除预设 ${name}`}
                          onClick={() => {
                            const next = { ...view.presets };
                            delete next[name];
                            void save({ presets: next });
                          }}
                        >
                          ×
                        </button>
                      </span>
                    ))}
                  </div>
                  <div className="flex gap-2">
                    <input
                      className={VEIL_INPUT}
                      style={VEIL_INPUT_STYLE}
                      aria-label="预设名称"
                      value={presetName}
                      onChange={(e) => setPresetName(e.target.value)} />
                    <button
                      type="button"
                      className={VEIL_BUTTON}
                      style={VEIL_PANEL_STYLE}
                      disabled={busy || !presetName.trim()}
                      onClick={() => void saveJsonOptions(true)}>
                      存为预设
                    </button>
                  </div>
                </div>
              </details>
            </div>
          )}

          {tab === "appearance" && (
            <div className="space-y-5">
              {phonePush === undefined && <WindowsAppsCard />}
              {phonePush && (
                <div className={`${VEIL_PANEL} flex items-center justify-between gap-3`} style={VEIL_PANEL_STYLE}>
                  <div>
                    <h2 className="text-sm font-medium">手机通知</h2>
                    {phonePush.message && <p className="text-xs mt-1" style={VEIL_MUTED}>{phonePush.message}</p>}
                  </div>
                  <HairlineSwitch
                    checked={phonePush.enabled}
                    disabled={phonePush.busy || !phonePush.available}
                    ariaLabel="手机通知"
                    onChange={() => onPhonePush?.(!phonePush.enabled)}
                  />
                </div>
              )}

              <section className={`${VEIL_PANEL} space-y-4`} style={VEIL_PANEL_STYLE}>
                <div>
                  <h2 className="text-[14.5px] font-semibold">主题风格</h2>
                  <p className="text-[12px] mt-0.5" style={VEIL_MUTED}>切换全站色彩与聊天气泡基调</p>
                </div>
                <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
                  {THEME_OPTIONS.map((card) => {
                    const active = theme === card.id;
                    return (
                      <button
                        key={card.id}
                        type="button"
                        aria-pressed={active}
                        onClick={() => onSelectTheme?.(card.id)}
                        className="text-left rounded-[20px] p-3.5 transition-all cursor-pointer veil-press"
                        style={{ backgroundColor: "var(--veil-surface)", border: active ? "2px solid var(--veil-accent)" : "1px solid var(--veil-border)" }}
                      >
                        <div className="h-[74px] rounded-[14px] p-2.5 flex flex-col justify-between mb-3" style={{ backgroundColor: card.bg }}>
                          <div className="flex justify-start">
                            <span
                              className="px-2.5 py-1 rounded-xl text-[10px]"
                              style={{ backgroundColor: card.ai, color: card.ink }}>今天过得怎么样？</span>
                          </div>
                          <div className="flex justify-end">
                            <span
                              className="px-2.5 py-1 rounded-xl text-[10px]"
                              style={{ backgroundColor: card.user, color: card.userInk }}>刚换好新主题 ✨</span>
                          </div>
                        </div>
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-[13.5px] font-semibold" style={{ color: "var(--veil-ink)" }}>{card.cardName}</span>
                          <span className="w-3 h-3 rounded-full shrink-0" style={{ backgroundColor: card.accent }} />
                        </div>
                        <p className="text-[11.5px] mt-0.5" style={VEIL_MUTED}>{card.desc}</p>
                      </button>
                    );
                  })}
                </div>
              </section>

              {appearance && onChangeAppearance && (
                <>
                  <WallpaperPickerCard
                    strong
                    className={`${VEIL_PANEL} space-y-4`}
                    title="背景图片"
                    description="上传自定义背景照片，支持调节透明度与高斯模糊"
                    imageUrl={wallpaperUrl || null}
                    onChange={(url) => onChangeWallpaper?.(url)}
                    blur={appearance.wallpaperBlur}
                    onBlur={(wallpaperBlur) => patchAppearance({ wallpaperBlur })}
                    uploadLabel="上传背景图"
                    replaceLabel="更换背景图"
                    clearLabel="清除背景"
                  >
                    <RangeSliders
                      className="grid grid-cols-1 sm:grid-cols-2 gap-4"
                      labelClassName="space-y-1.5 text-[12.5px]"
                      items={[
                        ["背景图可见度", `${Math.round(appearance.wallpaperOpacity * 100)}%`, 15, 100,
                          Math.round(appearance.wallpaperOpacity * 100), (v) => patchAppearance({ wallpaperOpacity: v / 100 }),
                        ],
                        ["背景模糊度", `${appearance.wallpaperBlur}px`, 0, 24, appearance.wallpaperBlur, (wallpaperBlur) => patchAppearance({ wallpaperBlur })],
                      ]}
                    />
                  </WallpaperPickerCard>

                  <section className={`${VEIL_PANEL} space-y-5`} style={VEIL_PANEL_STYLE}>
                    <h2 className="text-[14.5px] font-semibold">通透度与阅读偏好</h2>
                    <RangeSliders
                      className="grid grid-cols-1 sm:grid-cols-2 gap-5"
                      labelClassName="space-y-1.5 text-[12.5px]"
                      items={[
                        ["整体界面不透明度", `${Math.round(appearance.surfaceOpacity * 100)}%`, 55, 98,
                          Math.round(appearance.surfaceOpacity * 100), (v) => patchAppearance({ surfaceOpacity: v / 100 }),
                        ],
                        ["聊天气泡不透明度", `${Math.round(appearance.bubbleOpacity * 100)}%`, 60, 100,
                          Math.round(appearance.bubbleOpacity * 100), (v) => patchAppearance({ bubbleOpacity: v / 100 }),
                        ],
                      ]}
                    />
                    <div
                      className="pt-4 flex items-center justify-between gap-3 flex-wrap"
                      style={{ borderTop: "1px solid var(--veil-hairline)" }}>
                      <div>
                        <div className="text-[13px] font-medium">聊天气泡字号</div>
                        <div className="text-[11.5px] mt-0.5" style={VEIL_MUTED}>调节聊天正文的阅读大小</div>
                      </div>
                      <div className="flex items-center gap-1.5 p-1 rounded-full" style={{ backgroundColor: "var(--veil-surface-muted)" }}>
                        {([["compact", "紧凑"], ["normal", "标准"], ["large", "舒适"]] as const).map(([id, label]) => (
                          <button
                            key={id}
                            type="button"
                            onClick={() => patchAppearance({ fontSize: id })}
                            className="px-3.5 py-1.5 rounded-full text-[12px] font-medium cursor-pointer transition-colors"
                            style={appearance.fontSize === id ? VEIL_ACCENT_STYLE : { backgroundColor: "transparent", color: "var(--veil-ink-secondary)" }}
                          >
                            {label}
                          </button>
                        ))}
                      </div>
                    </div>
                  </section>

                  <CustomCssSection
                    className={`${VEIL_PANEL} space-y-3.5`}
                    title="全局自定义 CSS"
                    description="作用于全站界面；聊天室内的「聊天专属 CSS」可单独覆盖此处样式"
                    value={appearance.globalCustomCss}
                    onChange={(globalCustomCss) => patchAppearance({ globalCustomCss })}
                    presets={[
                      ["柔和圆角", ":root { --veil-accent: #b85d77; }\n.veil-glass, .veil-glass-strong { border-radius: 26px; }"],
                      ["极简无边框", ".veil-glass, .veil-glass-strong { border-color: transparent !important; }"],
                      ["暖纸高对比", ":root { --veil-ink-secondary: color-mix(in srgb, var(--veil-ink) 85%, transparent); }"],
                    ]}
                    placeholder={"/* 示例：覆盖全局强调色或圆角 */\n:root {\n  /* --veil-accent: #9a7d4f; */\n}"}
                  />
                </>
              )}

              <section className={`${VEIL_PANEL} space-y-3`} style={VEIL_PANEL_STYLE}>
                <div className="flex items-center justify-between gap-3">
                  <div>
                    <h2 className="text-[14.5px] font-semibold">配置总览</h2>
                    <p className="text-[12px] mt-0.5" style={VEIL_MUTED}>按需核对当前角色的配置与运行时生效状态</p>
                  </div>
                  <button
                    type="button"
                    className={VEIL_BUTTON}
                    style={VEIL_PANEL_STYLE}
                    disabled={overviewTask.busy}
                    onClick={() => void loadOverview()}
                  >
                    {overview ? "刷新配置" : "读取配置"}
                  </button>
                </div>
                {overviewTask.error && (
                  <p role="alert" className="text-xs" style={{ color: "var(--veil-danger)" }}>
                    {overviewTask.error}
                  </p>
                )}
                {overview && (
                  overview.length ? (
                    <ul className="space-y-2">
                      {overview.map((entry) => (
                        <li key={entry.key} className="rounded-[14px] px-3 py-2 text-xs" style={{ background: "var(--veil-surface-muted)" }}>
                          <strong className="block font-medium">{entry.label}</strong>
                          <p className="mt-0.5" style={VEIL_MUTED}>{formatConfigEntry(entry)}</p>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="text-xs" style={VEIL_MUTED}>没有可显示的配置项。</p>
                  )
                )}
              </section>
            </div>
          )}
        </div>
      </div>
    </section>
  );
}
