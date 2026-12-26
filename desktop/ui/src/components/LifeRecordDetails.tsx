import type { Row, Life } from "./lifeRecordsModel";
import { labels, recurring, dayDifference, today, stateLabels, surface, input, followupLabel, todoDone, todoCanToggle, todoToggleBody } from "./lifeRecordsModel";
import { VEIL_MUTED } from "./uiPrimitives";

export function LifeRecordDetails({
  row,
  selected,
  dayChecks,
  data,
  filter,
  peterName,
  busy,
  writer,
  editAllowed,
  open,
  action,
}: {
  row: Row;
  selected: string;
  dayChecks: NonNullable<Life["daily_checks"]>["days"][string];
  data: Life | null;
  filter: string;
  peterName: string;
  busy: boolean;
  writer: (actor?: string) => string;
  editAllowed: (row: Row) => boolean;
  open: (row?: Row) => void;
  action: (payload: Record<string, unknown>) => Promise<boolean>;
}) {
  const todayKey = today();
  const isRec = recurring(row);
  const check = dayChecks[row.id];
  const done = todoDone(row, selected, todayKey, check);
  const toggleable = todoCanToggle(row, selected, todayKey);
  const followup = followupLabel(check);
  const weekly = row.repeat === "weekly";
  let selectedStatus = stateLabels[row.state] || row.state;
  if (weekly) {
    if (selected > todayKey) selectedStatus = "还没到这一天";
    else if (done) selectedStatus = "已完成";
    else if (followup) selectedStatus = followup;
    else if (["active", "completed"].includes(row.state)) {
      const recorded = check || data?.daily_checks?.started && selected >= data.daily_checks.started;
      selectedStatus = selected === todayKey || recorded ? "未完成" : "没有记录";
    }
  }
  const diff = row.kind === "deadline" && row.state === "active" ? dayDifference(row.date, todayKey) : null;
  const metaNotes = [
    row.auto_recorded ? "自动记录" : "",
    row.remind ? (row.remind_before ? `提前 ${row.remind_before} 分钟提醒` : "准时提醒") : "",
    row.reminder_missed ? `错过提醒：${row.reminder_missed}` : "",
    row.mood,
  ].filter(Boolean);

  return (
    <article className="min-w-0 text-[13px]">
      <div className="flex justify-between gap-3">
        <span className="text-xs" style={{ color: "var(--veil-accent)" }}>
          {labels[row.kind]} · {writer(row.created_by || row.owner)}
        </span>
        {editAllowed(row) && <button className="text-xs cursor-pointer" onClick={() => open(row)}>编辑</button>}
      </div>
      <h3 className="mt-1 text-[13px] font-medium">{row.title}</h3>
      <p className="mt-1 text-xs" style={VEIL_MUTED}>
        {row.date}
        {row.time ? ` · ${row.time}` : ""} · {selectedStatus}
        {isRec ? ` · ${row.repeat === "daily" ? "每天" : "每周"}` : ""}
        {diff !== null ? ` · ${diff === 0 ? "今天截止" : diff > 0 ? `还剩 ${diff} 天` : `已过 ${-diff} 天`}` : ""}
      </p>
      {!!metaNotes.length && <p className="mt-2 text-xs" style={VEIL_MUTED}>{metaNotes.join(" · ")}</p>}
      {row.content && <p className="mt-1 text-sm whitespace-pre-wrap" style={{ color: "var(--veil-ink-secondary)" }}>{row.content}</p>}

      {row.replies?.map((reply, i) => (
        <div key={reply.id || i} className="mt-3 pt-2" style={{ borderTop: "1px solid var(--veil-hairline)" }}>
          <span className="text-xs" style={VEIL_MUTED}>{peterName} · {reply.at?.slice(0, 16).replace("T", " ")}</span>
          <p className="text-sm whitespace-pre-wrap mt-1">{reply.content}</p>
        </div>
      ))}

      {isRec && selected !== todayKey && filter === "all" && !weekly ? (
        <p className="mt-3 text-xs" style={VEIL_MUTED}>
          {selected > todayKey
            ? "还没到这一天"
            : dayChecks[row.id]?.state === "completed"
              ? `已完成 · ${dayChecks[row.id].at?.slice(11, 16) || ""}`
              : dayChecks[row.id] || (data?.daily_checks?.started && selected >= data.daily_checks.started) ? "未完成" : "没有记录"}
        </p>
      ) : (
        row.kind !== "sticky" &&
        (!row.read_only || row.source === "long_task_update") &&
        !(weekly ? done : row.state === "completed") && !["expired", "cancelled"].includes(row.state) &&
        (!isRec || toggleable) &&
        (row.source === "long_task_update" ? (
          <details className="mt-3 text-xs">
            <summary>标记完成</summary>
            <form
              className="mt-2 flex items-center gap-2"
              onSubmit={(e) => {
                e.preventDefault();
                const progress = new FormData(e.currentTarget).get("evidence");
                if (typeof progress === "string" && progress.trim())
                  void action({ id: row.id, state: "completed", progress_update: progress });
              }}
            >
              <input name="evidence" required className={input} style={surface} placeholder="完成结果或证据" />
              <button type="submit" disabled={busy}>确认</button>
            </form>
          </details>
        ) : (
          <button className="mt-3 text-xs cursor-pointer" disabled={busy} onClick={() => void action(todoToggleBody(row, selected, false))}>
            标记完成
          </button>
        ))
      )}

      {weekly && selected < todayKey && done && (
        <p className="mt-3 text-xs" style={VEIL_MUTED}>已完成 · {check?.at?.slice(11, 16) || ""}</p>
      )}
      {row.kind === "note" && done && toggleable && (
        <button type="button" className="mt-3 text-xs cursor-pointer" disabled={busy} onClick={() => void action(todoToggleBody(row, selected, true))}>
          撤回完成
        </button>
      )}
      {weekly && toggleable && followup && ["cancelled", "snoozed"].includes(check?.followup || "") && (
        <button type="button" className="mt-3 ml-3 text-xs cursor-pointer" disabled={busy} onClick={() => void action(todoToggleBody(row, selected, true))}>
          恢复待办
        </button>
      )}

      {!!row.history?.length && (
        <details className="mt-3 text-xs">
          <summary>修改历史（{row.history.length}）</summary>
          {[...row.history].reverse().map((h, i) => (
            <p className="mt-2 whitespace-pre-wrap" key={i}>
              {[h.at?.slice(0, 16).replace("T", " "), writer(h.by), h.title, h.date, h.time, stateLabels[h.state], h.content].filter(Boolean).join(" · ")}
            </p>
          ))}
        </details>
      )}

      {!!row.progress?.length && (
        <details className="mt-3 text-xs">
          <summary>计划进展（{row.progress.length}）</summary>
          {row.progress.map((v, i) => <p key={i} className="mt-2 whitespace-pre-wrap">{v.time?.slice(0, 16).replace("T", " ")} {v.text}</p>)}
        </details>
      )}
    </article>
  );
}
