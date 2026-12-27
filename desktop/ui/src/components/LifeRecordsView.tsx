import React, { useEffect, useRef, useState } from "react";
import { ArrowUpRight, CalendarHeart, ChevronLeft, MessageSquareHeart, Plus, RefreshCw, Trash2 } from "lucide-react";
import { api } from "../liveChat";
import { MONTH_EN, parseDateKey } from "./CalendarMonth";
import { LifeStampCalendar } from "./LifeStampCalendar";
import { LifeDailySheet } from "./LifeDailySheet";
import { LifeRecordOverlays, type LifeOverlay } from "./LifeRecordOverlays";
import { LifeRecordDetails } from "./LifeRecordDetails";
import { SparkFlameIcon } from "./icons/VeilIcons";
import { errorMessage, useAsyncTask, VEIL_ACCENT_STYLE, VEIL_MUTED } from "./uiPrimitives";
import {
  actorOf,
  dayDifference,
  due,
  editAllowed,
  getNextMilestone,
  getPeakChatDay,
  lifeCard,
  newCreateId,
  recurring,
  selectLifeRows,
  today,
  todoCanToggle,
  todoDone as isTodoDone,
  type Kind,
  type Life,
  type OwnerFilter,
  type Props,
  type RecordDraft,
  type Row,
  type Together,
} from "./lifeRecordsModel";

export { selectLifeRows, type Together } from "./lifeRecordsModel";

function TicketStub({ left, right }: { left: React.ReactNode; right: React.ReactNode }) {
  return (
    <div className="relative flex items-stretch rounded-[20px] overflow-hidden" style={lifeCard}>
      <div className="flex-1 min-w-0 px-4 py-3.5 flex items-center gap-3">{left}</div>
      <div className="w-px my-2.5 border-l border-dashed shrink-0" style={{ borderColor: "var(--veil-border-strong)" }} aria-hidden="true" />
      <div className="w-[96px] px-2.5 py-3 flex flex-col items-center justify-center shrink-0" style={{ backgroundColor: "var(--veil-accent-soft)" }}>
        {right}
      </div>
    </div>
  );
}

export function LiveLifeRecordsView({
  mode = "desktop",
  userName,
  peterName,
  onBackMobile,
  onJumpToChatDate,
  revision = 0,
  together = null,
  onTogetherChange,
  targetRecordId,
  favoriteQuoteMessages = [],
  onJumpToChatMessage,
}: Props) {
  const [data, setData] = useState<Life | null>(null);
  const { busy, error, setError, run } = useAsyncTask(true);
  const [sinceDraft, setSinceDraft] = useState("");
  const [selected, setSelected] = useState(today);
  const [clock, setClock] = useState(0);
  const [month, setMonth] = useState(() => new Date(new Date().getFullYear(), new Date().getMonth(), 1));
  const [overlay, setOverlay] = useState<LifeOverlay>(null);
  const [mood, setMood] = useState("");
  const [filter, setFilter] = useState<Kind | "all" | "completed">("all");
  const [owner, setOwner] = useState<OwnerFilter>("all");
  const [located, setLocated] = useState<Row | null>(null);
  const [locatedError, setLocatedError] = useState("");
  const [loadError, setLoadError] = useState("");
  const [mobileTab, setMobileTab] = useState<"sheet" | "board" | "notes">("sheet");
  const [addingSlip, setAddingSlip] = useState(false);
  const [slipDraft, setSlipDraft] = useState("");
  const [quoteIdx, setQuoteIdx] = useState(0);

  const reloadVersion = useRef(0);
  async function reload() {
    const version = ++reloadVersion.current;
    try {
      const incoming = await api<Life>("/api/life");
      if (version !== reloadVersion.current) return;
      setData(incoming);
      setLoadError("");
    } catch (e) {
      if (version === reloadVersion.current) setLoadError(errorMessage(e));
    }
  }
  useEffect(() => { void reload(); }, [revision]);
  useEffect(() => {
    if (together && overlay?.kind !== "since") setSinceDraft(together.since);
  }, [together?.since, overlay?.kind]);

  useEffect(() => {
    if (!targetRecordId || !data) return;
    let alive = true;
    setLocated(null);
    setLocatedError("");
    setFilter("all");
    setOwner("all");
    setMobileTab("sheet");
    const focus = (row: Row, folded = false) => {
      if (!alive) return;
      if (folded) setLocated(row);
      setSelected(row.date);
      const d = parseDateKey(row.date);
      setMonth(new Date(d.year, d.monthIndex, 1));
    };
    const visible = data.records.find((row) => row.id === targetRecordId);
    if (visible) return focus(visible);
    api<{ found: boolean; record: Row | null }>("/api/life", { find: targetRecordId })
      .then((res) => { if (alive) res.found && res.record ? focus(res.record, true) : setLocatedError("这条生活记录已不存在"); })
      .catch((e) => { if (alive) setLocatedError(errorMessage(e)); });
    return () => { alive = false; };
  }, [targetRecordId, !!data]);

  const action = async (payload: Record<string, unknown>) =>
    Boolean(
      await run(async () => {
        await api("/api/life", payload);
        if (located && payload.id === located.id) {
          if (payload.delete) setLocated(null);
          else {
            try { setLocated((await api<{ found: boolean; record: Row | null }>("/api/life", { find: located.id })).record); }
            catch { setLocated(null); }
          }
        }
        await reload();
        return true;
      }),
    );

  const saveSince = async () => {
    await run(async () => {
      await api("/api/chat/together", { since: sinceDraft });
      onTogetherChange?.(await api<Together>("/api/chat/together"));
      setOverlay(null);
    });
  };

  const openForm = (row?: Row) =>
    setOverlay({
      kind: "form",
      draft: {
        editing: row || null,
        createId: newCreateId(),
        title: row?.title || "",
        content: row?.content || "",
        kind: row?.kind || "event",
        date: row?.date || selected,
        time: row?.time || "",
        repeat: row?.repeat || "none",
        remind: !!row?.remind,
        before: row?.remind_before || 0,
      },
    });

  async function saveForm(e: React.FormEvent, form: RecordDraft) {
    e.preventDefault();
    const { editing, createId, kind, title, content, date, time, repeat, remind, before } = form;
    const idField = editing ? { id: editing.id, expected_revision: editing.revision ?? 0 } : { create_id: createId };
    const payload =
      kind === "sticky"
        ? { ...idField, kind, content }
        : editing?.source === "long_task_update"
          ? { ...idField, title, content }
          : {
              ...idField,
              kind,
              title,
              content,
              date,
              time: kind === "event" ? time : "",
              repeat: kind === "note" ? repeat : "none",
              remind: kind === "event" && !!time && remind,
              remind_before: kind === "event" ? before : 0,
            };
    if (await action(payload)) setOverlay(null);
  }

  const todayKey = today();
  const openMood = (day: string) => {
    setSelected(day);
    if (day > todayKey) return;
    setMood(data?.moods[day]?.user?.emoji || "");
    setOverlay({kind: "mood"});
  };
  const isMobile = mode === "mobile";
  const records = data?.records || [];
  const dayChecks = data?.daily_checks?.days[selected] || {};
  useEffect(() => {
    const now = Date.now();
    const next = Math.min(...Object.values(data?.daily_checks?.days[selected] || {})
      .filter(check => check.followup === "snoozed")
      .map(check => Date.parse(check.snoozed_until || ""))
      .filter(at => at > now));
    if (Number.isFinite(next)) {
      const timer = window.setTimeout(() => setClock(next), next - now + 1);
      return () => window.clearTimeout(timer);
    }
  }, [data, selected, clock]);
  const matches = (row: Row) => owner === "all" || actorOf(row.created_by || row.owner, userName, peterName) === owner;
  const writer = (actor?: string) => {
    const role = actorOf(actor, userName, peterName);
    return role === "character" ? peterName : role === "user" ? userName : actor || "共同";
  };

  const rows = selectLifeRows(records, selected, todayKey, filter, dayChecks).filter(matches);
  if (located && filter === "all" && owner === "all" && selected === located.date && !rows.some((r) => r.id === located.id)) rows.unshift(located);

  const chatDailyCounts = together?.activity || {};
  const periodContains = (key: string) => (data?.periods || []).some((p) => key >= p.start && key <= (p.end || todayKey));
  const hasEventOnDate = (day: string) =>
    records.some((r) => r.kind !== "sticky" && matches(r) && (r.date === day || (r.kind === "note" && recurring(r) && due(r, day))));
  const filteredNotes = records.filter((r) => r.kind === "sticky" && (matches(r) || (owner === "character" && !!r.replies?.length)));
  const filteredPlans = records.filter((r) => r.kind === "plan" && matches(r));
  const filteredDeadlines = records.filter((r) => r.kind === "deadline" && matches(r));
  const todoDone = (row: Row) => isTodoDone(row, selected, todayKey, dayChecks[row.id]);
  const todoToggleable = (row: Row) => !busy && todoCanToggle(row, selected, todayKey);

  const daysTogether = together?.days ?? null;
  const milestone = getNextMilestone(daysTogether);
  const peak = getPeakChatDay(chatDailyCounts, todayKey);
  const favoriteQuotes = favoriteQuoteMessages
    .filter((m) => m.content && !m.media && (!m.kind || m.kind === "text"))
    .map((m) => ({ linkedMessageId: m.id, text: m.content, dateLabel: `${m.dateKey || ""} · ${m.timestamp}` }));
  const activeQuote = favoriteQuotes[quoteIdx % Math.max(1, favoriteQuotes.length)];

  const renderRow = (row: Row) => (
    <LifeRecordDetails
      key={row.id}
      row={row}
      selected={selected}
      dayChecks={dayChecks}
      data={data}
      filter={filter}
      peterName={peterName}
      busy={busy}
      writer={writer}
      editAllowed={editAllowed}
      open={openForm}
      action={action}
    />
  );

  const calendarNode = (
    <>
      {(loadError || locatedError || (!overlay && error)) && (
        <p role="alert" style={{ color: "var(--veil-danger)" }}>
          {loadError || locatedError || error}
          {loadError && <button onClick={() => void reload()}>重试</button>}
        </p>
      )}
      <LifeStampCalendar
        isMobile={isMobile}
        month={month}
        setMonth={setMonth}
        selectedDate={selected}
        setSelectedDate={setSelected}
        owner={owner}
        userName={userName}
        peterName={peterName}
        today={todayKey}
        moods={data?.moods || {}}
        chatDailyCounts={chatDailyCounts}
        periodContains={periodContains}
        hasEventOnDate={hasEventOnDate}
        openMoodStamper={openMood}
        onPeriod={() => setOverlay({ kind: "periodList" })}
      />
    </>
  );

  const sheetNode = (
    <LifeDailySheet
      isMobile={isMobile}
      selected={selected}
      todayKey={todayKey}
      owner={owner}
      userName={userName}
      peterName={peterName}
      dayMood={data?.moods[selected]}
      chatCount={chatDailyCounts[selected] || 0}
      onJumpToChatDate={onJumpToChatDate}
      onOpenMood={openMood}
      daySchedules={rows.filter((r) => r.kind === "event")}
      dayTodos={rows.filter((r) => r.kind === "note")}
      writer={writer}
      busy={busy}
      action={action}
      onOpenDetail={(row) => setOverlay({ kind: "detail", id: row.id })}
      filter={filter}
      toggleHistory={() => setFilter((v) => (v === "completed" ? "all" : "completed"))}
      todoDone={todoDone}
      todoToggleable={todoToggleable}
      data={data}
      onOpenMore={() => openForm()}
    />
  );

  const plansAndTickets = (
    <div className="space-y-3">
      {peak.count > 0 && (
        <TicketStub
          left={
            <div className="min-w-0">
              <div className="text-[11px] tracking-wide" style={{ color: "var(--veil-ink-faint)" }}>近七天聊得最多</div>
              <div className="mt-1 flex items-baseline gap-2.5">
                <span className="font-editorial text-[26px] leading-none font-semibold tabular-nums">{peak.monthStr} / {peak.dayStr}</span>
                <span className="font-mono-num text-[12px]" style={VEIL_MUTED}>{peak.count} 条</span>
              </div>
            </div>
          }
          right={
            <button
              type="button"
              onClick={() => { setSelected(peak.dateKey); onJumpToChatDate?.(peak.dateKey); }}
              className="inline-flex items-center gap-0.5 text-[12px] font-medium cursor-pointer transition-transform active:scale-95 whitespace-nowrap"
              style={{ color: "var(--veil-accent)" }}
            >
              <span>翻到那天</span>
              <ArrowUpRight className="w-3.5 h-3.5" />
            </button>
          }
        />
      )}
      {filteredDeadlines.map((dl) => (
        <TicketStub
          key={dl.id}
          left={
            <>
              <div className="w-10 h-10 rounded-[14px] flex items-center justify-center text-[19px] shrink-0" style={{ backgroundColor: "var(--veil-surface-muted)" }}>🎨</div>
              <div className="min-w-0">{renderRow(dl)}</div>
            </>
          }
          right={
            <>
              <span className="font-editorial text-[28px] font-semibold" style={{ color: "var(--veil-accent)" }}>{dayDifference(dl.date, todayKey)}</span>
              <span className="text-[11px]">天</span>
            </>
          }
        />
      ))}
      {filteredPlans.map((plan) => <div key={plan.id} className="rounded-[20px] p-4" style={lifeCard}>{renderRow(plan)}</div>)}
    </div>
  );

  const quoteAndNotes = (
    <>
      {activeQuote && (
        <div className="rounded-[20px] p-4.5 mb-4" style={lifeCard}>
          <div className="flex items-center justify-between gap-2 mb-2">
            <div className="flex items-center gap-1.5 text-[11.5px]" style={VEIL_MUTED}>
              <SparkFlameIcon className="w-3.5 h-3.5" active />
              <span className="font-medium" style={{ color: "var(--veil-ink-secondary)" }}>收藏的一句话</span>
              <span aria-hidden="true">·</span>
              <span className="font-mono-num">{activeQuote.dateLabel}</span>
            </div>
            <div className="flex items-center gap-2.5 shrink-0">
              <button type="button" onClick={() => onJumpToChatMessage?.(activeQuote.linkedMessageId)} disabled={!onJumpToChatMessage} className="text-[11.5px] font-medium cursor-pointer hover:opacity-80 whitespace-nowrap" style={{ color: "var(--veil-accent)" }}>
                看原话
              </button>
              {favoriteQuotes.length > 1 && (
                <button type="button" onClick={() => setQuoteIdx((prev) => (prev + 1) % favoriteQuotes.length)} className="inline-flex items-center gap-1 text-[11.5px] cursor-pointer hover:opacity-80 whitespace-nowrap" style={VEIL_MUTED}>
                  <RefreshCw className="w-3 h-3" /><span>换一句</span>
                </button>
              )}
            </div>
          </div>
          <p className="text-[13.5px] leading-relaxed line-clamp-3">{activeQuote.text}</p>
        </div>
      )}

      <div className={isMobile ? "space-y-3" : "grid grid-cols-2 gap-3"}>
        {addingSlip ? (
          <form
            onSubmit={async (e) => {
              e.preventDefault();
              if (!slipDraft.trim() || busy) return;
              if (await action({ kind: "sticky", content: slipDraft.trim(), create_id: newCreateId() })) {
                setSlipDraft("");
                setAddingSlip(false);
              }
            }}
            className={`w-full ${isMobile ? "" : "col-span-2"} rounded-[20px] p-3.5 flex flex-col justify-between gap-2.5`}
            style={{ backgroundColor: "var(--veil-surface-strong)", border: "1.5px solid var(--veil-accent)" }}
          >
            <textarea rows={2} autoFocus value={slipDraft} onChange={(e) => setSlipDraft(e.target.value)} placeholder="写一句钉在绒布板上的话…" className="w-full bg-transparent text-[13px] resize-none focus:outline-none" />
            <div className="flex items-center justify-end gap-2">
              <button type="button" onClick={() => { setAddingSlip(false); setSlipDraft(""); }} className="text-[12px] px-2.5 py-1 cursor-pointer" style={VEIL_MUTED}>取消</button>
              <button type="submit" className="px-3.5 py-1 rounded-full text-[12px] font-medium cursor-pointer" style={VEIL_ACCENT_STYLE}>钉上去</button>
            </div>
          </form>
        ) : (
          <button
            type="button"
            onClick={() => setAddingSlip(true)}
            className={`w-full ${isMobile ? "h-12" : "col-span-2 h-11"} rounded-[18px] px-4 flex items-center justify-center gap-1.5 cursor-pointer transition-colors hover:opacity-90`}
            style={{ border: "1.5px dashed var(--veil-border-strong)", backgroundColor: "var(--veil-surface)", color: "var(--veil-ink-muted)" }}
          >
            <Plus className="w-4 h-4 shrink-0" style={{ color: "var(--veil-accent)" }} />
            <span className="text-[12.5px] font-medium">钉一张新便签</span>
          </button>
        )}

        {filteredNotes.map((note) => (
          <div key={note.id} className="group relative rounded-[20px] px-4.5 pt-5 pb-4 flex flex-col justify-between" style={lifeCard}>
            <span className="absolute top-2.5 left-1/2 -translate-x-1/2 w-2 h-2 rounded-full" style={{ backgroundColor: "var(--veil-accent)", opacity: 0.55 }} aria-hidden="true" />
            <div>
              <div className="flex items-center justify-between gap-2 mb-1.5">
                <span className="text-[11px] font-mono-num" style={{ color: "var(--veil-ink-faint)" }}>
                  {note.date} · {writer(note.created_by || note.owner)}
                </span>
                <div className="flex items-center gap-1">
                  {editAllowed(note) && <button type="button" onClick={() => openForm(note)} className="text-[11px] cursor-pointer">编辑</button>}
                  <button
                    type="button"
                    onClick={() => { if (!note.read_only && window.confirm("删除这条便签？")) void action({ id: note.id, delete: true }); }}
                    className={`${isMobile ? "opacity-70 active:opacity-100 p-1.5" : "opacity-0 group-hover:opacity-100 focus:opacity-100 p-1"} rounded-full cursor-pointer transition-opacity`}
                    style={{ color: "var(--veil-ink-faint)" }}
                    disabled={note.read_only || busy}
                    aria-label="撕掉便签"
                  >
                    <Trash2 className="w-3 h-3" />
                  </button>
                </div>
              </div>
              <p className="text-[13.5px] leading-relaxed">{note.content}</p>
            </div>
            {note.replies?.map((reply, i) => (
              <div key={reply.id || i} className="mt-2.5 pt-2 text-[12px] leading-relaxed" style={{ borderTop: "1px dashed var(--veil-hairline)", color: "var(--veil-ink-secondary)" }}>
                <span className="font-mono-num text-[10.5px] block mb-0.5 opacity-70">{peterName} · {reply.at?.slice(11, 16)}</span>
                {reply.content}
              </div>
            ))}
          </div>
        ))}
      </div>
    </>
  );

  const overlaysNode = (
    <LifeRecordOverlays
      overlay={overlay}
      detailRow={overlay?.kind === "detail" ? records.find(row => row.id === overlay.id) ?? (located?.id === overlay.id ? located : undefined) : undefined}
      setOverlay={(next) => { setError(""); setOverlay(next); }}
      data={data}
      selected={selected}
      mood={mood}
      setMood={setMood}
      userName={userName}
      sinceDraft={sinceDraft}
      setSinceDraft={setSinceDraft}
      saveSince={saveSince}
      saveForm={saveForm}
      renderDetail={renderRow}
      busy={busy}
      error={error}
      action={action}
      todayKey={todayKey}
    />
  );

  const segStyle = (active: boolean) => ({
    backgroundColor: active ? "var(--veil-surface-strong)" : "transparent",
    color: active ? "var(--veil-ink)" : "var(--veil-ink-muted)",
    boxShadow: active ? "var(--veil-shadow-bubble)" : "none",
  });

  const autoRecord = (
    <button
      type="button"
      disabled={!data || busy}
      aria-pressed={!!data?.auto_record_enabled}
      onClick={() => void action({ auto_record: !data?.auto_record_enabled })}
      className="inline-flex items-center gap-1.5 px-2.5 h-8 rounded-full text-[12px] font-medium cursor-pointer transition-colors"
      style={{ color: data?.auto_record_enabled ? "var(--veil-accent-ink)" : "var(--veil-ink-secondary)", backgroundColor: data?.auto_record_enabled ? "var(--veil-accent)" : "var(--veil-surface-muted)" }}
    >
      <MessageSquareHeart className="w-3.5 h-3.5" />
      自动入历
    </button>
  );

  if (isMobile)
    return (
      <div className="flex-1 flex flex-col min-h-0 relative">
        <div
          className="shrink-0 px-3 pb-1.5 flex items-center justify-between gap-2"
          style={{
            paddingTop: "var(--phone-nav-top, env(safe-area-inset-top, 0px))",
            backgroundColor: "var(--veil-glass)",
            backdropFilter: "blur(20px) saturate(150%)",
            WebkitBackdropFilter: "blur(20px) saturate(150%)",
            borderBottom: "1px solid var(--veil-hairline)",
          }}
        >
          {onBackMobile && (
            <button type="button" onClick={onBackMobile} className="w-9 h-9 rounded-full inline-flex items-center justify-center cursor-pointer veil-press" style={{ color: "var(--veil-ink-secondary)" }} aria-label="返回主页">
              <ChevronLeft className="w-5 h-5" />
            </button>
          )}
          <span className="font-editorial text-[19px] font-semibold">生活记录</span>
          {autoRecord}
          <button
            type="button"
            onClick={() => setOwner((p) => (p === "all" ? "user" : p === "user" ? "character" : "all"))}
            className="h-8 max-w-[25%] truncate px-3 rounded-full text-[11.5px] font-medium cursor-pointer"
            style={{
              backgroundColor: owner === "all" ? "var(--veil-surface-muted)" : "var(--veil-accent-soft)",
              color: owner === "all" ? "var(--veil-ink-secondary)" : "var(--veil-accent)",
            }}
          >
            {owner === "all" ? "全部" : owner === "user" ? userName : peterName}
          </button>
        </div>

        <div
          className="flex-1 overflow-y-auto veil-scroll px-4 pt-3.5 space-y-4"
          style={{ paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 28px)" }}
        >
          <button
            type="button"
            onClick={() => setOverlay({ kind: "since" })}
            className="veil-card-strong w-full rounded-[22px] px-4 py-3 flex items-center justify-between gap-3 text-left cursor-pointer active:scale-[0.99] transition-transform"
            style={{ boxShadow: "var(--veil-shadow-bubble)" }}
          >
            <div className="flex items-baseline gap-1.5 min-w-0">
              <span className="text-[12.5px]" style={VEIL_MUTED}>在一起第</span>
              <span className="font-editorial text-[28px] leading-none font-semibold tabular-nums">{daysTogether ?? "—"}</span>
              <span className="text-[12.5px]" style={VEIL_MUTED}>天</span>
            </div>
            <div className="text-right shrink-0 text-[12px] font-medium" style={{ color: "var(--veil-accent)" }}>
              距{milestone.title} {daysTogether === null ? "—" : milestone.daysLeft} 天
            </div>
          </button>

          {calendarNode}

          <div className="grid grid-cols-3 p-1 rounded-[16px]" style={{ backgroundColor: "var(--veil-surface-muted)", border: "1px solid var(--veil-hairline)" }}>
            {([
              ["sheet", "当日撕页"],
              ["board", "计划与票根"],
              ["notes", "绒布便签"],
            ] as const).map(([id, label]) => (
              <button
                key={id}
                type="button"
                onClick={() => setMobileTab(id)}
                className="py-2 rounded-[12px] text-[12px] font-medium cursor-pointer transition-all"
                style={segStyle(mobileTab === id)}
              >
                {label}
              </button>
            ))}
          </div>

          <div className="pb-4">
            {mobileTab === "sheet" ? sheetNode : mobileTab === "board" ? plansAndTickets : quoteAndNotes}
          </div>
        </div>
        {overlaysNode}
      </div>
    );

  return (
    <div className="flex-1 flex flex-col min-h-0 overflow-hidden relative">
      <div className="flex-1 overflow-y-auto veil-scroll px-8 lg:px-12 pt-5 pb-14">
        <div className="max-w-[1160px] mx-auto">
          <header className="flex flex-wrap items-end justify-between gap-4 pb-6 mb-7">
            <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1.5">
              <h1 className="font-editorial text-[42px] leading-none font-semibold tracking-tight italic">{MONTH_EN[month.getMonth()]}</h1>
              <span className="hidden sm:inline-block w-px h-5 self-center" style={{ backgroundColor: "var(--veil-border-strong)" }} aria-hidden="true" />
              <div className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1 text-[13px]">
                <span>
                  在一起第 <span className="font-editorial text-[24px] leading-none font-semibold tabular-nums" style={{ color: "var(--veil-accent)" }}>{daysTogether ?? "—"}</span> 天
                </span>
                <span style={{ color: "var(--veil-ink-faint)" }} aria-hidden="true">·</span>
                <span style={VEIL_MUTED}>
                  距{milestone.title} <span className="font-mono-num font-medium" style={{ color: "var(--veil-ink-secondary)" }}>{daysTogether === null ? "—" : milestone.daysLeft}</span> 天
                </span>
                <span style={{ color: "var(--veil-ink-faint)" }} aria-hidden="true">·</span>
                <button type="button" onClick={() => setOverlay({ kind: "since" })} className="inline-flex items-center gap-1 text-[12px] underline decoration-dotted underline-offset-4 cursor-pointer hover:opacity-80" style={VEIL_MUTED}>
                  <CalendarHeart className="w-3.5 h-3.5" style={{ color: "var(--veil-accent)" }} />
                  <span>纪念日</span>
                </button>
              </div>
            </div>

            <div className="flex items-center gap-3">
              {autoRecord}
              <div className="inline-flex items-center p-1 rounded-full" style={lifeCard} role="tablist">
                {([
                  ["all", "全部"],
                  ["user", userName],
                  ["character", peterName],
                ] as const).map(([id, label]) => (
                  <button
                    key={id}
                    type="button"
                    role="tab"
                    aria-selected={owner === id}
                    onClick={() => setOwner(id)}
                    className="px-3.5 h-7 rounded-full text-[12px] font-medium cursor-pointer transition-all"
                    style={segStyle(owner === id)}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>
          </header>

          <div className="grid grid-cols-1 lg:grid-cols-[1.32fr_0.95fr] gap-9 lg:gap-10 items-stretch">
            <div className="min-w-0">{calendarNode}</div>
            <div className="min-w-0">{sheetNode}</div>
          </div>

          <div className="mt-12 pt-10" style={{ borderTop: "1px solid var(--veil-hairline)" }}>
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-9 lg:gap-10 items-start">
              <div className="min-w-0">
                <h2 className="text-[13.5px] font-medium mb-4" style={VEIL_MUTED}>计划与票根</h2>
                {plansAndTickets}
              </div>
              <div className="min-w-0">
                <h2 className="text-[13.5px] font-medium mb-4" style={VEIL_MUTED}>绒布板 · {filteredNotes.length}</h2>
                {quoteAndNotes}
              </div>
            </div>
          </div>
        </div>
      </div>
      {overlaysNode}
    </div>
  );
}
