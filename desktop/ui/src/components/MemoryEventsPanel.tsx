import { useEffect, useState } from "react";
import { api } from "../liveChat";
import {
  errorText,
  fieldFull,
  format,
  MemoryButton,
  MemorySplitPane,
  muted,
  surface,
  useLatestSeq,
  useMemoryDraftGuard,
  useMemoryRead,
} from "./MemoryUi";
import { useAsyncTask } from "./uiPrimitives";

type Evidence = string | { quote?: string; text?: string; summary?: string; source_id?: string };
type Story = {
  event_id: string;
  title: string;
  first_at?: string;
  last_at?: string;
  status?: string;
  story?: string;
  summary?: string;
  body?: string;
  pending_review?: boolean;
  dirty?: boolean;
  story_pending?: boolean;
  pending_stages?: number;
  versions?: { at?: string; old_story?: string; old_content?: string }[];
  belief_history?: { at?: string; belief?: string }[];
  related?: { event_id: string; title?: string }[];
  sources?: Evidence[];
  stages?: {
    stage_id: string;
    stage_title?: string;
    at?: string;
    evidence?: Evidence[];
    narrative?: string;
    text?: string;
    summary?: string;
    note?: string;
    content?: string;
  }[];
  linked_memories?: { memory_id: string; title: string }[];
};

const STAGE_PROMPT = "已选择未应用的阶段操作，确定放弃？";

export function MemoryEventsPanel({
  mode,
  initialStoryId,
  onOpenMemory,
}: {
  mode: "desktop" | "mobile";
  initialStoryId?: string;
  onOpenMemory: (id: string) => void;
}) {
  const [stories, setStories] = useState<Story[]>([]);
  const [story, setStory] = useState<Story | null>(null);
  const [eventFilter, setEventFilter] = useState("");
  const [stageIds, setStageIds] = useState<string[]>([]);
  const [stageTarget, setStageTarget] = useState("");
  const { busy, error, setError, run } = useAsyncTask(true);
  const detailSeq = useLatestSeq();

  const { loading, reload } = useMemoryRead(
    "/api/memory/events",
    (data: { items?: Story[]; events?: Story[] }) =>
      setStories((data.events || data.items || []).map((e) => ({ ...e, event_id: e.event_id || (e as Story & { id: string }).id }))),
    setError,
  );

  async function openStory(id: string) {
    const seq = detailSeq.next();
    setError("");
    setStageIds([]);
    setStageTarget("");
    try {
      const data = await api<Story>("/api/memory/event?" + new URLSearchParams({ id }));
      if (detailSeq.isCurrent(seq)) setStory(data);
    } catch (e) {
      if (detailSeq.isCurrent(seq)) setError(errorText(e));
    }
  }

  useEffect(() => {
    if (initialStoryId) void openStory(initialStoryId);
    return () => detailSeq.invalidate();
  }, [initialStoryId]);

  async function changeStages(move: boolean) {
    if (!story || busy) return;
    if (move ? stageIds.length !== 1 || !stageTarget : !stageIds.length || stageIds.length >= (story.stages?.length || 0))
      return setError(move ? "选择一个阶段和目标经历" : "选择要拆出的阶段，不能全部拆出");
    await run(async () => {
      const data = await api<{ event_id?: string }>(
        "/api/memory/event/" + (move ? "move" : "split"),
        move ? { id: stageIds[0], to: stageTarget } : { id: story.event_id, stage_ids: stageIds },
      );
      reload();
      await openStory(move ? stageTarget : data.event_id || story.event_id);
    });
  }

  const dirty = stageIds.length > 0 || !!stageTarget;
  const canLeave = () => !busy && (!dirty || window.confirm(STAGE_PROMPT));
  useMemoryDraftGuard(busy, dirty, STAGE_PROMPT);

  const query = eventFilter.trim().toLowerCase();
  const visible = stories.filter((e) => `${e.title || ""} ${e.summary || ""} ${e.story || ""}`.toLowerCase().includes(query));
  const pendingNotes = story
    ? [
        story.pending_review && "待检查",
        story.dirty && "待修复",
        story.story_pending && "故事待生成",
        !!story.pending_stages && `${story.pending_stages} 个阶段待修复`,
      ].filter(Boolean)
    : [];
  const allSources = story ? [...(story.sources || []), ...(story.stages || []).flatMap((st) => st.evidence || [])] : [];

  return (
    <div className="flex-1 min-h-0 flex flex-col gap-2 px-6 pb-6">
      {error && <p role="alert" className="text-xs" style={muted}>{error}</p>}
      <MemorySplitPane
        mobile={mode === "mobile"}
        selected={!!story}
        scroll="standard"
        onBack={() => { if (canLeave()) { setStory(null); setStageIds([]); setStageTarget(""); } }}
        emptyText="选择一段经历"
        list={
          <>
            {loading && <p className="text-xs" style={muted}>读取中…</p>}
            <input
              type="search"
              className={fieldFull + " mb-2"}
              style={surface}
              value={eventFilter}
              onChange={(e) => setEventFilter(e.target.value)}
              placeholder="搜索经历"
              aria-label="搜索经历"
            />
            {visible.map((e) => (
              <button key={e.event_id} className="w-full text-left rounded-[18px] p-4" style={surface} onClick={() => { if (canLeave()) void openStory(e.event_id); }}>
                <span className="text-sm">{e.title}</span>
                <span className="block text-xs mt-1" style={muted}>
                  {format(e.last_at)}{e.pending_review ? " · 待复核" : ""}
                </span>
              </button>
            ))}
            {!loading && !stories.length && !error && <p className="text-sm" style={muted}>暂无共同经历</p>}
          </>
        }
      >
        {story && (
          <>
            <h2 className="font-editorial text-[22px]">{story.title}</h2>
            <p className="text-xs mt-1" style={muted}>
              {format(story.first_at)} {story.last_at && story.last_at !== story.first_at ? "– " + format(story.last_at) : ""}
            </p>
            <p className="text-sm mt-5 leading-7 whitespace-pre-wrap">{story.story || story.summary || story.body || "暂无正文"}</p>
            {!!story.linked_memories?.length && (
              <div className="mt-5">
                <h3 className="text-sm font-medium">关联记忆</h3>
                {story.linked_memories.map((m) => (
                  <MemoryButton key={m.memory_id} className="mt-2 mr-2" onClick={() => { if (canLeave()) onOpenMemory(m.memory_id); }}>
                    {m.title}
                  </MemoryButton>
                ))}
              </div>
            )}
            {!!pendingNotes.length && <p className="text-xs mt-3" style={muted}>{pendingNotes.join(" · ")}</p>}
            {([
              ["历史版本", story.versions || []],
              ["认知变化", story.belief_history || []],
            ] as const).map(
              ([label, rows]) =>
                !!rows.length && (
                  <details key={label} className="mt-4 text-sm">
                    <summary className="cursor-pointer">{label}（{rows.length}）</summary>
                    {rows.map((row, i) => (
                      <div key={i} className="mt-2 whitespace-pre-wrap">
                        <small style={muted}>{format(row.at)}</small>
                        <p>{"old_story" in row ? row.old_story : "old_content" in row ? row.old_content : "belief" in row ? row.belief : ""}</p>
                      </div>
                    ))}
                  </details>
                ),
            )}
            {!!story.related?.length && (
              <div className="mt-4 text-sm">
                相关经历：
                {story.related.map((e) => (
                  <MemoryButton key={e.event_id} onClick={() => { if (canLeave()) void openStory(e.event_id); }}>
                    {e.title || e.event_id}
                  </MemoryButton>
                ))}
              </div>
            )}
            {!!allSources.length && (
              <details className="mt-4 text-sm">
                <summary className="cursor-pointer">原始来源与证据</summary>
                {allSources.map((e, i) => (
                  <p key={i} className="mt-2 whitespace-pre-wrap" style={muted}>
                    {typeof e === "string" ? e : e.quote || e.text || e.summary || e.source_id || ""}
                  </p>
                ))}
              </details>
            )}
            {!!story.stages?.length && (
              <div className="mt-5 space-y-3">
                <h3 className="text-sm font-medium">阶段</h3>
                {story.stages.map((st) => (
                  <label key={st.stage_id} className="block p-3 rounded-2xl" style={surface}>
                    <span className="flex gap-2 items-center text-xs">
                      <input
                        type="checkbox"
                        checked={stageIds.includes(st.stage_id)}
                        onChange={(e) => setStageIds(e.target.checked ? [...stageIds, st.stage_id] : stageIds.filter((id) => id !== st.stage_id))}
                      />
                      {st.stage_title || format(st.at)}
                    </span>
                    <span className="block mt-2 text-sm whitespace-pre-wrap">
                      {st.narrative || st.text || st.summary || st.note || st.content}
                    </span>
                  </label>
                ))}
                <select aria-label="目标经历" className={fieldFull} style={surface} value={stageTarget} onChange={(e) => setStageTarget(e.target.value)}>
                  <option value="">选择目标经历</option>
                  {stories.filter((x) => x.event_id !== story.event_id).map((x) => (
                    <option key={x.event_id} value={x.event_id}>{x.title}</option>
                  ))}
                </select>
                <div className="flex gap-2">
                  <MemoryButton disabled={busy} onClick={() => void changeStages(false)}>拆出所选</MemoryButton>
                  <MemoryButton disabled={busy} onClick={() => void changeStages(true)}>移动所选</MemoryButton>
                </div>
              </div>
            )}
          </>
        )}
      </MemorySplitPane>
    </div>
  );
}
