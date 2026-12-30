import { useState } from "react";
import { ChevronLeft, ChevronRight, Heart, Search, Sparkles, SquarePen } from "lucide-react";
import { CharacterAvatar } from "../../src/components/icons/VeilIcons";
import type { LivePhoneSummary } from "../model/types";

interface MessagesSheetProps {
  summary: LivePhoneSummary;
  avatarUrl?: string | null;
  onClose: () => void;
  onOpenView: (view: string) => void;
}

export function MessagesSheet({ summary, avatarUrl, onClose, onOpenView }: MessagesSheetProps) {
  const [query, setQuery] = useState("");
  const openRealChat = () => onOpenView("chat");
  const needle = query.trim().toLowerCase();

  const threads = [
    {
      view: "chat",
      name: summary.characterName,
      time: summary.lastMessageTime || "此刻",
      preview: summary.lastMessageText || "点这里开始今天的聊天",
    },
    {
      view: "favorites",
      name: "消息收藏",
      time: "归档",
      preview: "查看你和角色收藏下来的重要消息",
    },
  ].filter((t) => !needle || t.name.toLowerCase().includes(needle) || t.preview.toLowerCase().includes(needle));

  return (
    <div className="app-host">
      <header className="app-host-header flex items-center justify-between bg-shell-solid shrink-0">
        <button type="button" className="app-back-btn" onClick={onClose}>
          <ChevronLeft size={21} strokeWidth={2.1} /><span>桌面</span>
        </button>
        <span className="text-[13.5px] font-semibold tracking-[0.02em]" style={{ color: "var(--veil-ink-secondary)" }}>Messages</span>
        <button type="button" className="app-back-btn w-[34px] h-[34px] justify-center rounded-full" aria-label="进入对话" onClick={openRealChat}>
          <SquarePen size={18} strokeWidth={1.9} />
        </button>
      </header>

      <div className="imsg-scroll flex-1 min-h-0 overflow-y-auto overscroll-contain touch-pan-y">
        <h2 className="imsg-large-title text-[30px] font-bold tracking-[-0.02em] text-ink">信息</h2>

        <div className="relative mb-1">
          <Search size={15} className="absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" style={{ color: "var(--veil-ink-muted)" }} />
          <input className="imsg-search w-full h-9.5 rounded-xl border-0 bg-surface-muted text-ink text-[16px]" placeholder="搜索联系人或消息" value={query} onChange={(e) => setQuery(e.target.value)} />
        </div>

        {!needle && (
          <div className="imsg-pinned-row grid gap-3.5">
            <button type="button" className="imsg-pinned-card" onClick={openRealChat}>
              <div className="imsg-pinned-avatar !p-0 overflow-visible">
                <CharacterAvatar src={avatarUrl} name={summary.characterName} className="w-full h-full rounded-full object-cover" />
                {summary.connected && (
                  <span className="absolute top-0.5 right-0.5 w-[13px] h-[13px] rounded-full" style={{ background: "var(--veil-imessage-blue)", border: "2.5px solid var(--veil-shell-solid)" }} />
                )}
              </div>
              <span className="text-[12px] font-medium text-ink tracking-[0.01em]">{summary.characterName}</span>
            </button>
            {([
              ["peter", "角色档案", <Sparkles key="s" size={24} strokeWidth={1.7} />, "var(--veil-accent)"],
              ["favorites", "收藏夹", <Heart key="h" size={23} strokeWidth={1.7} />, "var(--veil-ink-secondary)"],
            ] as const).map(([view, label, icon, color]) => (
              <button key={view} type="button" className="imsg-pinned-card" onClick={() => onOpenView(view)}>
                <div className="imsg-pinned-avatar" style={{ background: "var(--veil-surface-muted)", color }}>{icon}</div>
                <span className="text-[12px] font-medium text-ink tracking-[0.01em]">{label}</span>
              </button>
            ))}
          </div>
        )}

        <div className="rounded-[20px] overflow-hidden" style={{ background: "var(--veil-surface-strong)", border: "1px solid var(--veil-hairline)" }}>
          {threads.map((t) => (
            <button
              key={t.view}
              type="button"
              className="imsg-row appearance-none w-full border-0 bg-transparent flex items-center gap-3 text-left cursor-pointer"
              onClick={() => onOpenView(t.view)}
            >
              <div className="w-2.5 flex justify-center shrink-0">
                {t.view === "chat" && summary.connected && <span className="w-2 h-2 rounded-full" style={{ background: "var(--veil-imessage-blue)" }} />}
              </div>
              {t.view === "chat" ? (
                <div className="imsg-row-avatar !p-0 overflow-hidden">
                  <CharacterAvatar src={avatarUrl} name={t.name} className="w-full h-full rounded-full object-cover" />
                </div>
              ) : (
                <div className="imsg-row-avatar" style={{ background: "var(--veil-surface-muted)", color: "var(--veil-ink-secondary)" }}>
                  <Heart size={20} strokeWidth={1.75} />
                </div>
              )}
              <div className="flex-1 min-w-0">
                <div className="flex justify-between items-baseline gap-2">
                  <span className="text-[15.5px] font-semibold" style={{ color: "var(--veil-ink)" }}>{t.name}</span>
                  <span className="text-[12px] inline-flex items-center gap-0.5 shrink-0" style={{ color: "var(--veil-ink-muted)" }}>
                    {t.time}<ChevronRight size={14} className="opacity-60" />
                  </span>
                </div>
                <div className="text-[13.5px] leading-[1.4] mt-[3px] line-clamp-2" style={{ color: "var(--veil-ink-secondary)" }}>
                  {t.preview}
                </div>
              </div>
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}
