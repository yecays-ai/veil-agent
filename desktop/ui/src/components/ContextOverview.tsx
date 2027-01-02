import { useState } from "react";
import { api } from "../liveChat";
import { MemoryButton } from "./MemoryUi";
import { useAsyncTask } from "./uiPrimitives";

type Turn = {
  time?: string;
  kind?: string;
  history_rounds?: number;
  history_total_rounds?: number;
  history_dropped_rounds?: number;
  estimated_input_tokens?: number;
  actual_input_tokens?: number;
  memory_count?: number;
  background_count?: number;
  trim_note?: string;
  tools?: { tool?: string; state?: string }[];
  recall?: unknown;
};
type Tool = { name: string; group?: string; bytes?: number; recent_calls?: number };
type Voice = { available?: boolean; enabled?: boolean; text?: string; characters?: number; limit?: number; samples?: number };
type Evidence = { tool?: string; path?: string; state?: string };
type Checkpoint = {
  id: string;
  status: string;
  goal?: string;
  next_step?: string;
  updated_at?: string;
  confirmed?: Evidence[];
  unconfirmed?: Evidence[];
  failed?: Evidence[];
};
export type LiveContext = {
  turns?: Turn[];
  tool_inventory?: {
    rows?: Tool[];
    always_on_bytes?: number;
    budget?: { always_on?: number };
    recent_call_total?: number;
    over?: { kind?: string; group?: string; bytes?: number; limit?: number }[];
  };
  voice_style?: Voice;
  work_checkpoint?: Checkpoint | null;
};

const STATUS_LABEL: Record<string, string> = { open: "进行中", closed: "已结束" };
const kb = (n?: number) => (typeof n === "number" ? (n / 1024).toFixed(1) + " KB" : "未记录");

export function ContextOverview({ read, readOnly }: { read: () => Promise<LiveContext | undefined>; readOnly: boolean }) {
  const [data, setData] = useState<LiveContext | null>(null);
  const [draft, setDraft] = useState<{ text: string; base: string } | null>(null);
  const { busy, error, run } = useAsyncTask(true);
  const voice = data?.voice_style, checkpoint = data?.work_checkpoint, inventory = data?.tool_inventory;

  const refresh = () =>
    run(async () => {
      const value = await read();
      if (!value) throw Error("当前上下文暂不可读");
      setData(value);
    });
  const saveVoice = (body: { enabled?: boolean; text?: string; previous_text?: string }) =>
    run(async () => {
      try {
        const result = await api<{ voice_style: Voice }>("/api/voice-style", body);
        setData((old) => old && { ...old, voice_style: result.voice_style });
        if (body.text !== undefined) setDraft(null);
      } catch (e) {
        if ((e as { status?: number }).status === 409) {
          const latest = await read().catch(() => undefined);
          if (latest) setData(latest);
        }
        throw e;
      }
    });
  const closeCheckpoint = () =>
    run(async () => {
      if (!checkpoint || !window.confirm("结束这个断点？")) return;
      const result = await api<{ work_checkpoint: Checkpoint }>("/api/work-checkpoint", { action: "close", id: checkpoint.id });
      setData((old) => old && { ...old, work_checkpoint: result.work_checkpoint });
    });

  const groups = new Map<string, Tool[]>();
  for (const row of inventory?.rows || []) {
    const group = row.group || "常驻工具";
    groups.set(group, [...(groups.get(group) || []), row]);
  }

  return (
    <details
      className="rounded-[16px] px-4 py-2.5 mb-3 text-sm veil-card-strong text-ink"
      onToggle={(e) => { if (e.currentTarget.open && !data && !busy) void refresh(); }}
    >
      <summary className="cursor-pointer font-medium">当前上下文</summary>
      <div className="max-h-[50vh] overflow-y-auto veil-scroll mt-3 space-y-3">
        <MemoryButton type="button" disabled={busy} onClick={() => void refresh()}>刷新</MemoryButton>
        {error && <p role="alert" className="text-danger">{error}</p>}
        {busy && !data && <p className="text-ink-muted">读取中…</p>}
        {data && (
          <>
            {checkpoint && (
              <section className="rounded-xl p-3 veil-card-strong text-ink">
                <div className="flex justify-between items-center gap-2">
                  <strong>工作断点</strong>
                  <span className="text-ink-muted">{STATUS_LABEL[checkpoint.status] || checkpoint.status}</span>
                </div>
                <p className="mt-2 whitespace-pre-wrap">{checkpoint.goal || "目标待确认"}</p>
                {([
                  ["confirmed", "已确认"],
                  ["unconfirmed", "未确认"],
                  ["failed", "失败或被拒绝"],
                ] as const).map(
                  ([key, label]) =>
                    !!checkpoint[key]?.length && (
                      <details key={key} className="mt-1">
                        <summary>{label} · {checkpoint[key]!.length}</summary>
                        {checkpoint[key]!.map((r, i) => (
                          <div key={i} className="text-ink-muted">{[r.tool, r.path, r.state].filter(Boolean).join(" · ")}</div>
                        ))}
                      </details>
                    ),
                )}
                {checkpoint.next_step && <p className="mt-2">下一步：{checkpoint.next_step}</p>}
                {!readOnly && checkpoint.status === "open" && (
                  <MemoryButton type="button" className="mt-2" disabled={busy} onClick={() => void closeCheckpoint()}>结束断点</MemoryButton>
                )}
              </section>
            )}

            <section>
              <strong>最近请求</strong>
              {!(data.turns || []).length && <p className="text-ink-muted">暂无记录</p>}
              {(data.turns || []).map((turn, i) => (
                <details key={i} className="mt-2 rounded-xl p-3 veil-card-strong text-ink">
                  <summary className="cursor-pointer">
                    {[
                      turn.time?.slice(0, 19).replace("T", " "),
                      turn.kind,
                      turn.actual_input_tokens != null
                        ? `${turn.actual_input_tokens} tokens`
                        : turn.estimated_input_tokens != null ? `约 ${turn.estimated_input_tokens} tokens` : null,
                    ].filter(Boolean).join(" · ")}
                  </summary>
                  <p className="mt-2">
                    原文 {turn.history_rounds ?? "?"}{turn.history_total_rounds != null ? "/" + turn.history_total_rounds : ""} 轮 · 背景 {turn.background_count ?? "?"} 段 · 记忆 {turn.memory_count ?? "?"} 条
                  </p>
                  {!!turn.history_dropped_rounds && <p className="text-ink-muted">未带入 {turn.history_dropped_rounds} 轮</p>}
                  {turn.trim_note && <p className="text-ink-muted">{turn.trim_note}</p>}
                  {!!turn.tools?.length && <p>工具：{turn.tools.map((t) => t.tool + (t.state ? ` (${t.state})` : "")).join("、")}</p>}
                  {turn.recall != null && (
                    <details>
                      <summary>召回候选明细</summary>
                      <pre className="whitespace-pre-wrap break-words text-xs">{JSON.stringify(turn.recall, null, 2)}</pre>
                    </details>
                  )}
                </details>
              ))}
            </section>

            {inventory && (
              <section>
                <strong>工具上下文</strong>
                <p className="text-ink-muted">
                  常驻 {kb(inventory.always_on_bytes)}{inventory.budget?.always_on != null ? " / " + kb(inventory.budget.always_on) : ""} · 最近 {inventory.recent_call_total ?? "?"} 次调用
                </p>
                {inventory.over?.map((r, i) => (
                  <p key={i} className="text-danger">{r.group || r.kind} 超出预算：{kb(r.bytes)} / {kb(r.limit)}</p>
                ))}
                {[...groups].map(([group, rows]) => (
                  <details key={group} className="mt-2">
                    <summary>{group} · {rows.length} 个</summary>
                    <ul>
                      {rows.map((r) => (
                        <li key={r.name} className="text-ink-muted">{r.name} · {kb(r.bytes)}{r.recent_calls ? " ×" + r.recent_calls : ""}</li>
                      ))}
                    </ul>
                  </details>
                ))}
              </section>
            )}

            {voice?.available && (
              <section className="rounded-xl p-3 veil-card-strong text-ink">
                <div className="flex items-center justify-between gap-2">
                  <strong>说话方式</strong>
                  {!readOnly ? (
                    <label className="flex items-center gap-2">
                      <input aria-label="说话方式" type="checkbox" checked={!!voice.enabled} disabled={busy} onChange={(e) => void saveVoice({ enabled: e.target.checked })} />
                      {voice.enabled ? "开启" : "关闭"}
                    </label>
                  ) : (
                    <span className="text-ink-muted">{voice.enabled ? "开启" : "关闭"}</span>
                  )}
                </div>
                <p className="my-2 text-xs text-ink-muted">{voice.samples ?? "?"} 段样例 · {voice.characters ?? "?"} / {voice.limit ?? "?"} 字</p>
                <textarea
                  aria-label="说话方式正文"
                  value={draft?.text ?? voice.text ?? ""}
                  readOnly={readOnly}
                  className="w-full min-h-28 rounded-lg p-2 bg-transparent"
                  onChange={(e) => setDraft({ text: e.target.value, base: draft?.base ?? voice.text ?? "" })}
                />
                {!readOnly && draft !== null && (
                  <div className="flex gap-2">
                    <MemoryButton type="button" disabled={busy} onClick={() => void saveVoice({ text: draft.text, previous_text: draft.base })}>保存</MemoryButton>
                    <MemoryButton type="button" disabled={busy} onClick={() => setDraft(null)}>取消</MemoryButton>
                  </div>
                )}
              </section>
            )}
          </>
        )}
      </div>
    </details>
  );
}
