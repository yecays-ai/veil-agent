import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Calendar, ChevronRight, Copy, FileText, Gift, Image as ImageIcon, Link2, Search, User, X } from "lucide-react";
import { copyText, decorateChatMessage, fetchArchive, previewChatText } from "../liveChat";
import { useStickerCatalog } from "../stickerCatalog";
import type { ChatMessage } from "../types/veil";
import { ArchiveMedia } from "./ChatRichCards";
import { CalendarMonth, dateKey } from "./CalendarMonth";
import { errorMessage, useDismiss, VEIL_ACCENT_STYLE, VEIL_MUTED } from "./uiPrimitives";

const TABS = [
  ["all", "全部", Search],
  ["date", "日期", Calendar],
  ["media", "图片与媒体", ImageIcon],
  ["files", "文件", FileText],
  ["links", "链接", Link2],
  ["keepsakes", "交易与礼物", Gift],
] as const;
type Tab = (typeof TABS)[number][0];

const buttonStyle = { color: "var(--veil-ink-muted)", background: "var(--veil-surface-muted)" };

function cardSummary(msg: ChatMessage) {
  if (msg.transfer) return `${msg.transfer.amount.toFixed(2)} · ${msg.transfer.note}`;
  if (msg.gift) return `${msg.gift.emoji} ${msg.gift.note}`;
  if (msg.whisper) return msg.whisper.hint || "悄悄话";
  if (msg.decision) return `${msg.decision.question} · ${msg.decision.result}`;
  if (msg.music) return msg.music.title;
  return previewChatText(msg.content);
}

export function ChatSearchModal({
  open,
  revision,
  mode,
  initialDateKey,
  onClose,
  onJumpToMessage,
  userName = "用户",
  peterName = "角色",
  activity = {},
}: {
  open: boolean;
  revision: number;
  mode: "desktop" | "mobile";
  initialDateKey?: string | null;
  onClose: () => void;
  onJumpToMessage: (id: string) => void;
  userName?: string;
  peterName?: string;
  activity?: Record<string, number>;
}) {
  const [tab, setTab] = useState<Tab>("all");
  const [sender, setSender] = useState<"all" | "user" | "assistant">("all");
  const [query, setQuery] = useState("");
  const [day, setDay] = useState(() => dateKey(new Date()));
  const [rows, setRows] = useState<ChatMessage[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [total, setTotal] = useState(0);
  const [more, setMore] = useState(false);
  const [preview, setPreview] = useState<ChatMessage | null>(null);
  const request = useRef(0);
  const loadedKey = useRef("");
  const input = useRef<HTMLInputElement>(null);

  const params = new URLSearchParams({ kind: tab === "date" ? "all" : tab, q: query });
  if (tab === "date") params.set("day", day);
  if (sender !== "all") params.set("sender", sender);
  const key = params.toString();

  async function load(append = false) {
    const generation = ++request.current;
    setLoading(true);
    setError("");
    try {
      const count = !append && loadedKey.current === key ? rows.length : 1;
      const page = await fetchArchive(new URLSearchParams(key), append ? rows.length : 0, count);
      if (generation !== request.current) return;
      loadedKey.current = key;
      const merged = append ? [...rows, ...page.items] : page.items;
      const unique = new Map(merged.map((item) => [item.id, item]));
      setRows([...unique.values()]);
      setPreview((old) => old ? unique.get(old.id) ?? null : null);
      setTotal(page.total);
      setMore(page.more);
    } catch (e) {
      if (generation === request.current) setError(errorMessage(e));
    } finally {
      if (generation === request.current) setLoading(false);
    }
  }

  useEffect(() => {
    setPreview(null);
    setRows([]);
    setTotal(0);
    setMore(false);
  }, [open, key]);

  useEffect(() => {
    if (!open) return;
    setLoading(true);
    const timer = setTimeout(() => void load(), query ? 220 : 0);
    return () => {
      clearTimeout(timer);
      request.current++;
    };
  }, [open, key, revision]);

  useEffect(() => {
    if (!open) return;
    if (initialDateKey) {
      setTab("date");
      setDay(initialDateKey);
    } else input.current?.focus();
  }, [open, initialDateKey]);

  const catalog = useStickerCatalog();
  useDismiss(open, () => (preview ? setPreview(null) : onClose()));
  if (!open) return null;

  const mobile = mode === "mobile";
  const stickers = catalog.packs.flatMap((p) => p.stickers);
  const displayRows = rows.map((m) => decorateChatMessage(m, stickers, catalog.history));
  const locate = (id: string) => { onJumpToMessage(id); onClose(); };
  const meta = (msg: ChatMessage) => (
    <span className="text-[11px]" style={VEIL_MUTED}>
      {msg.sender === "user" ? userName : peterName} · {msg.dateKey?.slice(5)} {msg.timestamp}
    </span>
  );

  const modal = (
    <div className={mobile ? "fixed inset-0 z-50" : "fixed inset-0 z-50 flex items-center justify-center p-4"}>
      {!mobile && <div className="absolute inset-0 bg-black/25 backdrop-blur-[3px]" onClick={onClose} />}
      <div
        role="dialog"
        aria-modal="true"
        aria-label="查找聊天记录"
        className={`relative z-10 flex flex-col overflow-hidden w-full ${mobile ? "h-full" : "max-w-[740px] h-[min(640px,84vh)] rounded-[28px]"}`}
        style={{
          background: "var(--veil-shell-solid)",
          border: "1px solid var(--veil-border)",
          boxShadow: mobile ? "none" : "var(--veil-shadow-shell)",
        }}
      >
        <header
          className={`shrink-0 ${mobile ? "px-4 pb-2.5" : "px-5 pt-4 pb-3"}`}
          style={{
            borderBottom: "1px solid var(--veil-hairline)",
            ...(mobile ? { paddingTop: "var(--phone-nav-top, env(safe-area-inset-top, 0px))" } : {}),
          }}
        >
          <div className="flex items-center gap-2.5">
            <div className="veil-card-strong flex-1 h-10 px-3.5 rounded-full flex items-center gap-2">
              <Search size={16} style={VEIL_MUTED} />
              <input
                ref={input}
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="搜索关键词、文件名、链接或礼物…"
                className="flex-1 min-w-0 bg-transparent text-[13px] outline-none"
              />
              {query && (
                <button type="button" aria-label="清空关键词" onClick={() => setQuery("")} className="p-1 rounded-full cursor-pointer hover:bg-black/[0.05]" style={VEIL_MUTED}>
                  <X size={14} />
                </button>
              )}
            </div>
            <button
              type="button"
              onClick={onClose}
              className="w-9 h-9 grid place-items-center rounded-full cursor-pointer transition-colors hover:bg-black/[0.05]"
              style={{ color: "var(--veil-ink-secondary)" }}
              aria-label="关闭查找"
            >
              <X size={16} />
            </button>
          </div>
          <div className="mt-3 flex items-center justify-between gap-2">
            <div className="flex gap-1.5 overflow-x-auto veil-no-scrollbar">
              {TABS.map(([id, label, Icon]) => (
                <button
                  key={id}
                  onClick={() => setTab(id)}
                  className="inline-flex items-center gap-1.5 px-3 h-8 rounded-full text-xs whitespace-nowrap shrink-0 cursor-pointer"
                  style={tab === id ? VEIL_ACCENT_STYLE : buttonStyle}
                >
                  <Icon size={14} />
                  {label}
                  {tab === id && id !== "date" && <span>{total}</span>}
                </button>
              ))}
            </div>
            <button
              onClick={() => setSender((s) => (s === "all" ? "assistant" : s === "assistant" ? "user" : "all"))}
              className="shrink-0 h-8 px-2.5 rounded-full text-xs flex items-center gap-1 cursor-pointer"
              style={buttonStyle}
            >
              <User size={13} />
              {sender === "all" ? "全部成员" : sender === "user" ? userName : peterName}
            </button>
          </div>
        </header>
        <div
          className={`flex-1 overflow-y-auto veil-scroll ${mobile ? "px-4 py-3.5" : "px-5 py-4"} space-y-3`}
          style={mobile ? { paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 28px)" } : undefined}
        >
          {tab === "date" && (
            <div className="veil-card-strong rounded-[22px] p-4">
              <CalendarMonth selected={day} onSelect={setDay} activity={activity} />
            </div>
          )}
          {error && <p role="alert" className="text-sm py-4" style={{ color: "var(--veil-danger)" }}>{error}</p>}
          {!error && !loading && !displayRows.length && <p className="py-10 text-center text-sm" style={VEIL_MUTED}>没有找到匹配的记录</p>}
          <div className={tab === "media" ? "grid grid-cols-2 sm:grid-cols-3 gap-3" : "space-y-2.5"}>
            {displayRows.map((msg) =>
              tab === "media" ? (
                <article key={msg.id} className="veil-card-strong rounded-[18px] overflow-hidden">
                  <div className="h-28 flex items-center justify-center relative overflow-hidden" style={{ background: "var(--veil-surface-muted)" }}>
                    <ArchiveMedia message={msg} />
                    {(msg.media?.kind === "image" || msg.sticker) && (
                      <button className="absolute inset-0 cursor-pointer" aria-label="查看原图" onClick={() => setPreview(msg)} />
                    )}
                  </div>
                  <div className="p-2.5 flex flex-col gap-1">
                    <span className="text-[13px] truncate">{msg.sticker?.label || msg.media?.name || (msg.media?.kind === "voice" ? "语音" : msg.content)}</span>
                    {meta(msg)}
                    <button className="text-[11px] text-right cursor-pointer" style={{ color: "var(--veil-accent)" }} onClick={() => locate(msg.id)}>
                      定位原消息
                    </button>
                  </div>
                </article>
              ) : (
                <article key={msg.id} className="veil-card-strong rounded-[18px] p-3.5 flex flex-col gap-1.5">
                  <div className="flex items-center justify-between">
                    {meta(msg)}
                    <button className="flex items-center gap-1 text-xs cursor-pointer" style={{ color: "var(--veil-accent)" }} onClick={() => locate(msg.id)}>
                      定位 <ChevronRight size={13} />
                    </button>
                  </div>
                  {msg.media || msg.sticker || msg.attachments?.length ? (
                    <ArchiveMedia message={msg} />
                  ) : (
                    <button className="text-left text-sm leading-relaxed whitespace-pre-wrap break-words cursor-pointer" onClick={() => locate(msg.id)}>
                      {cardSummary(msg)}
                    </button>
                  )}
                  {tab === "links" && (
                    <button
                      className="self-end flex items-center gap-1 text-xs cursor-pointer"
                      style={VEIL_MUTED}
                      onClick={() => void copyText(msg.content.match(/https?:\/\/[^\s<>]+/)?.[0] || msg.content)}
                    >
                      <Copy size={12} />复制链接
                    </button>
                  )}
                </article>
              ),
            )}
          </div>
          {loading && <p className="py-4 text-center text-xs" style={VEIL_MUTED}>读取中…</p>}
          {more && !loading && (
            <button className="block mx-auto px-4 py-2 rounded-full text-xs cursor-pointer" style={buttonStyle} onClick={() => void load(true)}>
              加载更多
            </button>
          )}
        </div>
        {preview && (
          <div className="absolute inset-0 z-20 flex items-center justify-center bg-black/25 backdrop-blur-sm" onClick={() => setPreview(null)}>
            <div className="veil-card-strong relative p-5 max-w-[90%] rounded-[24px]" onClick={(e) => e.stopPropagation()}>
              <button className="absolute top-2 right-2 cursor-pointer" aria-label="关闭预览" onClick={() => setPreview(null)}>
                <X size={18} />
              </button>
              <ArchiveMedia message={preview} />
              <button className="mt-3 text-xs block ml-auto cursor-pointer" onClick={() => locate(preview.id)}>
                定位原消息
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
  return typeof document !== "undefined" ? createPortal(modal, document.body) : modal;
}
