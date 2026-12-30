import React from "react";
import type { ChatMessage } from "../types/veil";
import { previewChatText, splitInlineQuote } from "../liveChat";
import { LiveMedia, PhotoAlbum } from "./LiveMedia";
import { ArchiveMedia, StickerBubble } from "./ChatRichCards";
import { isBubbleTranslationText } from "./useBubbleTranslations";

function formatBubble(text: string) {
  return text.split(/(\x60{3}[\s\S]*?\x60{3})/).map((block, i) => {
    if (i % 2) {
      const code = block.slice(3, -3).replace(/^[^\n]*\n/, "").replace(/\n$/, "");
      return <pre key={i}><code>{code}</code></pre>;
    }
    const parts = block.split(/(\x60[^\x60\n]+\x60|\*\*[^*\n]+\*\*)/);
    return (
      <React.Fragment key={i}>
        {parts.map((part, j) => {
          if (!(j % 2)) return part;
          if (part.startsWith("**")) return <strong key={j}>{part.slice(2, -2)}</strong>;
          return <code key={j}>{part.slice(1, -1)}</code>;
        })}
      </React.Fragment>
    );
  });
}

const mediaCaption = (message: ChatMessage) =>
  message.media?.kind !== "voice" &&
  !message.media?.mime?.startsWith("audio/") &&
  !/^\[(?:图片|视频|PDF|文件|voice message)\]$/i.test(message.content.trim())
    ? previewChatText(message.content)
    : "";

function bubbleCorner(isUser: boolean, first: boolean, last: boolean) {
  if (first && last) return isUser ? "rounded-[20px] rounded-br-[6px]" : "rounded-[20px] rounded-bl-[6px]";
  if (first) return isUser ? "rounded-[20px] rounded-br-[8px]" : "rounded-[20px] rounded-bl-[8px]";
  if (last) return isUser ? "rounded-[20px] rounded-tr-[8px] rounded-br-[6px]" : "rounded-[20px] rounded-tl-[8px] rounded-bl-[6px]";
  return isUser ? "rounded-[20px] rounded-r-[8px]" : "rounded-[20px] rounded-l-[8px]";
}

interface BubbleProps {
  compact: boolean;
  msg: ChatMessage;
  album?: ChatMessage[];
  isFirst: boolean;
  isLast: boolean;
  hasHeart: boolean;
  peterName: string;
  userName: string;
  translated?: string;
  showTranslation: boolean;
  showTranscript: boolean;
  transcriptStatus?: string;
  highlighted: string | null;
  onPhotoMenu: (message: ChatMessage, event: React.MouseEvent, anchor: HTMLElement) => void;
  onPhotoSelect?: (photo: ChatMessage) => void;
  onLocateArchive: (id: string) => void;
  onOpenCard: (id: string) => void;
  onRevealWhisper: (id: string) => void;
}

export function MessageBubble({
  compact, msg, album, isFirst, isLast, hasHeart, peterName, userName, translated, showTranslation,
  showTranscript, transcriptStatus, highlighted, onPhotoMenu, onPhotoSelect,
  onLocateArchive, onOpenCard, onRevealWhisper,
}: BubbleProps) {
  const isUser = msg.sender === "user";
  const bubbleClass = isUser ? "veil-bubble-user" : "veil-bubble-ai";
  function renderQuote(quote?: ChatMessage["quote"] | { author: string; preview: string }) {
    if (!quote) return null;
    const { preview } = quote;
    const id = "id" in quote ? quote.id : undefined;
    const author = "author" in quote ? quote.author : quote.sender === "peter" ? peterName : quote.sender === "user" ? userName : "引用";
    const inner = <><strong>{author}</strong><span>{preview}</span></>;
    return id ? (
      <button type="button" className="veil-quote-block cursor-pointer" onClick={() => onLocateArchive(id)}>
        {inner}
      </button>
    ) : <span className="veil-quote-block">{inner}</span>;
  }

  function caption(message: ChatMessage) {
    const sticker = message.sticker;
    const text = sticker ? sticker.caption || "" : mediaCaption(message);
    if (!text && !message.quote) return null;
    const parsed = sticker ? {body: text, quote: undefined} : splitInlineQuote(text);
    return (
      <div key={message.id} onContextMenu={album ? e => onPhotoMenu(message, e, e.currentTarget) : undefined}
        className={`relative px-4 py-2.5 ${bubbleCorner(isUser, true, true)} ${bubbleClass}`}>
        {renderQuote(message.quote ?? parsed.quote)}
        {parsed.body && <p className="text-[14.5px] leading-[1.6] whitespace-pre-wrap break-words">{parsed.body}</p>}
      </div>
    );
  }

  const column = isUser ? "flex flex-col items-end gap-1.5" : "flex flex-col items-start gap-1.5";
  if (album) return (
    <div className={column}>
      <PhotoAlbum messages={album} highlighted={highlighted} onPhotoMenu={onPhotoMenu} onPhotoSelect={onPhotoSelect} />
      {album.slice(1).map((photo) => (
        <span
          key={photo.id}
          className="absolute top-1 left-1 w-px h-px pointer-events-none"
          data-message-id={photo.id}
          data-push-event={photo.timelineId}
          data-read-message={photo.sender === "peter" && photo.timelineId ? photo.id : undefined}
        />
      ))}
      {album.map(caption)}
    </div>
  );
  if (msg.media && (msg.media.filename || msg.media.localUrl)) return (
    <div className={column}>
      <LiveMedia message={msg} showTranscript={showTranscript} transcriptStatus={transcriptStatus} />
      {caption(msg)}
    </div>
  );
  if (msg.transfer || msg.gift || msg.music || msg.whisper || msg.decision) return (
    <ArchiveMedia message={msg} peterName={peterName}
      onOpenOriginal={() => onOpenCard(msg.id)} onReveal={() => onRevealWhisper(msg.id)} />
  );
  if (msg.sticker) return (
    <div className={column}>
      <StickerBubble sticker={msg.sticker} />
      {caption(msg)}
    </div>
  );
  if (msg.attachments?.length && !msg.content.trim()) return null;

  const parsed = splitInlineQuote(msg.content);
  const inset = compact ? "" : "pr-1";
  return (
    <div data-translation-text={showTranslation && isBubbleTranslationText(msg.content) ? msg.content : undefined}
      className={`relative ${compact ? "px-3 py-[7px]" : "px-4 py-2.5 sm:px-4.5 sm:py-3"} ${bubbleCorner(isUser, isFirst, isLast)} ${bubbleClass} transition-all duration-150`}>
      {renderQuote(msg.quote ?? parsed.quote)}
      <div className={`chat-bubble-content whitespace-pre-wrap break-words ${compact ? "leading-[1.4]" : "leading-[1.6]"} ${hasHeart && !translated ? "pr-4" : inset}`}>
        {formatBubble(parsed.body)}
      </div>
      {translated && (
        <div
          className={`veil-bubble-translation text-[13px] text-ink-secondary ${compact ? "mt-1 leading-[1.4]" : "mt-2 pt-2 border-t border-hairline leading-[1.6]"} ${hasHeart ? "pr-4" : inset}`}
        >
          {translated}
        </div>
      )}
    </div>
  );
}
