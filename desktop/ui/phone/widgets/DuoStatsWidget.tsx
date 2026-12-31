import { useEffect, useRef, useState } from "react";
import { Activity, Heart, Smartphone } from "lucide-react";
import type { LivePhoneSummary } from "../model/types";
import { api } from "../../src/liveChat";
import { useAsyncTask } from "../../src/components/uiPrimitives";

type AppStat = { name: string; opens: number; seconds: number | null };
type PhoneStats = { pwa_observed?: boolean; longest: AppStat | null; most_opened: AppStat | null; veil_seconds: number; chat_seconds: number };

function duration(seconds: number | null | undefined) {
  if (seconds == null) return "—";
  if (seconds < 60) return `${seconds}秒`;
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds / 60) % 60;
  return hours ? `${hours}时${minutes}分` : `${minutes}分`;
}

export function DuoStatsWidget({ summary }: { summary: LivePhoneSummary }) {
  const [phone, setPhone] = useState<PhoneStats | null>(null);
  const version = useRef(0);
  const { runLatest } = useAsyncTask();
  useEffect(() => {
    const load = () => {
      if (document.hidden) return;
      void runLatest(version,
        () => api<{ stats?: PhoneStats | null }>("/api/mobile/activity", { action: "stats" }).catch(() => ({ stats: null })),
        value => setPhone(value.stats ?? null));
    };
    load();
    document.addEventListener("visibilitychange", load);
    return () => { ++version.current; document.removeEventListener("visibilitychange", load); };
  }, [summary.footprintRevision]);
  const stats = summary.activityStats;
  return (
    <div className="widget-card-inner widget-surface px-4 py-3 flex flex-col gap-2 [@media(max-height:700px)]:py-2 [@media(max-height:700px)]:gap-1">
      <div className="flex items-center justify-between">
        <span className="font-editorial text-[15px] font-semibold">今日双人足迹</span>
        <Heart size={14} fill="currentColor" style={{ color: "var(--veil-accent)" }} />
      </div>
      <div className="grid grid-cols-2 gap-3 flex-1 min-h-0 text-[11px] leading-relaxed [@media(max-height:700px)]:leading-tight">
        <div className="min-w-0 flex flex-col justify-center gap-1 [@media(max-height:700px)]:gap-0.5">
          <div className="flex gap-1 items-center font-semibold text-[13px]"><Smartphone size={13} />{summary.userName}</div>
          <div className="font-editorial text-[21px] leading-tight" style={{color:"var(--veil-accent)"}}>{duration(phone?.longest?.seconds)}</div>
          <span className="truncate">最久 · {phone?.longest?.name || "—"}</span>
          <span className="truncate">最常打开 · {phone?.most_opened?.name || "—"} {phone?.most_opened ? `${phone.most_opened.opens}次` : ""}</span>
          <span style={{color:"var(--veil-ink-secondary)"}}>VEIL {duration(phone?.pwa_observed === false ? null : phone?.veil_seconds)}</span>
          <span style={{color:"var(--veil-ink-secondary)"}}>聊天 {duration(phone?.pwa_observed === false ? null : phone?.chat_seconds)}</span>
        </div>
        <div className="min-w-0 flex flex-col justify-center gap-1 border-l pl-3 [@media(max-height:700px)]:gap-0.5" style={{borderColor:"var(--veil-border)"}}>
          <div className="flex gap-1 items-center font-semibold text-[13px]"><Activity size={13} />{summary.characterName}</div>
          <div className="font-editorial text-[21px] leading-tight" style={{color:"var(--veil-accent)"}}>{stats?.runs ?? "—"}<span className="text-[12px]"> 次</span></div>
          <span>自主活动</span>
          <span className="truncate">最常用 · {stats?.most ? `${stats.most.name} ${stats.most.count}次` : "—"}</span>
          <span className="truncate">最少用 · {stats?.least ? `${stats.least.name} ${stats.least.count}次` : "—"}</span>
          <span style={{color:"var(--veil-ink-secondary)"}}>工具调用 {stats?.calls ?? "—"} 次</span>
        </div>
      </div>
      <span className="text-[9.5px]" style={{color:"var(--veil-ink-muted)"}}>已记录时段估算 · 已完成自主活动</span>
    </div>
  );
}
