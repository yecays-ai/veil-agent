import type { FormEvent } from "react";
import { Plus, ChevronRight, Trash2, Pencil } from "lucide-react";
import { api } from "../liveChat";
import {
  CatalogForm,
  VEIL_BUTTON,
  VEIL_MUTED,
  VEIL_PANEL_STYLE,
  draftField,
  selectField,
} from "./uiPrimitives";
import {
  type Model,
  type ModelDraft,
  type BuiltinModelDraft,
  type FetchedModel,
  modelDraft,
  ProtocolOptions,
  maxInputField,
  tokenPriceFields,
  customModelConfig,
  builtinModelConfig,
} from "./ModelConfigurationFields";

type SettingsEndpoint = {
  id: string;
  name: string;
  base_url: string;
  auth?: "chatgpt_plan";
  key_set: boolean;
  key_hint?: string;
};

function authStatus(endpoint: SettingsEndpoint) {
  if (endpoint.auth === "chatgpt_plan") return endpoint.key_set ? "订阅已授权" : "订阅未授权";
  return endpoint.key_set ? "已配置 Key" : "未配置 Key";
}

export type SettingsView = {
  revision: string;
  presets?: Record<string, Record<string, unknown>>;
  endpoints: SettingsEndpoint[];
  models: Model[];
  use: Record<string, string>;
  authorized_models: string[];
  request_options: Record<string, Record<string, unknown>>;
  builtin_overrides?: Record<string, unknown>;
  limits?: Record<string, string>;
};

type ProviderDraft = { id?: string; name: string; base_url: string; key: string; auth?: "chatgpt_plan" };

type ModelsTabForm =
  | { kind: "endpoint"; draft: ProviderDraft }
  | { kind: "custom"; draft: ModelDraft }
  | { kind: "builtin"; draft: BuiltinModelDraft }
  | null;

export type ModelsTabState = {
  selected: string;
  form: ModelsTabForm;
  fetched: FetchedModel[];
};

export const pickEndpoint = (old: string, endpoints: SettingsEndpoint[]) =>
  old === "builtin" || endpoints.some((e) => e.id === old) ? old : endpoints[0]?.id || "";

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

type Props = {
  view: SettingsView;
  busy: boolean;
  state: ModelsTabState;
  onStateChange: (updater: (prev: ModelsTabState) => ModelsTabState) => void;
  onSave: (change: Record<string, unknown>, path?: string) => Promise<boolean>;
  onRunTask: <T>(work: () => Promise<T>) => Promise<T | undefined>;
};

export function SettingsModelsTab({ view, busy, state, onStateChange, onSave, onRunTask }: Props) {
  const { selected, form, fetched } = state;
  const endpointForm = form?.kind === "endpoint" ? form.draft : null;
  const modelForm = form?.kind === "custom" ? form.draft : null;
  const builtinForm = form?.kind === "builtin" ? form.draft : null;

  const setForm = (next: ModelsTabForm) => onStateChange((prev) => ({ ...prev, form: next }));
  const setEndpointForm = (draft: ProviderDraft) => setForm({ kind: "endpoint", draft });
  const setModelForm = (draft: ModelDraft) => setForm({ kind: "custom", draft });
  const setBuiltinForm = (draft: BuiltinModelDraft) => setForm({ kind: "builtin", draft });

  const catalog = (endpoints: Partial<SettingsEndpoint>[], models: Model[]) => onSave({ endpoints, models });
  const models = view.models || [];
  const custom = models.filter((m) => !m.builtin);
  const endpoint = view.endpoints.find((e) => e.id === selected);
  const builtinView = selected === "builtin";
  const visibleModels = builtinView
    ? models.filter((m) => m.builtin)
    : custom.filter((m) => m.endpoint === endpoint?.id);

  function selectProvider(id: string) {
    onStateChange((prev) => ({ ...prev, selected: id, form: null, fetched: [] }));
  }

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
      onStateChange((prev) => ({
        ...prev,
        form: { kind: "custom", draft: modelDraft(m.endpoint || "", m) },
        fetched: [],
      }));
    }
  }

  async function saveEndpoint(e: FormEvent) {
    e.preventDefault();
    if (!endpointForm) return;
    const item = {
      ...(endpointForm.id ? { id: endpointForm.id } : {}),
      name: endpointForm.name.trim(),
      base_url: endpointForm.base_url.trim(),
      ...(endpointForm.auth ? { auth: endpointForm.auth } : {}),
      ...(endpointForm.auth !== "chatgpt_plan" && endpointForm.key.trim() ? { key: endpointForm.key.trim() } : {}),
    };
    const endpoints = endpointForm.id
      ? view.endpoints.map((p) => (p.id === endpointForm.id ? { ...p, ...item } : p))
      : [...view.endpoints, item];
    if (await catalog(endpoints, custom)) {
      onStateChange((prev) => ({ ...prev, form: null, fetched: [] }));
    }
  }

  const fetchModels = (endpointId: string) =>
    onRunTask(async () => {
      const result = await api<{ models: FetchedModel[] }>("/api/models/fetch", { endpoint_id: endpointId });
      onStateChange((prev) => (
        prev.selected === endpointId && prev.form?.kind === "custom" && prev.form.draft.endpoint === endpointId
          ? { ...prev, fetched: result.models }
          : prev
      ));
    });

  async function removeEndpoint(p: SettingsEndpoint) {
    if (!window.confirm(`删除「${p.name}」及其模型？`)) return;
    if (await catalog(view.endpoints.filter((e) => e.id !== p.id), custom.filter((m) => m.endpoint !== p.id))) {
      onStateChange((prev) => ({ ...prev, selected: "", fetched: [] }));
    }
  }

  async function saveModel(e: FormEvent) {
    e.preventDefault();
    if (!modelForm) return;
    const next = customModelConfig(modelForm, custom.find((m) => m.id === modelForm.id), fetched);
    const nextModels = modelForm.id ? custom.map((m) => (m.id === modelForm.id ? next : m)) : [...custom, next];
    if (await catalog(view.endpoints, nextModels)) {
      onStateChange((prev) => ({ ...prev, form: null, fetched: [] }));
    }
  }

  async function saveBuiltin(e: FormEvent) {
    e.preventDefault();
    if (!builtinForm) return;
    const original = view.models.find((m) => m.builtin && m.endpoint_name === builtinForm.endpoint_name);
    const previous = view.builtin_overrides?.[builtinForm.endpoint_name] as Record<string, unknown> | undefined;
    const next = builtinModelConfig(builtinForm, original, previous);
    const changes = {
      builtin_overrides: { ...view.builtin_overrides, [builtinForm.endpoint_name]: next },
      ...(builtinForm.key ? { builtin_keys: { [builtinForm.endpoint_name]: builtinForm.key } } : {}),
    };
    if (await onSave(changes)) setForm(null);
  }

  async function resetBuiltin() {
    if (!builtinForm || !window.confirm("恢复此内置模型的默认配置？")) return;
    const builtin_overrides = { ...view.builtin_overrides };
    delete builtin_overrides[builtinForm.endpoint_name];
    if (await onSave({ builtin_overrides })) setForm(null);
  }

  async function removeModel(m: Model) {
    if (!window.confirm(`删除模型「${m.label || m.model}」？`)) return;
    await catalog(view.endpoints, custom.filter((x) => x.id !== m.id));
  }

  return (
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
              subtitle={`${view.models.filter((m) => m.endpoint === p.id).length} 模型 · ${authStatus(p)}`}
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
                <ProtocolOptions value={builtinForm} onChange={setBuiltinForm} />
              </>
            ) : endpointForm ? (
              <>
                {!endpointForm.id && (
                  <select aria-label="接口授权方式" value={endpointForm.auth || "api_key"}
                    onChange={(e) => setEndpointForm(e.target.value === "chatgpt_plan"
                      ? { name: "ChatGPT 订阅", base_url: "https://api.openai.com/v1", key: "", auth: "chatgpt_plan" }
                      : { name: "", base_url: "", key: "" })}>
                    <option value="api_key">API Key</option>
                    <option value="chatgpt_plan">ChatGPT 订阅</option>
                  </select>
                )}
                {draftField("名称", endpointForm, setEndpointForm, "name", { required: true })}
                {endpointForm.auth === "chatgpt_plan" ? (
                  <p className="text-xs" style={VEIL_MUTED}>使用订阅额度，支持文本模型场景。请在 VEIL 目录运行 <code>python -m veil.core.chatgpt_plan login</code> 授权。</p>
                ) : (
                  <>
                    {draftField("API 地址", endpointForm, setEndpointForm, "base_url", { required: true, type: "url" })}
                    {draftField(endpointForm.id ? "API Key（留空保留原来的）" : "API Key", endpointForm, setEndpointForm, "key", {
                      type: "password", autoComplete: "off", required: !endpointForm.id,
                    })}
                  </>
                )}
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
                  {fetched.length > 0 && selectField("选择模型", { id: "" }, ({ id }) => {
                    const item = fetched.find((m) => m.id === id);
                    if (item) setModelForm({
                      ...modelForm,
                      model: id,
                      max_input_tokens: String(item.max_input_tokens || modelForm.max_input_tokens),
                    });
                  }, "id", [["", "选择已获取模型"], ...fetched.map((m): [string, string] => [m.id, m.id])])}
                </div>
                {draftField("模型 ID", modelForm, setModelForm, "model", { required: true })}
                {draftField("显示名", modelForm, setModelForm, "label")}
                {maxInputField(modelForm, setModelForm, true)}
                {modelForm.protocol === "chatgpt_plan" ? (
                  <p className="text-xs">使用 ChatGPT 订阅额度。可调整推理强度，无法指定输出上限。</p>
                ) : (
                  <>
                    {selectField("计费", modelForm, setModelForm, "billing", [["tokens", "按 token"], ["call", "按次"], ["subscription", "订阅额度（零元/次）"]])}
                    {modelForm.billing === "call"
                      ? draftField("每次价格（元）", modelForm, setModelForm, "cny_per_call", { type: "number", min: "0", step: "any", required: true })
                      : modelForm.billing === "tokens" ? tokenPriceFields(modelForm, setModelForm, false)
                        : <p className="text-xs">仅用于已确认按额度、而不按请求扣费的线路。不会自动切换至付费模型。</p>}
                    <ProtocolOptions value={modelForm} onChange={setModelForm} />
                  </>
                )}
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
                    {endpoint.base_url} · {authStatus(endpoint)}
                  </p>
                </div>
                <div className="flex gap-1">
                  <button
                    className={VEIL_BUTTON}
                    type="button"
                    onClick={() => onStateChange((prev) => ({
                      ...prev,
                      form: { kind: "custom", draft: modelDraft(endpoint.id, undefined, endpoint.auth) },
                      fetched: [],
                    }))}
                    aria-label="添加模型"
                  >
                    <Plus size={15} />
                  </button>
                  <button
                    className={VEIL_BUTTON}
                    type="button"
                    onClick={() => setEndpointForm({ id: endpoint.id, name: endpoint.name, base_url: endpoint.base_url, key: "", auth: endpoint.auth })}
                    aria-label="编辑中转站"
                  >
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
  );
}
