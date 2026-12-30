import { useState } from "react";
import { api } from "../liveChat";
import type { Row } from "./lifeRecordsModel";
import type { LifeView } from "./LifeRecordsView";
import { labels, recurring, dayDifference, editAllowed, stateLabels, input, followupLabel, todoDone, todoCanToggle, todoToggleBody } from "./lifeRecordsModel";

export function LifeRecordDetails({row, ticket, selected, dayChecks, data, filter, peterName, busy, writer, openForm, action, todayKey}:
  LifeView["details"] & {row: Row; ticket?: boolean}) {
  const [detail, setDetail] = useState<{ id: string; updated_at?: string; progress?: Row["progress"] | null }>();
  const task = row.source === "long_task_update";
  const archive = task && detail?.id === row.id && detail.updated_at === row.updated_at ? detail : undefined;
  const progress = archive?.progress ?? row.progress;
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
  const diff = !ticket && row.kind === "deadline" && row.state === "active" ? dayDifference(row.date, todayKey) : null;
  const metaNotes = [
    row.auto_recorded ? "自动记录" : "",
    row.remind ? (row.remind_before ? `提前 ${row.remind_before} 分钟提醒` : "准时提醒") : "",
    row.reminder_missed ? `错过提醒：${row.reminder_missed}` : "",
    row.mood,
  ].filter(Boolean);

  return (
    <article className="min-w-0 flex-1 wrap-anywhere text-[13px]">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs text-accent">
          {labels[row.kind]} · {writer(row.created_by || row.owner)}
        </span>
        {editAllowed(row) && <button className="shrink-0 min-h-8 px-2 -mr-2 text-xs cursor-pointer" onClick={() => openForm(row)}>编辑</button>}
      </div>
      <h3 className="mt-1 text-[13px] font-medium">{row.title}</h3>
      <p className="mt-1 text-xs text-ink-muted">
        {row.date}
        {row.time ? ` · ${row.time}` : ""}{!ticket && ` · ${selectedStatus}`}
        {isRec ? ` · ${row.repeat === "daily" ? "每天" : "每周"}` : ""}
        {diff !== null ? ` · ${diff === 0 ? "今天截止" : diff > 0 ? `还剩 ${diff} 天` : `已过 ${-diff} 天`}` : ""}
        {row.state === "completed" && row.completed_at && (row.kind === "deadline" || row.kind === "plan") ? ` · 完成于 ${row.completed_at.slice(0, 10)}` : ""}
      </p>
      {!!metaNotes.length && <p className="mt-2 text-xs text-ink-muted">{metaNotes.join(" · ")}</p>}
      {row.content && <p className="mt-1 text-sm whitespace-pre-wrap text-ink-secondary">{row.content}</p>}

      {row.replies?.map((reply, i) => (
        <div key={reply.id || i} className="mt-3 pt-2 border-t border-hairline">
          <span className="text-xs text-ink-muted">{peterName} · {reply.at?.slice(0, 16).replace("T", " ")}</span>
          <p className="text-sm whitespace-pre-wrap mt-1">{reply.content}</p>
        </div>
      ))}

      {isRec && selected !== todayKey && filter === "all" && !weekly ? (
        <p className="mt-3 text-xs text-ink-muted">
          {selected > todayKey
            ? "还没到这一天"
            : dayChecks[row.id]?.state === "completed"
              ? `已完成 · ${dayChecks[row.id].at?.slice(11, 16) || ""}`
              : dayChecks[row.id] || (data?.daily_checks?.started && selected >= data.daily_checks.started) ? "未完成" : "没有记录"}
        </p>
      ) : (
        row.kind !== "sticky" &&
        !row.archived && (!row.read_only || row.source === "long_task_update") &&
        !(weekly ? done : row.state === "completed") && !["expired", "cancelled"].includes(row.state) &&
        (!isRec || toggleable) &&
        (row.source === "long_task_update" ? (
          <div className="mt-3 flex items-start gap-4 text-xs">
            {(row.state === "active" || row.state === "paused") && (
              <button type="button" className="cursor-pointer" disabled={busy}
                onClick={() => void action({ id: row.id, state: row.state === "paused" ? "active" : "paused", expected_revision: row.revision })}>
                {row.state === "paused" ? "恢复任务" : "暂停任务"}
              </button>
            )}
            <details className="min-w-0 flex-1">
              <summary>标记完成</summary>
              <form
                className="mt-2 flex items-center gap-2"
                onSubmit={(e) => {
                  e.preventDefault();
                  const progress = String(new FormData(e.currentTarget).get("evidence") ?? "").trim();
                  void action({ id: row.id, state: "completed", expected_revision: row.revision, progress_update: progress || undefined });
                }}
              >
                <input name="evidence" maxLength={500} className={input + " veil-card-strong text-ink"} placeholder="完成结果（选填）" />
                <button type="submit" disabled={busy}>确认</button>
              </form>
            </details>
          </div>
        ) : (
          <button className={row.kind === "deadline" ? "mt-3 px-3 py-2 rounded-full text-xs font-medium cursor-pointer bg-accent-soft text-accent" : "mt-3 text-xs cursor-pointer"} disabled={busy} onClick={() => void action(todoToggleBody(row, selected, false))}>
            标记完成
          </button>
        ))
      )}

      {weekly && selected < todayKey && done && (
        <p className="mt-3 text-xs text-ink-muted">已完成 · {check?.at?.slice(11, 16) || ""}</p>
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

      {!!progress?.length && (
        <details className="mt-3 text-xs" onToggle={async e => {
          if (!task || !e.currentTarget.open || (archive && archive.progress !== null)) return;
          const request = { id: row.id, updated_at: row.updated_at };
          setDetail(request);
          const record = await api<{ record: Row | null }>("/api/life", { find: row.id })
            .then(data => data.record).catch(() => null);
          const steps = record?.id === row.id && record.updated_at === row.updated_at ? record.progress : null;
          setDetail(current => current === request ? { ...request, progress: steps ?? null } : current);
        }}>
          <summary>计划进展（{task && !archive?.progress ? "最近 " : ""}{progress.length}）</summary>
          {archive?.progress === null && <p>更早进展未能读取，重新展开可重试。</p>}
          {progress.map((v, i) => <p key={i} className="mt-2 whitespace-pre-wrap">{v.time?.slice(0, 16).replace("T", " ")} {v.text}</p>)}
        </details>
      )}
    </article>
  );
}
