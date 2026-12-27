import { useState } from "react";
import { previewChatText } from "../liveChat";
import type { ChatMessage, NavId } from "../types/veil";
import { FavoritesSoftIcon } from "./icons/VeilIcons";
import { ArchiveMedia } from "./ChatRichCards";
import { DrawerShell } from "./OverlayShells";
import { VEIL_MUTED } from "./uiPrimitives";

interface FavoritesProps {
  messages: ChatMessage[];
  onToggleUserBookmark: (messageId: string) => void;
  onJumpToMessage?: (messageId: string) => void;
  userName?: string;
  peterName?: string;
}

export function FavoritesPanelContent({
  messages,
  onToggleUserBookmark,
  onJumpToMessage,
  userName = "用户",
  peterName = "角色",
}: FavoritesProps) {
  const [favOwner, setFavOwner] = useState<"me" | "peter">("me");
  const [query, setQuery] = useState("");
  const favorites = {
    me: messages.filter((m) => m.bookmarkedByUser),
    peter: messages.filter((m) => m.bookmarkedByPeter),
  };

  const needle = query.trim().toLowerCase();
  const filtered = favorites[favOwner].filter((m) => {
    if (!needle) return true;
    const fields = [
      previewChatText(m.content),
      m.gift?.note,
      m.transfer?.note,
      m.peterBookmarkNote,
      m.media?.transcript,
      m.media?.name,
      m.media?.filename,
      ...(m.attachments || []).flatMap((a) => [a.name, a.filename]),
    ];
    return fields.some((text) => text?.toLowerCase().includes(needle));
  });
  return (
    <>
      <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="搜索收藏" aria-label="搜索收藏" className="veil-card-strong w-full rounded-2xl px-3 py-2 mb-3 text-sm outline-none" />
      <div
        className="grid grid-cols-2 p-1 rounded-[18px]"
        style={{ backgroundColor: "var(--veil-surface-muted)", border: "1px solid var(--veil-border)" }}
        role="tablist"
      >
        {(["me", "peter"] as const).map((owner) => (
          <button
            key={owner}
            type="button"
            role="tab"
            aria-selected={favOwner === owner}
            onClick={() => setFavOwner(owner)}
            className="py-2 rounded-[14px] text-[13px] font-medium transition-all cursor-pointer"
            style={{
              backgroundColor: favOwner === owner ? "var(--veil-surface-strong)" : "transparent",
              color: favOwner === owner ? "var(--veil-ink)" : "var(--veil-ink-muted)",
              boxShadow: favOwner === owner ? "var(--veil-shadow-bubble)" : "none",
            }}
          >
            {owner === "me" ? userName : peterName} 的收藏 · {favorites[owner].length}
          </button>
        ))}
      </div>

      <div className="space-y-3 veil-stage-enter mt-3">
        {filtered.map((msg) => (
          <article key={msg.id} className="veil-glass p-4 rounded-[20px]" data-favorite-id={msg.id}>
            <div className="flex items-center justify-between gap-2 mb-2">
              <span className="text-[11.5px]" style={VEIL_MUTED}>
                {msg.sender === "peter" ? peterName : userName} · {msg.dateKey} {msg.timestamp}
              </span>
              {favOwner === "me" && (
                <button
                  type="button"
                  aria-label="移出收藏"
                  title="移出收藏"
                  onClick={() => onToggleUserBookmark(msg.id)}
                  className="cursor-pointer"
                  style={{ color: "var(--veil-accent)" }}
                >
                  <FavoritesSoftIcon className="w-4 h-4" active />
                </button>
              )}
            </div>
            <ArchiveMedia
              message={msg}
              peterName={peterName}
              onOpenOriginal={onJumpToMessage ? () => onJumpToMessage(msg.id) : undefined}
              fallback={<p className="text-[13.5px] leading-relaxed whitespace-pre-wrap">{msg.content}</p>}
            />
            {favOwner === "peter" && msg.peterBookmarkNote && (
              <p className="text-xs mt-2" style={{ color: "var(--veil-ink-secondary)" }}>{msg.peterBookmarkNote}</p>
            )}
            {onJumpToMessage && (
              <button
                type="button"
                onClick={() => onJumpToMessage(msg.id)}
                className="block ml-auto mt-2 text-[11.5px] cursor-pointer hover:underline"
                style={{ color: "var(--veil-accent)" }}
              >
                定位原消息
              </button>
            )}
          </article>
        ))}
        {filtered.length === 0 && (
          <p className="py-12 text-center text-[13px]" style={VEIL_MUTED}>{query.trim() ? "未找到收藏" : "还没有收藏"}</p>
        )}
      </div>
    </>
  );
}

export function SecondaryDrawer({ activeSection, onClose, ...rest }: FavoritesProps & { activeSection: NavId; onClose: () => void }) {
  return (
    <DrawerShell open={activeSection === "favorites"} onClose={onClose} title="收藏" ariaLabel="收藏">
      <FavoritesPanelContent {...rest} />
    </DrawerShell>
  );
}
