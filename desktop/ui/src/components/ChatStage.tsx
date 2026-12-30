import React, { useEffect, useRef, useState } from "react";
import { ChevronDown, Check, CircleAlert, Info, Heart, Star } from "lucide-react";
import { ChatMessage } from "../types/veil";
import { LiveAttachments, photoGroup, useVoiceTranscripts } from "./LiveMedia";
import { copyText, isConversationMessage, previewChatText } from "../liveChat";
import { MessageBubble } from "./MessageBubble";
import { CharacterAvatar, ProfileSoftIcon } from "./icons/VeilIcons";
import { ChatHeader, type ChatHeaderProps } from "./ChatHeader";
import {
  ApprovalCard,
  ApprovalReceiptModal,
  ArchiveMedia,
  buildApprovalCards,
  GiftRevealModal,
  ToolReasoningBlock,
  TransferReceiptModal,
} from "./ChatRichCards";
import { MessageActionMenu, MessageInspectorKind, MessageInspectorModal } from "./MessageActionMenu";
import { ChatSearchModal } from "./ChatSearchModal";
import { useChatScroll } from "./useChatScroll";
import { useReadReceipts } from "./useReadReceipts";
import { useBubbleTranslations } from "./useBubbleTranslations";
import type { Approval } from "./PendingApprovals";

function selectable(message: ChatMessage) {
  return isConversationMessage(message) && !message.pending && !message.pendingVoice;
}

function findLastMessage(messages: ChatMessage[], predicate: (m: ChatMessage) => boolean) {
  for (let i = messages.length - 1; i >= 0; i--) if (predicate(messages[i])) return messages[i];
  return undefined;
}

interface ChatStageProps extends ChatHeaderProps {
  messages: ChatMessage[];
  arrivalReady: boolean;
  approvals?: Approval[];
  approvalError?: string;
  approvalTarget?: string | null;
  onDecideApproval?: (id: string, decision: "approved" | "denied") => Promise<void>;
  onOpenLifeRecord: (id: string) => void;
  onUndoCalendar: (id: string) => void;
  showTranslation: boolean;
  translationRevision?: string;
  isPeterTyping: boolean;
  archiveRevision: number;
  onToggleBookmark: (messageId: string, favorite: boolean) => Promise<boolean>;
  pendingApprovalId?: number | null;
  onAnswerApproval: (id: number, answer: "y" | "n") => Promise<void>;
  onQuoteMessage: (message: ChatMessage) => void;
  onReactMessage: (messageId: string, emoji: string) => void;
  onDeleteMessage: (messageId: string | string[]) => void;
  onRecallMessage?: (messageId: string) => void;
  onRegenerateMessage?: (messageId: string) => void;
  onRevealWhisper: (messageId: string) => void;
  onNudgePeter: () => Promise<boolean>;
  jumpToMessageId?: string | null;
  onLocateArchive: (id: string) => void;
  onClearJumpToMessage?: () => void;
  searchInitialDateKey?: string | null;
  userName?: string;
  patEnabled?: boolean;
}

function useAvatarTap({messages, patEnabled, onNudgePeter, onOpenPeterProfile}: ChatStageProps) {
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
  const lastTap = useRef<{id: string; timer: number} | null>(null);
  useEffect(() => () => window.clearTimeout(lastTap.current?.timer), []);

  function handleAvatarTap(id: string) {
    window.clearTimeout(lastTap.current?.timer);
    if (lastTap.current?.id === id && patEnabled) {
      lastTap.current = null;
      tappedAvatar.current = id;
      void onNudgePeter().then(ok => {
        if (!ok && tappedAvatar.current === id) tappedAvatar.current = null;
      });
      return;
    }
    const timer = window.setTimeout(() => {
      lastTap.current = null;
      onOpenPeterProfile?.();
    }, 280);
    lastTap.current = {id, timer};
  }
  return {activePat, nudgedMsgId, handleAvatarTap};
}

function Notice({msg, activePat, peterName, peterAvatarUrl, onOpenLifeRecord, onUndoCalendar}:
  Pick<ChatStageProps, "peterName" | "peterAvatarUrl" | "onOpenLifeRecord" | "onUndoCalendar"> &
  {msg: ChatMessage; activePat: string | null}) {
  const { life } = msg;
  const undo = life?.undo;
  return (
    <div data-message-id={msg.id} data-push-event={msg.timelineId} className="my-4 flex flex-col items-center justify-center gap-1.5 select-none">
      <span className="font-mono-num text-[11px] text-ink-faint">{msg.timestamp}</span>
      <div
        className="veil-card-strong inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-full text-[12px]"
        style={{ color: "var(--veil-ink-secondary)", boxShadow: "var(--veil-shadow-bubble)" }}
      >
        {msg.pat ? (
          <span className={`w-6 h-6 rounded-full shrink-0 ${activePat === msg.id ? "veil-avatar-wobble" : ""}`}>
            {msg.pat.actor === "user"
              ? <CharacterAvatar src={peterAvatarUrl} name={peterName} className="w-6 h-6 rounded-full" />
              : <ProfileSoftIcon className="w-6 h-6" />}
          </span>
        ) : (
          <Info className="w-3.5 h-3.5 shrink-0 text-ink-muted" />
        )}
        <span>
          {msg.pat ? `${msg.pat.actor === "user" ? "你" : peterName}${msg.pat.body}` : msg.content}
          {life && <button type="button" className="ml-2 underline cursor-pointer" onClick={() => onOpenLifeRecord(life.id)}>查看</button>}
          {undo && <button type="button" className="ml-2 underline cursor-pointer" onClick={() => onUndoCalendar(undo)}>撤销</button>}
        </span>
      </div>
    </div>
  );
}

export function ChatStage(props: ChatStageProps) {
  const {
    messages, arrivalReady, approvals = [], approvalError, approvalTarget, onDecideApproval,
    showTranslation, isPeterTyping, searchOpen,
    onToggleSearch, archiveRevision, onToggleBookmark, onQuoteMessage, onReactMessage,
    onDeleteMessage, onRecallMessage, onRegenerateMessage, onRevealWhisper, jumpToMessageId, onLocateArchive,
    onClearJumpToMessage, searchInitialDateKey, compactMobile = false,
    userName = "用户", peterName = "角色", peterAvatarUrl, patEnabled,
  } = props;
  const {activePat, nudgedMsgId, handleAvatarTap} = useAvatarTap(props);
  const latestUserId = findLastMessage(messages, (m) => m.sender === "user" && isConversationMessage(m))?.id;
  const [menuMessageId, setMenuMessageId] = useState<string | null>(null);
  const [inspector, setInspector] = useState<{ id: string; kind: MessageInspectorKind } | null>(null);
  const [activeCardId, setActiveCardId] = useState<string | null>(null);
  const [activeApprovalKey, setActiveApprovalKey] = useState<string | null>(null);
  const [localDecisions, setLocalDecisions] = useState<Record<string, "approved" | "denied">>({});
  useEffect(() => {
    if (approvalTarget) {
      document.querySelector<HTMLElement>(`[data-approval-id="${CSS.escape(approvalTarget)}"]`)?.scrollIntoView({ block: "nearest" });
    }
  }, [approvalTarget, approvals.length]);
  const [selectMode, setSelectMode] = useState(false);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [bookmarking, setBookmarking] = useState(false);
  useEffect(() => {
    if (!selectMode || !selectedIds.length) return;
    const available = new Set(messages.filter(selectable).map((m) => m.id));
    const remaining = selectedIds.filter((id) => available.has(id));
    if (remaining.length !== selectedIds.length) {
      setSelectedIds(remaining);
      if (!remaining.length) setSelectMode(false);
    }
  }, [messages, selectMode, selectedIds]);
  const [toastText, setToastText] = useState<string | null>(null);

  const { scrollContainerRef, onScroll, scrollToBottom, showScrollBottom, highlightedMsgId } =
    useChatScroll(messages, isPeterTyping, jumpToMessageId, onClearJumpToMessage);
  useReadReceipts(scrollContainerRef, messages);
  const translations = useBubbleTranslations(scrollContainerRef, messages, showTranslation, props.translationRevision);
  const transcripts = useVoiceTranscripts(messages);
  const menuAnchor = useRef<HTMLElement | null>(null);
  const toastTimer = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(toastTimer.current), []);
  const arrivals = useRef<Map<string, number> | null>(null);
  const animatedDraft = useRef("");
  if (!arrivalReady) arrivals.current = null;
  else {
    const prior = arrivals.current, until = Date.now() + 450;
    arrivals.current = new Map(messages.map(m => [
      m.id, prior?.get(m.id) ?? (!prior || animatedDraft.current === m.id ? 0 : until),
    ]));
  }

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
  const toggleSelectId = (id: string) => {
    if (!bookmarking) setSelectedIds((prev) => (prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id]));
  };
  async function bookmarkSelected() {
    setBookmarking(true);
    const eligible = new Set(messages.filter((m) => !m.recalled && !m.bookmarkedByUser).map((m) => m.id));
    const remaining = selectedIds.filter((id) => eligible.has(id));
    while (remaining.length && await onToggleBookmark(remaining[0], true)) remaining.shift();
    setBookmarking(false);
    setSelectedIds(remaining);
    setSelectMode(remaining.length > 0);
    showToast(remaining.length ? `还有 ${remaining.length} 条未收藏` : "已收藏");
  }
  const bubbleClick = (msg: ChatMessage, ignore: string, mainBubble = false) => {
    if (!compactMobile && !(mainBubble && selectMode)) return;
    return (e: React.MouseEvent<HTMLElement>) => {
      if ((e.target as HTMLElement | null)?.closest(ignore)) return;
      if (selectMode) {
        if (selectable(msg)) toggleSelectId(msg.id);
        return;
      }
      if (mainBubble && window.getSelection?.()?.toString().trim()) return;
      openMenu(msg, e, e.currentTarget);
    };
  };
  function copyMessage(msg: ChatMessage) {
    void copyText(msg.whisper?.revealed ? msg.whisper.secret : previewChatText(msg.content))
      .then(() => showToast("已复制到剪贴板")).catch(() => showToast("复制失败"));
  }

  const liveMenuMsg = messages.find((m) => m.id === menuMessageId);
  const latestTurn = findLastMessage(messages, (m) => isConversationMessage(m) && !m.recalled && !m.transfer && !m.gift);
  const canRegenerate = latestTurn?.sender === "peter" && liveMenuMsg?.sender === "peter" &&
    !!latestTurn.requestId && latestTurn.requestId === liveMenuMsg.requestId && !liveMenuMsg.recalled &&
    latestTurn.inputMessageIds?.length === liveMenuMsg.inputMessageIds?.length &&
    (latestTurn.inputMessageIds ?? []).every((id, i) => id === liveMenuMsg.inputMessageIds?.[i]) &&
    !liveMenuMsg.autonomous && !liveMenuMsg.deliveryRejected && !liveMenuMsg.transfer && !liveMenuMsg.gift &&
    messages.some((m) => m.sender === "user" && !m.recalled && !m.deliveryRejected &&
      (liveMenuMsg.inputMessageIds?.length ? m.id === liveMenuMsg.inputMessageIds[0] : m.requestId === liveMenuMsg.requestId));
  const liveInspectorMsg = messages.find((m) => m.id === inspector?.id);
  const liveCard = messages.find((m) => m.id === activeCardId);
  const { cards: approvalCards, orphans: orphanCards } = buildApprovalCards(
    messages, approvals, props.pendingApprovalId, localDecisions,
    async (id, accept) => {
      const decision = accept ? "approved" : "denied";
      await onDecideApproval?.(id, decision);
      setLocalDecisions((old) => ({ ...old, [id]: decision }));
    },
    async (id, accept) => {
      await props.onAnswerApproval(id, accept ? "y" : "n");
      setLocalDecisions((old) => ({ ...old, [`live:${id}`]: accept ? "approved" : "denied" }));
    },
  );
  const activeApproval = activeApprovalKey ? approvalCards.get(activeApprovalKey) : undefined;

  return (
    <div className="veil-chat-stage flex-1 flex flex-col min-h-0 relative">
      <ChatHeader {...props} />

      <div className="veil-chat-header-extras">
      {selectMode && (
        <div className="px-4 sm:px-8 pb-2 shrink-0">
          <div className="veil-card-strong max-w-[820px] mx-auto px-3 py-2 rounded-2xl flex flex-wrap gap-2 items-center justify-between text-[12.5px]">
            <span>已选择 <span className="font-mono-num font-semibold">{selectedIds.length}</span> 条消息</span>
            <fieldset disabled={bookmarking} className="flex items-center gap-3 disabled:opacity-60">
              <button type="button" onClick={() => {
                const ids = messages.filter(selectable).map((m) => m.id);
                setSelectedIds(ids.slice(-100));
                if (ids.length > 100) showToast("每次最多选择 100 条消息");
              }} className="cursor-pointer text-ink-muted">全选</button>
              <button type="button" disabled={!selectedIds.length} onClick={bookmarkSelected}
                className="font-medium cursor-pointer disabled:opacity-40 text-[var(--veil-accent)]">批量收藏</button>
              <button type="button" disabled={!selectedIds.length || selectedIds.length > 100 ||
                  messages.some(m => m.pending && selectedIds.includes(m.id))}
                onClick={() => onDeleteMessage(selectedIds)}
                className="font-medium cursor-pointer disabled:opacity-40 text-[var(--veil-danger)]">批量删除</button>
              <button type="button" onClick={() => { setSelectMode(false); setSelectedIds([]); }} className="cursor-pointer text-ink-muted">
                完成
              </button>
            </fieldset>
          </div>
        </div>
      )}

      </div>

      <div
        ref={scrollContainerRef}
        onScroll={onScroll}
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

            if (msg.deliveryRejected === "unsent")
              return (
                <div key={msg.id} data-message-id={msg.id} className="self-end max-w-[85%] my-2 select-text whitespace-pre-wrap break-words">
                  {msg.whisper ? <ArchiveMedia message={msg} peterName={peterName} onReveal={() => onRevealWhisper(msg.id)} /> : previewChatText(msg.content)}
                  <div className="flex gap-3 text-[12px] mt-1 text-danger">
                    未发送，可复制后重发
                    {(!msg.whisper || msg.whisper.revealed) && <button type="button" onClick={() => copyMessage(msg)}>复制正文</button>}
                    <button type="button" onClick={() => onDeleteMessage(msg.id)}>删除</button>
                  </div>
                </div>
              );
            if (msg.reasoningSteps?.length)
              return (
                <div key={msg.id} className="pl-11 mt-2 -mb-0.5">
                  <ToolReasoningBlock steps={msg.reasoningSteps} durationSec={msg.reasoningDurationSec} />
                </div>
              );

            const approvalCard = approvalCards.get(msg.id);
            if (approvalCard) {
              return (
                <div
                  key={msg.id}
                  data-message-id={msg.id}
                  data-push-event={msg.timelineId}
                  className={approvalCard.receipt ? "self-end max-w-[85%] my-2 flex flex-col items-end" : "my-2 pl-11 min-w-0 flex flex-col items-start"}
                >
                  <ApprovalCard card={approvalCard} onClick={() => setActiveApprovalKey(approvalCard.key)} />
                  {msg.timestamp && <span className="font-mono-num text-[11px] text-ink-faint mt-1 px-1">{msg.timestamp}</span>}
                </div>
              );
            }
            if (msg.sender === "system" || msg.kind === "system")
              return <Notice key={msg.id} msg={msg} activePat={activePat} peterName={peterName} peterAvatarUrl={peterAvatarUrl}
                onOpenLifeRecord={props.onOpenLifeRecord} onUndoCalendar={props.onUndoCalendar} />;

            const prev = messages[index - 1], next = messages[end];
            const prevIsReasoning = Boolean(prev?.reasoningSteps?.length);
            const isFirst = !prev || prev.sender !== msg.sender || !isConversationMessage(prev);
            const isLast = !next || next.sender !== msg.sender || !isConversationMessage(next);
            const isUser = msg.sender === "user";
            const isFreshLive = (arrivals.current?.get(msg.id) || 0) > Date.now();
            const isSelected = selectedIds.includes(msg.id);
            const isHighlighted = highlightedMsgId === msg.id || !!albumMessages?.some((p) => p.id === highlightedMsgId);
            const hasReactions = Boolean(msg.reactions?.length);
            let spacing = hasReactions ? "mt-3" : "mt-1.5";
            if (isFirst) spacing = "mt-5 first:mt-0";
            if (prevIsReasoning) spacing = "mt-1";
            const handleOpenMenu = (e: React.MouseEvent) => openMenu(msg, e, e.currentTarget as HTMLElement);
            const translate = !isUser && !msg.recalled && showTranslation;
            const heartMessage = msg.hasHeart ? msg : albumMessages?.find((photo) => photo.hasHeart);
            const moodButton = !isUser && heartMessage && (
              <button
                type="button"
                onClick={(e) => { e.stopPropagation(); setInspector({ id: heartMessage.id, kind: "mood" }); }}
                className="absolute bottom-1.5 right-1.5 w-5 h-5 rounded-full flex items-center justify-center cursor-pointer group/dot z-10"
                title={`${peterName} 的心情`}
                aria-label={`偷看 ${peterName} 写下的心情`}
              >
                <span className="w-[5.5px] h-[5.5px] rounded-full transition-transform duration-150 group-hover/dot:scale-150" style={{ backgroundColor: "var(--veil-accent)", opacity: 0.72 }} />
              </button>
            );
            return (
              <div
                key={msg.id}
                data-message-id={msg.id}
                onAnimationStart={msg.pending ? e => {
                  if (e.target === e.currentTarget) animatedDraft.current = msg.id;
                } : undefined}
                data-push-event={msg.timelineId}
                data-read-message={msg.sender === "peter" && msg.timelineId && !msg.recalled ? msg.id : undefined}
                className={[
                  "group flex flex-col rounded-[24px] transition-all duration-300",
                  isUser ? "items-end" : "items-start",
                  spacing,
                  isFreshLive && (isUser ? "veil-bubble-enter-user" : "veil-bubble-enter-ai"),
                  isHighlighted && "px-2.5 py-2 -mx-2.5",
                ].filter(Boolean).join(" ")}
                style={isHighlighted ? { backgroundColor: "var(--veil-accent-soft)", boxShadow: "0 0 0 1.5px var(--veil-accent)" } : undefined}
              >
                <div className={`flex items-start gap-3 max-w-[92%] sm:max-w-[80%] ${isUser ? "flex-row-reverse" : "flex-row"}`}>
                  {selectMode && selectable(msg) && (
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
                          <CharacterAvatar src={peterAvatarUrl} name={peterName} className="w-8 h-8 rounded-full shadow-xs" />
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

                        <MessageBubble msg={msg} album={albumMessages} isFirst={isFirst} isLast={isLast} hasHeart={!!heartMessage}
                          peterName={peterName} userName={userName} onLocateArchive={onLocateArchive}
                          onOpenCard={setActiveCardId} onRevealWhisper={onRevealWhisper}
                          showTranslation={translate} translated={translate ? translations.get(msg.content)?.text : undefined}
                          showTranscript={transcripts.open.has(msg.id)} transcriptStatus={transcripts.status[msg.id]}
                          highlighted={highlightedMsgId} onPhotoMenu={openMenu}
                          onPhotoSelect={selectMode ? photo => toggleSelectId(photo.id) : undefined} />
                        {!(msg.attachments?.length && !msg.content.trim()) && moodButton}
                      </div>
                      {(msg.bookmarkedByUser || msg.bookmarkedByPeter) && (
                        <span className="inline-flex items-center gap-1 self-start text-accent">
                          {msg.bookmarkedByUser && <Star size={13} aria-label="已收藏" />}
                          {msg.bookmarkedByPeter && <Heart size={13} aria-label={peterName + "收藏了这条消息"} />}
                        </span>
                      )}
                      {msg.deliveryRejected && <CircleAlert size={18} className="shrink-0 text-danger" aria-label="消息被拒收" />}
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
                    {msg.deliveryRejected && <span className="text-[11px] mt-1 text-ink-muted">消息已发出，但被对方拒收了</span>}
                    {isLast && (
                      <div className={`mt-1.5 flex items-center gap-1.5 text-[11px] px-1 ${isUser ? "justify-end" : "justify-start"}`} style={{ color: "var(--veil-ink-faint)" }}>
                        <span className="font-mono-num">{receiptMessage.timestamp}</span>
                        {isUser && receiptMessage.timelineId && !receiptMessage.recalled && !receiptMessage.pending && !receiptMessage.deliveryRejected && receiptMessage.id === latestUserId && (
                          <>
                            <span aria-hidden="true">·</span>
                            <span>{receiptMessage.read ? "已读" : "已送达"}</span>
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
              <CharacterAvatar src={peterAvatarUrl} name={peterName} className="w-8 h-8 rounded-full shrink-0" />
              <div
                className="veil-typing px-3.5 py-2.5 rounded-[20px] rounded-bl-[6px] inline-flex items-center justify-center"
                style={{ backgroundColor: "var(--veil-bubble-ai)" }}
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
          {(orphanCards.length > 0 || approvalError) && (
            <div className="my-2 pl-11 min-w-0 space-y-2 flex flex-col items-start">
              {approvalError && <p className="text-xs text-danger">{approvalError}</p>}
              {orphanCards.map((card) => (
                <ApprovalCard key={card.key} card={card} onClick={() => setActiveApprovalKey(card.key)} />
              ))}
            </div>
          )}
          <div className="h-2" />
        </div>
      </div>

      {showScrollBottom && (
        <button
          type="button"
          onClick={scrollToBottom}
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
          onCopy={copyMessage}
          onQuote={onQuoteMessage}
          onToggleBookmark={(id) => void onToggleBookmark(id, !liveMenuMsg.bookmarkedByUser)}
          onDelete={onDeleteMessage}
          onRecall={onRecallMessage}
          alreadyAnswered={messages.some((m) => m.sender === "peter" &&
            (m.inputMessageIds?.length ? m.inputMessageIds.includes(liveMenuMsg.id) : (!!liveMenuMsg.requestId && m.requestId === liveMenuMsg.requestId)))}
          onRegenerate={canRegenerate ? onRegenerateMessage : undefined}
          onToggleTranscript={(id) => void transcripts.toggle(id)}
          onToggleSelectMode={(id) => { setSelectMode(true); setSelectedIds([id]); }}
          onOpenInspector={(m, kind) => setInspector({ id: m.id, kind })}
        />
      )}

      {liveInspectorMsg && inspector && (
        <MessageInspectorModal
          key={inspector.id}
          message={liveInspectorMsg}
          kind={inspector.kind}
          peterName={peterName}
          peterAvatarUrl={peterAvatarUrl}
          onClose={() => setInspector(null)}
        />
      )}

      {liveCard?.transfer && (
        <TransferReceiptModal message={liveCard} peterName={peterName} onClose={() => setActiveCardId(null)} />
      )}
      {liveCard?.gift && (
        <GiftRevealModal message={liveCard} peterName={peterName} onClose={() => setActiveCardId(null)} />
      )}
      {activeApproval && (
        <ApprovalReceiptModal card={activeApproval} onClose={() => setActiveApprovalKey(null)} />
      )}

      <ChatSearchModal
        open={searchOpen}
        revision={archiveRevision}
        mode={compactMobile ? "mobile" : "desktop"}
        userName={userName}
        peterName={peterName}
        activity={props.together.activity}
        initialDateKey={searchInitialDateKey}
        onClose={onToggleSearch}
        onJumpToMessage={onLocateArchive}
      />
    </div>
  );
}
