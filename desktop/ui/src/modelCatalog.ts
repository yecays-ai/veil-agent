import type { Snapshot } from "./liveChat";
import type { ReasoningEffort, VeilModel } from "./types/veil";

const VALID_EFFORTS: ReasoningEffort[] = ["", "none", "minimal", "low", "medium", "high", "xhigh", "max"];

export function modelIcon(model: string): VeilModel["iconKey"] {
  if (/gemini/i.test(model)) return "gemini";
  if (/claude/i.test(model)) return "claude";
  if (/grok/i.test(model)) return "grok";
  return "gpt";
}

export function planBillingNotice(background?: { model: string; label?: string; endpoint_name?: string; billing?: string }) {
  if (!background) return;
  const name = [background.label || background.model, background.endpoint_name].filter(Boolean).join(" · ");
  return `聊天用订阅时，经历整理、事件故事和已开启的日历自动记事（需读取最近对话和相关日程）都由记忆后台（${name}）处理，${background.billing === "subscription" ? "消耗后台订阅额度" : "按后台模型单独计费"}。`;
}

export function deriveModelCatalog(view: Snapshot["models"]) {
  const background = view?.models?.find((m) => m.id === view.use?.background);
  const models: VeilModel[] = (view?.models || []).map((m) => ({
    id: m.id,
    shortName: m.label || m.model,
    billingNotice: m.billing === "subscription" ? planBillingNotice(background) : undefined,
    variant: m.model,
    provider: m.builtin ? "内置" : m.endpoint_name || "未命名中转站",
    providerId: m.builtin ? "builtin" : m.endpoint || m.endpoint_name || "unregistered",
    iconKey: modelIcon(m.model),
  }));
  const providers = [
    ...(view?.endpoints || []),
    ...(models.some((m) => m.providerId === "builtin") ? [{ id: "builtin", name: "内置" }] : []),
  ];
  for (const model of models)
    if (model.providerId && !providers.some((p) => p.id === model.providerId))
      providers.push({ id: model.providerId, name: model.provider });
  const activeModelId = view?.use?.peter || "";
  const activeModel = models.find((m) => m.id === activeModelId);
  const rawEffort = String(view?.request_options?.peter?.reasoning_effort || "");
  const reasoningEffort = VALID_EFFORTS.find((option) => option === rawEffort) ?? "";
  const effortOptions = reasoningOptions(activeModel?.iconKey, reasoningEffort);
  return { models, providers, activeModelId, reasoningEffort, effortOptions };
}

export function reasoningOptions(icon?: VeilModel["iconKey"], reasoningEffort?: ReasoningEffort) {
  let baseEfforts: ReasoningEffort[] = ["", "none", "low", "medium", "high", "xhigh"];
  if (icon === "gemini") baseEfforts = ["", "minimal", "low", "medium", "high"];
  if (icon === "claude") baseEfforts = ["", "low", "medium", "high", "max"];
  const effortOptions = reasoningEffort && !baseEfforts.includes(reasoningEffort) ? [...baseEfforts, reasoningEffort] : baseEfforts;
  return effortOptions;
}
