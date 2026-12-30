import { useRef, useState } from "react";
import { ChevronLeft, ChevronRight, MoreHorizontal, Search } from "lucide-react";
import { FavoritesSoftIcon, CharacterAvatar, SparkFlameIcon } from "./icons/VeilIcons";
import { formatCurrency, useDismiss, VEIL_MUTED } from "./uiPrimitives";
import type { Together } from "./lifeRecordsModel";

export interface ChatHeaderProps {
  autonomousMode: boolean;
  onToggleAutonomous?: () => void;
  allowanceBalance: number | null;
  searchOpen: boolean;
  onToggleSearch: () => void;
  onOpenLedger: () => void;
  onOpenFavorites: () => void;
  onOpenJournal?: () => void;
  together: Together;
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
  together,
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
  const { streak: streakDays, lit_today: streakLitToday } = together;
  const daysTogether = together.days || 0;
  const todayMessageCount = together.activity?.[together.today] || 0;
  const [sparkOpen, setSparkOpen] = useState(false);
  const sparkRef = useRef<HTMLDivElement>(null);
  useDismiss(sparkOpen, () => setSparkOpen(false), sparkRef);

  return (
    <header className="veil-floating-chat-header">
      <div className="veil-chat-header-controls">
        {compactMobile && onBackMobile && (
          <button type="button" aria-label="返回主页" onClick={onBackMobile} className="veil-chat-header-button">
            <ChevronLeft size={22} strokeWidth={2.1} />
          </button>
        )}
        {!compactMobile && (
          <div className="flex flex-col gap-1.5 text-[11.5px]">
            <button type="button" onClick={onToggleAutonomous} aria-pressed={autonomousMode}
              style={VEIL_MUTED} className="text-left cursor-pointer hover:underline" title="切换自主活动">
              {autonomousMode ? "自主活动已开启" : "静默模式"}
            </button>
            <div className="hidden lg:flex items-center gap-2 text-ink-muted">
              <button type="button" onClick={onOpenJournal} className="cursor-pointer hover:opacity-80 text-ink-secondary" title="打开日记与生活记录">
                在一起 <span className="font-mono-num">{daysTogether}</span> 天
              </button>
              <button type="button" onClick={onOpenLedger} className="font-mono-num underline decoration-dotted underline-offset-4 cursor-pointer text-accent">
                {formatCurrency(allowanceBalance)}
              </button>
            </div>
          </div>
        )}
      </div>
      <div className="veil-chat-header-portrait" ref={sparkRef}>
        <button type="button" onClick={onOpenPeterProfile} className="veil-chat-header-avatar" title={`查看 ${peterName} 主页`}>
          <CharacterAvatar src={peterAvatarUrl} name={peterName} className="w-full h-full rounded-full" />
        </button>
        <div className="veil-chat-header-name">
          <button type="button" onClick={onOpenPeterProfile} className="font-semibold cursor-pointer">{peterName}</button>
          {isBlocked && <span className="text-[10px] text-danger">已拉黑</span>}
          <button type="button" onClick={() => setSparkOpen(v => !v)}
            className="veil-streak-pill inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded-full font-mono-num text-[11.5px] font-semibold cursor-pointer"
            data-lit={streakLitToday ? "true" : "false"} title={`火花 · 连续 ${streakDays} 天`} aria-label={`火花 ${streakDays} 天`}>
            <SparkFlameIcon className="w-3.5 h-3.5 shrink-0" active={streakLitToday} />
            <span>{streakDays}</span>
          </button>
          <ChevronRight size={14} strokeWidth={2.3} className="opacity-45" aria-hidden="true" />
        </div>
          {sparkOpen && (
            <div
              className="veil-pop-enter absolute top-[calc(100%+8px)] left-1/2 -translate-x-1/2 z-40 w-[236px] rounded-[20px] p-3.5 text-left"
              style={{ backgroundColor: "var(--veil-shell-solid)", border: "1px solid var(--veil-border)", boxShadow: "var(--veil-shadow-float)" }}
            >
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-1.5">
                  <SparkFlameIcon className="w-4 h-4 shrink-0" active={streakLitToday} />
                  <span className="text-[13px] font-semibold">火花 · {streakDays} 天</span>
                </div>
                <span className="text-[11px] font-medium" style={{ color: streakLitToday ? "#E25320" : "var(--veil-ink-muted)" }}>
                  {streakLitToday ? "今日已点亮" : "待点亮"}
                </span>
              </div>
              <p className="text-[11.5px] mt-1.5 leading-relaxed whitespace-normal text-ink-muted">
                {streakLitToday ? (
                  <>今天 <span className="font-mono-num font-medium text-ink">{todayMessageCount}</span> 条消息</>
                ) : (
                  <>今天互发消息后点亮</>
                )}
              </p>
              {onOpenJournal && (
                <button
                  type="button"
                  onClick={() => { setSparkOpen(false); onOpenJournal(); }}
                  className="mt-2.5 text-[11.5px] font-medium underline decoration-dotted underline-offset-4 cursor-pointer text-accent"
                >
                  查看日历 →
                </button>
              )}
            </div>
          )}

      </div>
      <div className="veil-chat-header-controls justify-end">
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
              className="veil-chat-header-button veil-focus-ring"
              style={{
                backgroundColor: active === undefined ? undefined : active ? "var(--veil-accent-soft)" : undefined,
                color: active ? "var(--veil-accent)" : "var(--veil-ink-muted)",
              }}
              aria-label={label}
              title={title}
            >
              {icon}
            </button>
          ))}
      </div>
    </header>
  );
}
