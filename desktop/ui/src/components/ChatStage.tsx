import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import { ChevronDown, Check, CircleAlert, Info, Heart, Star } from "lucide-react";
import { ChatMessage } from "../types/veil";
import { LiveMedia, LiveAttachments, PhotoAlbum, photoGroup, useVoiceTranscripts } from "./LiveMedia";
import { api, copyText, previewChatText, splitInlineQuote } from "../liveChat";
import { PeterAvatar, ProfileSoftIcon } from "./icons/VeilIcons";
import { ChatHeader, type ChatHeaderProps } from "./ChatHeader";
import {
  ArchiveMedia,
  StickerBubble,
  GiftRevealModal,
  ToolReasoningBlock,
  TransferReceiptModal,
} from "./ChatRichCards";
import { MessageActionMenu, MessageInspectorKind, MessageInspectorModal } from "./MessageActionMenu";
import { ChatSearchModal } from "./ChatSearchModal";
import { errorMessage, VEIL_ACCENT_STYLE, VEIL_MUTED } from "./uiPrimitives";

// Original bubble formatter: React escapes all text; only these three formats are supported.
function formatBubble(text: string) {
  return text.split(/(\x60{3}[\s\S]*?\x60{3})/).map((block, i) => block.startsWith("\x60\x60\x60") && block.endsWith("\x60\x60\x60")
    ? <pre key={i}><code>{block.slice(3, -3).replace(/^[^\n]*\n/, "").replace(/\n$/, "")}</code></pre>
    : <React.Fragment key={i}>{block.split(/(\x60[^\x60\n]+\x60|\*\*[^*\n]+\*\*)/).map((part, j) =>
      part.startsWith("\x60") && part.endsWith("\x60") && part.length > 2 ? <code key={j}>{part.slice(1, -1)}</code> :
      part.startsWith("**") && part.endsWith("**") && part.length > 4 ? <strong key={j}>{part.slice(2, -2)}</strong> : part)}</React.Fragment>);
}

function isBubbleTranslationText(text: string) {
  const prose = text
    .replace(/\x60{3}[\s\S]*?(?:\x60{3}|$)|\x60[^\x60\n]+\x60|https?:\/\/[^\s<>\x60\u3000-\u303f\uff00-\uffef]*[^\s<>\x60\u3000-\u303f\uff00-\uffef.,!?;:)]/g, " ")
    .normalize("NFKC");
  return /[\u3400-\u9fff]/.test(prose) ? /[A-Za-z]{2,}/.test(prose) : /[A-Za-z]/.test(prose);
}

const mediaCaption = (message: ChatMessage) =>
  message.media?.kind !== "voice" &&
  !message.media?.mime?.startsWith("audio/") &&
  !/^\[(?:图片|视频|PDF|文件|voice message)\]$/i.test(message.content.trim())
    ? previewChatText(message.content)
    : "";

const bubbleCorner = (isUser: boolean, first: boolean, last: boolean) =>
  isUser
    ? first && last ? "rounded-[20px] rounded-br-[6px]" : first ? "rounded-[20px] rounded-br-[8px]" : last ? "rounded-[20px] rounded-tr-[8px] rounded-br-[6px]" : "rounded-[20px] rounded-r-[8px]"
    : first && last ? "rounded-[20px] rounded-bl-[6px]" : first ? "rounded-[20px] rounded-bl-[8px]" : last ? "rounded-[20px] rounded-tl-[8px] rounded-bl-[6px]" : "rounded-[20px] rounded-l-[8px]";

const BUBBLE_GLASS_STYLE = {
  backdropFilter: "blur(8px)",
  WebkitBackdropFilter: "blur(8px)",
  boxShadow: "0 1px 4px rgba(0, 0, 0, 0.045)",
} as const;

function findLastMessage(messages: ChatMessage[], predicate: (m: ChatMessage) => boolean) {
  for (let i = messages.length - 1; i >= 0; i--) if (predicate(messages[i])) return messages[i];
  return undefined;
}

interface ChatStageProps extends ChatHeaderProps {
  messages: ChatMessage[];
  arrivalReady: boolean;
  approvalSlot?: React.ReactNode;
  onOpenMemoryReview?: () => void;
  showTranslation: boolean;
  isPeterTyping: boolean;
  onToggleBookmark: (messageId: string, favorite?: boolean) => void;
  pendingApprovalId?: number | null;
  onAnswerApproval?: (id: number, answer: "y" | "n") => Promise<void>;
  onQuoteMessage: (message: ChatMessage) => void;
  onReactMessage: (messageId: string, emoji: string) => void;
  onEditMessage: (messageId: string, nextContent: string) => Promise<boolean>;
  onDeleteMessage: (messageId: string | string[]) => void;
  onRecallMessage?: (messageId: string) => void;
  onRegenerateMessage?: (messageId: string) => void;
  onAcceptTransfer: (messageId: string) => void;
  onOpenGift: (messageId: string) => void;
  onRevealWhisper: (messageId: string) => void;
  onNudgePeter: () => Promise<boolean>;
  jumpToMessageId?: string | null;
  onLocateArchive?: (id: string) => void;
  chatActivity?: Record<string, number>;
  onClearJumpToMessage?: () => void;
  searchInitialDateKey?: string | null;
  onDeclineCard?: (id: string) => void;
  userName?: string;
  patEnabled?: boolean;
}

export function ChatStage({
  messages,
  arrivalReady,
  approvalSlot,
  onOpenMemoryReview,
  showTranslation,
  isPeterTyping,
  searchOpen,
  onToggleSearch,
  onToggleBookmark,
  pendingApprovalId,
  onAnswerApproval,
  onQuoteMessage,
  onReactMessage,
  onEditMessage,
  onDeleteMessage,
  onRecallMessage,
  onRegenerateMessage,
  onAcceptTransfer,
  onOpenGift,
  onRevealWhisper,
  onNudgePeter,
  jumpToMessageId,
  onLocateArchive,
  chatActivity,
  onClearJumpToMessage,
  searchInitialDateKey,
  compactMobile = false,
  onDeclineCard,
  userName = "用户",
  peterName = "角色",
  peterAvatarUrl = null,
  patEnabled = true,
  onOpenPeterProfile,
  ...headerProps
}: ChatStageProps) {
  const latestUserId = findLastMessage(messages, (m) => m.sender === "user")?.id;
  const [answering, setAnswering] = useState<number | null>(null);
  const translations = useRef(new Map<string, string>());
  const translating = useRef(new Set<string>());
  const failedTranslations = useRef(new Set<string>());
  const [, setTranslationRevision] = useState(0);
  const [nudgedMsgId, setNudgedMsgId] = useState<string | null>(null);
  const [activePat, setActivePat] = useState<string | null>(null);
  const tappedAvatar = useRef<string | null>(null);
  const latestPat = findLastMessage(messages, (m) => Boolean(m.pat && !m.pat.history));
  const seenPat = useRef(latestPat?.id);
  useEffect(() => {
    if (!latestPat || seenPat.current === latestPat.id) return;
    seenPat.current = latestPat.id;
    setActivePat(latestPat.id);
    if (latestPat.pat?.actor === "user") {
      setNudgedMsgId(tappedAvatar.current || findLastMessage(messages, (m) => m.sender === "peter")?.id || null);
      tappedAvatar.current = null;
    }
    const timer = window.setTimeout(() => { setNudgedMsgId(null); setActivePat(null); }, 520);
    return () => window.clearTimeout(timer);
  }, [latestPat?.id]);
  const [highlightedMsgId, setHighlightedMsgId] = useState<string | null>(null);
  const [menuMessageId, setMenuMessageId] = useState<string | null>(null);
  const [inspector, setInspector] = useState<{ id: string; kind: MessageInspectorKind } | null>(null);
  const [activeCard, setActiveCard] = useState<{ id: string; kind: "transfer" | "gift" } | null>(null);
  const [selectMode, setSelectMode] = useState(false);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  useEffect(() => {
    if (!selectMode || !selectedIds.length) return;
    const remaining = selectedIds.filter((id) => messages.some((m) => m.id === id));
    if (remaining.length !== selectedIds.length) {
      setSelectedIds(remaining);
      if (!remaining.length) setSelectMode(false);
    }
  }, [messages, selectMode, selectedIds]);
  const [toastText, setToastText] = useState<string | null>(null);
  const [showScrollBottom, setShowScrollBottom] = useState(false);

  const transcripts = useVoiceTranscripts(messages);
  const menuAnchor = useRef<HTMLElement | null>(null);
  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const lastAvatarTapRef = useRef<{ id: string; time: number } | null>(null);
  const singleTapTimerRef = useRef<number | null>(null);
  const highlightTimer = useRef<number | undefined>(undefined);
  const toastTimer = useRef<number | undefined>(undefined);
  useEffect(() => () => {
    if (singleTapTimerRef.current !== null) window.clearTimeout(singleTapTimerRef.current);
    window.clearTimeout(highlightTimer.current);
    window.clearTimeout(toastTimer.current);
  }, []);
  const followBottom = useRef(true);
  const viewed = useRef(new Set<string>());
  const arrivals = useRef<Map<string, number> | null>(null);
  if (!arrivalReady) arrivals.current = null;
  else {
    const prior = arrivals.current, until = Date.now() + 450;
    arrivals.current = new Map(messages.map(m => [m.id, prior ? prior.get(m.id) ?? until : 0]));
  }

  useEffect(() => {
    if (showTranslation && failedTranslations.current.size) {
      for (const text of failedTranslations.current) translations.current.delete(text);
      failedTranslations.current.clear();
      setTranslationRevision((v) => v + 1);
    }
  }, [showTranslation]);
  useEffect(() => {
    if (!showTranslation || !scrollContainerRef.current) return;
    let active = true, running = 0;
    const queue: string[] = [], pending = new Set<string>();
    const bump = () => setTranslationRevision((v) => v + 1);
    const drain = () => {
      while (active && running < 3 && queue.length) {
        const text = queue.shift()!;
        if (translating.current.has(text) || translations.current.has(text)) continue;
        running++;
        translating.current.add(text);
        void api<{ translation?: string; error?: string }>("/api/chat/translate", { text })
          .then((v) => {
            if (!v.translation) failedTranslations.current.add(text);
            translations.current.set(text, v.translation || v.error || "翻译失败"); bump();
          })
          .catch((e) => { failedTranslations.current.add(text); translations.current.set(text, errorMessage(e, "翻译失败")); bump(); })
          .finally(() => { running--; pending.delete(text); translating.current.delete(text); drain(); });
      }
    };
    const observer = new IntersectionObserver((entries) => {
      for (const { target, isIntersecting } of entries) {
        if (!isIntersecting) continue;
        observer.unobserve(target);
        const text = (target as HTMLElement).dataset.translationText;
        if (!text || translations.current.has(text) || pending.has(text) || translating.current.has(text)) continue;
        if (Array.from(text).length > 3000) {
          translations.current.set(text, "这条太长，未翻译（最多 3000 字）。");
          bump();
        } else {
          pending.add(text);
          queue.push(text);
        }
      }
      drain();
    }, { root: scrollContainerRef.current });
    scrollContainerRef.current.querySelectorAll("[data-translation-text]").forEach((node) => observer.observe(node));
    return () => { active = false; observer.disconnect(); };
  }, [showTranslation, messages]);

  useLayoutEffect(() => {
    const el = scrollContainerRef.current;
    if (el && followBottom.current && !jumpToMessageId) el.scrollTop = el.scrollHeight;
  }, [messages.length, isPeterTyping, jumpToMessageId]);

  useEffect(() => {
    const el = scrollContainerRef.current;
    if (!el) return;
    const observer = new ResizeObserver(() => {
      if (followBottom.current && !jumpToMessageId) el.scrollTop = el.scrollHeight;
    });
    observer.observe(el);
    if (el.firstElementChild) observer.observe(el.firstElementChild);
    return () => observer.disconnect();
  }, [jumpToMessageId]);

  useEffect(() => {
    const el = scrollContainerRef.current;
    if (!el) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const queued = new Set<string>();
    const flush = () => {
      timer = undefined;
      const ids = [...queued].slice(0, 100);
      ids.forEach((id) => queued.delete(id));
      if (ids.length)
        void api("/api/message/action", { action: "read", message_ids: ids }).catch(() => ids.forEach((id) => viewed.current.delete(id)));
      if (queued.size) timer = setTimeout(flush, 80);
    };
    const observer = new IntersectionObserver((entries) => {
      for (const { target, isIntersecting } of entries) {
        const id = (target as HTMLElement).dataset.readMessage;
        if (!id || !isIntersecting || document.hidden || !document.hasFocus() || viewed.current.has(id)) continue;
        viewed.current.add(id);
        queued.add(id);
        observer.unobserve(target);
      }
      if (queued.size && !timer) timer = setTimeout(flush, 80);
    }, { root: el });
    const refresh = () => el.querySelectorAll("[data-read-message]").forEach((node) => { observer.unobserve(node); observer.observe(node); });
    refresh();
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      observer.disconnect();
      clearTimeout(timer);
      queued.forEach((id) => viewed.current.delete(id));
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [messages.length]);

  const handleJumpToMessage = (messageId: string) => {
    const node = scrollContainerRef.current?.querySelector(`[data-message-id="${CSS.escape(messageId)}"]`)?.closest("div[data-message-id]");
    if (!node) return false;
    followBottom.current = false;
    node.scrollIntoView({ behavior: "auto", block: "center" });
    setHighlightedMsgId(messageId);
    window.clearTimeout(highlightTimer.current);
    highlightTimer.current = window.setTimeout(() => setHighlightedMsgId(null), 1800);
    return true;
  };

  useLayoutEffect(() => {
    if (jumpToMessageId && handleJumpToMessage(jumpToMessageId)) onClearJumpToMessage?.();
  }, [jumpToMessageId, messages]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        onToggleSearch();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onToggleSearch]);

  const handleAvatarTap = (msgId: string) => {
    const now = Date.now(), prev = lastAvatarTapRef.current;
    if (prev && prev.id === msgId && now - prev.time < 320) {
      if (singleTapTimerRef.current !== null) window.clearTimeout(singleTapTimerRef.current);
      singleTapTimerRef.current = null;
      lastAvatarTapRef.current = null;
      if (patEnabled) {
        tappedAvatar.current = msgId;
        void onNudgePeter().then((ok) => { if (!ok && tappedAvatar.current === msgId) tappedAvatar.current = null; });
      }
    } else {
      lastAvatarTapRef.current = { id: msgId, time: now };
      if (singleTapTimerRef.current !== null) window.clearTimeout(singleTapTimerRef.current);
      if (onOpenPeterProfile) {
        singleTapTimerRef.current = window.setTimeout(() => {
          singleTapTimerRef.current = null;
          lastAvatarTapRef.current = null;
          onOpenPeterProfile();
        }, 280);
      }
    }
  };

  const showToast = (label: string) => {
    setToastText(label);
    window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToastText(null), 1600);
  };
  const openMenu = (message: ChatMessage, event: React.MouseEvent, anchor: HTMLElement) => {
    event.preventDefault();
    event.stopPropagation();
    if (compactMobile && document.activeElement instanceof HTMLElement && document.activeElement.matches("[data-chat-draft]")) {
      document.activeElement.blur();
    }
    menuAnchor.current = anchor;
    setMenuMessageId(message.id);
  };
  const toggleSelectId = (id: string) =>
    setSelectedIds((prev) => (prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id]));
  const bubbleClick = (msg: ChatMessage, ignore: string, mainBubble = false) => {
    if (!compactMobile && !(mainBubble && selectMode)) return;
    return (e: React.MouseEvent<HTMLElement>) => {
      if ((e.target as HTMLElement | null)?.closest(ignore)) return;
      if (selectMode) return toggleSelectId(msg.id);
      if (mainBubble && window.getSelection?.()?.toString().trim()) return;
      openMenu(msg, e, e.currentTarget);
    };
  };
  const renderQuote = ({ id, author, preview }: { id?: string; author: string; preview: string }) => {
    const inner = <><strong>{author}</strong><span>{preview}</span></>;
    return id ? (
      <button
        type="button"
        className="veil-quote-block cursor-pointer"
        onClick={(e) => {
          e.stopPropagation();
          onLocateArchive?.(id);
        }}
      >
        {inner}
      </button>
    ) : (
      <span className="veil-quote-block">{inner}</span>
    );
  };

  const liveMenuMsg = messages.find((m) => m.id === menuMessageId);
  const latestTurn = findLastMessage(messages, (m) => m.sender !== "system" && !m.recalled && !m.transfer && !m.gift);
  const canRegenerate = latestTurn?.sender === "peter" && liveMenuMsg?.sender === "peter" &&
    !!latestTurn.requestId && latestTurn.requestId === liveMenuMsg.requestId && !liveMenuMsg.recalled &&
    !liveMenuMsg.deliveryRejected && !liveMenuMsg.transfer && !liveMenuMsg.gift;
  const liveInspectorMsg = messages.find((m) => m.id === inspector?.id);
  const liveCard = messages.find((m) => m.id === activeCard?.id);

  return (
    <div className="flex-1 flex flex-col min-h-0 relative">
      <ChatHeader
        {...headerProps}
        compactMobile={compactMobile}
        peterName={peterName}
        peterAvatarUrl={peterAvatarUrl}
        onOpenPeterProfile={onOpenPeterProfile}
        searchOpen={searchOpen}
        onToggleSearch={onToggleSearch}
      />

      {approvalSlot}

      {selectMode && (
        <div className="px-4 sm:px-8 pb-2 shrink-0">
          <div className="veil-card-strong max-w-[820px] mx-auto px-4 py-2 rounded-2xl flex items-center justify-between text-[12.5px]">
            <span>已选择 <span className="font-mono-num font-semibold">{selectedIds.length}</span> 条消息</span>
            <div className="flex items-center gap-3">
              <button type="button" onClick={() => {
                const ids = messages.filter((m) => m.sender !== "system" && !m.pending).map((m) => m.id);
                setSelectedIds(ids.slice(-100));
                if (ids.length > 100) showToast("每次最多选择 100 条消息");
              }} className="cursor-pointer" style={VEIL_MUTED}>全选</button>
              <button
                type="button"
                disabled={selectedIds.length === 0}
                onClick={() => { selectedIds.filter((id) => messages.some((m) => m.id === id && !m.recalled && !m.bookmarkedByUser)).forEach((id) => onToggleBookmark(id, true)); setSelectMode(false); setSelectedIds([]); }}
                className="font-medium cursor-pointer disabled:opacity-40"
                style={{ color: "var(--veil-accent)" }}
              >
                批量收藏
              </button>
              <button type="button" disabled={!selectedIds.length || selectedIds.length > 100 || selectedIds.some((id) => messages.some((m) => m.id === id && m.pending))} onClick={() => onDeleteMessage(selectedIds)} className="font-medium cursor-pointer disabled:opacity-40" style={{ color: "var(--veil-danger)" }}>
                批量删除
              </button>
              <button type="button" onClick={() => { setSelectMode(false); setSelectedIds([]); }} className="cursor-pointer" style={VEIL_MUTED}>
                完成
              </button>
            </div>
          </div>
        </div>
      )}

      <div
        ref={scrollContainerRef}
        onScroll={() => {
          const el = scrollContainerRef.current;
          if (!el) return;
          followBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight <= 120;
          setShowScrollBottom(!followBottom.current);
        }}
        data-chat-scroll
        className="flex-1 overflow-y-auto veil-scroll px-4 sm:px-8 pt-3 pb-6"
      >
        <div className="max-w-[820px] mx-auto flex flex-col">
          {messages.map((msg, index) => {
            const group = photoGroup(msg);
            const belongs = (c?: ChatMessage) => !!group && c?.sender === msg.sender && photoGroup(c) === group && !!c.deliveryRejected === !!msg.deliveryRejected;
            if (belongs(messages[index - 1])) return null;
            let end = index + 1;
            while (belongs(messages[end])) end++;
            const albumMessages = end > index + 1 ? messages.slice(index, end) : undefined;
            const receiptMessage = messages[end - 1];

            if (msg.reasoningSteps?.length)
              return (
                <div key={msg.id} className="pl-11 mt-2 -mb-0.5">
                  <ToolReasoningBlock steps={msg.reasoningSteps} durationSec={msg.reasoningDurationSec} />
                </div>
              );

            if (msg.approvalId !== undefined) {
              const id = msg.approvalId, pending = id === pendingApprovalId;
              return (
                <article key={msg.id} className="veil-card-strong mx-auto my-3 w-full max-w-[460px] rounded-[20px] p-4">
                  <p className="text-sm whitespace-pre-wrap">{msg.content}</p>
                  <div className="mt-3 flex justify-end gap-2">
                    {pending && onAnswerApproval ? (
                      (["n", "y"] as const).map((answer) => (
                        <button
                          key={answer}
                          type="button"
                          disabled={answering === id}
                          className="px-4 py-2 rounded-full text-xs cursor-pointer"
                          style={answer === "y" ? VEIL_ACCENT_STYLE : { background: "var(--veil-surface-muted)", color: "var(--veil-ink)" }}
                          onClick={async () => {
                            setAnswering(id);
                            try { await onAnswerApproval(id, answer); } finally { setAnswering(null); }
                          }}
                        >
                          {answer === "y" ? "同意" : "拒绝"}
                        </button>
                      ))
                    ) : (
                      <span className="text-xs" style={VEIL_MUTED}>审批已结束</span>
                    )}
                  </div>
                </article>
              );
            }

            if (msg.sender === "system" || msg.kind === "system") {
              return (
                <div key={msg.id} data-message-id={msg.id} data-push-event={msg.timelineId} className="my-4 flex flex-col items-center justify-center gap-1.5 select-none">
                  <span className="font-mono-num text-[11px]" style={{ color: "var(--veil-ink-faint)" }}>{msg.timestamp}</span>
                  <div className="veil-card-strong inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-full text-[12px]" style={{ color: "var(--veil-ink-secondary)", boxShadow: "var(--veil-shadow-bubble)" }}>
                    {msg.pat ? <span className={`w-6 h-6 rounded-full shrink-0 ${activePat === msg.id ? "veil-avatar-wobble" : ""}`}>{msg.pat.actor === "user" ? <PeterAvatar src={peterAvatarUrl} name={peterName} className="w-6 h-6 rounded-full" /> : <ProfileSoftIcon className="w-6 h-6" />}</span> : <Info className="w-3.5 h-3.5 shrink-0" style={VEIL_MUTED} />}
                    <span>
                      {msg.pat ? `${msg.pat.actor === "user" ? "你" : peterName}${msg.pat.body}` : msg.content}
                      {msg.content.startsWith("维护：经历整理待人工核查") && onOpenMemoryReview && (
                        <button type="button" className="ml-2 underline cursor-pointer" onClick={onOpenMemoryReview}>查看</button>
                      )}
                    </span>
                  </div>
                </div>
              );
            }

            const prev = messages[index - 1], next = messages[end];
            const prevIsReasoning = Boolean(prev?.reasoningSteps?.length);
            const isFirst = !prev || prev.sender !== msg.sender;
            const isLast = !next || next.sender !== msg.sender;
            const isUser = msg.sender === "user";
            const isFreshLive = (arrivals.current?.get(msg.id) || 0) > Date.now();
            const isSelected = selectedIds.includes(msg.id);
            const isHighlighted = highlightedMsgId === msg.id || !!albumMessages?.some((p) => p.id === highlightedMsgId);
            const hasReactions = Boolean(msg.reactions?.length);
            const handleOpenMenu = (e: React.MouseEvent) => openMenu(msg, e, e.currentTarget as HTMLElement);
            const translated = !isUser && !msg.recalled && showTranslation ? translations.current.get(msg.content) : undefined;
            const isRead = receiptMessage.read || (isPeterTyping && receiptMessage.processing);

            const bubbleStyle = {
              backgroundColor: isUser ? "var(--veil-bubble-user)" : "var(--veil-bubble-ai)",
              color: isUser ? "var(--veil-bubble-user-ink)" : "var(--veil-ink)",
              ...BUBBLE_GLASS_STYLE,
            };
            const renderCaption = (caption: string, photo?: ChatMessage, sticker = false) => {
              if (!caption) return null;
              const parsed = sticker ? { body: caption, quote: undefined } : splitInlineQuote(caption);
              return (
                <div key={photo?.id} onContextMenu={photo ? e => openMenu(photo, e, e.currentTarget) : undefined}
                  className={["relative px-4 py-2.5", photo ? (isUser ? "self-end mt-1" : "self-start mt-1") : "", bubbleCorner(isUser, true, true), isUser ? "veil-bubble-user" : "veil-bubble-ai"].join(" ")}
                  style={bubbleStyle}>
                  {parsed.quote && renderQuote(parsed.quote)}
                  <p className="text-[14.5px] leading-[1.6] whitespace-pre-wrap break-words">{parsed.body}</p>
                </div>
              );
            };
            const heartMessage = msg.hasHeart ? msg : albumMessages?.find((photo) => photo.hasHeart);
            const moodButton = !isUser && heartMessage && (
              <button
                type="button"
                onClick={(e) => { e.stopPropagation(); setInspector({ id: heartMessage.id, kind: "mood" }); }}
                className="absolute bottom-1.5 right-1.5 w-5 h-5 rounded-full flex items-center justify-center cursor-pointer group/dot z-10"
                title={`${peterName} 在这里写下了心情 · 点击偷看`}
                aria-label={`偷看 ${peterName} 写下的心情`}
              >
                <span className="w-[5.5px] h-[5.5px] rounded-full transition-transform duration-150 group-hover/dot:scale-150" style={{ backgroundColor: "var(--veil-accent)", opacity: 0.72 }} />
              </button>
            );
            return (
              <div
                key={msg.id}
                data-message-id={msg.id}
                data-push-event={msg.timelineId}
                data-read-message={msg.sender === "peter" && msg.timelineId && !msg.recalled ? msg.id : undefined}
                className={`group flex flex-col rounded-[24px] transition-all duration-300 ${isUser ? "items-end" : "items-start"} ${prevIsReasoning ? "mt-1" : isFirst ? "mt-5 first:mt-0" : hasReactions ? "mt-3" : "mt-1.5"} ${isFreshLive ? (isUser ? "veil-bubble-enter-user" : "veil-bubble-enter-ai") : ""} ${isHighlighted ? "px-2.5 py-2 -mx-2.5" : ""}`}
                style={isHighlighted ? { backgroundColor: "var(--veil-accent-soft)", boxShadow: "0 0 0 1.5px var(--veil-accent)" } : undefined}
              >
                <div className={`flex items-start gap-3 max-w-[92%] sm:max-w-[80%] ${isUser ? "flex-row-reverse" : "flex-row"}`}>
                  {selectMode && (
                    <button
                      type="button"
                      onClick={() => toggleSelectId(msg.id)}
                      className="mt-2.5 w-5 h-5 rounded-full flex items-center justify-center shrink-0 cursor-pointer transition-colors"
                      style={{
                        backgroundColor: isSelected ? "var(--veil-accent)" : "transparent",
                        border: isSelected ? "1px solid var(--veil-accent)" : "1.5px solid var(--veil-border-strong)",
                        color: "var(--veil-accent-ink)",
                      }}
                      aria-label="选择消息"
                    >
                      {isSelected && <Check className="w-3 h-3" />}
                    </button>
                  )}

                  {!isUser && (
                    <div className="w-8 shrink-0 flex justify-center pt-0.5">
                      {isFirst ? (
                        <button
                          type="button"
                          onClick={() => handleAvatarTap(msg.id)}
                          className={`rounded-full cursor-pointer select-none focus-visible:outline-none ${nudgedMsgId === msg.id ? "veil-avatar-wobble" : ""}`}
                          aria-label={`单击查看 ${peterName} 主页，双击拍一拍`}
                          title={patEnabled ? `单击查看 ${peterName} 主页 · 双击拍一拍` : `点击查看 ${peterName} 主页`}
                        >
                          <PeterAvatar src={peterAvatarUrl} name={peterName} className="w-8 h-8 rounded-full shadow-xs" />
                        </button>
                      ) : (
                        <span className="w-8" aria-hidden="true" />
                      )}
                    </div>
                  )}

                  <div className={`flex flex-col ${isUser ? "items-end" : "items-start"} min-w-0`}>
                    <div className="relative flex items-center gap-1.5">
                      <div
                        className="relative inline-flex"
                        data-message-bubble
                        onContextMenu={handleOpenMenu}
                        onClick={bubbleClick(msg, "button, a, audio, video, input, textarea, [data-no-bubble-menu]", true)}
                      >
                        {hasReactions && msg.reactions && (
                          <div
                            className={`veil-card-strong absolute -top-3 ${isUser ? "-left-2.5" : "-right-2.5"} z-10 inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded-full`}
                            style={{ boxShadow: "0 0 0 2px var(--veil-shell-bg), 0 4px 10px -2px rgba(42, 33, 24, 0.16)" }}
                          >
                            {[...new Set(msg.reactions)].map((emoji) => {
                              const count = msg.reactions!.filter((r) => r === emoji).length;
                              return (
                                <button
                                  key={emoji}
                                  type="button"
                                  onClick={(e) => { e.stopPropagation(); onReactMessage(msg.id, msg.userReaction === emoji ? "" : emoji); }}
                                  className="px-0.5 text-[12.5px] leading-none cursor-pointer transition-transform hover:scale-120 active:scale-90"
                                  title="轻点取消此贴纸回应"
                                >
                                  {emoji}{count > 1 && <small> {count}</small>}
                                </button>
                              );
                            })}
                          </div>
                        )}

                        {albumMessages ? (
                          <div className="flex flex-col gap-1">
                            <PhotoAlbum
                              messages={albumMessages}
                              highlighted={highlightedMsgId}
                              onPhotoMenu={openMenu}
                              onPhotoSelect={selectMode ? (photo) => toggleSelectId(photo.id) : undefined}
                            />
                            {albumMessages.slice(1).map((photo) => (
                              <span
                                key={photo.id}
                                className="absolute top-1 left-1 w-px h-px pointer-events-none"
                                data-message-id={photo.id}
                                data-push-event={photo.timelineId}
                                data-read-message={photo.sender === "peter" && photo.timelineId ? photo.id : undefined}
                              />
                            ))}
                            {albumMessages.map(photo => renderCaption(mediaCaption(photo), photo))}
                          </div>
                        ) : msg.media && (msg.media.filename || msg.media.localUrl) ? (
                          <div className={`flex flex-col ${isUser ? "items-end" : "items-start"} gap-1.5`}>
                            <LiveMedia message={msg} showTranscript={transcripts.open.has(msg.id)} transcriptStatus={transcripts.status[msg.id]} />
                            {renderCaption(mediaCaption(msg))}
                          </div>
                        ) : msg.transfer || msg.gift || msg.music || msg.whisper || msg.decision ? (
                          <ArchiveMedia message={msg} peterName={peterName}
                            onOpenOriginal={() => setActiveCard({ id: msg.id, kind: msg.transfer ? "transfer" : "gift" })}
                            onReveal={() => onRevealWhisper(msg.id)} />
                        ) : msg.sticker ? (
                          <div className={`flex flex-col ${isUser ? "items-end" : "items-start"} gap-1.5`}>
                            <StickerBubble sticker={msg.sticker} />
                            {renderCaption(msg.sticker.caption || "", undefined, true)}
                          </div>
                        ) : msg.attachments?.length && !msg.content.trim() ? null : (() => {
                          const parsed = splitInlineQuote(msg.content);
                          const structuredQuote = msg.quote
                            ? {
                                id: msg.quote.id,
                                author: msg.quote.sender === "peter" ? peterName : userName,
                                preview: msg.quote.preview,
                              }
                            : parsed.quote;
                          return (
                            <div
                              data-translation-text={!isUser && !msg.recalled && showTranslation && isBubbleTranslationText(msg.content) ? msg.content : undefined}
                              className={`relative px-4 py-2.5 sm:px-4.5 sm:py-3 ${bubbleCorner(isUser, isFirst, isLast)} ${isUser ? "veil-bubble-user" : "veil-bubble-ai"} transition-all duration-150`}
                              style={bubbleStyle}
                            >
                              {structuredQuote && renderQuote(structuredQuote)}
                              <div className={`chat-bubble-content text-[14.5px] leading-[1.6] whitespace-pre-wrap break-words ${heartMessage && !translated ? "pr-4" : "pr-1"}`}>{formatBubble(parsed.body)}</div>
                              {translated && (
                                <div className={`veil-bubble-translation mt-2 pt-2 text-[13px] leading-[1.6] ${heartMessage ? "pr-4" : "pr-1"}`} style={{ borderTop: "1px solid var(--veil-hairline)", color: "var(--veil-ink-secondary)" }}>
                                  {translated}
                                </div>
                              )}
                            </div>
                          );
                        })()}
                        {!(msg.attachments?.length && !msg.content.trim()) && moodButton}
                      </div>
                      {(msg.bookmarkedByUser || msg.bookmarkedByPeter) && (
                        <span className="inline-flex items-center gap-1 self-start" style={{ color: "var(--veil-accent)" }}>
                          {msg.bookmarkedByUser && <Star size={13} aria-label="已收藏" />}
                          {msg.bookmarkedByPeter && <Heart size={13} aria-label={peterName + "收藏了这条消息"} />}
                        </span>
                      )}
                      {msg.deliveryRejected && <CircleAlert size={18} className="shrink-0" style={{ color: "var(--veil-danger)" }} aria-label="消息被拒收" />}
                    </div>

                    {!!msg.attachments?.length && (
                      <div
                        className="relative"
                        data-message-bubble
                        onContextMenu={handleOpenMenu}
                        onClick={bubbleClick(msg, "button, a, summary")}
                      >
                        <LiveAttachments message={msg} />
                        {!msg.content.trim() && moodButton}
                      </div>
                    )}
                    {msg.deliveryRejected && <span className="text-[11px] mt-1" style={VEIL_MUTED}>消息已发出，但被对方拒收了</span>}
                    {isLast && (
                      <div className={`mt-1.5 flex items-center gap-1.5 text-[11px] px-1 ${isUser ? "justify-end" : "justify-start"}`} style={{ color: "var(--veil-ink-faint)" }}>
                        <span className="font-mono-num">{receiptMessage.timestamp}</span>
                        {isUser && receiptMessage.timelineId && !receiptMessage.recalled && !receiptMessage.pending && !receiptMessage.deliveryRejected && receiptMessage.id === latestUserId && (
                          <>
                            <span aria-hidden="true">·</span>
                            <span>{isRead ? "已读" : "已送达"}</span>
                          </>
                        )}
                      </div>
                    )}
                  </div>
                </div>
              </div>
            );
          })}

          {isPeterTyping && (
            <div className="mt-4 flex items-center gap-3 veil-bubble-enter-ai">
              <PeterAvatar src={peterAvatarUrl} name={peterName} className="w-8 h-8 rounded-full shrink-0" />
              <div
                className="px-3.5 py-2.5 rounded-[20px] rounded-bl-[6px] inline-flex items-center justify-center"
                style={{ backgroundColor: "var(--veil-bubble-ai)", ...BUBBLE_GLASS_STYLE }}
                role="status"
                aria-label="正在回复"
              >
                <span className="veil-typing-dots typing-indicator" aria-hidden="true">
                  <i />
                  <i />
                  <i />
                </span>
              </div>
            </div>
          )}
          <div className="h-2" />
        </div>
      </div>

      {showScrollBottom && (
        <button
          type="button"
          onClick={() => {
            followBottom.current = true;
            scrollContainerRef.current?.scrollTo({ top: scrollContainerRef.current.scrollHeight, behavior: "smooth" });
          }}
          className="veil-card-strong veil-pop-enter veil-press absolute bottom-4 right-5 sm:right-8 z-30 w-9 h-9 rounded-full flex items-center justify-center cursor-pointer backdrop-blur-md"
          style={{ color: "var(--veil-ink-secondary)", boxShadow: "var(--veil-shadow-float)" }}
          aria-label="回到底部"
          title="回到最新消息"
        >
          <ChevronDown className="w-4 h-4" />
        </button>
      )}

      {toastText && (
        <div className="veil-toast-enter pointer-events-none absolute bottom-4 left-1/2 -translate-x-1/2 z-40">
          <div className="px-4 py-2 rounded-full text-[12px] font-medium" style={{ backgroundColor: "var(--veil-ink)", color: "var(--veil-surface-strong)", boxShadow: "var(--veil-shadow-float)" }}>
            {toastText}
          </div>
        </div>
      )}

      {liveMenuMsg && (
        <MessageActionMenu
          message={liveMenuMsg}
          anchor={menuAnchor.current}
          scrollRoot={scrollContainerRef.current}
          onClose={() => setMenuMessageId(null)}
          onReact={onReactMessage}
          onCopy={(msg) => {
            void copyText(msg.whisper?.revealed ? msg.whisper.secret : previewChatText(msg.content)).then(() => showToast("已复制到剪贴板")).catch(() => showToast("复制失败"));
          }}
          onQuote={onQuoteMessage}
          onToggleBookmark={onToggleBookmark}
          onDelete={onDeleteMessage}
          onRecall={onRecallMessage}
          alreadyAnswered={messages.some((m) => m.sender === "peter" && !!liveMenuMsg.requestId && m.requestId === liveMenuMsg.requestId)}
          onRegenerate={canRegenerate ? onRegenerateMessage : undefined}
          onToggleTranscript={(id) => void transcripts.toggle(id)}
          onToggleSelectMode={(id) => { setSelectMode(true); setSelectedIds([id]); }}
          onOpenInspector={(m, kind) => setInspector({ id: m.id, kind })}
        />
      )}

      {liveInspectorMsg && inspector && (
        <MessageInspectorModal
          message={liveInspectorMsg}
          kind={inspector.kind}
          peterName={peterName}
          peterAvatarUrl={peterAvatarUrl}
          onClose={() => setInspector(null)}
          onSaveEdit={onEditMessage}
        />
      )}

      {activeCard?.kind === "transfer" && liveCard && (
        <TransferReceiptModal message={liveCard} peterName={peterName} onDeclineCard={onDeclineCard} onClose={() => setActiveCard(null)} onAcceptTransfer={onAcceptTransfer} />
      )}
      {activeCard?.kind === "gift" && liveCard && (
        <GiftRevealModal message={liveCard} peterName={peterName} onDeclineCard={onDeclineCard} onClose={() => setActiveCard(null)} onOpenGift={onOpenGift} />
      )}

      <ChatSearchModal
        open={searchOpen}
        mode={compactMobile ? "mobile" : "desktop"}
        userName={userName}
        peterName={peterName}
        activity={chatActivity}
        initialDateKey={searchInitialDateKey}
        onClose={onToggleSearch}
        onJumpToMessage={onLocateArchive || handleJumpToMessage}
      />
    </div>
  );
}
