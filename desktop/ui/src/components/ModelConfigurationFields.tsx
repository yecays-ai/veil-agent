import { draftField, selectField } from "./uiPrimitives";

const tokenPrices = {
  input_cny_per_million: "输入 / 百万",
  cached_input_cny_per_million: "缓存 / 百万",
  output_cny_per_million: "输出 / 百万",
};
type TokenPrices = Record<keyof typeof tokenPrices, string>;
type Billing = "call" | "tokens" | "subscription";

export type Model = Partial<TokenPrices> & {
  base_url?: string;
  max_output_tokens?: number;
  overridden?: boolean;
  id: string;
  endpoint?: string;
  endpoint_name: string;
  model: string;
  label: string;
  builtin: boolean;
  key_set: boolean;
  billing?: Billing;
  thinking?: boolean | "enabled" | "disabled";
  protocol?: string;
  max_input_tokens?: number;
  provider_output_tokens?: number;
  reasoning_field?: string;
  cny_per_call?: string;
  [key: string]: unknown;
};

export type ModelDraft = TokenPrices & {
  id?: string;
  endpoint: string;
  model: string;
  label: string;
  thinking: boolean;
  billing: Billing;
  protocol: string;
  max_input_tokens: string;
  reasoning_field: string;
  wake_boundary: string;
  cny_per_call: string;
};

export type BuiltinModelDraft = ModelDraft & {
  base_url: string;
  key: string;
  max_output_tokens: string;
  endpoint_name: string;
};

export type FetchedModel = {
  id: string;
  max_input_tokens?: number;
  max_output_tokens?: number;
};

export const modelDraft = (endpoint: string, m?: Model, auth?: "chatgpt_plan"): ModelDraft => ({
  id: m?.id,
  endpoint,
  model: m?.model || "",
  label: m?.label || "",
  thinking: m?.thinking !== false && m?.thinking !== "disabled",
  billing: m?.billing || (auth ? "subscription" : "tokens"),
  protocol: m?.protocol || auth || "openai",
  max_input_tokens: String(m?.max_input_tokens || 32768),
  reasoning_field: m?.reasoning_field || "",
  wake_boundary: typeof m?.requires_user_wake === "boolean" ? String(m.requires_user_wake) : "",
  cny_per_call: m?.cny_per_call || "",
  input_cny_per_million: m?.input_cny_per_million || "",
  cached_input_cny_per_million: m?.cached_input_cny_per_million || "",
  output_cny_per_million: m?.output_cny_per_million || "",
});

type ChangeModelDraft<T extends ModelDraft> = (next: T) => void;

export function ModelOptions<T extends ModelDraft>({ value, onChange, builtin = false }: {
  value: T;
  onChange: ChangeModelDraft<T>;
  builtin?: boolean;
}) {
  if (value.protocol === "chatgpt_plan") {
    return <p className="text-xs">使用 ChatGPT 订阅额度，不计本机人民币预算，不等于官方 API 免费，耗尽不会暗转按量付费。可调整推理强度，无法指定输出上限。</p>;
  }
  return (
    <>
      {selectField("计费", value, onChange, "billing", [
        ["tokens", "按 token"],
        ...(!builtin ? [["call", "按次"]] as [string, string][] : []),
        ["subscription", "订阅·外部额度·赠金，不计人民币预算"],
      ])}
      {value.billing === "call"
        ? draftField("每次价格（元）", value, onChange, "cny_per_call", { type: "number", min: "0", step: "any", required: true })
        : value.billing === "tokens" ? tokenPriceFields(value, onChange, builtin)
          : <p className="text-xs">使用外部订阅或赠金额度，不计入本机人民币预算（不等于官方 API 免费），耗尽不会暗转按量付费。</p>}
      <div className="grid grid-cols-2 gap-2">
        {selectField("协议", value, onChange, "protocol", [
          ["openai", "OpenAI 官方 Responses / 兼容接口"],
          ["gemini_native", "Gemini 原生"],
        ])}
        {selectField("思考字段", value, onChange, "reasoning_field", [
          ["", "自动"],
          ["reasoning_content", "reasoning_content"],
          ["reasoning", "reasoning"],
        ])}
      </div>
      <label className="flex gap-2 text-sm">
        <input type="checkbox" checked={value.thinking}
          onChange={(e) => onChange({ ...value, thinking: e.target.checked })} />
        支持思考
      </label>
      <details>
        <summary className="text-sm cursor-pointer">高级兼容选项</summary>
        <div className="grid grid-cols-1 gap-2 mt-2">
          {selectField("系统唤醒边界", value, onChange, "wake_boundary", [
            ["", "自动"],
            ["true", "加一条唤醒消息"],
            ["false", "不加"],
          ])}
        </div>
      </details>
    </>
  );
}

export function maxInputField<T extends ModelDraft>(value: T, onChange: ChangeModelDraft<T>, custom: boolean) {
  return draftField("最大输入 tokens", value, onChange, "max_input_tokens", {
    type: "number",
    required: true,
    min: "4096",
    max: custom ? "2000000" : undefined,
  });
}

function tokenPriceFields<T extends ModelDraft>(value: T, onChange: ChangeModelDraft<T>, requireCached: boolean) {
  return (
    <div className="grid grid-cols-3 gap-2">
      {Object.entries(tokenPrices).map(([key, label]) =>
        draftField(label, value, onChange, key as keyof TokenPrices, {
          type: "number",
          min: "0",
          step: "any",
          required: requireCached || key !== "cached_input_cny_per_million",
        }),
      )}
    </div>
  );
}

export function modelConfig(
  form: ModelDraft | BuiltinModelDraft,
  original: Model | undefined,
  fetched: FetchedModel[],
  overrides?: Record<string, unknown>,
) {
  const builtin = "base_url" in form;
  const model = builtin ? form.model : form.model.trim();
  const same = original && original.model === model && (original.protocol || "openai") === form.protocol
    && (builtin ? original.base_url === form.base_url : original.endpoint === form.endpoint);
  const previous = builtin ? overrides : original;
  const next: Partial<Model> = {
    ...(same ? previous : {}),
    model,
    protocol: form.protocol,
    reasoning_field: form.reasoning_field,
    max_input_tokens: Number(form.max_input_tokens),
    billing: form.billing,
  };
  if (form.wake_boundary) next.requires_user_wake = form.wake_boundary === "true";
  else delete next.requires_user_wake;
  if (form.billing === "call") next.cny_per_call = form.cny_per_call;
  else delete next.cny_per_call;
  for (const key of Object.keys(tokenPrices) as (keyof TokenPrices)[]) {
    if (form.billing === "tokens") next[key] = form[key];
    else delete next[key];
  }
  if (builtin) {
    if (form.max_output_tokens) next.max_output_tokens = Number(form.max_output_tokens);
    else delete next.max_output_tokens;
    next.base_url = form.base_url;
    next.thinking = form.thinking ? "enabled" : "disabled";
    return next;
  }
  if (form.billing === "tokens" && !form.cached_input_cny_per_million) {
    next.cached_input_cny_per_million = form.input_cny_per_million;
  }
  const output = fetched.find((item) => item.id === model)?.max_output_tokens ?? next.provider_output_tokens;
  if (output) next.provider_output_tokens = output;
  else delete next.provider_output_tokens;
  if (form.id) next.id = form.id;
  return { ...next, endpoint: form.endpoint, label: form.label.trim(), thinking: form.thinking };
}
