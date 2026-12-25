import { draftField, selectField } from "./uiPrimitives";

// Model catalog fields and serialization: shared between custom providers and built-ins.
export type Model = {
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
  billing?: "call" | "tokens";
  thinking?: boolean | "enabled" | "disabled";
  protocol?: string;
  max_input_tokens?: number;
  provider_output_tokens?: number;
  reasoning_field?: string;
  cny_per_call?: string;
  input_cny_per_million?: string;
  cached_input_cny_per_million?: string;
  output_cny_per_million?: string;
  input_modalities?: string[];
  [key: string]: unknown;
};

export type ModelDraft = {
  id?: string;
  endpoint: string;
  model: string;
  label: string;
  thinking: boolean;
  billing: "call" | "tokens";
  protocol: string;
  max_input_tokens: string;
  reasoning_field: string;
  wake_boundary: string;
  story_thinking: string;
  cny_per_call: string;
  input_cny_per_million: string;
  cached_input_cny_per_million: string;
  output_cny_per_million: string;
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

export const modelDraft = (endpoint: string, m?: Model): ModelDraft => ({
  id: m?.id,
  endpoint,
  model: m?.model || "",
  label: m?.label || "",
  thinking: m?.thinking !== false && m?.thinking !== "disabled",
  billing: m?.billing || "tokens",
  protocol: m?.protocol || "openai",
  max_input_tokens: String(m?.max_input_tokens || 32768),
  reasoning_field: m?.reasoning_field || "",
  wake_boundary: typeof m?.requires_user_wake === "boolean" ? String(m.requires_user_wake) : "",
  story_thinking: typeof m?.story_thinking === "string" ? m.story_thinking : "",
  cny_per_call: m?.cny_per_call || "",
  input_cny_per_million: m?.input_cny_per_million || "",
  cached_input_cny_per_million: m?.cached_input_cny_per_million || "",
  output_cny_per_million: m?.output_cny_per_million || "",
});

type ChangeModelDraft<T extends ModelDraft> = (next: T) => void;

export function ProtocolOptions({ value, onChange }: { value: ModelDraft; onChange: (value: ModelDraft) => void }) {
  return (
    <details>
      <summary className="text-sm cursor-pointer">高级兼容选项</summary>
      <div className="grid grid-cols-2 gap-2 mt-2">
        {selectField("系统唤醒边界", value, onChange, "wake_boundary", [
          ["", "自动"],
          ["true", "加一条唤醒消息"],
          ["false", "不加"],
        ])}
        {selectField("事件故事推理", value, onChange, "story_thinking", [
          ["", "自动"],
          ["enabled", "沿用开启"],
          ["disabled", "关闭"],
        ])}
      </div>
    </details>
  );
}

export function protocolField<T extends ModelDraft>(value: T, onChange: ChangeModelDraft<T>) {
  return selectField("协议", value, onChange, "protocol", [
    ["openai", "OpenAI 兼容"],
    ["gemini_native", "Gemini 原生"],
  ]);
}

export function reasoningField<T extends ModelDraft>(value: T, onChange: ChangeModelDraft<T>) {
  return selectField("思考字段", value, onChange, "reasoning_field", [
    ["", "自动"],
    ["reasoning_content", "reasoning_content"],
    ["reasoning", "reasoning"],
  ]);
}

export function maxInputField<T extends ModelDraft>(value: T, onChange: ChangeModelDraft<T>, custom: boolean) {
  return draftField("最大输入 tokens", value, onChange, "max_input_tokens", {
    type: "number",
    required: true,
    min: "4096",
    max: custom ? "2000000" : undefined,
  });
}

export function thinkingField<T extends ModelDraft>(value: T, onChange: ChangeModelDraft<T>) {
  return (
    <label className="flex gap-2 text-sm">
      <input
        type="checkbox"
        checked={value.thinking}
        onChange={(e) => onChange({ ...value, thinking: e.target.checked })}
      />
      支持思考
    </label>
  );
}

export function tokenPriceFields<T extends ModelDraft>(
  value: T,
  onChange: ChangeModelDraft<T>,
  requireCached: boolean,
) {
  return (
    <div className="grid grid-cols-3 gap-2">
      {(
        [
          ["input_cny_per_million", "输入 / 百万"],
          ["cached_input_cny_per_million", "缓存 / 百万"],
          ["output_cny_per_million", "输出 / 百万"],
        ] as const
      ).map(([key, label]) =>
        draftField(label, value, onChange, key, {
          type: "number",
          min: "0",
          step: "any",
          required: requireCached || key !== "cached_input_cny_per_million",
        }),
      )}
    </div>
  );
}

function commonModelParameters(form: ModelDraft) {
  return {
    protocol: form.protocol,
    reasoning_field: form.reasoning_field,
    max_input_tokens: Number(form.max_input_tokens),
  };
}

function applyCompatibility(next: Record<string, unknown>, form: ModelDraft) {
  if (form.wake_boundary) next.requires_user_wake = form.wake_boundary === "true";
  else delete next.requires_user_wake;
  if (form.story_thinking) next.story_thinking = form.story_thinking;
  else delete next.story_thinking;
}

export function customModelConfig(modelForm: ModelDraft, previous: Model | undefined, fetched: FetchedModel[]): Model {
  const trimmedModel = modelForm.model.trim();
  const same =
    previous &&
    previous.endpoint === modelForm.endpoint &&
    previous.model === trimmedModel &&
    (previous.protocol || "openai") === modelForm.protocol;
  const next = {
    ...(same ? previous : {}),
    ...(modelForm.id ? { id: modelForm.id } : {}),
    endpoint: modelForm.endpoint,
    model: trimmedModel,
    label: modelForm.label.trim(),
    thinking: modelForm.thinking,
    billing: modelForm.billing,
    ...commonModelParameters(modelForm),
    ...(modelForm.billing === "call"
      ? { cny_per_call: modelForm.cny_per_call }
      : {
          input_cny_per_million: modelForm.input_cny_per_million,
          cached_input_cny_per_million: modelForm.cached_input_cny_per_million || modelForm.input_cny_per_million,
          output_cny_per_million: modelForm.output_cny_per_million,
        }),
  } as Model;
  applyCompatibility(next, modelForm);
  const providerOutput =
    fetched.find((item) => item.id === trimmedModel)?.max_output_tokens ??
    (same ? previous?.provider_output_tokens : undefined);
  if (providerOutput) next.provider_output_tokens = providerOutput;
  else delete next.provider_output_tokens;
  return next;
}

export function builtinModelConfig(
  builtinForm: BuiltinModelDraft,
  original: Model | undefined,
  previous: Record<string, unknown> | undefined,
): Record<string, unknown> {
  const same =
    original &&
    original.model === builtinForm.model &&
    original.base_url === builtinForm.base_url &&
    (original.protocol || "openai") === builtinForm.protocol;
  const next: Record<string, unknown> = {
    ...(same && previous ? previous : {}),
    model: builtinForm.model,
    base_url: builtinForm.base_url,
    ...commonModelParameters(builtinForm),
    ...(builtinForm.max_output_tokens ? { max_output_tokens: Number(builtinForm.max_output_tokens) } : {}),
    thinking: builtinForm.thinking ? "enabled" : "disabled",
    input_cny_per_million: builtinForm.input_cny_per_million,
    cached_input_cny_per_million: builtinForm.cached_input_cny_per_million,
    output_cny_per_million: builtinForm.output_cny_per_million,
  };
  applyCompatibility(next, builtinForm);
  if (!builtinForm.max_output_tokens) delete next.max_output_tokens;
  return next;
}
