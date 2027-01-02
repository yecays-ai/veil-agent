import { useMemo, useState } from "react";
import { Check, Sparkles } from "lucide-react";
import { api } from "../../src/liveChat";
import { followupLabel, selectLifeRows, today, todoCanToggle, todoDone, todoToggleBody, useLifeCalendar, type Row } from "../../src/components/lifeRecordsModel";

export function TodoWidget({ revision, epoch }: { revision?: number; epoch: number }) {
  const [todoBusy, setTodoBusy] = useState(false);
  const { data, day, clock, reload, loadError: todoError, setLoadError: setTodoError } =
    useLifeCalendar({ revision, epoch });
  const checks = data?.daily_checks?.days[day];
  const todos = useMemo(() => data
    ? selectLifeRows(data.records, day, day, "all", checks).filter(row => row.kind === "note")
    : [], [data, day, checks]);

  async function toggleTodo(row: Row) {
    setTodoBusy(true);
    try {
      if (day !== today()) { await reload("更新失败"); return; }
      await api("/api/life", todoToggleBody(row, day, todoDone(row, checks?.[row.id])));
      await reload("更新失败");
    } catch {
      setTodoError("更新失败");
    } finally {
      setTodoBusy(false);
    }
  }

  const doneCount = todos.filter((t) => todoDone(t, checks?.[t.id])).length;
  return (
    <div className="widget-card-inner widget-surface px-[13px] py-3 flex flex-col justify-between">
      <div className="flex justify-between items-center">
        <span className="text-[11px] font-semibold" style={{ color: "var(--veil-ink)" }}>今日清单</span>
        <span className="text-[10px] inline-flex items-center gap-[3px]" style={{ color: "var(--veil-ink-muted)" }}>
          {doneCount}/{todos.length}<Sparkles size={11} />
        </span>
      </div>
      <div className="flex flex-col gap-0.5">
        {todoError && <span role="status">{todoError}</span>}
        {!todos.length && !todoError && <span>今天没有待办</span>}
        {todos.slice(0, 3).map((item) => {
          const done = todoDone(item, checks?.[item.id]);
          const followup = followupLabel(checks?.[item.id], clock);
          return (
            <button
              key={item.id}
              type="button"
              className="wf-todo-row appearance-none border-0 bg-transparent py-1 px-0 w-full flex items-center gap-2 text-[11.5px] text-left cursor-pointer"
              aria-pressed={done}
              disabled={
                todoBusy || day !== today() || !todoCanToggle(item, day, day)
              }
              onPointerDown={(e) => e.stopPropagation()}
              onClick={(e) => { e.stopPropagation(); void toggleTodo(item); }}
            >
              <span
                className="w-[15px] h-[15px] rounded-full grid place-items-center shrink-0"
                style={{ background: done ? "var(--veil-ink)" : "transparent", border: "1.2px solid var(--veil-ink-muted)", color: "var(--veil-canvas-bg)" }}
              >
                {done && <Check size={9} strokeWidth={3} />}
              </span>
              <span className={done ? "line-through" : ""} style={{ color: done ? "var(--veil-ink-muted)" : "var(--veil-ink)" }}>
                {item.title}{followup && <small className="ml-1">· {followup}</small>}
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
}
