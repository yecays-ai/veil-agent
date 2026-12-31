import { useEffect, useRef, useState } from "react";
import { Check, Sparkles } from "lucide-react";
import { api } from "../../src/liveChat";
import { followupLabel, selectLifeRows, today, todoCanToggle, todoDone, todoToggleBody, type DayCheck, type Life, type Row } from "../../src/components/lifeRecordsModel";

export function TodoWidget({ revision }: { revision: number }) {
  const [list, setList] = useState<{ rows: Row[]; day: string; checks: Record<string, DayCheck> }>(() => ({ rows: [], day: today(), checks: {} }));
  const [clock, setClock] = useState(Date.now);
  const { rows: todos, day, checks } = list;
  const [todoBusy, setTodoBusy] = useState(false);
  const [todoError, setTodoError] = useState("");

  const latest = useRef(0);
  async function reloadTodos() {
    const version = ++latest.current;
    const life = await api<Life>("/api/life");
    if (latest.current !== version) return;
    const day = today();
    const checks = life.daily_checks?.days[day] || {};
    const rows = selectLifeRows(life.records, day, day, "all", checks);
    setList({ rows: rows.filter(row => row.kind === "note"), day, checks });
    setClock(Date.now());
    setTodoError("");
  }
  useEffect(() => {
    let day = today();
    const reload = () => void reloadTodos().catch(() => setTodoError("待办未同步"));
    const checkDay = () => {
      const next = today();
      if (day !== next) { day = next; reload(); }
      setClock(Date.now());
    };
    reload();
    const timer = window.setInterval(checkDay, 15000);
    document.addEventListener("visibilitychange", checkDay);
    return () => { window.clearInterval(timer); document.removeEventListener("visibilitychange", checkDay); };
  }, [revision]);

  async function toggleTodo(row: Row) {
    setTodoBusy(true);
    try {
      if (day !== today()) { await reloadTodos(); return; }
      await api("/api/life", todoToggleBody(row, day, todoDone(row, checks[row.id])));
      await reloadTodos();
    } catch {
      setTodoError("更新失败");
    } finally {
      setTodoBusy(false);
    }
  }

  const doneCount = todos.filter((t) => todoDone(t, checks[t.id])).length;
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
          const done = todoDone(item, checks[item.id]);
          const followup = followupLabel(checks[item.id], clock);
          return (
            <button
              key={item.id}
              type="button"
              className="wf-todo-row appearance-none border-0 bg-transparent py-1 px-0 w-full flex items-center gap-2 text-[11.5px] text-left cursor-pointer"
              aria-pressed={done}
              disabled={
                todoBusy || day !== today() || !todoCanToggle(item, day)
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
