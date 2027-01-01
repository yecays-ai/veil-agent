import { useState } from "react";
import { api } from "../liveChat";
import type { Row } from "./lifeRecordsModel";
import type { LifeView } from "./LifeRecordsView";
import { labels, recordTarget, recurring, dayDifference, editAllowed, stateLabels, input, followupLabel, todoDone, todoCanToggle, todoToggleBody } from "./lifeRecordsModel";

export function LifeRecordDetails({row, ticket, selected, dayChecks, data, peterName, busy, writer, openForm, action, todayKey}:
  LifeView["details"] & {row: Row; ticket?: boolean}) {
  const [detail, setDetail] = useState<{ row: Row; result?: Row | null }>();
  const task = row.source === "long_task_update";
  const current = (saved: Row) => saved.id === row.id && saved.revision === row.revision && saved.updated_at === row.updated_at;
  const archive = detail && current(detail.row) ? detail : undefined;
  const progress = archive?.result?.progress ?? row.progress;
  const history = archive?.result?.history ?? row.history;
  const historyCount = row.history_count ?? history?.length;
  const loadArchive = async (event: React.SyntheticEvent<HTMLDetailsElement>) => {
    if (!event.currentTarget.open || (archive && archive.result !== null) || (!task && history)) return;
    const request = { row };
    setDetail(request);
    const result = await api<{ record: Row | null }>("/api/life", { find: row.id })
      .then(data => data.record).catch(() => null);
    setDetail(active => active === request ? { row, result: result && current(result) ? result : null } : active);
  };
  const isRec = row.kind === "note" && recurring(row);
  const series = row.kind === "event" && row.occurrence_day && data?.records.find(r => r.id === row.id);
  const check = dayChecks[row.id];
  const done = todoDone(row, check);
  const toggleable = todoCanToggle(row, selected, todayKey);
  const followup = followupLabel(check);
  const weekly = row.repeat === "weekly";
  let selectedStatus = stateLabels[row.state] || row.state;
  if (isRec) {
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
        {editAllowed(row) && <button className="shrink-0 min-h-8 px-2 -mr-2 text-xs cursor-pointer" onClick={() => openForm(row)}>{series ? "编辑本次" : "编辑"}</button>}
        {series && <button className="min-h-8 text-xs cursor-pointer" onClick={() => openForm(series)}>编辑整组</button>}
      </div>
      <h3 className="mt-1 text-[13px] font-medium">{row.title}</h3>
      <p className="mt-1 text-xs text-ink-muted">
        {row.date}
        {row.time ? ` · ${row.time}` : ""}{!ticket && ` · ${selectedStatus}`}
        {recurring(row) ? ` · ${row.repeat === "daily" ? "每天" : "每周"}` : ""}
        {diff !== null ? ` · ${diff === 0 ? "今天截止" : diff > 0 ? `还剩 ${diff} 天` : `已过 ${-diff} 天`}` : ""}
        {row.state === "completed" && row.completed_at && (row.kind === "deadline" || row.kind === "plan") ? ` · 完成于 ${row.completed_at.slice(0, 10)}` : ""}
      </p>
      {!!metaNotes.length && <p className="mt-2 text-xs text-ink-muted">{metaNotes.join(" · ")}</p>}
      {row.content && <p className="mt-1 text-sm whitespace-pre-wrap text-ink-secondary">{row.content}</p>}

      {row.replies?.map(reply => (
        <div key={reply.id} className="mt-3 pt-2 border-t border-hairline">
          <span className="text-xs text-ink-muted">{peterName} · {reply.at?.slice(0, 16).replace("T", " ")}</span>
          <p className="text-sm whitespace-pre-wrap mt-1">{reply.content}</p>
        </div>
      ))}

      {
        row.kind !== "sticky" &&
        !row.archived && (!row.read_only || row.source === "long_task_update") &&
        !done && !["expired", "cancelled"].includes(row.state) &&
        (!recurring(row) || toggleable) &&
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
                <input name="evidence" className={input + " veil-card-strong text-ink"} placeholder="完成结果（选填）" />
                <button type="submit" disabled={busy}>确认</button>
              </form>
            </details>
          </div>
        ) : (
          <button className={row.kind === "deadline" ? "mt-3 px-3 py-2 rounded-full text-xs font-medium cursor-pointer bg-accent-soft text-accent" : "mt-3 text-xs cursor-pointer"} disabled={busy} onClick={() => void action(todoToggleBody(row, selected, false))}>
            标记完成
          </button>
        ))}

      {task && row.state === "completed" && (
        <button type="button" disabled={busy} onClick={() => void action({ ...recordTarget(row), state: "active" })}>重新打开任务</button>
      )}
      {isRec && selected < todayKey && done && (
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

      {!!historyCount && (
        <details key={row.revision} className="mt-3 text-xs" onToggle={loadArchive}>
          <summary>修改历史（{historyCount}）</summary>
          {!history && <p>{archive?.result === null ? "历史未能读取，重新展开可重试。" : "正在读取…"}</p>}
          {[...(history ?? [])].reverse().map((h, i) => (
            <p className="mt-2 whitespace-pre-wrap" key={i}>
              {[h.at?.slice(0, 16).replace("T", " "), writer(h.by), h.title, h.date, h.time, stateLabels[h.state], h.content].filter(Boolean).join(" · ")}
            </p>
          ))}
        </details>
      )}

      {!!progress?.length && (
        <details className="mt-3 text-xs" onToggle={task ? loadArchive : undefined}>
          <summary>计划进展（{task && !archive?.result?.progress ? "最近 " : ""}{progress.length}）</summary>
          {archive?.result === null && <p>更早进展未能读取，重新展开可重试。</p>}
          {progress.map((v, i) => <p key={i} className="mt-2 whitespace-pre-wrap">{v.time?.slice(0, 16).replace("T", " ")} {v.text}</p>)}
        </details>
      )}
    </article>
  );
}
