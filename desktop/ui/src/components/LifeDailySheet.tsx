import React, { useState } from "react";
import { ArrowUp, Check, Plus, Repeat, Trash2 } from "lucide-react";
import { formatChineseDate, getWeekdayLabel, MONTH_CN, parseDateKey } from "./CalendarMonth";
import { editAllowed, followupLabel, newCreateId, recordTarget, recurring, todoToggleBody, type Kind, type Life, type OwnerFilter, type Row } from "./lifeRecordsModel";
import { VEIL_ACCENT_STYLE, VEIL_MUTED } from "./uiPrimitives";

const CHIPS: readonly (readonly [Kind, string])[] = [
  ["note", "待办"],
  ["event", "日程"],
  ["plan", "计划"],
  ["deadline", "倒数"],
  ["sticky", "便签"],
];

export function LifeDailySheet({
  isMobile,
  selected,
  todayKey,
  owner,
  userName,
  peterName,
  dayMood,
  chatCount,
  onJumpToChatDate,
  onOpenMood,
  daySchedules,
  dayTodos,
  writer,
  busy,
  action,
  onOpenDetail,
  filter,
  toggleHistory,
  todoDone,
  todoToggleable,
  data,
  onOpenMore,
}: {
  isMobile: boolean;
  selected: string;
  todayKey: string;
  owner: OwnerFilter;
  userName: string;
  peterName: string;
  dayMood?: Record<string, { emoji: string; at: string }>;
  chatCount: number;
  onJumpToChatDate?: (day: string) => void;
  onOpenMood: (day: string) => void;
  daySchedules: Row[];
  dayTodos: Row[];
  writer: (actor?: string) => string;
  busy: boolean;
  action: (body: Record<string, unknown>) => Promise<boolean>;
  onOpenDetail: (row: Row) => void;
  filter: string;
  toggleHistory: () => void;
  todoDone: (row: Row) => boolean;
  todoToggleable: (row: Row) => boolean;
  data: Life | null;
  onOpenMore: () => void;
}) {
  const [captureKind, setCaptureKind] = useState<Kind>("note");
  const [captureText, setCaptureText] = useState("");
  const [captureTime, setCaptureTime] = useState("");
  const [captureDaily, setCaptureDaily] = useState(false);
  const [captureDeadlineDate, setCaptureDeadlineDate] = useState(todayKey);

  const parsed = parseDateKey(selected);
  const userMood = owner === "all" || owner === "user" ? dayMood?.user : undefined;
  const charMood = owner === "all" || owner === "character" ? dayMood?.character : undefined;

  async function submitCapture(e: React.FormEvent) {
    e.preventDefault();
    if (!captureText.trim() || busy) return;
    const text = captureText.trim();
    const payload =
      captureKind === "sticky"
        ? { kind: "sticky", content: text }
        : {
            kind: captureKind,
            title: text,
            content: "",
            date: captureKind === "deadline" ? captureDeadlineDate : selected,
            time: captureKind === "event" ? captureTime : "",
            repeat: captureKind === "note" && captureDaily ? "daily" : "none",
          };
    if (await action({ ...payload, create_id: newCreateId() })) setCaptureText("");
  }

  const placeholder = {
    note: `记一条${captureDaily ? "每日" : "今日"}待办…`,
    event: `记一条 ${formatChineseDate(selected)} 日程…`,
    plan: "开启一个新的长期打卡计划…",
    deadline: "添加一张截止日倒数票根…",
    sticky: "钉一句悄悄话到绒布板…",
  }[captureKind];
  const trashClass = `${isMobile ? "opacity-70 active:opacity-100 p-1.5" : "opacity-0 group-hover:opacity-100 focus:opacity-100 p-1"} disabled:invisible rounded-full cursor-pointer shrink-0 transition-opacity`;
  const strongBg = { backgroundColor: "var(--veil-surface-strong)" };
  const miniInputClass = "h-6 px-2 rounded-lg text-[11.5px] font-mono-num focus:outline-none";

  return (
    <div
      className={`veil-card-strong flex flex-col ${isMobile ? "rounded-[24px] p-4" : "rounded-[28px] p-5 h-full justify-between"}`}
      style={{ boxShadow: "var(--veil-shadow-float)" }}
    >
      <div className="flex items-center justify-between gap-3 pb-4" style={{ borderBottom: "1px dashed var(--veil-border-strong)" }}>
        <div className="flex items-end gap-3">
          <span className="font-editorial text-[52px] leading-[0.86] font-semibold tabular-nums">{String(parsed.day).padStart(2, "0")}</span>
          <div className="pb-0.5">
            <div className="text-[13px] font-medium">{MONTH_CN[parsed.monthIndex]} · {getWeekdayLabel(selected)}</div>
            <div className="text-[11.5px] mt-0.5 flex items-center gap-1.5" style={VEIL_MUTED}>
              {chatCount > 0 ? (
                <>
                  <span className="font-mono-num">聊了 {chatCount} 条</span>
                  {onJumpToChatDate && (
                    <>
                      <span aria-hidden="true">·</span>
                      <button
                        type="button"
                        onClick={() => onJumpToChatDate(selected)}
                        className="underline decoration-dotted underline-offset-4 cursor-pointer hover:opacity-80"
                        style={{ color: "var(--veil-accent)" }}
                      >
                        看当天聊天
                      </button>
                    </>
                  )}
                </>
              ) : (
                <span>安静未留消息</span>
              )}
            </div>
          </div>
        </div>

        <div className="flex items-center gap-2 shrink-0">
          {[
            { mood: userMood, name: userName, interactive: selected <= todayKey, title: selected <= todayKey ? "贴我的心情贴纸" : "还没到这一天", empty: selected <= todayKey ? <Plus className="w-4 h-4" /> : "—" },
            { mood: charMood, name: peterName, interactive: false, title: peterName, empty: "—" },
          ].map(({ mood, name, interactive, title, empty }) => (
            <button
              key={name}
              type="button"
              disabled={!interactive}
              onClick={interactive ? () => onOpenMood(selected) : undefined}
              className="flex flex-col items-center gap-1 cursor-pointer group"
              title={title}
            >
              <span
                className="w-11 h-11 rounded-full flex items-center justify-center text-[20px] transition-transform group-hover:scale-108 active:scale-95"
                style={{
                  backgroundColor: mood ? "var(--veil-accent-soft)" : "var(--veil-surface-muted)",
                  border: mood ? "1.5px solid var(--veil-accent)" : "1.5px dashed var(--veil-border-strong)",
                  color: "var(--veil-ink-muted)",
                }}
              >
                {mood ? mood.emoji : empty}
              </span>
              <span className="text-[10.5px]" style={VEIL_MUTED}>{name}</span>
            </button>
          ))}
        </div>
      </div>

      <div className="py-4 space-y-5 flex-1">
        <div>
          <div className="flex items-center justify-between mb-2">
            <span className="text-[12px] font-semibold" style={VEIL_MUTED}>当日安排</span>
            <span className="font-mono-num text-[11px]" style={{ color: "var(--veil-ink-faint)" }}>{daySchedules.length} 项</span>
          </div>
          {daySchedules.length === 0 ? (
            <p className="text-[12.5px]" style={{ color: "var(--veil-ink-faint)" }}>无日程</p>
          ) : (
            <div className="relative pl-4 space-y-3">
              <span className="absolute left-[5px] top-2 bottom-2 w-px" style={{ backgroundColor: "var(--veil-hairline)" }} aria-hidden="true" />
              {daySchedules.map((sch) => (
                <div key={sch.id} className="group relative flex items-start justify-between gap-2">
                  <span className="absolute -left-[14px] top-1.5 w-2 h-2 rounded-full" style={{ backgroundColor: "var(--veil-accent)" }} aria-hidden="true" />
                  <button type="button" className="min-w-0 text-left cursor-pointer" onClick={() => onOpenDetail(sch)}>
                    <div className="flex items-baseline gap-2">
                      <span className="font-mono-num text-[11.5px] font-medium shrink-0" style={{ color: "var(--veil-accent)" }}>{sch.time || "全天"}</span>
                      <span className="text-[13px] leading-snug">{sch.title}</span>
                    </div>
                    <div className="text-[11px] mt-0.5" style={{ color: "var(--veil-ink-faint)" }}>
                      {writer(sch.created_by || sch.owner)}{sch.auto_recorded ? " · 聊天约定" : ""}
                    </div>
                  </button>
                  <button
                    type="button"
                    disabled={!editAllowed(sch) || busy}
                    onClick={() => { if (window.confirm("删除这条日程？")) void action({ ...recordTarget(sch), delete: true }); }}
                    className={trashClass}
                    style={{ color: "var(--veil-ink-faint)" }}
                    aria-label="删除日程"
                  >
                    <Trash2 className="w-3.5 h-3.5" />
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="pt-4" style={{ borderTop: "1px solid var(--veil-hairline)" }}>
          <div className="flex items-center justify-between mb-2">
            <span className="text-[12px] font-semibold" style={VEIL_MUTED}>待办与日常</span>
            <span className="font-mono-num text-[11px]" style={{ color: "var(--veil-ink-faint)" }}>
              <button type="button" onClick={toggleHistory} className="mr-2 cursor-pointer" style={{ color: "var(--veil-accent)" }}>
                {filter === "completed" ? "当日" : "历史"}
              </button>
              {dayTodos.filter(todoDone).length}/{dayTodos.length} 已完成
            </span>
          </div>
          <div className="space-y-1">
            {dayTodos.map((todo) => {
              const done = todoDone(todo);
              const followup = followupLabel(data?.daily_checks?.days[selected]?.[todo.id]);
              return (
                <div key={todo.id} className="group flex items-center justify-between gap-2 py-1.5 px-1.5 -mx-1.5 rounded-[12px] hover:bg-black/[0.02]">
                  <button
                    type="button"
                    onClick={() => void action(todoToggleBody(todo, selected, done))}
                    disabled={!todoToggleable(todo)}
                    aria-label={done ? "撤回完成" : "标记完成"}
                    aria-pressed={done}
                    className="flex items-center shrink-0 text-left cursor-pointer disabled:cursor-default"
                  >
                    <span
                      className="w-[18px] h-[18px] rounded-full flex items-center justify-center shrink-0 transition-all"
                      style={{
                        backgroundColor: done ? "var(--veil-accent)" : "transparent",
                        border: done ? "1.5px solid var(--veil-accent)" : "1.5px solid var(--veil-border-strong)",
                        color: "var(--veil-accent-ink)",
                      }}
                    >
                      {done && <Check className="w-2.5 h-2.5 stroke-[2.8]" />}
                    </span>
                  </button>
                  <button type="button" onClick={() => onOpenDetail(todo)} className="flex-1 min-w-0 text-left cursor-pointer">
                    <span className={`text-[13px] truncate ${done ? "line-through opacity-50" : ""}`}>{todo.title}</span>
                    {followup && <span className="ml-2 text-[11px]" style={VEIL_MUTED}>{followup}</span>}
                  </button>
                  <div className="flex items-center gap-1.5 shrink-0">
                    {recurring(todo) && <Repeat className="w-3 h-3 opacity-50" style={{ color: "var(--veil-ink-faint)" }} />}
                    <button
                      type="button"
                      disabled={!editAllowed(todo) || busy}
                      onClick={() => { if (window.confirm("删除这条待办？")) void action({ ...recordTarget(todo), delete: true }); }}
                      className={trashClass}
                      style={{ color: "var(--veil-ink-faint)" }}
                      aria-label="删除待办"
                    >
                      <Trash2 className="w-3 h-3" />
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
          {!!data?.folded && <p className="text-xs" style={VEIL_MUTED}>另有 {data.folded} 条已完成便签已折叠</p>}
        </div>

        <button type="button" onClick={onOpenMore} className="text-[11.5px] cursor-pointer" style={{ color: "var(--veil-accent)" }}>
          更多记录选项
        </button>
      </div>

      <form onSubmit={submitCapture} className="rounded-[20px] p-2.5 space-y-2" style={{ backgroundColor: "var(--veil-surface-muted)", border: "1px solid var(--veil-hairline)" }}>
        <div className="flex items-center gap-1 overflow-x-auto veil-no-scrollbar">
          {CHIPS.map(([id, label]) => {
            const active = captureKind === id;
            return (
              <button
                key={id}
                type="button"
                onClick={() => setCaptureKind(id)}
                className="px-2.5 h-6 rounded-full text-[11px] font-medium cursor-pointer transition-colors whitespace-nowrap shrink-0"
                style={{
                  backgroundColor: active ? "var(--veil-surface-strong)" : "transparent",
                  color: active ? "var(--veil-ink)" : "var(--veil-ink-muted)",
                  boxShadow: active ? "var(--veil-shadow-bubble)" : "none",
                }}
              >
                {label}
              </button>
            );
          })}
        </div>

        {captureKind === "event" && (
          <div className="flex items-center gap-2 px-1">
            <span className="text-[11px]" style={VEIL_MUTED}>时间</span>
            <input type="time" value={captureTime} onChange={(e) => setCaptureTime(e.target.value)} className={miniInputClass} style={strongBg} />
          </div>
        )}
        {captureKind === "note" && (
          <div className="flex items-center gap-2 px-1">
            <button type="button" onClick={() => setCaptureDaily((v) => !v)} className="inline-flex items-center gap-1 text-[11px] cursor-pointer" style={{ color: captureDaily ? "var(--veil-accent)" : "var(--veil-ink-muted)" }}>
              <Repeat className="w-3 h-3" />
              <span>{captureDaily ? "每日重复" : "仅当日"}</span>
            </button>
          </div>
        )}
        {captureKind === "deadline" && (
          <div className="flex items-center gap-1.5 px-1">
            <input type="date" value={captureDeadlineDate} onChange={(e) => setCaptureDeadlineDate(e.target.value)} className={miniInputClass} style={strongBg} />
          </div>
        )}

        <div className="flex items-center gap-2">
          <input
            type="text"
            value={captureText}
            onChange={(e) => setCaptureText(e.target.value)}
            placeholder={placeholder}
            className="flex-1 h-9 px-3 rounded-[14px] text-[13px] focus:outline-none min-w-0"
            style={strongBg}
          />
          <button
            type="submit"
            disabled={busy || !data || !captureText.trim()}
            className="w-9 h-9 rounded-full flex items-center justify-center shrink-0 cursor-pointer transition-transform active:scale-90 disabled:opacity-40"
            style={VEIL_ACCENT_STYLE}
            aria-label="添加记录"
          >
            <ArrowUp className="w-4 h-4" />
          </button>
        </div>
      </form>
    </div>
  );
}
