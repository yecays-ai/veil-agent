import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { ChatMessage } from "../types/veil";

export function useChatScroll(
  messages: ChatMessage[],
  isPeterTyping: boolean,
  jumpToMessageId?: string | null,
  onClearJumpToMessage?: () => void,
) {
  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const followBottom = useRef(true);
  const highlightTimer = useRef<number | undefined>(undefined);
  const [highlightedMsgId, setHighlightedMsgId] = useState<string | null>(null);
  const [showScrollBottom, setShowScrollBottom] = useState(false);

  useEffect(() => () => window.clearTimeout(highlightTimer.current), []);

  function onScroll() {
    const el = scrollContainerRef.current;
    if (!el) return;
    followBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight <= 120;
    setShowScrollBottom(!followBottom.current);
  }

  function scrollToBottom() {
    followBottom.current = true;
    const el = scrollContainerRef.current;
    if (el) el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  }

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

  return { scrollContainerRef, onScroll, scrollToBottom, showScrollBottom, highlightedMsgId, handleJumpToMessage };
}
