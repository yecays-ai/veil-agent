import { useEffect, useRef, useState } from "react";
import { api } from "../liveChat";
import { errorMessage } from "./uiPrimitives";
import type { ChatMessage, LifeTarget } from "../types/veil";
import { dayDifference, today } from "./CalendarMonth";

export { dayDifference, today };

export function useLifeCalendar({ revision, epoch, scope = "" }: Pick<Props, "revision" | "epoch"> & { scope?: string }) {
  const widget = !scope;
  const [clock, setClock] = useState(Date.now);
  const [data, setData] = useState<Life | null>(null);
  const [day, setDay] = useState(today);
  const [loadError, setLoadError] = useState("");
  const view = useRef({ epoch, scope });
  const latest = useRef(0);

  async function reload(failure?: string) {
    const version = ++latest.current;
    const query = view.current.scope;
    const requestedDay = today();
    try {
      const incoming = await api<Life>(query ? `/api/life?${query}` : "/api/life");
      if (version !== latest.current) return;
      setData(incoming);
      setDay(requestedDay);
      if (widget) setClock(Date.now());
      setLoadError("");
    } catch (e) {
      if (version === latest.current) setLoadError(failure ?? (query ? errorMessage(e) : "待办未同步"));
    }
  }

  useEffect(() => {
    const switched = view.current.epoch !== epoch || view.current.scope !== scope;
    view.current = { epoch, scope };
    // Home revisions are local refresh signals, not server life_revision values.
    if (widget || switched || !data || data.life_revision !== revision) void reload();
  }, [revision, epoch, scope]);

  useEffect(() => {
    let previous = today();
    const checkDay = () => {
      const next = today();
      if (next !== previous) { previous = next; void reload(); }
      if (widget) setClock(Date.now());
    };
    const timer = window.setInterval(checkDay, 15000);
    document.addEventListener("visibilitychange", checkDay);
    return () => {
      ++latest.current;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", checkDay);
    };
  }, [widget]);
  return { data, day, clock, reload, loadError, setLoadError };
}

export type Kind = "event" | "note" | "plan" | "deadline" | "sticky";
export type OwnerFilter = "all" | "user" | "character";
export type Row = {
  id: string;
  revision: number;
  kind: Kind;
  title: string;
  content: string;
  date: string;
  time?: string;
  state: string;
  repeat?: string;
  occurrence_day?: string | null;
  exceptions?: Record<string, Partial<Row>>;
  interval_days?: number;
  created_by?: string;
  owner?: string;
  read_only?: boolean;
  archived?: boolean;
  remind?: boolean;
  remind_before?: number;
  replies?: { id: string; at: string; content: string }[];
  source?: string;
  created_at?: string;
  updated_at?: string;
  completed_at?: string;
  mood?: string;
  reminder_missed?: string;
  history_count?: number;
  history?: { at: string; by: string; title: string; content?: string; date?: string; time?: string; state: string }[];
  progress?: { time: string; text: string }[];
};
export type RecordDraft = {
  editing: Row | null;
  title: string;
  content: string;
  kind: Kind;
  date: string;
  time: string;
  repeat: string;
  remind: boolean;
  before: number;
};
export type PeriodDraft = { previous: string | null; expected_end?: string | null; start: string; end: string };
export type DayCheck = { state: string; at?: string; by?: string; followup?: string; snoozed_until?: string };
export type Life = {
  life_revision?: number;
  records: Row[];
  moods: Record<string, Record<string, { emoji: string; at: string }>>;
  periods: { start: string; end?: string }[];
  folded?: number;
  daily_checks?: {
    started?: string | null;
    days: Record<string, Record<string, DayCheck>>;
  };
};
export type Together = {
  today: string;
  since: string;
  days: number | null;
  streak: number;
  lit_today: boolean;
  activity: Record<string, number>;
};
export type Props = {
  mode?: "desktop" | "mobile";
  userName: string;
  peterName: string;
  onBackMobile?: () => void;
  onJumpToChatDate?: (date: string) => void;
  revision?: number;
  epoch?: number;
  together?: Together | null;
  targetRecord?: LifeTarget;
  favoriteQuoteMessages?: ChatMessage[];
  onJumpToChatMessage?: (messageId: string) => void;
};

export const labels: Record<Kind, string> = { event: "日程", note: "待办", plan: "计划", deadline: "截止日", sticky: "便利贴" };
export const stateLabels: Record<string, string> = { active: "进行中", completed: "已完成", paused: "已搁置", cancelled: "已取消", blocked: "受阻", expired: "已过期" };
export const input = "w-full rounded-2xl px-4 py-3 text-sm outline-none";
export const surface = { background: "var(--veil-surface-strong)", border: "1px solid var(--veil-border)", color: "var(--veil-ink)" };
export const lifeCard = { backgroundColor: "var(--veil-surface)", border: "1px solid var(--veil-hairline)" };

export const recurring = (row: Row) => row.repeat === "daily" || row.repeat === "weekly";
export function due(row: Row, day: string) {
  if (!row.interval_days) return row.date === day;
  if (row.date > day || dayDifference(day, row.date) % row.interval_days !== 0) return false;
  if (row.kind === "event") return row.state !== "cancelled" && row.exceptions?.[day]?.state !== "cancelled";
  return row.repeat !== "daily" || !row.created_at || day >= row.created_at.slice(0, 10);
}

export function onDay(row: Row, day: string) {
  return row.kind === "event" && recurring(row) && due(row, day)
    ? { ...row, ...row.exceptions?.[day], date: day, occurrence_day: day } : row;
}

export function todoDone(row: Row, check?: DayCheck) {
  return (row.kind === "note" && recurring(row) ? check?.state : row.state) === "completed";
}

export function todoCanToggle(row: Row, selected: string, current: string) {
  return !row.read_only && !["expired", "cancelled"].includes(row.state) &&
    (!recurring(row) || (row.state !== "paused" && selected <= current && due(row, selected)));
}

export function recordTarget(row: Row) {
  return { id: row.id, expected_revision: row.revision };
}

export function todoToggleBody(row: Row, selected: string, done: boolean) {
  return { ...recordTarget(row), state: done ? "active" : "completed",
    ...(recurring(row) ? { occurrence_day: selected } : {}) };
}

export function followupLabel(check?: DayCheck, now = Date.now()) {
  if (!check || check.state === "completed") return "";
  if (check.followup === "cancelled") return "已取消本次";
  if (check.followup === "reminded") return "已提醒";
  if (check.followup === "snoozed" && check.snoozed_until && Date.parse(check.snoozed_until) > now)
    return "推迟至 " + new Date(check.snoozed_until).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false });
  return "";
}

export const editAllowed = (row: Row) =>
  !row.archived && !["expired", "completed"].includes(row.state) && (!row.read_only || row.source === "long_task_update");

export function actorOf(actor: string | undefined, userName: string, peterName: string) {
  if (actor === userName || ["user", "lan", "Lan"].includes(actor || "")) return "user";
  if (actor === peterName || ["character", "assistant", "Peter", "peter"].includes(actor || "")) return "character";
  return actor;
}

export function selectLifeRows(
  records: Row[],
  selected: string,
  current: string,
  filter: Kind | "all" | "completed",
  dayChecks: Record<string, DayCheck> = {},
) {
  return records.map(row => onDay(row, selected)).filter(r => {
    if (filter === "completed") return r.kind !== "sticky" && todoDone(r, dayChecks[r.id]);
    if (filter !== "all") return r.kind === filter;
    if (r.kind === "sticky" || due(r, selected)) return true;
    if (r.kind === "plan" || r.kind === "deadline") return r.state === "active";
    return r.kind === "note" && !recurring(r) &&
      ((selected >= current && r.date < selected && r.state !== "completed") ||
       (selected === current && r.completed_at?.slice(0, 10) === selected));
  });
}

export function getNextMilestone(daysTogether: number | null) {
  const d = daysTogether || 0;
  const target = [100, 150, 200, 300, 365, 500, 730, 1000].find((m) => m > d) || Math.ceil((d + 1) / 100) * 100;
  const title = target === 100 ? "百日纪念" : target === 365 ? "一周年纪念" : target === 730 ? "两周年纪念" : `第 ${target} 天`;
  return { title, daysLeft: target - d };
}

export function getPeakChatDay(counts: Record<string, number>, todayKey: string) {
  const dateKey =
    Object.keys(counts)
      .filter((day) => day <= todayKey && dayDifference(todayKey, day) < 7)
      .sort((a, b) => counts[b] - counts[a])[0] || todayKey;
  return { dateKey, monthStr: dateKey.slice(5, 7), dayStr: dateKey.slice(8, 10), count: counts[dateKey] || 0 };
}
