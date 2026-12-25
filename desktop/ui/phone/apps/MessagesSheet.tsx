import { useState } from "react";
import { ChevronLeft, ChevronRight, Search, SquarePen } from "lucide-react";
import type { LivePhoneSummary } from "../lib/veil-api";
import { phoneUrl } from "../lib/phone-url";

interface MessagesSheetProps {
  summary: LivePhoneSummary;
  onClose: () => void;
}

/**
 * iPhone 原生 iMessage 风格联系人入口：
 * 展示当前活跃角色的实时对话摘要，点击直接进入 VEIL 真实聊天页（/mobile/?view=chat）。
 */
export function MessagesSheet({ summary, onClose }: MessagesSheetProps) {
  const [query, setQuery] = useState("");
  const charInitial = Array.from(summary.characterName)[0]?.toUpperCase() || "V";

  const openRealChat = () => {
    location.assign(phoneUrl("chat"));
  };

  const threads = [
    {
      id: "active-character",
      name: summary.characterName,
      initial: charInitial,
      time: summary.lastMessageTime || "刚刚",
      preview: summary.lastMessageText || "点击进入实时对话",
      active: true,
      onOpen: openRealChat,
    },
    {
      id: "favorites",
      name: "消息收藏",
      initial: "♡",
      time: "归档",
      preview: "查看你和角色收藏下来的重要消息",
      active: false,
      onOpen: () => location.assign(phoneUrl("favorites")),
    },
  ].filter(
    (t) =>
      !query.trim() ||
      t.name.toLowerCase().includes(query.trim().toLowerCase()) ||
      t.preview.includes(query.trim()),
  );

  return (
    <div className="app-host">
      <div className="imsg-root">
        <header className="app-host-header">
          <button type="button" className="app-back-btn" onClick={onClose}>
            <ChevronLeft size={20} />
            <span>桌面</span>
          </button>
          <span style={{ fontSize: 13, fontWeight: 600, color: "var(--veil-ink-secondary)" }}>
            VEIL Messages
          </span>
          <button
            type="button"
            className="app-back-btn"
            aria-label="进入对话"
            onClick={openRealChat}
          >
            <SquarePen size={18} />
          </button>
        </header>

        <div className="imsg-scroll">
          <h2 className="imsg-large-title">信息</h2>

          <div style={{ position: "relative" }}>
            <Search
              size={15}
              style={{
                position: "absolute",
                left: 11,
                top: "50%",
                transform: "translateY(-50%)",
                color: "var(--veil-ink-muted)",
                pointerEvents: "none",
              }}
            />
            <input
              className="imsg-search"
              placeholder="搜索联系人或消息"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
          </div>

          {!query.trim() && (
            <div className="imsg-pinned-row">
              <button type="button" className="imsg-pinned-card" onClick={openRealChat}>
                <div className="imsg-pinned-avatar">
                  {charInitial}
                  {summary.connected && (
                    <span
                      style={{
                        position: "absolute",
                        top: 2,
                        right: 2,
                        width: 12,
                        height: 12,
                        borderRadius: 999,
                        background: "var(--veil-imessage-blue)",
                        border: "2px solid var(--veil-canvas-bg)",
                      }}
                    />
                  )}
                </div>
                <span className="imsg-pinned-name">{summary.characterName}</span>
              </button>

              <button
                type="button"
                className="imsg-pinned-card"
                onClick={() => location.assign(phoneUrl("peter"))}
              >
                <div className="imsg-pinned-avatar" style={{ opacity: 0.78 }}>
                  ✦
                </div>
                <span className="imsg-pinned-name">角色档案</span>
              </button>

              <button
                type="button"
                className="imsg-pinned-card"
                onClick={() => location.assign(phoneUrl("favorites"))}
              >
                <div className="imsg-pinned-avatar" style={{ opacity: 0.78 }}>
                  ♡
                </div>
                <span className="imsg-pinned-name">收藏夹</span>
              </button>
            </div>
          )}

          <div>
            {threads.map((t) => (
              <button key={t.id} type="button" className="imsg-row" onClick={t.onOpen}>
                <div style={{ width: 8, display: "flex", justifyContent: "center" }}>
                  {t.active && summary.connected && (
                    <span
                      style={{
                        width: 8,
                        height: 8,
                        borderRadius: 999,
                        background: "var(--veil-imessage-blue)",
                      }}
                    />
                  )}
                </div>
                <div className="imsg-row-avatar">{t.initial}</div>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", gap: 8 }}>
                    <span style={{ fontSize: 15.5, fontWeight: 600, color: "var(--veil-ink)" }}>
                      {t.name}
                    </span>
                    <span
                      style={{
                        fontSize: 12,
                        color: "var(--veil-ink-muted)",
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 2,
                      }}
                    >
                      {t.time}
                      <ChevronRight size={13} />
                    </span>
                  </div>
                  <div
                    style={{
                      fontSize: 13.5,
                      color: "var(--veil-ink-secondary)",
                      marginTop: 2,
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                      whiteSpace: "nowrap",
                    }}
                  >
                    {t.preview}
                  </div>
                </div>
              </button>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
