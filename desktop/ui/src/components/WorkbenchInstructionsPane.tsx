import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { ChevronLeft, ChevronRight, Copy, Pencil, RotateCcw, Search, X } from "lucide-react";
import { api, copyText } from "../liveChat";
import { VEIL_ACCENT_STYLE, VEIL_BUTTON, VEIL_MUTED, VEIL_PANEL_STYLE, useAsyncTask } from "./uiPrimitives";

export type WorkbenchPaneStatus = { count?: number; updatedAt?: string; busy: boolean };

export function workbenchSplitClass(isMobile: boolean) {
  return isMobile
    ? "flex-1 overflow-y-auto veil-scroll px-4 pt-4 pb-[calc(env(safe-area-inset-bottom,0px)+28px)] space-y-5"
    : "flex-1 flex min-h-0 overflow-hidden";
}

export function WorkbenchRow({
  active,
  showRail,
  extraClass = "",
  onClick,
  children,
}: {
  active: boolean;
  showRail: boolean;
  extraClass?: string;
  onClick: () => void;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={`relative w-full text-left px-3.5 py-2.5 rounded-[14px] cursor-pointer transition-colors ${extraClass}`}
      style={{ background: active ? "var(--veil-surface)" : "transparent" }}
    >
      {active && showRail && (
        <span className="absolute left-0 top-2.5 bottom-2.5 w-[2.5px] rounded-full" style={{ backgroundColor: "var(--veil-accent)" }} />
      )}
      {children}
    </button>
  );
}

type Instruction = {
  id: string;
  title: string;
  site?: string;
  note?: string;
  source?: string;
  text?: string;
  kind: string;
  kind_label?: string;
  editable?: boolean;
  overridden?: boolean;
  default_changed?: boolean;
};

type InstructionPage = { categories: { id?: string; title: string; entries: Instruction[] }[]; generated_at?: string };

export function WorkbenchInstructionsPane({
  active,
  isMobile,
  refreshTick,
  targetInstructionId,
  onStatus,
}: {
  active: boolean;
  isMobile: boolean;
  refreshTick: number;
  targetInstructionId?: string;
  onStatus: (status: WorkbenchPaneStatus) => void;
}) {
  const [instructions, setInstructions] = useState<InstructionPage | null>(null);
  const [search, setSearch] = useState("");
  const [group, setGroup] = useState("");
  const [onlyModified, setOnlyModified] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  const [mobileDetailOpen, setMobileDetailOpen] = useState(false);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const task = useAsyncTask();
  const loadVersion = useRef(0);
  const selectedRef = useRef(selected);
  selectedRef.current = selected;

  const entries = useMemo(
    () => instructions?.categories?.flatMap((g) => g.entries.map((e) => ({ ...e, group: g.title }))) || [],
    [instructions],
  );
  const query = search.toLocaleLowerCase();
  const filtered = entries.filter(
    (e) =>
      (!group || e.group === group) &&
      (!onlyModified || e.overridden) &&
      [e.title, e.text, e.site, e.note].some((t) => t?.toLocaleLowerCase().includes(query)),
  );
  const chosen = entries.find((e) => e.id === selected);
  const instructionGroups = ["", ...new Set(entries.map((e) => e.group))];
  const modifiedCount = entries.filter((e) => e.overridden).length;

  useEffect(() => {
    if (targetInstructionId) {
      setSelected(targetInstructionId);
      setMobileDetailOpen(true);
      setEditing(false);
    }
  }, [targetInstructionId]);

  useEffect(() => {
    if (!active) return;
    void task.runLatest(loadVersion, () => api<InstructionPage>("/api/instructions"), setInstructions);
    return () => {
      ++loadVersion.current;
    };
  }, [active, refreshTick]);

  useEffect(() => {
    onStatus({ count: instructions ? entries.length : undefined, updatedAt: instructions?.generated_at, busy: task.busy });
  }, [entries.length, instructions, onStatus, task.busy]);

  const openInstruction = (id: string) => {
    setSelected(id);
    setEditing(false);
    if (isMobile) setMobileDetailOpen(true);
  };

  const startEdit = () => {
    if (!chosen) return;
    setDraft(chosen.text || "");
    setEditing(true);
  };

  async function saveInstruction(reset = false) {
    if (!chosen || !chosen.editable) return;
    if (reset && !window.confirm("恢复这一条的默认内容？")) return;
    const targetId = chosen.id;
    const textToSave = draft;
    await task.run(async () => {
      const data = await api<{ page: InstructionPage }>(
        "/api/instructions",
        reset ? { id: targetId, action: "reset" } : { id: targetId, text: textToSave },
      );
      setInstructions(data.page);
      if (selectedRef.current === targetId) setEditing(false);
    });
  }

  const pillStyle = (on: boolean) => ({
    backgroundColor: on ? "var(--veil-accent-soft)" : isMobile ? "var(--veil-surface-muted)" : "transparent",
    color: on ? "var(--veil-accent)" : isMobile ? "var(--veil-ink-secondary)" : "var(--veil-ink-muted)",
    border: isMobile ? (on ? "1px solid var(--veil-accent)" : "1px solid transparent") : undefined,
  });
  const pillClass = isMobile
    ? "px-3 h-7 rounded-full text-[12px] font-medium whitespace-nowrap shrink-0 cursor-pointer transition-colors"
    : "px-2.5 py-1 rounded-full text-[12px] cursor-pointer";

  const filters = (
    <div className={isMobile ? "shrink-0 px-4 pt-3 pb-2.5 space-y-2.5" : "px-5 pt-4 pb-3 space-y-3 shrink-0"}
      style={isMobile ? { borderBottom: "1px solid var(--veil-hairline)" } : undefined}>
      <label className={isMobile ? "veil-card-strong flex items-center gap-2 rounded-full px-3.5 h-10" : "flex items-center gap-2 rounded-full px-3 py-2"}
        style={isMobile ? undefined : VEIL_PANEL_STYLE}>
        <Search size={15} style={isMobile ? VEIL_MUTED : undefined} />
        <input value={search} onChange={(e) => setSearch(e.target.value)}
          className="bg-transparent min-w-0 flex-1 text-sm outline-none"
          placeholder={isMobile ? "搜索指令名称或原文…" : "搜名称或原文…"} />
        {isMobile && search && (
          <button type="button" aria-label="清空搜索" onClick={() => setSearch("")} className="p-1" style={VEIL_MUTED}><X size={14} /></button>
        )}
      </label>
      <div className={isMobile ? "flex items-center gap-1.5 overflow-x-auto veil-no-scrollbar pb-0.5" : "flex flex-wrap items-center gap-1.5"}>
        {instructionGroups.map((g) => (
          <button type="button" key={g} onClick={() => setGroup(g)} className={pillClass} style={pillStyle(group === g)}>
            {g || "全部"}
          </button>
        ))}
        <button type="button" onClick={() => setOnlyModified((v) => !v)} className={pillClass} style={pillStyle(onlyModified)}>
          已改 · {modifiedCount}
        </button>
      </div>
    </div>
  );

  const detailBody = chosen ? (
    <>
      <div className={isMobile ? "space-y-1.5" : undefined}>
        {isMobile && (
          <div className="flex items-center gap-1.5 flex-wrap">
            <span className="px-2.5 py-0.5 rounded-full text-[11px] font-medium"
              style={{ backgroundColor: "var(--veil-accent-soft)", color: "var(--veil-accent)" }}>{chosen.group}</span>
            {chosen.overridden && (
              <span className="px-2 py-0.5 rounded-full text-[11px] font-medium"
                style={{ backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-secondary)" }}>已修改</span>
            )}
            {chosen.editable && (
              <span className="px-2 py-0.5 rounded-full text-[11px]"
                style={{ backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-muted)" }}>可编辑</span>
            )}
          </div>
        )}
        <h2 className="text-[19px] font-semibold leading-snug">{chosen.title}</h2>
        {(chosen.kind_label || chosen.site || chosen.source) && (
          <p className={isMobile ? "text-[11.5px] leading-relaxed break-all" : "text-xs mt-1"} style={VEIL_MUTED}>
            {[chosen.kind_label, chosen.site, chosen.source].filter(Boolean).join(" · ")}
          </p>
        )}
        {isMobile && chosen.note && <p className="text-[12.5px] leading-relaxed" style={{ color: "var(--veil-ink-secondary)" }}>{chosen.note}</p>}
      </div>
      {editing ? (
        <textarea autoFocus rows={isMobile ? 14 : 10}
          className={isMobile
            ? "veil-card-strong w-full rounded-[20px] p-4 font-mono-num text-[14px] leading-[1.8] focus:outline-none resize-y"
            : "w-full rounded-[20px] px-4.5 py-4 font-mono-num text-[13px] leading-[1.85] focus:outline-none resize-y"}
          style={isMobile ? { borderColor: "var(--veil-accent)" } : { background: "var(--veil-surface)", border: "1px solid var(--veil-border)" }}
          value={draft} onChange={(e) => setDraft(e.target.value)} />
      ) : isMobile ? (
        <div className="veil-card-strong rounded-[20px] p-4 space-y-3">
          <div className="flex items-center justify-between gap-2 pb-2" style={{ borderBottom: "1px solid var(--veil-hairline)" }}>
            <span className="text-[11.5px] font-medium" style={VEIL_MUTED}>指令原文</span>
            {chosen.text && (
              <button type="button" onClick={() => void task.run(() => copyText(chosen.text || ""))}
                className="inline-flex items-center gap-1 text-[11.5px] cursor-pointer" style={{ color: "var(--veil-accent)" }}>
                <Copy className="w-3 h-3" /><span>复制</span>
              </button>
            )}
          </div>
          <pre className="font-mono-num text-[13px] leading-[1.8] whitespace-pre-wrap break-words select-text" style={{ color: "var(--veil-ink)" }}>
            {chosen.text || "（空）"}
          </pre>
        </div>
      ) : (
        <pre className="pl-4 py-1 font-mono-num text-[13px] leading-[1.85] whitespace-pre-wrap break-words"
          style={{ borderLeft: "2px solid var(--veil-hairline)" }}>{chosen.text || "（空）"}</pre>
      )}
      {isMobile ? (
        chosen.editable && chosen.overridden && !editing && (
          <button type="button" disabled={task.busy} onClick={() => void saveInstruction(true)}
            className="w-full h-10 rounded-full text-[13px] font-medium inline-flex items-center justify-center gap-1.5 cursor-pointer"
            style={{ ...VEIL_PANEL_STYLE, color: "var(--veil-danger)" }}>
            <RotateCcw className="w-3.5 h-3.5" /><span>恢复这条指令的默认内容</span>
          </button>
        )
      ) : chosen.editable && (
        <div className="flex gap-2 mt-4">
          {editing ? (
            <>
              <button type="button" className={VEIL_BUTTON} style={VEIL_ACCENT_STYLE} disabled={task.busy} onClick={() => void saveInstruction()}>保存</button>
              <button type="button" className={VEIL_BUTTON} onClick={() => setEditing(false)}>取消</button>
            </>
          ) : (
            <button type="button" className={VEIL_BUTTON} style={VEIL_PANEL_STYLE} onClick={startEdit}>修改</button>
          )}
          {chosen.overridden && !editing && (
            <button type="button" className={VEIL_BUTTON} style={VEIL_PANEL_STYLE} disabled={task.busy} onClick={() => void saveInstruction(true)}>
              <RotateCcw size={13} className="inline mr-1" />恢复默认
            </button>
          )}
        </div>
      )}
    </>
  ) : (
    <p className="text-sm" style={VEIL_MUTED}>选择一条指令</p>
  );

  return (
    <div hidden={!active} className={active ? "flex-1 flex flex-col min-h-0 overflow-hidden veil-stage-enter" : "hidden"}>
      {task.error && <p role="alert" className="text-sm px-5 py-2" style={{ color: "var(--veil-danger)" }}>{task.error}</p>}
      {task.busy && !instructions && <p className="text-sm px-5 py-2">读取中…</p>}
      {isMobile ? (
        mobileDetailOpen && chosen ? (
          <div className="flex-1 flex flex-col min-h-0 overflow-hidden veil-stage-enter">
            <div className="shrink-0 px-4 py-2.5 flex items-center justify-between gap-2"
              style={{ borderBottom: "1px solid var(--veil-hairline)", backgroundColor: "var(--veil-surface)" }}>
              <button type="button" onClick={() => { setMobileDetailOpen(false); setEditing(false); }}
                className="inline-flex items-center gap-0.5 h-8 px-1 -ml-1 text-[13.5px] font-medium cursor-pointer veil-press"
                style={{ color: "var(--veil-accent)" }}>
                <ChevronLeft className="w-4 h-4" /><span>返回指令集</span>
              </button>
              {chosen.editable && (
                <div className="flex items-center gap-2 shrink-0">
                  {editing ? (
                    <>
                      <button type="button" onClick={() => setEditing(false)} className="h-8 px-3 rounded-full text-[12.5px] cursor-pointer"
                        style={{ backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-secondary)" }}>取消</button>
                      <button type="button" disabled={task.busy} onClick={() => void saveInstruction()}
                        className="h-8 px-3.5 rounded-full text-[12.5px] font-medium cursor-pointer disabled:opacity-40"
                        style={VEIL_ACCENT_STYLE}>保存</button>
                    </>
                  ) : (
                    <button type="button" onClick={startEdit}
                      className="inline-flex items-center gap-1.5 h-8 px-3.5 rounded-full text-[12.5px] font-medium cursor-pointer veil-press"
                      style={VEIL_ACCENT_STYLE}>
                      <Pencil className="w-3.5 h-3.5" /><span>修改</span>
                    </button>
                  )}
                </div>
              )}
            </div>
            <div className="flex-1 min-h-0 overflow-y-auto veil-scroll px-4 pt-4 space-y-4"
              style={{ paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 32px)" }}>{detailBody}</div>
          </div>
        ) : (
          <div className="flex-1 flex flex-col min-h-0 overflow-hidden">
            {filters}
            <div className="flex-1 min-h-0 overflow-y-auto veil-scroll px-4 pt-3 space-y-2.5"
              style={{ paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 28px)" }}>
              <div className="flex items-center justify-between px-1 text-[11.5px]" style={VEIL_MUTED}>
                <span>{group || "全部指令"} · {filtered.length} 条</span>
                <span>轻点卡片查看与修改</span>
              </div>
              {filtered.map((e) => (
                <button key={e.id} type="button" onClick={() => openInstruction(e.id)}
                  className="veil-card-strong w-full text-left rounded-[18px] px-4 py-3.5 flex items-center gap-3 cursor-pointer veil-press"
                  style={{ boxShadow: "var(--veil-shadow-bubble)" }}>
                  <div className="flex-1 min-w-0 space-y-1">
                    <div className="flex items-center gap-1.5 min-w-0">
                      <span className="text-[14px] font-semibold truncate">{e.title}</span>
                      {e.overridden && (
                        <span className="px-1.5 py-0.5 rounded-full text-[10px] font-medium shrink-0"
                          style={{ backgroundColor: "var(--veil-accent-soft)", color: "var(--veil-accent)" }}>已改</span>
                      )}
                    </div>
                    {e.text && <p className="text-[12px] leading-[1.5] line-clamp-2" style={{ color: "var(--veil-ink-secondary)" }}>{e.text}</p>}
                    <div className="flex items-center gap-2 text-[11px]" style={{ color: "var(--veil-ink-faint)" }}>
                      <span>{e.group}</span>
                      {e.editable && <span>· 可编辑</span>}
                      {e.default_changed && <span style={{ color: "var(--veil-accent)" }}>· 默认有更新</span>}
                    </div>
                  </div>
                  <ChevronRight className="w-4 h-4 shrink-0 opacity-45" aria-hidden="true" />
                </button>
              ))}
              {!filtered.length && !task.busy && <p className="py-10 text-center text-sm" style={VEIL_MUTED}>没有匹配的指令</p>}
            </div>
          </div>
        )
      ) : (
        <div className={workbenchSplitClass(false)}>
          <section className="w-[340px] lg:w-[370px] shrink-0 flex flex-col min-h-0" style={{ borderRight: "1px solid var(--veil-hairline)" }}>
            {filters}
            <div className="flex-1 overflow-y-auto veil-scroll px-3 py-2 space-y-0.5" style={{ borderColor: "var(--veil-hairline)" }}>
              {filtered.map((e) => (
                <WorkbenchRow key={e.id} active={selected === e.id} showRail onClick={() => openInstruction(e.id)}>
                  <div className="text-[13.5px] font-medium truncate">{e.title}</div>
                  <div className="text-[11px] mt-1" style={VEIL_MUTED}>
                    {e.group}{e.overridden ? " · 已修改" : ""}{e.default_changed ? " · 默认有更新" : ""}
                  </div>
                </WorkbenchRow>
              ))}
              {!filtered.length && !task.busy && <p className="p-4 text-sm" style={VEIL_MUTED}>没有匹配的指令</p>}
            </div>
          </section>
          <section className="flex-1 overflow-y-auto veil-scroll px-9 py-7 min-w-0">
            <div className="max-w-[740px] space-y-5">{detailBody}</div>
          </section>
        </div>
      )}
    </div>
  );
}
