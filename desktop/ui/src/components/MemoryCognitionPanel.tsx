import { useState } from "react";
import { Pencil } from "lucide-react";
import { api } from "../liveChat";
import {
  fieldFull,
  format,
  MemoryButton,
  normalizeLF,
  useMemoryDraftGuard,
  useMemoryRead,
} from "./MemoryUi";
import { useAsyncTask } from "./uiPrimitives";

type Collection = "relationship" | "ongoing";
type CognitionItem = { id: string; text: string; status: string; stale_ref?: boolean; sources?: string[]; updated_at?: string; locked?: boolean; source?: string; completed_at?: string };
const ITEM_STATUS = { relationship: [["confirmed", "已确认"], ["uncertain", "尚未确认"], ["outdated", "已不再适用"]], ongoing: [["active", "进行中"], ["uncertain", "尚不确定"], ["completed", "已完成"]] };
type Section = {
  text?: string;
  updated_at?: string;
  items?: CognitionItem[];
};
type Experience = {
  id?: string;
  experience_type?: string;
  trigger_condition?: string;
  guidance?: string;
  reason?: string;
  evidence_refs?: string[];
};
type Consolidation = {
  available?: boolean;
  error?: string;
  next_before?: string;
  recent_runs?: {
    run_id?: string;
    model?: string;
    model_responses?: number;
    prompt_tokens?: number;
    completion_tokens?: number;
    cached_tokens?: number;
    duration_ms?: number;
    inputs?: { new_memory_ids?: string[]; autonomy_ids?: string[]; chat_ids?: string[] };
    finished_at?: string;
    started_at?: string;
    status?: string;
    reason?: string;
    cost_cny?: number;
    note?: string;
    changes?: { tool?: string; summary?: string; result?: string }[];
    results?: { cognition_updates?: { text?: string; replace_old_text?: string; item_id?: string; reason?: string; evidence_refs?: string[] }[] };
  }[];
  experience_candidates?: Experience[];
};
type Cognition = {
  consolidation?: Consolidation;
  versions?: { time?: string; reason?: string; tool?: string; action?: string; diff?: string | string[]; before_text?: string; after_text?: string }[];
  learned?: {
    sections?: { facts?: Section; growth?: Section };
    relationship?: Section;
    ongoing?: Section;
    available?: boolean;
    budgets?: { used_bytes?: number; max_bytes?: number };
  };
};

export function MemoryCognitionPanel() {
  const [cognition, setCognition] = useState<Cognition | null>(null);
  const [visibleExperiences, setVisibleExperiences] = useState(100);
  const [cogEdit, setCogEdit] = useState<"facts" | "growth" | null>(null);
  const [cogText, setCogText] = useState("");
  const [itemEdit, setItemEdit] = useState<{ key: Collection; base?: string; item: CognitionItem } | null>(null);
  const [cogBase, setCogBase] = useState("");
  const [message, setMessage] = useState("");
  const { busy, error, setError, run } = useAsyncTask(true);
  const { loading, reload } = useMemoryRead<Cognition>("/api/character-page?view=cognition", setCognition, setError);

  const loadOlderDreams = () => run(async () => {
    const before = cognition?.consolidation?.next_before;
    if (!before) return;
    const page = await api<Consolidation>("/api/character-page?" + new URLSearchParams({ view: "dream-history", before }));
    if (!page.available) throw new Error(page.error || "历史整理记录暂不可读");
    setCognition(current => current && {
      ...current, consolidation: {
        ...current.consolidation, next_before: page.next_before,
        recent_runs: [...(current.consolidation?.recent_runs || []), ...(page.recent_runs || [])],
      },
    });
  });

  const saveCognition = () =>
    cogEdit &&
    run(async () => {
      await api("/api/character-page", { action: "save_learned", section: cogEdit, text: cogText, expected_updated_at: cogBase });
      setCogEdit(null);
      reload();
      setMessage("已保存");
    });

  const experiences = cognition?.consolidation?.experience_candidates || [];
  const learned = cognition?.learned;
  const section = learned && { ...learned, ...learned.sections };
  const itemAction = (key: Collection, patch: Record<string, unknown>) => run(async () => {
    await api("/api/character-page", { expected_updated_at: section?.[key]?.updated_at, ...patch });
    setItemEdit(null);
    reload();
    setMessage("已保存");
  });
  const saveItem = (key: Collection, item: CognitionItem | null, id: string, base = section?.[key]?.updated_at) => {
    const rows = section?.[key]?.items || [];
    const found = rows.some((r) => r.id === id);
    const items = found ? rows.flatMap((r) => r.id === id ? item ? [item] : [] : [r]) : item ? [...rows, item] : rows;
    return itemAction(key, { action: "save_" + key, items, expected_updated_at: base });
  };
  const editItem = (key: Collection, item: CognitionItem) => setItemEdit({ key, base: section?.[key]?.updated_at, item: { ...item } });
  const itemLocked = busy || loading || !!itemEdit || !!cogEdit;
  const dirty = !!itemEdit || (!!cogEdit && cogText !== normalizeLF(section?.[cogEdit]?.text));
  useMemoryDraftGuard(busy, dirty, "认知修改尚未保存，确定放弃？");

  return (
    <div className="flex-1 overflow-y-auto px-6 pb-6 space-y-3 veil-scroll">
      {(error || message) && <p className="text-xs text-ink-muted" role={error ? "alert" : "status"}>{error || message}</p>}
      {loading && <p className="text-xs text-ink-muted">读取中…</p>}
      {!!cognition?.versions?.length && (
        <details className="rounded-[20px] p-5 veil-card-strong text-ink">
          <summary className="text-sm cursor-pointer">认知版本历史（{cognition.versions.length}）</summary>
          {cognition.versions.map((v, i) => (
            <details key={i} className="mt-3 text-sm">
              <summary className="cursor-pointer">{format(v.time)} {v.reason || v.tool || v.action || "自动保存"}</summary>
              <pre className="mt-2 whitespace-pre-wrap break-words text-xs text-ink-muted">
                {(Array.isArray(v.diff) ? v.diff.join("\n") : v.diff) || v.after_text || v.before_text || "这个版本没有记录文本差异"}
              </pre>
            </details>
          ))}
        </details>
      )}
      {section && (
        <>
          {section.budgets && (
            <div className="rounded-[20px] px-5 py-4 space-y-2.5 veil-card-strong text-ink">
              <div className="flex items-baseline justify-between gap-2">
                <span className="text-[12.5px] font-medium">认知上下文占用</span>
                <span className="font-mono-num text-[12px] text-ink-muted">{section.budgets.used_bytes ?? "—"} / {section.budgets.max_bytes ?? "—"} B</span>
              </div>
              {section.budgets.used_bytes != null && section.budgets.max_bytes ? (
                <div className="h-[5px] w-full rounded-full overflow-hidden" style={{ backgroundColor: "var(--veil-bar-track)" }}>
                  <div
                    className="h-full rounded-full transition-all duration-300"
                    style={{
                      width: `${Math.min(100, Math.round((section.budgets.used_bytes / section.budgets.max_bytes) * 100))}%`,
                      background: "linear-gradient(90deg, var(--veil-bar-from), var(--veil-bar-to))",
                    }}
                  />
                </div>
              ) : null}
            </div>
          )}

          <div className="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
            <div className="lg:col-span-7 space-y-5">
              {([
                ["facts", "他记的你"],
                ["growth", "成长记录"],
              ] as const).map(([key, label]) => {
                const value = section[key];
                const paragraphs = (value?.text || "").split(/\n{2,}/).map((p) => p.trim()).filter(Boolean);
                return (
                  <article key={key} className="rounded-[22px] p-5 sm:p-6 space-y-4 veil-card-strong text-ink">
                    <div className="flex items-start justify-between gap-3 pb-3 border-b border-hairline">
                      <h2 className="font-editorial text-[20px] leading-tight font-medium">{label}</h2>
                      {value && !cogEdit && !itemEdit && (
                        <button
                          type="button"
                          aria-label={"编辑" + label}
                          onClick={() => { setCogBase(value.updated_at || ""); setCogText(normalizeLF(value.text)); setCogEdit(key); }}
                          className="inline-flex items-center gap-1 px-3 py-1.5 rounded-full text-[12px] cursor-pointer transition-colors hover:bg-black/[0.04]"
                          style={{ backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-secondary)" }}
                        >
                          <Pencil size={13} /><span>编辑</span>
                        </button>
                      )}
                    </div>
                    {cogEdit === key ? (
                      <div className="space-y-3">
                        <textarea className={fieldFull + " leading-relaxed" + " veil-card-strong text-ink"} rows={9} value={cogText} onChange={(e) => setCogText(e.target.value)} aria-label={label} />
                        <div className="flex gap-2">
                          <MemoryButton active disabled={busy} onClick={() => void saveCognition()}>保存</MemoryButton>
                          <MemoryButton disabled={busy} onClick={() => setCogEdit(null)}>取消</MemoryButton>
                        </div>
                      </div>
                    ) : paragraphs.length ? (
                      <div className="max-w-[64ch] space-y-3.5 text-[14px] leading-[1.85]">
                        {paragraphs.map((p, idx) => <p key={idx} className="whitespace-pre-wrap break-words">{p}</p>)}
                      </div>
                    ) : (
                      <p className="text-[13px] text-ink-muted">暂无记录</p>
                    )}
                  </article>
                );
              })}
            </div>

            <div className="lg:col-span-5 space-y-5">
              {([
                ["relationship", "关系底座"],
                ["ongoing", "进行中"],
              ] as const).map(([key, label]) => {
                const items = section[key]?.items || [];
                return (
                  <article key={key} className="rounded-[22px] p-5 space-y-3 veil-card-strong text-ink">
                    <div className="flex items-baseline justify-between pb-2.5 border-b border-hairline">
                      <h2 className="font-editorial text-[19px] leading-tight font-medium">{label}</h2>
                      <div className="flex items-center gap-2"><span className="font-mono-num text-[11.5px] text-ink-muted">{items.length} 条</span><MemoryButton disabled={itemLocked} onClick={() => editItem(key, {id: "new-" + crypto.randomUUID(), text: "", status: ITEM_STATUS[key][0][0], sources: []})}>添加</MemoryButton></div>
                    </div>
                    {items.length ? (
                      <div className="space-y-2.5">
                        {items.map((item) => (
                          <div key={item.id} className="rounded-[16px] p-3.5 space-y-1.5 bg-surface-muted">
                            <p className="text-[13.5px] leading-[1.65] break-words">{item.text}</p>
                            <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-ink-muted">
                              <span>{ITEM_STATUS[key].find(([id]) => id === item.status)?.[1]}</span>
                              {item.stale_ref && <span>部分引用失效</span>}
                              {item.locked && <span className="px-2 py-0.5 rounded-full bg-accent-soft text-accent">已锁定</span>}
                              {item.updated_at && <span className="font-mono-num">{format(item.updated_at)}</span>}
                            </div>
                            <div className="flex flex-wrap gap-1.5">
                              <MemoryButton disabled={itemLocked} onClick={() => editItem(key, item)}>编辑</MemoryButton>
                              {key === "relationship" && <>
                                <MemoryButton disabled={itemLocked} onClick={() => void itemAction(key, {action: "lock_relationship", id: item.id, locked: !item.locked})}>{item.locked ? "解锁" : "锁定"}</MemoryButton>
                                {item.status === "uncertain" && <MemoryButton disabled={itemLocked} onClick={() => void saveItem(key, {...item, status: "confirmed"}, item.id)}>确认生效</MemoryButton>}
                                {item.status === "outdated" && <MemoryButton disabled={itemLocked} onClick={() => void itemAction(key, {action: "restore_relationship", id: item.id})}>恢复为当前</MemoryButton>}
                              </>}
                              {key === "ongoing" && item.status === "completed" && <MemoryButton disabled={itemLocked} onClick={() => { const {completed_at, ...row} = item; void saveItem(key, {...row, status: "active"}, item.id); }}>重开</MemoryButton>}
                              <MemoryButton disabled={itemLocked} onClick={() => {if(window.confirm("删除这条记录？")) void saveItem(key, null, item.id);}}>删除</MemoryButton>
                            </div>
                            {!!item.sources?.length && (
                              <details className="pt-1">
                                <summary className="text-[11.5px] cursor-pointer select-none text-accent">
                                  查看来源（{item.sources.length}）
                                </summary>
                                <p className="mt-1.5 text-[11.5px] leading-relaxed whitespace-pre-wrap text-ink-muted">{item.sources.join("、")}</p>
                              </details>
                            )}
                          </div>
                        ))}
                      </div>
                    ) : (
                      <p className="text-[13px] text-ink-muted">暂无记录</p>
                    )}
                    {itemEdit?.key === key && (
                      <form className="space-y-2" onSubmit={(e) => {e.preventDefault(); void saveItem(key, itemEdit.item, itemEdit.item.id, itemEdit.base);}}>
                        <textarea className={fieldFull + " veil-card-strong text-ink"} rows={4} aria-label={label + "正文"} value={itemEdit.item.text} onChange={(e) => setItemEdit({...itemEdit, item: {...itemEdit.item, text: e.target.value}})} />
                        <select className={fieldFull + " veil-card-strong text-ink"} aria-label="状态" value={itemEdit.item.status} onChange={(e) => setItemEdit({...itemEdit, item: {...itemEdit.item, status: e.target.value}})}>{ITEM_STATUS[key].map(([id, title]) => <option key={id} value={id}>{title}</option>)}</select>
                        {key === "ongoing" && <input className={fieldFull + " veil-card-strong text-ink"} aria-label="来源" placeholder="来源 chat:…, memory:…" defaultValue={itemEdit.item.sources?.join(", ") || ""} onChange={(e) => setItemEdit({...itemEdit, item: {...itemEdit.item, sources: e.target.value.split(",").map((v) => v.trim()).filter(Boolean)}})} />}
                        <div className="flex gap-2"><MemoryButton active type="submit" disabled={busy || !itemEdit.item.text.trim()}>保存</MemoryButton><MemoryButton type="button" disabled={busy} onClick={() => setItemEdit(null)}>取消</MemoryButton></div>
                      </form>
                    )}
                  </article>
                );
              })}
            </div>
          </div>

        </>
      )}
      {cognition?.consolidation?.available === false && <p className="text-xs text-ink-muted" role="alert">{cognition.consolidation.error || "认知整理历史暂不可读"}</p>}
      {cognition?.consolidation?.available && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-5">
          {!!cognition.consolidation.recent_runs?.length && (
            <article className="rounded-[22px] p-5 space-y-3 veil-card-strong text-ink">
              <h2 className="text-[14px] font-semibold">认知整理历史</h2>
              <div className="space-y-2">
                {cognition.consolidation.recent_runs.map((r, i) => {
                  const counts = [
                    r.inputs?.new_memory_ids && `${r.inputs.new_memory_ids.length} 条记忆`,
                    r.inputs?.autonomy_ids && `${r.inputs.autonomy_ids.length} 次活动`,
                    r.inputs?.chat_ids && `${r.inputs.chat_ids.length} 条聊天`,
                  ].filter(Boolean).join(" · ");
                  return (
                  <details className="rounded-[14px] p-3 text-[13px] bg-surface-muted" key={r.run_id || i}>
                    <summary className="cursor-pointer select-none font-medium">
                      {[format(r.finished_at || r.started_at), r.status, r.cost_cny == null ? "" : `¥${r.cost_cny}`].filter(Boolean).join(" · ")}
                    </summary>
                    {r.model && <p className="mt-1.5 text-xs text-ink-muted">{r.model}{r.model_responses != null ? ` · ${r.model_responses} 次模型响应` : ""}</p>}
                    {counts && <p className="text-xs text-ink-muted">{r.model_responses == null ? "材料数量" : "已读"} {counts}</p>}
                    {r.prompt_tokens != null && <p className="text-xs text-ink-muted">输入 {r.prompt_tokens.toLocaleString()}{r.cached_tokens != null ? ` · 缓存 ${r.cached_tokens.toLocaleString()}` : ""}{r.completion_tokens != null ? ` · 输出 ${r.completion_tokens.toLocaleString()}` : ""} token{r.duration_ms != null ? ` · ${(r.duration_ms / 1000).toFixed(1)} 秒` : ""}</p>}
                    {r.reason && <p className="mt-1.5 text-xs text-ink-muted">{r.reason}</p>}
                    {r.note && <p className="mt-1.5 text-xs whitespace-pre-wrap">{r.note}</p>}
                    {r.changes?.map((c, j) => (
                      <div key={j} className="mt-2 pt-2 text-xs space-y-1 border-t border-hairline">
                        <p className="font-medium">{c.tool}{c.summary && c.summary !== c.tool ? ` · ${c.summary}` : ""}</p>
                        {c.result && <p className="text-ink-muted whitespace-pre-wrap">{c.result}</p>}
                      </div>
                    ))}
                    {r.results?.cognition_updates?.map((u, j) => (
                      <div key={`legacy-${j}`} className="mt-2 pt-2 text-xs space-y-1 border-t border-hairline">
                        <p className="whitespace-pre-wrap">
                          {u.replace_old_text && `旧：${u.replace_old_text}\n`}
                          {u.text || section?.relationship?.items?.find((item) => item.id === u.item_id)?.text}
                        </p>
                        {u.reason && <p className="text-ink-muted">{u.reason}</p>}
                        {!!u.evidence_refs?.length && <p className="text-ink-muted">依据：{u.evidence_refs.join("、")}</p>}
                      </div>
                    ))}
                  </details>
                  );
                })}
                {cognition.consolidation.next_before && <MemoryButton disabled={busy || loading} onClick={() => { void loadOlderDreams(); }}>查看更多</MemoryButton>}
              </div>
            </article>
          )}
          {experiences.length > 0 && <article className="rounded-[22px] p-5 space-y-3 veil-card-strong text-ink">
            <h2 className="text-[14px] font-semibold">历史情境经验</h2>
            <div className="space-y-2">
              {experiences.slice(0, visibleExperiences).map((item, i) => (
                <details className="rounded-[14px] p-3 text-[13px] bg-surface-muted" key={item.id || i}>
                  <summary className="cursor-pointer select-none font-medium">{item.trigger_condition || item.experience_type || "情境经验"}</summary>
                  {item.guidance && <p className="mt-2 text-[13px] leading-relaxed whitespace-pre-wrap">{item.guidance}</p>}
                  {item.reason && <p className="mt-1.5 text-xs text-ink-muted">{item.reason}</p>}
                  {!!item.evidence_refs?.length && <p className="mt-1 text-xs text-ink-muted">依据：{item.evidence_refs.join("、")}</p>}
                </details>
              ))}
            </div>
            {visibleExperiences < experiences.length && (
              <MemoryButton onClick={() => setVisibleExperiences(n => n + 100)}>加载更多经验</MemoryButton>
            )}
          </article>}
        </div>
      )}
    </div>
  );
}
