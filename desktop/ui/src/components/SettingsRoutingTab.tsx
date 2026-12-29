import { modelIcon, planBillingNotice, reasoningOptions } from "../modelCatalog";
import type { SettingsView } from "./SettingsModelsTab";
import {
  VEIL_BUTTON,
  VEIL_INPUT,
  VEIL_INPUT_STYLE,
  VEIL_PANEL,
  VEIL_PANEL_STYLE,
  errorMessage,
} from "./uiPrimitives";

const ROLES = [
  ["peter", "聊天"],
  ["autonomy", "自主活动"],
  ["delegate", "子 Agent"],
  ["background", "记忆后台"],
  ["dream", "Dream 认知整理"],
  ["glance", "瞄一眼"],
  ["image_gen", "生图"],
  ["translation", "翻译"],
] as const;

export type RoutingTabState = {
  role: string;
  options: string;
  presetName: string;
};

function parseJsonObject(raw: string): Record<string, unknown> {
  const parsed = JSON.parse(raw);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw Error("参数应为 JSON 对象");
  return parsed;
}

type Props = {
  view: SettingsView;
  busy: boolean;
  state: RoutingTabState;
  onStateChange: (updater: (prev: RoutingTabState) => RoutingTabState) => void;
  onSave: (change: Record<string, unknown>, path?: string) => Promise<boolean>;
  onError: (message: string) => void;
};

export function SettingsRoutingTab({ view, busy, state, onStateChange, onSave, onError }: Props) {
  const { role, options, presetName } = state;
  const chatSubscription = view.models.find((m) => m.id === view.use.peter)?.billing === "subscription";
  const selected = view.use[role];
  const effective = selected === "follow-chat" || (role === "delegate" && !selected) ? view.use.peter : selected;
  const plan = view.models.find((m) => m.id === effective)?.protocol === "chatgpt_plan";
  const dream = view.models.find((m) => m.id === view.use.dream);
  const dreamOptions = view.request_options?.dream || {};
  const background = view.models.find((m) => m.id === view.use.background);
  const saveOptions = (values: Record<string, unknown>) => onSave({
    role_options: { role, model: effective || null, previous: view.request_options?.[role] || {}, values },
  });
  async function saveJsonOptions(asPreset = false) {
    try {
      const parsed = parseJsonObject(options);
      if (asPreset) {
        if (view.presets?.[presetName] && !window.confirm("覆盖同名预设？")) return;
        if (await onSave({ presets: { ...view.presets, [presetName]: parsed } })) {
          onStateChange((prev) => ({ ...prev, presetName: "" }));
        }
      } else {
        await saveOptions(parsed);
      }
    } catch (e) {
      onError(errorMessage(e));
    }
  }

  async function selectModel(purpose: string, value: string, control?: HTMLSelectElement) {
    const restore = control && control.ownerDocument.activeElement === control;
    await onSave({ role: purpose, model: value }, "/api/models/use");
    if (restore) {
      requestAnimationFrame(() => {
        if (control.isConnected && control.ownerDocument.activeElement === control.ownerDocument.body) control.focus();
      });
    }
  }

  return (
    <div className={`${VEIL_PANEL} space-y-4`} style={VEIL_PANEL_STYLE}>
      <p className="text-xs leading-relaxed">
        {chatSubscription ? planBillingNotice(background) : "经历整理、事件故事和已开启的日历自动记事按聊天模型计费。"}
      </p>
      {ROLES.map(([id, label]) => (
        <div key={id} className="flex items-center justify-between gap-3">
          <span className="text-sm">{label}</span>
          <select
            className="w-1/2 rounded-xl px-3 py-2 text-sm"
            style={VEIL_INPUT_STYLE}
            disabled={busy}
            aria-label={label}
            value={view.use[id] || (id === "dream" ? "follow-chat" : "")}
            onChange={(e) => void selectModel(id, e.target.value, e.currentTarget)}
          >
            {(id === "delegate" || id === "image_gen" || id === "translation") && (
              <option value="">{id === "delegate" ? "跟随聊天模型" : "未配置"}</option>
            )}
            {(id === "autonomy" || id === "glance" || id === "dream") && <option value="follow-chat">跟随聊天模型</option>}
            {view.models.filter((m) => id !== "image_gen" || m.protocol !== "chatgpt_plan").map((m) => (
              <option key={m.id} value={m.id}>
                {m.label || m.model} · {m.endpoint_name}{m.key_set ? "" : m.protocol === "chatgpt_plan" ? "（订阅未授权）" : "（未配置 Key）"}
              </option>
            ))}
          </select>
        </div>
      ))}

      {dream && (
        <label className="flex items-center justify-between gap-3 text-sm">
          Dream 推理强度
          <select aria-label="Dream 推理强度" className="w-1/2 rounded-xl px-3 py-2" style={VEIL_INPUT_STYLE} disabled={busy}
            value={String(dreamOptions.reasoning_effort || "")}
            onChange={({ target }) => {
              const values = { ...dreamOptions };
              if (target.value) values.reasoning_effort = target.value;
              else delete values.reasoning_effort;
              void onSave({ role_options: { role: "dream", model: dream.id, previous: dreamOptions, values } });
            }}>
            {reasoningOptions(modelIcon(dream.model)).map((v) => <option key={v} value={v}>{v || "模型默认"}</option>)}
          </select>
        </label>
      )}
      <p className="text-xs">Dream 使用共享预算。跟随聊天时，推理设置也随聊天模型切换。</p>
      <div className="pt-3 border-t border-border">
        <h2 className="text-sm font-medium mb-2">备用模型</h2>
        {view.authorized_models.map((id) => {
          const m = view.models.find((x) => x.id === id);
          return (
            <div key={id} className="flex justify-between text-sm py-1">
              <span>{m?.label || m?.model || id}</span>
              <button type="button" className="text-xs" disabled={busy} onClick={() => void onSave({ fallback: { id, enabled: false } })}>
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
            if (e.target.value) void onSave({ fallback: { id: e.target.value, enabled: true } });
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
          <select
            className={VEIL_INPUT}
            style={VEIL_INPUT_STYLE}
            value={role}
            onChange={(e) => onStateChange((prev) => ({ ...prev, role: e.target.value }))}
          >
            {ROLES.map(([id, label]) => (
              <option key={id} disabled={id === "dream" && !dream} value={id}>{label}</option>
            ))}
          </select>
          {plan && <p className="text-xs">订阅仅支持 reasoning_effort，无法指定输出上限。</p>}
          <textarea
            aria-label="请求参数 JSON"
            rows={6}
            className={`${VEIL_INPUT} font-mono`}
            style={VEIL_INPUT_STYLE}
            value={options}
            onChange={(e) => onStateChange((prev) => ({ ...prev, options: e.target.value }))}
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
            onClick={() => void saveOptions({})}
          >
            恢复默认参数
          </button>
          <div className="flex flex-wrap gap-2">
            {Object.entries(view.presets || {}).map(([name, preset]) => (
              <span key={name} className="flex items-center gap-1 rounded-full px-2 bg-surface-muted">
                <button
                  type="button"
                  className="text-xs py-1"
                  disabled={busy}
                  onClick={() => void saveOptions(preset)}>
                  {name}
                </button>
                <button
                  type="button"
                  aria-label={`删除预设 ${name}`}
                  onClick={() => {
                    const next = { ...view.presets };
                    delete next[name];
                    void onSave({ presets: next });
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
              onChange={(e) => onStateChange((prev) => ({ ...prev, presetName: e.target.value }))} />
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
  );
}
