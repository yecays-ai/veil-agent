import { useEffect, useState } from "react";
import { Check, Sparkles } from "lucide-react";
import { api } from "../../src/liveChat";
import { due, recurring, selectLifeRows, today, type Life, type Row } from "../../src/components/lifeRecordsModel";

export function TodoWidget({ revision }: { revision: number }) {
  const [todos, setTodos] = useState<Row[]>([]);
  const [todoBusy, setTodoBusy] = useState(false);
  const [todoError, setTodoError] = useState("");

  async function reloadTodos() {
    const life = await api<Life>("/api/life");
    const day = today();
    const rows = selectLifeRows(life.records, day, day, "all", life.daily_checks?.days[day] || {});
    setTodos(rows.filter(row => row.kind === "note"));
    setTodoError("");
  }
  useEffect(() => {
    let day = today();
    const reload = () => void reloadTodos().catch(() => setTodoError("待办未同步"));
    const checkDay = () => {
      const next = today();
      if (day !== next) { day = next; reload(); }
    };
    reload();
    const timer = window.setInterval(checkDay, 15000);
    document.addEventListener("visibilitychange", checkDay);
    return () => { window.clearInterval(timer); document.removeEventListener("visibilitychange", checkDay); };
  }, [revision]);

  async function toggleTodo(row: Row) {
    setTodoBusy(true);
    try {
      await api("/api/life", { id: row.id, state: row.state === "completed" ? "active" : "completed" });
      await reloadTodos();
    } catch {
      setTodoError("更新失败");
    } finally {
      setTodoBusy(false);
    }
  }

  const doneCount = todos.filter((t) => t.state === "completed").length;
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
          const done = item.state === "completed";
          return (
            <button
              key={item.id}
              type="button"
              className="wf-todo-row"
              aria-pressed={done}
              disabled={
                todoBusy || item.read_only || ["expired", "cancelled"].includes(item.state) ||
                (recurring(item) && !due(item, today()))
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
                {item.title}
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
}
