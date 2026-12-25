import type { ChatMessage } from "../types/veil";
import { dayDifference, today } from "./CalendarMonth";

export { dayDifference, today };
export type Kind = "event" | "note" | "plan" | "deadline" | "sticky";
export type OwnerFilter = "all" | "user" | "character";
export type Row = {
  id: string;
  kind: Kind;
  title: string;
  content: string;
  date: string;
  time?: string;
  state: string;
  repeat?: string;
  created_by?: string;
  owner?: string;
  read_only?: boolean;
  remind?: boolean;
  remind_before?: number;
  replies?: { id?: string; at: string; content: string }[];
  source?: string;
  created_at?: string;
  updated_at?: string;
  updated_by?: string;
  completed_at?: string;
  mood?: string;
  auto_recorded?: boolean;
  reminder_missed?: string;
  history?: { at: string; by: string; title: string; content?: string; date?: string; time?: string; state: string }[];
  progress?: { time: string; text: string }[];
};
export type RecordDraft = {
  editing: Row | null;
  createId: string;
  title: string;
  content: string;
  kind: Kind;
  date: string;
  time: string;
  repeat: string;
  remind: boolean;
  before: number;
};
export type PeriodDraft = { previous: string | null; start: string; end: string };
export type Life = {
  records: Row[];
  moods: Record<string, Record<string, { emoji: string; at: string }>>;
  periods: { start: string; end?: string }[];
  auto_record_enabled: boolean;
  folded?: number;
  daily_checks?: {
    started?: string | null;
    days: Record<string, Record<string, { state: string; at?: string; by?: string }>>;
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
  together?: Together | null;
  onTogetherChange?: (next: Together) => void;
  targetRecordId?: string;
  favoriteQuoteMessages?: ChatMessage[];
  onJumpToChatMessage?: (messageId: string) => void;
};

export const labels: Record<Kind, string> = { event: "日程", note: "待办", plan: "计划", deadline: "截止日", sticky: "便利贴" };
export const stateLabels: Record<string, string> = { active: "进行中", completed: "已完成", paused: "已搁置", cancelled: "已取消", blocked: "受阻", expired: "已过期" };
export const input = "w-full rounded-2xl px-4 py-3 text-sm outline-none";
export const surface = { background: "var(--veil-surface-strong)", border: "1px solid var(--veil-border)", color: "var(--veil-ink)" };
export const lifeCard = { backgroundColor: "var(--veil-surface)", border: "1px solid var(--veil-hairline)" };

export const newCreateId = () => crypto.randomUUID().replaceAll("-", "");
export const recurring = (row: Row) => row.repeat === "daily" || row.repeat === "weekly";
export const due = (row: Row, day: string) =>
  row.date <= day && (row.repeat === "daily" || (row.repeat === "weekly" && dayDifference(day, row.date) % 7 === 0));
export const editAllowed = (row: Row) =>
  !["expired", "completed"].includes(row.state) && (!row.read_only || row.source === "long_task_update");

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
  dayChecks: Record<string, unknown> = {},
) {
  const byDate = (r: Row) =>
    r.date === selected ||
    r.kind === "sticky" ||
    (r.kind === "plan" && r.state === "active") ||
    (r.kind === "deadline" && r.state === "active") ||
    (r.kind === "note" &&
      (recurring(r)
        ? due(r, selected) && (!(r.created_at && selected < r.created_at.slice(0, 10)) || !!dayChecks[r.id])
        : (selected >= current && r.date < selected && r.state !== "completed") ||
          (selected === current && r.completed_at?.slice(0, 10) === selected)));
  return records.filter((r) => (filter === "all" ? byDate(r) : filter === "completed" ? r.state === "completed" && r.kind !== "sticky" : r.kind === filter));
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
