import { useLayoutEffect, useRef, useState } from "react";
import { Archive, ArrowLeft, BookOpen, Lock, Pencil, Search, Trash2, Unlock } from "lucide-react";
import { api, readMemoryRaw } from "../liveChat";
import {
  errorText,
  fieldFull,
  format,
  MemoryButton,
  MemoryPagination,
  MemoryViewHeader,
  normalizeLF,
  surface,
  useLatestSeq,
  useMemoryDraftGuard,
  useMemoryRead,
  VeilSelect,
} from "./MemoryUi";
import { HealthArchive } from "./HealthArchive";
import { MemoryEventsPanel } from "./MemoryEventsPanel";
import { MemoryCognitionPanel } from "./MemoryCognitionPanel";

type Memory = {
  memory_id: string;
  title: string;
  body?: string;
  body_exact?: string;
  why?: string;
  bucket?: string;
  source_channel?: string;
  archived?: boolean;
  archived_story?: string;
  locked?: boolean;
  delete_pending?: boolean;
  confirmed_delete?: boolean;
  pinned?: boolean;
  updated_at?: string;
  edit_revision?: string;
  sha256?: string;
  event?: { event_id: string; title: string };
  recalled?: number;
  peter_after_lan?: boolean;
};
type Version = { index: number; time?: string; reason?: string; body?: string; why_remembered?: string; restorable?: boolean };
type VaultTab = "archive" | "memories" | "events" | "cognition";

const PAGE_SIZE = 30;
const SOURCES = [["all", "全部来源"], ["experience", "经历整理"], ["chat", "日常记录"], ["lan", "手动编辑"]];
const DRAFT_PROMPT = "有未保存的修改，确定放弃？";
const EDIT_FIELDS = [
  { key: "title", label: "记忆标题" },
  { key: "why_remembered", label: "为什么记住", rows: 2 },
  { key: "content", label: "记忆正文", rows: 10 },
] as const;

export function MemoryVaultView({
  mode,
  onOpenEngine,
  tab,
  setTab,
  scope,
}: {
  tab: VaultTab;
  setTab: (tab: VaultTab) => void;
  scope?: "memory" | "brain";
  mode: "desktop" | "mobile";
  onOpenEngine?: () => void;
}) {
  const actualTab = scope === "memory" && tab === "cognition" ? "memories" : tab;
  const [items, setItems] = useState<Memory[]>([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [query, setQuery] = useState("");
  const [search, setSearch] = useState("");
  const [status, setStatus] = useState("active");
  const [kind, setKind] = useState("all");
  const [source, setSource] = useState("all");
  const [sort, setSort] = useState("updated");
  const [selected, setSelected] = useState<Memory | null>(null);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState({ title: "", why_remembered: "", content: "" });
  const [base, setBase] = useState("");
  const [conflict, setConflict] = useState(false);
  const [conflictRefreshed, setConflictRefreshed] = useState(false);
  const [versions, setVersions] = useState<Version[] | null>(null);
  const [initialStoryId, setInitialStoryId] = useState("");
  const [pendingAction, setPendingAction] = useState<string | null>(null);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [raw, setRaw] = useState("");
  const [rawLoading, setRawLoading] = useState(false);
  const originalDraft = useRef(draft);
  const detailSeq = useLatestSeq();
  const busy = pendingAction !== null;

  const { loading, reload } = useMemoryRead(
    actualTab === "memories"
      ? "/api/memory/library?" + new URLSearchParams({ q: search, status, kind, source, sort, offset: String(offset), limit: String(PAGE_SIZE) })
      : null,
    (data: { items: Memory[]; filtered: number; source?: string }) => {
      if (data.source === "unavailable") throw Error("记忆库暂不可用");
      setItems(data.items || []);
      setTotal(data.filtered ?? 0);
    },
    setError,
  );

  const changes = Object.fromEntries(
    Object.entries(draft).filter(([k, v]) => v !== originalDraft.current[k as keyof typeof draft]),
  );
  const dirty = actualTab === "memories" && editing && Object.keys(changes).length > 0;
  useMemoryDraftGuard(pendingAction !== null && pendingAction !== "versions", dirty, DRAFT_PROMPT);

  const checkDraft = () => !dirty || window.confirm(DRAFT_PROMPT);
  const clearDetail = () => {
    detailSeq.current++;
    setSelected(null);
    setEditing(false);
    setVersions(null);
    setRaw("");
    setRawLoading(false);
  };
  const changeList = (update?: () => void) => {
    if (!checkDraft()) return;
    clearDetail();
    update?.();
  };
  const readMemory = async (id: string) => (await api<{ items: Memory[] }>("/api/memory/library?" + new URLSearchParams({ id }))).items?.[0];
  const draftFrom = (m: Memory) => ({
    title: m.title || "",
    why_remembered: normalizeLF(m.why),
    content: normalizeLF(m.body_exact ?? m.body),
  });

  async function readRaw(id: string) {
    const seq = detailSeq.current;
    setRawLoading(true);
    setRaw("");
    try {
      const text = await readMemoryRaw(id, () => seq === detailSeq.current);
      if (text !== null) setRaw(text || "（空文件）");
    } catch (e) {
      if (seq === detailSeq.current) setRaw(errorText(e));
    } finally {
      if (seq === detailSeq.current) setRawLoading(false);
    }
  }

  async function openMemory(id: string) {
    if (!checkDraft()) return;
    clearDetail();
    const seq = detailSeq.current;
    setError("");
    setMessage("");
    try {
      const memory = await readMemory(id);
      if (seq !== detailSeq.current) return;
      if (!memory) throw Error("找不到这条记忆");
      setSelected(memory);
      setEditing(false);
      setConflict(false);
    } catch (e) {
      if (seq === detailSeq.current) setError(errorText(e));
    }
  }

  async function refreshSelected(id: string, seq = detailSeq.current) {
    const memory = await readMemory(id);
    if (seq !== detailSeq.current) return false;
    if (!memory) { clearDetail(); return false; }
    detailSeq.current++;
    setSelected(memory);
    setVersions(null);
    setRaw("");
    setRawLoading(false);
    return true;
  }

  function beginEdit() {
    if (!selected) return;
    setBase(selected.edit_revision || selected.sha256 || "");
    const original = draftFrom(selected);
    originalDraft.current = original;
    setDraft(original);
    setConflictRefreshed(false);
    setConflict(false);
    setEditing(true);
    setMessage("");
  }

  async function write(action: string, fields: Record<string, unknown> = {}, confirmText?: string) {
    if (!selected || busy || (confirmText && !window.confirm(confirmText))) return;
    const seq = detailSeq.current;
    setPendingAction(action);
    setError("");
    setMessage("");
    try {
      const out = await api<{ message?: string; versions?: Version[] }>("/api/memory/" + action, { id: selected.memory_id, ...fields });
      if (action !== "versions") reload();
      if (seq !== detailSeq.current) return;
      if (action === "versions") return setVersions(out.versions || []);
      if (action === "delete") clearDetail();
      else {
        if (action === "edit") setEditing(false);
        if (await refreshSelected(selected.memory_id, seq)) setMessage(out.message || "已更新");
      }
    } catch (e) {
      if (seq !== detailSeq.current) return;
      setError(errorText(e));
      if (action === "edit") { setConflict(true); setConflictRefreshed(false); }
    } finally {
      setPendingAction(null);
    }
  }

  useLayoutEffect(() => {
    if (actualTab !== "events") setInitialStoryId("");
    if (actualTab !== "memories") {
      clearDetail();
      setMessage("");
      setError("");
    }
  }, [actualTab]);

  const nav = (nextTab: VaultTab) => {
    if (nextTab === actualTab || (scope === "memory" && nextTab === "cognition")) return;
    if (window.dispatchEvent(new Event("veil:before-navigate", { cancelable: true }))) setTab(nextTab);
  };

  const tabs = ([
    ["memories", "记忆档案"],
    ["events", "共同经历"],
    ["cognition", "习得认知"],
    ["archive", "体检"],
  ] as const).filter(([k]) => scope !== "memory" || k !== "cognition");

  return (
    <div
      className={"flex-1 h-full min-h-0 flex flex-col w-full mx-auto overflow-hidden " + (mode === "mobile" ? "px-4 pt-3 pb-4" : "px-7 lg:px-11 pt-4 pb-6 max-w-[1340px]") + " text-ink"}
    >
      <MemoryViewHeader
        title="记忆库"
        tabs={tabs}
        activeTab={actualTab}
        onSelectTab={nav}
        error={error}
        notice={message}
        rightAction={
          scope !== "memory" && onOpenEngine && (
            <button type="button" onClick={onOpenEngine} className="text-[12.5px] cursor-pointer hover:opacity-80 whitespace-nowrap text-ink-muted">
              记忆引擎 →
            </button>
          )
        }
      />

      {actualTab === "memories" && (
        <div className="flex-1 min-h-0 grid grid-cols-1 lg:grid-cols-12 gap-7 items-stretch">
          <div className={(mode === "mobile" && selected ? "hidden " : "flex ") + "lg:col-span-4 min-h-0 flex-col gap-3"}>
            <form
              className="flex flex-wrap gap-2 shrink-0"
              onSubmit={(e) => { e.preventDefault(); changeList(() => { setOffset(0); setSearch(query); }); }}
            >
              <div className="veil-glass flex items-center gap-2 px-3.5 h-10 rounded-[16px] flex-1 basis-full">
                <Search className="w-3.5 h-3.5 shrink-0 text-ink-muted" />
                <input
                  className="flex-1 bg-transparent text-[13px] focus:outline-none min-w-0"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder="搜索记忆"
                  aria-label="搜索记忆"
                />
                <button type="submit" className="text-[12px] cursor-pointer text-ink-muted">搜索</button>
              </div>
              {[
                { label: "记忆状态", current: status, change: setStatus, options: [["active", "活跃"], ["archived", "归档"], ["locked", "锁定"], ["pending_vector", "待补索引"], ["all", "全部"]] },
                { label: "记忆类型", current: kind, change: setKind, options: [["all", "全部类型"], ["pinned", "置顶"], ["event_link", "关联经历"], ["fragment", "短片段"]] },
                { label: "记忆来源", current: source, change: setSource, options: SOURCES },
                { label: "排序", current: sort, change: setSort, options: [["updated", "最近更新"], ["recalled", "召回频次"], ["importance", "重要度"], ["created", "创建时间"]] },
              ].map(({ label, current, change, options }) => (
                <VeilSelect
                  key={label}
                  ariaLabel={label}
                  value={current}
                  options={options as [string, string][]}
                  onChange={(next) => changeList(() => { setOffset(0); change(next); })}
                />
              ))}
            </form>

            <div
              className="flex-1 min-h-0 overflow-y-auto veil-scroll space-y-2.5 pr-1 pb-4"
              style={mode === "mobile" ? { paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 28px)" } : undefined}
            >
              {loading && <p className="text-xs text-ink-muted">读取中…</p>}
              {!loading && !items.length && !error && <p className="text-sm py-8 text-center text-ink-muted">没有找到记忆</p>}
              {items.map((item) => {
                const active = selected?.memory_id === item.memory_id;
                return (
                  <button
                    type="button"
                    key={item.memory_id}
                    aria-current={active}
                    disabled={loading}
                    onClick={() => void openMemory(item.memory_id)}
                    className={"relative w-full text-left px-4 py-3.5 rounded-[18px] transition-all duration-150 cursor-pointer block veil-press " + (active ? "veil-glass-strong" : "veil-glass hover:opacity-100")}
                    style={{ borderColor: active ? "var(--veil-border-strong)" : "var(--veil-border)" }}
                  >
                    {active && mode !== "mobile" && <span className="absolute left-0 top-3.5 bottom-3.5 w-[3px] rounded-r-full bg-accent" />}
                    <div className="flex items-center justify-between gap-2 mb-1.5">
                      <span className="font-mono-num font-medium text-[11px] text-ink-muted">
                        {format(item.updated_at)}{item.pinned ? " · 置顶" : ""}
                      </span>
                      {item.locked && <Lock className="w-3 h-3 shrink-0 text-accent" aria-label="已锁定" />}
                    </div>
                    <h3 className="text-[14px] font-semibold leading-[1.4] line-clamp-2">{item.title}</h3>
                    <p className="text-[12.5px] mt-1.5 line-clamp-2 leading-[1.65] text-ink-secondary">
                      {item.why || item.body}
                    </p>
                    {item.recalled !== undefined && (
                      <div className="mt-2.5 pt-2 flex items-center justify-between text-[11px] font-mono-num border-t border-hairline text-ink-faint">
                        召回 {item.recalled} 次
                      </div>
                    )}
                  </button>
                );
              })}
              <MemoryPagination
                canPrev={offset > 0}
                canNext={offset + PAGE_SIZE < total}
                onPrev={() => changeList(() => setOffset(Math.max(0, offset - PAGE_SIZE)))}
                onNext={() => changeList(() => setOffset(offset + PAGE_SIZE))}
                label={`${total ? offset + 1 : 0}–${Math.min(offset + PAGE_SIZE, total)} / ${total}`}
              />
            </div>
          </div>

          <div
            className={(mode === "mobile" && !selected ? "hidden " : "flex ") + "lg:col-span-8 flex-col min-h-0 overflow-y-auto veil-scroll pr-1"}
            style={mode === "mobile" ? { paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 28px)" } : undefined}
          >
            {(selected || items.length > 0) && <article className={"veil-glass-strong space-y-5 max-w-[740px] mx-auto w-full veil-stage-enter " + (mode === "mobile" ? "rounded-[22px] p-5" : "rounded-[26px] p-7 sm:p-9")}>
              {selected ? (
                <>
                  <div className="flex items-start justify-between gap-2">
                    <div>
                      {mode === "mobile" && (
                        <button
                          type="button"
                          onClick={() => changeList()}
                          aria-label="返回列表"
                          className="inline-flex items-center gap-1 py-1 mb-1 text-[13px] font-medium cursor-pointer text-accent"
                        >
                          <ArrowLeft size={16} />
                          <span>返回列表</span>
                        </button>
                      )}
                      <h2 className="font-editorial text-[22px]">{selected.title}</h2>
                      <p className="text-[11px] mt-1 text-ink-muted">
                        {format(selected.updated_at)}
                        {selected.recalled ? ` · 召回 ${selected.recalled} 次` : ""}
                        {selected.locked ? " · 已锁定" : ""}
                        {selected.archived ? " · 已归档，恢复活跃后可编辑或恢复旧版本" : ""}
                      </p>
                    </div>
                    {!editing && (
                      <button
                        title="编辑"
                        aria-label="编辑"
                        disabled={busy || selected.delete_pending || !["dynamic", "permanent"].includes(selected.bucket || "")}
                        onClick={beginEdit}
                      >
                        <Pencil size={17} />
                      </button>
                    )}
                  </div>

                  {editing ? (
                    <div className="space-y-3 mt-5">
                      {EDIT_FIELDS.map(({ key, label, ...options }) => {
                        const Control = "rows" in options ? "textarea" : "input";
                        return (
                          <Control
                            key={key}
                            aria-label={label}
                            className={fieldFull}
                            style={surface}
                            value={draft[key]}
                            {...options}
                            onChange={(e) => setDraft({ ...draft, [key]: e.target.value })}
                          />
                        );
                      })}
                      {conflict && (
                        <div className="text-xs" role="alert">
                          保存失败，草稿仍在。请核对当前版本后再决定。
                          <button
                            className="underline ml-2"
                            onClick={() => void refreshSelected(selected.memory_id).then((ok) => { if (ok) setConflictRefreshed(true); }).catch((e) => setError(errorText(e)))}
                          >
                            读取最新版本
                          </button>
                          {conflictRefreshed && (
                            <details className="mt-2">
                              <summary>查看服务器最新版本</summary>
                              {[selected.title, selected.why, selected.body_exact ?? selected.body].map((t, i) => (
                                <p key={i} className="whitespace-pre-wrap mt-2">{t}</p>
                              ))}
                            </details>
                          )}
                          <button
                            className="underline ml-2"
                            disabled={!conflictRefreshed}
                            onClick={() => {
                              const current = draftFrom(selected);
                              setDraft({ ...current, ...changes });
                              originalDraft.current = current;
                              setBase(selected.edit_revision || selected.sha256 || "");
                              setError("");
                              setConflict(false);
                            }}
                          >
                            已核对，继续编辑
                          </button>
                          <button
                            className="underline ml-2"
                            disabled={!conflictRefreshed}
                            onClick={() => { setEditing(false); setConflict(false); setError(""); }}
                          >
                            丢弃草稿
                          </button>
                        </div>
                      )}
                      <div className="flex gap-2">
                        <MemoryButton active disabled={busy || conflict || !base || !Object.keys(changes).length} onClick={() => void write("edit", { changes, expected_sha256: base })}>
                          保存
                        </MemoryButton>
                        <MemoryButton disabled={busy} onClick={() => setEditing(false)}>取消</MemoryButton>
                      </div>
                    </div>
                  ) : (
                    <>
                      <div className="mt-5 text-[14px] leading-7 whitespace-pre-wrap">
                        {selected.why && <p className="mb-5 text-ink-muted">{selected.why}</p>}
                        {selected.body}
                      </div>
                      {selected.archived_story && (
                        <details className="mt-4">
                          <summary>归档时的另一份故事原文</summary>
                          <p className="mt-2 whitespace-pre-wrap">{selected.archived_story}</p>
                        </details>
                      )}
                      {selected.event && (
                        <button className="text-xs mt-4 underline" onClick={() => { setTab("events"); setInitialStoryId(selected.event!.event_id); }}>
                          关联经历：{selected.event.title}
                        </button>
                      )}
                      <details
                        key={selected.memory_id + (selected.edit_revision || selected.sha256 || "")}
                        className="mt-4 text-xs"
                        onToggle={(e) => { if (e.currentTarget.open && !raw && !rawLoading) void readRaw(selected.memory_id); }}
                      >
                        <summary className="cursor-pointer">原始文件与来源</summary>
                        {selected.source_channel && (
                          <p className="mt-2 text-ink-muted">来源 · {SOURCES.find(([id]) => id === selected.source_channel)?.[1]}</p>
                        )}
                        <pre className="whitespace-pre-wrap break-words mt-2">{rawLoading ? "读取中…" : raw}</pre>
                      </details>
                      <div className="flex flex-wrap gap-2 mt-6">
                        <MemoryButton disabled={busy} onClick={() => void write("versions")}>
                          <BookOpen size={14} className="inline mr-1" />版本
                        </MemoryButton>
                        <MemoryButton disabled={busy || !!selected.delete_pending} onClick={() => void write(selected.archived ? "unarchive" : "archive")}>
                          <Archive size={14} className="inline mr-1" />{selected.archived ? "恢复活跃" : "归档"}
                        </MemoryButton>
                        <MemoryButton disabled={busy || !!selected.delete_pending} onClick={() => void write("lock", { locked: !selected.locked })}>
                          {selected.locked ? <Unlock size={14} className="inline mr-1" /> : <Lock size={14} className="inline mr-1" />}
                          {selected.locked ? "解锁" : "锁定"}
                        </MemoryButton>
                        {selected.peter_after_lan && <MemoryButton disabled={busy} onClick={() => void write("seen")}>知道了</MemoryButton>}
                        <MemoryButton
                          className="veil-card-strong text-ink text-danger"
                          disabled={busy || (!!selected.delete_pending && !selected.confirmed_delete)}
                          onClick={() => void write(
                            "delete",
                            { expected_sha256: selected.edit_revision || selected.sha256 },
                            "确定删除这条记忆？正文和历史版本也会删除。",
                          )}
                        >
                          <Trash2 size={14} className="inline mr-1" />删除
                        </MemoryButton>
                      </div>
                      {versions && (
                        <div className="mt-5 space-y-2">
                          {versions.length ? (
                            versions.map((v) => (
                              <details key={v.index} className="rounded-2xl p-3 veil-card-strong text-ink">
                                <summary className="text-xs cursor-pointer">{format(v.time)} · {v.reason || "编辑"}</summary>
                                <p className="whitespace-pre-wrap text-sm mt-2">{v.body}</p>
                                {v.why_remembered && <p className="whitespace-pre-wrap text-xs mt-2 text-ink-muted">为什么记住：{v.why_remembered}</p>}
                                {v.restorable !== false && (
                                  <MemoryButton
                                    className="mt-2"
                                    disabled={busy || !!selected.archived}
                                    onClick={() => void write("restore-version", { index: v.index, expected_sha256: selected.edit_revision || selected.sha256 }, "恢复此版本的正文、标题和“为什么记住”？")}
                                  >
                                    恢复此版本
                                  </MemoryButton>
                                )}
                              </details>
                            ))
                          ) : (
                            <p className="text-xs text-ink-muted">暂无历史版本</p>
                          )}
                        </div>
                      )}
                    </>
                  )}
                </>
              ) : (
                <div className="h-full grid place-items-center text-sm text-ink-muted">选择一条记忆</div>
              )}
            </article>}
          </div>
        </div>
      )}

      {actualTab === "events" && (
        <MemoryEventsPanel
          mode={mode}
          initialStoryId={initialStoryId}
          onOpenMemory={(id) => { setTab("memories"); void openMemory(id); }}
        />
      )}
      {actualTab === "archive" && <HealthArchive open={(id) => { setTab("memories"); void openMemory(id); }} />}
      {actualTab === "cognition" && <MemoryCognitionPanel />}
    </div>
  );
}
