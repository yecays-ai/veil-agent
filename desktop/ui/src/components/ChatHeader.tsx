import { useRef, useState } from "react";
import { ChevronLeft, MoreHorizontal, Search } from "lucide-react";
import { FavoritesSoftIcon, PeterAvatar, SparkFlameIcon } from "./icons/VeilIcons";
import { formatCurrency, useDismiss, VEIL_MUTED } from "./uiPrimitives";

export interface ChatHeaderProps {
  autonomousMode: boolean;
  onToggleAutonomous?: () => void;
  allowanceBalance: number | null;
  searchOpen: boolean;
  onToggleSearch: () => void;
  onOpenLedger: () => void;
  onOpenFavorites: () => void;
  onOpenJournal?: () => void;
  daysTogether: number;
  streakDays: number;
  streakLitToday: boolean;
  todayMessageCount: number;
  compactMobile?: boolean;
  onBackMobile?: () => void;
  peterName?: string;
  peterAvatarUrl?: string | null;
  isBlocked?: boolean;
  onOpenPeterProfile?: () => void;
  onOpenChatSettings?: () => void;
}

export function ChatHeader({
  autonomousMode,
  onToggleAutonomous,
  allowanceBalance,
  onOpenLedger,
  onOpenFavorites,
  onOpenJournal,
  daysTogether,
  streakDays,
  streakLitToday,
  todayMessageCount,
  onBackMobile,
  isBlocked,
  onOpenChatSettings,
  searchOpen,
  onToggleSearch,
  compactMobile,
  peterName,
  peterAvatarUrl,
  onOpenPeterProfile,
}: ChatHeaderProps) {
  const [sparkOpen, setSparkOpen] = useState(false);
  const sparkRef = useRef<HTMLDivElement>(null);
  useDismiss(sparkOpen, () => setSparkOpen(false), sparkRef);

  return (
    <div className="relative flex items-center justify-between px-3 sm:px-8 pt-3 pb-2 shrink-0">
      <div className="flex items-center gap-2.5 min-w-0">
        {compactMobile && onBackMobile && (
          <button type="button" aria-label="返回主页" onClick={onBackMobile} className="shrink-0">
            <ChevronLeft size={22} />
          </button>
        )}
        <div className="flex items-center gap-2 text-[12.5px] whitespace-nowrap relative" ref={sparkRef}>
          <button
            type="button"
            onClick={onOpenPeterProfile}
            className="inline-flex items-center gap-2 cursor-pointer group focus-visible:outline-none"
            title={`查看 ${peterName} 主页`}
          >
            <PeterAvatar src={peterAvatarUrl} name={peterName} className="w-6 h-6 rounded-full transition-transform group-hover:scale-105" />
            <span className="font-semibold group-hover:opacity-75 transition-opacity">{peterName}</span>
          </button>
          {isBlocked && (
            <span className="px-1.5 py-0.5 rounded-full text-[10.5px] font-medium" style={{ backgroundColor: "rgba(184, 75, 67, 0.12)", color: "#B84B43" }}>
              已拉黑
            </span>
          )}
          <button
            type="button"
            onClick={() => setSparkOpen((v) => !v)}
            className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded-full font-mono-num text-[11.5px] font-medium cursor-pointer transition-transform hover:scale-105 active:scale-95"
            style={{
              backgroundColor: streakLitToday ? "var(--veil-accent-soft)" : "var(--veil-surface-muted)",
              color: streakLitToday ? "var(--veil-accent)" : "var(--veil-ink-muted)",
            }}
            title={`火花 · 连续 ${streakDays} 天（点击查看）`}
            aria-label={`火花连续 ${streakDays} 天`}
          >
            <SparkFlameIcon className="w-3 h-3" active={streakLitToday} />
            <span>{streakDays}</span>
          </button>

          {sparkOpen && (
            <div
              className="veil-pop-enter absolute top-[calc(100%+8px)] left-0 z-40 w-[236px] rounded-[20px] p-3.5 text-left"
              style={{ backgroundColor: "var(--veil-shell-solid)", border: "1px solid var(--veil-border)", boxShadow: "var(--veil-shadow-float)" }}
            >
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-1.5">
                  <SparkFlameIcon className="w-4 h-4" active={streakLitToday} />
                  <span className="text-[13px] font-semibold">火花 · {streakDays} 天</span>
                </div>
                <span className="text-[11px]" style={{ color: "var(--veil-accent)" }}>{streakLitToday ? "今日已点亮" : "待点亮"}</span>
              </div>
              <p className="text-[11.5px] mt-1.5 leading-relaxed whitespace-normal" style={VEIL_MUTED}>
                今天已经聊了 <span className="font-mono-num font-medium" style={{ color: "var(--veil-ink)" }}>{todayMessageCount}</span> 条消息，热力色块已同步落进生活记录日历里。
              </p>
              {onOpenJournal && (
                <button
                  type="button"
                  onClick={() => { setSparkOpen(false); onOpenJournal(); }}
                  className="mt-2.5 text-[11.5px] font-medium underline decoration-dotted underline-offset-4 cursor-pointer"
                  style={{ color: "var(--veil-accent)" }}
                >
                  去生活记录看聊天气候 →
                </button>
              )}
            </div>
          )}

          <span className="hidden sm:inline" style={{ color: "var(--veil-ink-faint)" }} aria-hidden="true">·</span>
          <button
            type="button"
            onClick={onToggleAutonomous}
            aria-pressed={autonomousMode}
            style={VEIL_MUTED}
            className="hidden sm:inline cursor-pointer hover:underline"
            title="切换自主活动"
          >
            {autonomousMode ? "自主活动已开启" : "静默陪伴"}
          </button>
        </div>
      </div>

      <div className="hidden lg:flex flex-col items-center pointer-events-none select-none">
        <div className="flex items-center gap-3 text-[11.5px]" style={VEIL_MUTED}>
          <span className="w-10 h-px" style={{ backgroundColor: "var(--veil-hairline)" }} />
          <span className="tracking-wide">
            <button
              type="button"
              onClick={onOpenJournal}
              className="pointer-events-auto cursor-pointer hover:opacity-80 transition-opacity"
              style={{ color: "var(--veil-ink-secondary)" }}
              title="打开生活记录与纪念日"
            >
              在一起第 <span className="font-mono-num">{daysTogether}</span> 天
            </button>{" "}
            · 账本{" "}
            <button
              type="button"
              onClick={onOpenLedger}
              className="pointer-events-auto font-mono-num underline decoration-dotted underline-offset-4 cursor-pointer transition-colors hover:opacity-80"
              style={{ color: "var(--veil-accent)" }}
            >
              {formatCurrency(allowanceBalance)}
            </button>
          </span>
          <span className="w-10 h-px" style={{ backgroundColor: "var(--veil-hairline)" }} />
        </div>
      </div>

      <div className="flex items-center gap-1.5 shrink-0">
        {[
          { action: onOpenFavorites, icon: <FavoritesSoftIcon className="w-[18px] h-[18px]" />, label: "打开收藏页面", title: "收藏" },
          { action: onToggleSearch, icon: <Search className="w-4 h-4" />, label: "查找聊天记录", title: "查找聊天记录 (⌘K)", active: searchOpen },
          { action: onOpenChatSettings, icon: <MoreHorizontal className="w-4 h-4" />, label: "聊天设置", title: "聊天设置" },
        ]
          .filter(({ action }) => action)
          .map(({ action, icon, label, title, active }) => (
            <button
              type="button"
              key={label}
              onClick={action}
              className="veil-focus-ring w-9 h-9 rounded-full flex items-center justify-center transition-colors cursor-pointer focus-visible:outline-none focus-visible:ring-2 hover:bg-black/[0.04]"
              style={{
                backgroundColor: active === undefined ? undefined : active ? "var(--veil-accent-soft)" : "transparent",
                color: active ? "var(--veil-accent)" : "var(--veil-ink-muted)",
              }}
              aria-label={label}
              title={title}
            >
              {icon}
            </button>
          ))}
      </div>
    </div>
  );
}
