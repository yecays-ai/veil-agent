import type { ThemeId } from "../model/types";

const MOBILE_THEME_STORAGE_KEY = "veil-mobile-visual-theme";

const THEME_TO_NATIVE: Record<ThemeId, string> = {
  parchment: "gold",
  rose: "rose",
  mist: "blue",
  midnight: "night",
};

const NATIVE_TO_THEME: Record<string, ThemeId> = {
  gold: "parchment",
  rose: "rose",
  blue: "mist",
  night: "midnight",
};

export function readSyncedTheme(): ThemeId {
  try {
    const raw = localStorage.getItem(MOBILE_THEME_STORAGE_KEY);
    if (raw && raw in NATIVE_TO_THEME) return NATIVE_TO_THEME[raw];
  } catch {
    // Ignore storage access errors
  }
  return "mist";
}

export function writeSyncedTheme(theme: ThemeId): void {
  try {
    localStorage.setItem(MOBILE_THEME_STORAGE_KEY, THEME_TO_NATIVE[theme]);
  } catch {
    // Ignore storage access errors
  }
}

export interface LivePhoneSummary {
  characterName: string;
  userName: string;
  daysTogether: number | null;
  sinceDate: string;
  balanceYuan: number | null;
  lastMessageText: string;
  lastMessageTime: string;
  lastMessageFrom: "assistant" | "user" | null;
  wallpaperUrl: string | null;
  connected: boolean;
}

export const INITIAL_LIVE_SUMMARY: LivePhoneSummary = {
  characterName: "VEIL",
  userName: "你",
  daysTogether: null,
  sinceDate: "",
  balanceYuan: null,
  lastMessageText: "",
  lastMessageTime: "",
  lastMessageFrom: null,
  wallpaperUrl: null,
  connected: false,
};

function getAuthToken(): string {
  return new URLSearchParams(location.search).get("t") || "";
}

async function apiGet<T>(path: string): Promise<T | null> {
  try {
    const token = getAuthToken();
    const res = await fetch(path, {
      method: "GET",
      headers: token ? { "X-Token": token } : {},
      cache: "no-store",
      credentials: "omit",
    });
    if (!res.ok) return null;
    return (await res.json()) as T;
  } catch {
    return null;
  }
}

function formatShortTime(iso?: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const now = new Date();
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  if (sameDay) {
    return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  }
  return `${d.getMonth() + 1}/${d.getDate()}`;
}

interface EventsSnapshotResponse {
  character_name?: string;
  display_name?: string;
  user_name?: string;
  events?: Array<{
    kind?: string;
    text?: string;
    time?: string;
  }>;
}

interface TogetherResponse {
  days?: number | null;
  since?: string;
}

interface WalletResponse {
  pocket_cents?: number;
}

interface BackgroundResponse {
  dataUrl?: string | null;
}

/**
 * 并行拉取 VEIL 后端只读摘要，供桌面小组件与 iMessage 联系人卡片实时展示。
 * 保持完全只读、零副作用，不触发任何对话或写入。
 */
export async function fetchLivePhoneSummary(): Promise<LivePhoneSummary> {
  const [eventsRes, togetherRes, walletRes, bgRes] = await Promise.all([
    apiGet<EventsSnapshotResponse>("/api/events?after=0&context=none"),
    apiGet<TogetherResponse>("/api/chat/together"),
    apiGet<WalletResponse>("/api/wallet"),
    apiGet<BackgroundResponse>("/api/mobile/background"),
  ]);

  const events = Array.isArray(eventsRes?.events) ? eventsRes.events : [];
  const lastChat = [...events]
    .reverse()
    .find((e) => (e.kind === "assistant" || e.kind === "user") && typeof e.text === "string" && e.text.trim());

  const characterName =
    eventsRes?.display_name?.trim() || eventsRes?.character_name?.trim() || "VEIL";
  const userName = eventsRes?.user_name?.trim() || "你";

  return {
    characterName,
    userName,
    daysTogether: typeof togetherRes?.days === "number" ? togetherRes.days : null,
    sinceDate: typeof togetherRes?.since === "string" ? togetherRes.since : "",
    balanceYuan:
      typeof walletRes?.pocket_cents === "number" && Number.isFinite(walletRes.pocket_cents)
        ? walletRes.pocket_cents / 100
        : null,
    lastMessageText: lastChat?.text?.trim() || "",
    lastMessageTime: formatShortTime(lastChat?.time),
    lastMessageFrom:
      lastChat?.kind === "assistant" || lastChat?.kind === "user" ? lastChat.kind : null,
    wallpaperUrl: bgRes?.dataUrl || null,
    connected: Boolean(eventsRes || togetherRes || walletRes),
  };
}
