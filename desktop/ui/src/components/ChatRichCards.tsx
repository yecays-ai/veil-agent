import React, { useState, useEffect } from "react";
import { ArrowLeftRight, Check, ChevronDown, ChevronRight, Disc3, Eye, Sparkles, Wrench, X } from "lucide-react";
import { LiveMedia, LiveAttachments } from "./LiveMedia";
import { ModalShell } from "./OverlayShells";
import { VEIL_ACCENT_STYLE, VEIL_MUTED } from "./uiPrimitives";
import type {
  ChatMessage,
  DecisionPayload,
  GiftPayload,
  MusicPayload,
  ReasoningStep,
  StickerPayload,
  TransferPayload,
  WhisperPayload,
} from "../types/veil";

export function StickerBubble({
  sticker,
  compact = false,
  onContextMenu,
}: {
  sticker: StickerPayload;
  compact?: boolean;
  onContextMenu?: (e: React.MouseEvent) => void;
}) {
  const [historicalUrl, setHistoricalUrl] = useState("");
  useEffect(() => {
    let current = true;
    if (sticker.file)
      void window.veilDesktop.stickerUrl(sticker.file).then((v) => { if (current) setHistoricalUrl(v); }).catch(() => {});
    return () => { current = false; };
  }, [sticker.file]);
  const src = historicalUrl || sticker.url;
  const isSvg = Boolean(src && /\.svg(?:$|\?)/i.test(src));
  const imgClass = compact
    ? "w-[104px] h-[104px] object-contain drop-shadow-sm"
    : isSvg
      ? "w-[156px] max-w-[160px] max-h-[160px] h-auto object-contain drop-shadow-sm"
      : "max-w-[160px] max-h-[160px] min-w-[124px] min-h-[124px] w-auto h-auto object-contain drop-shadow-sm";
  return (
    <div onContextMenu={onContextMenu} className="relative p-1 select-none transition-transform duration-150 hover:scale-[1.03] cursor-pointer" title={sticker.label}>
      {src ? <img src={src} alt={sticker.label} loading="lazy" className={imgClass} /> : <span>{sticker.label}</span>}
    </div>
  );
}

export function ArchiveMedia({ message, fallback, peterName, onOpenOriginal, onReveal }: { message: ChatMessage; fallback?: React.ReactNode; peterName?: string; onOpenOriginal?: () => void; onReveal?: () => void }) {
  if (message.transfer && onOpenOriginal)
    return <TransferCard transfer={message.transfer} peterName={peterName} onClick={onOpenOriginal} />;
  if (message.gift && onOpenOriginal)
    return <GiftCard gift={message.gift} peterName={peterName} onClick={onOpenOriginal} />;
  if (message.whisper) return <WhisperCard whisper={message.whisper} onReveal={onReveal} />;
  if (message.decision) return <DecisionCard decision={message.decision} />;
  if (message.music) return <MusicCard music={message.music} />;
  if (message.sticker)
    return <StickerBubble sticker={message.sticker} compact onContextMenu={(e) => e.preventDefault()} />;
  if (message.media && (!fallback || message.media.filename)) return <LiveMedia message={message} compact />;
  if (message.attachments?.length) return <LiveAttachments message={message} />;
  return fallback || null;
}

function TransferCard({ transfer, peterName = "Peter", onClick }: { transfer: TransferPayload; peterName?: string; onClick: () => void }) {
  const isReceived = transfer.status === "received";
  const isReturned = transfer.status === "declined" || transfer.status === "returned";
  const statusSubtitle = isReturned
    ? "已退回"
    : isReceived
      ? transfer.direction === "to-peter" ? `${peterName} 已收下` : "你已收下"
      : transfer.note || (transfer.direction === "to-peter" ? `待 ${peterName} 收款` : "点击收下这笔转账");

  return (
    <button
      type="button"
      onClick={onClick}
      className="group/card veil-focus-ring text-left w-[252px] sm:w-[268px] rounded-[20px] overflow-hidden transition-all duration-200 hover:-translate-y-0.5 active:scale-[0.985] cursor-pointer focus-visible:outline-none focus-visible:ring-2"
      style={{
        background: isReceived
          ? "linear-gradient(135deg, rgba(208, 165, 110, 0.44) 0%, rgba(181, 138, 88, 0.34) 100%)"
          : "linear-gradient(135deg, #D59852 0%, #BD7E3B 58%, #A4672C 100%)",
        border: isReceived ? "1px solid rgba(154, 120, 74, 0.28)" : "1px solid rgba(156, 98, 40, 0.32)",
        boxShadow: isReceived
          ? "0 6px 18px -10px rgba(72, 52, 30, 0.14)"
          : "0 12px 26px -12px rgba(138, 84, 30, 0.42), inset 0 1px 0 rgba(255,255,255,0.28)",
      }}
    >
      <div className="relative px-4 pt-3.5 pb-3 flex items-center gap-3.5">
        <div
          className="pointer-events-none absolute -right-5 -top-6 w-24 h-24 rounded-full"
          style={{ background: `radial-gradient(circle, ${isReceived ? "rgba(255,255,255,0.16)" : "rgba(255,245,225,0.22)"} 0%, transparent 70%)` }}
          aria-hidden="true"
        />
        <div
          className="w-10 h-10 rounded-full flex items-center justify-center shrink-0"
          style={{
            backgroundColor: isReceived ? "rgba(138, 102, 58, 0.16)" : "rgba(255, 250, 240, 0.22)",
            border: isReceived ? "1px solid rgba(138, 102, 58, 0.24)" : "1px solid rgba(255, 250, 240, 0.36)",
            color: isReceived ? "var(--veil-ink)" : "#FFFBF3",
          }}
        >
          {isReceived ? <Check className="w-[18px] h-[18px] stroke-[2.2]" /> : <ArrowLeftRight className="w-[17px] h-[17px] stroke-[1.9]" />}
        </div>
        <div className="min-w-0 flex-1">
          <div className="font-mono-num text-[18px] font-semibold leading-tight tracking-tight" style={{ color: isReceived ? "var(--veil-ink)" : "#FFFDF8" }}>
            ¥{transfer.amount.toFixed(2)}
          </div>
          <div className="text-[12px] truncate mt-0.5" style={{ color: isReceived ? "var(--veil-ink-secondary)" : "rgba(255, 250, 240, 0.9)" }}>
            {statusSubtitle}
          </div>
        </div>
      </div>
      <div
        className="px-4 py-1.5 flex items-center justify-between text-[11px]"
        style={{
          backgroundColor: isReceived ? "rgba(255, 252, 246, 0.36)" : "rgba(84, 48, 16, 0.16)",
          borderTop: isReceived ? "1px solid rgba(138, 102, 58, 0.14)" : "1px solid rgba(255, 255, 255, 0.14)",
          color: isReceived ? "var(--veil-ink-muted)" : "rgba(255, 248, 236, 0.88)",
        }}
      >
        <span>{transfer.receipt ? "转账回执" : "VEIL 转账"}</span>
        <span className="flex items-center gap-0.5 opacity-90">
          <span>{isReturned ? "已退回" : isReceived ? "查看凭证" : "待确认"}</span>
          <ChevronRight className="w-3 h-3 transition-transform group-hover/card:translate-x-0.5" />
        </span>
      </div>
    </button>
  );
}

function ReceiptButton({ onClick, primary, children }: { onClick: () => void; primary?: boolean; children: React.ReactNode }) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={`w-full py-2.5 rounded-full font-medium cursor-pointer ${primary ? "text-[13.5px] transition-opacity hover:opacity-90" : "text-[13px]"}`}
      style={primary ? VEIL_ACCENT_STYLE : { backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-secondary)" }}
    >
      {children}
    </button>
  );
}

function ReceiptDialog({ gift = false, onClose, children }: { gift?: boolean; onClose: () => void; children: React.ReactNode }) {
  return (
    <ModalShell
      open
      onClose={onClose}
      ariaLabel={gift ? "礼物详情" : "转账凭证"}
      maxWidth={gift ? "max-w-[360px]" : "max-w-[348px]"}
      panelClassName={`rounded-[28px] p-6 ${gift ? "text-center" : ""}`}
    >
      <button
        type="button"
        onClick={onClose}
        className="absolute top-4 right-4 w-8 h-8 rounded-full flex items-center justify-center cursor-pointer"
        style={{ backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-secondary)" }}
        aria-label="关闭"
      >
        <X className="w-4 h-4" />
      </button>
      {children}
    </ModalShell>
  );
}

export function TransferReceiptModal({
  message,
  onClose,
  onAcceptTransfer,
  onDeclineCard,
  peterName = "Peter",
}: {
  message: ChatMessage;
  onClose: () => void;
  onAcceptTransfer: (messageId: string) => void;
  onDeclineCard?: (messageId: string) => void;
  peterName?: string;
}) {
  const transfer = message.transfer;
  if (!transfer) return null;
  const canAccept = transfer.direction === "from-peter" && transfer.status === "pending" && !message.deliveryRejected;
  const rows: [string, string, boolean?][] = [
    ["转账附言", transfer.note || "无附言"],
    ["发起时间", [message.dateKey, message.timestamp].filter(Boolean).join(" "), true],
  ];

  return (
    <ReceiptDialog onClose={onClose}>
      <div className="flex flex-col items-center text-center pt-2">
        <div
          className="w-13 h-13 rounded-full flex items-center justify-center mb-3"
          style={{
            background: transfer.status === "received" ? "var(--veil-accent-soft)" : "linear-gradient(135deg, #D59852, #B47434)",
            color: transfer.status === "received" ? "var(--veil-accent)" : "#FFFDF8",
          }}
        >
          {transfer.status === "received" ? <Check className="w-6 h-6" /> : <ArrowLeftRight className="w-5 h-5" />}
        </div>
        <div className="text-[12.5px]" style={VEIL_MUTED}>
          {transfer.direction === "to-peter" ? `你向 ${peterName} 转账` : `${peterName} 向你转账`}
        </div>
        <div className="font-mono-num text-[34px] font-semibold tracking-tight mt-1">¥{transfer.amount.toFixed(2)}</div>
        <div className="mt-1.5 text-[12px] font-medium" style={{ color: transfer.status === "received" ? "var(--veil-positive)" : "var(--veil-accent)" }}>
          {transfer.status === "returned" || transfer.status === "declined"
            ? "已退回"
            : transfer.status === "received"
              ? transfer.direction === "to-peter" ? `${peterName} 已收下并计入账本` : "你已收下这笔转账"
              : "等待确认收款"}
        </div>
      </div>

      <div className="mt-5 pt-4 space-y-2.5 text-[12.5px]" style={{ borderTop: "1px dashed var(--veil-border-strong)" }}>
        {rows.map(([label, value, mono]) => (
          <div key={label} className="flex items-center justify-between gap-3">
            <span style={VEIL_MUTED}>{label}</span>
            <span className={mono ? "font-mono-num" : "font-medium text-right"} style={{ color: mono ? "var(--veil-ink-secondary)" : "var(--veil-ink)" }}>
              {value}
            </span>
          </div>
        ))}
      </div>

      <div className="mt-6 space-y-2">
        {canAccept ? (
          <>
            <ReceiptButton onClick={() => { onAcceptTransfer(message.id); onClose(); }} primary>
              确认收下 ¥{transfer.amount.toFixed(2)}
            </ReceiptButton>
            {onDeclineCard && (
              <ReceiptButton onClick={() => { onDeclineCard(message.id); onClose(); }}>退回</ReceiptButton>
            )}
          </>
        ) : (
          <ReceiptButton onClick={onClose}>知道了</ReceiptButton>
        )}
      </div>
    </ReceiptDialog>
  );
}

function giftStatus(gift: GiftPayload, peterName: string) {
  const recipient = gift.direction === "to-peter" ? `${peterName} ` : "你";
  if (gift.declined || gift.opened) return recipient + (gift.declined ? "已退回" : "已收下");
  return gift.direction === "to-peter" ? `待 ${peterName} 领取` : "待领取";
}

function GiftCard({ gift, peterName = "Peter", onClick }: { gift: GiftPayload; peterName?: string; onClick: () => void }) {
  const settled = gift.opened || gift.declined;
  return (
    <button
      type="button"
      onClick={onClick}
      className="group/gift veil-focus-ring relative text-left w-[258px] sm:w-[276px] rounded-[20px] overflow-hidden transition-all duration-200 hover:-translate-y-0.5 active:scale-[0.985] cursor-pointer focus-visible:outline-none focus-visible:ring-2"
      style={{
        backgroundColor: "var(--veil-surface-strong)",
        border: settled ? "1px solid var(--veil-border)" : "1px solid var(--veil-accent)",
        boxShadow: settled ? "var(--veil-shadow-bubble)" : "0 12px 26px -14px rgba(138, 102, 54, 0.32)",
      }}
    >
      <div className="pointer-events-none absolute top-0 right-5 w-3.5 h-full opacity-25" style={{ backgroundColor: "var(--veil-accent)" }} aria-hidden="true" />
      <div className="pointer-events-none absolute top-7 left-0 right-0 h-px opacity-20" style={{ backgroundColor: "var(--veil-accent)" }} aria-hidden="true" />
      <div className="relative px-4 pt-3.5 pb-3 flex items-center gap-3.5">
        <div
          className="w-12 h-12 rounded-[15px] flex items-center justify-center shrink-0 text-[24px] leading-none select-none"
          style={{ backgroundColor: "var(--veil-accent-soft)", border: "1px solid var(--veil-hairline)" }}
        >
          {gift.emoji || "🎁"}
        </div>
        <div className="min-w-0 flex-1 pr-2">
          <span className="block text-[14px] font-semibold truncate">{gift.name}</span>
          <div className="text-[12px] line-clamp-1 mt-0.5" style={{ color: "var(--veil-ink-secondary)" }}>
            {gift.opened ? gift.note : giftStatus(gift, peterName)}
          </div>
        </div>
      </div>
      <div
        className="relative px-4 py-1.5 flex items-center justify-between text-[11px]"
        style={{ backgroundColor: "var(--veil-surface-muted)", borderTop: "1px solid var(--veil-hairline)", color: "var(--veil-ink-muted)" }}
      >
        <span className="flex items-center gap-1">
          <Sparkles className="w-3 h-3" style={{ color: "var(--veil-accent)" }} />
          <span>{gift.direction === "from-peter" ? `${peterName} 的礼物` : `送给 ${peterName} 的礼物`}</span>
        </span>
        <span className="font-medium flex items-center gap-0.5" style={{ color: settled ? "var(--veil-ink-muted)" : "var(--veil-accent)" }}>
          <span>{gift.declined ? "已退回" : gift.opened ? "已收下" : "查看礼物"}</span>
          <ChevronRight className="w-3 h-3 transition-transform group-hover/gift:translate-x-0.5" />
        </span>
      </div>
    </button>
  );
}

export function GiftRevealModal({
  message,
  onClose,
  onOpenGift,
  onDeclineCard,
  peterName = "Peter",
}: {
  message: ChatMessage;
  onClose: () => void;
  onOpenGift: (messageId: string) => void;
  onDeclineCard?: (messageId: string) => void;
  peterName?: string;
}) {
  const gift = message.gift;
  if (!gift) return null;
  const isUnwrapped = gift.opened || gift.direction === "to-peter";
  const canAccept = !isUnwrapped && !gift.declined && !message.deliveryRejected;

  return (
    <ReceiptDialog gift onClose={onClose}>
      <div className="pt-2 flex flex-col items-center">
        <div
          className="w-20 h-20 rounded-[24px] flex items-center justify-center text-[38px] leading-none transition-transform duration-300 select-none"
          style={{ backgroundColor: "var(--veil-accent-soft)", border: "1px solid var(--veil-border)", transform: isUnwrapped ? "scale(1)" : "scale(0.95)" }}
        >
          {gift.emoji || "🎁"}
        </div>
        <div className="text-[11.5px] mt-4 tracking-wide" style={VEIL_MUTED}>
          {gift.direction === "from-peter" ? `来自 ${peterName} 的礼物` : `你送给 ${peterName} 的礼物`} · <span className="font-mono-num">{message.timestamp}</span>
        </div>
        <h3 className="font-editorial text-[24px] font-medium mt-1">{gift.name}</h3>
        <div className="mt-1.5 text-[12px] font-medium" style={{ color: gift.opened ? "var(--veil-positive)" : "var(--veil-accent)" }}>
          {message.deliveryRejected ? "消息已拒收" : giftStatus(gift, peterName)}
        </div>
        {isUnwrapped ? (
          <div className="veil-card-strong w-full mt-4 p-4 rounded-[20px] text-left">
            <div className="text-[11px] font-medium mb-1.5" style={{ color: "var(--veil-accent)" }}>礼物内容</div>
            <p className="text-[14px] leading-[1.75] whitespace-pre-wrap">{gift.note}</p>
          </div>
        ) : null}
      </div>

      <div className="mt-6 space-y-2">
        {canAccept ? (
          <>
            <ReceiptButton onClick={() => onOpenGift(message.id)} primary>领取礼物</ReceiptButton>
            {onDeclineCard && <ReceiptButton onClick={() => { onDeclineCard(message.id); onClose(); }}>退回</ReceiptButton>}
          </>
        ) : (
          <ReceiptButton onClick={onClose}>{gift.opened ? "收好珍藏" : "知道了"}</ReceiptButton>
        )}
      </div>
    </ReceiptDialog>
  );
}

function MusicCard({ music }: { music: MusicPayload }) {
  return (
    <div className="veil-card-strong w-[268px] rounded-[20px] p-3.5 flex items-center gap-3">
      <div className="w-12 h-12 rounded-full grid place-items-center shrink-0" style={{ background: "var(--veil-accent-soft)", color: "var(--veil-accent)" }}>
        <Disc3 size={24} />
      </div>
      <div className="min-w-0">
        <div className="text-xs" style={VEIL_MUTED}>分享音乐</div>
        <span className="block truncate font-medium">{music.title}</span>
        <span className="text-[11px] break-all select-text">{music.url}</span>
        {music.artist && <div className="text-xs">{music.artist}</div>}
      </div>
    </div>
  );
}

function WhisperCard({ whisper, onReveal }: { whisper: WhisperPayload; onReveal?: () => void }) {
  const [localRevealed, setLocalRevealed] = useState(false);
  const revealed = onReveal ? whisper.revealed : localRevealed;
  return (
    <button
      type="button"
      onClick={onReveal || (() => setLocalRevealed((v) => !v))}
      className="text-left w-[256px] sm:w-[276px] rounded-[20px] p-4 transition-all cursor-pointer active:scale-[0.99]"
      style={{
        backgroundColor: "var(--veil-surface-strong)",
        border: revealed ? "1px solid var(--veil-border)" : "1px dashed var(--veil-accent)",
        boxShadow: "var(--veil-shadow-bubble)",
      }}
    >
      <div className="flex items-center justify-between gap-2 mb-1.5">
        <span className="text-[11px] font-medium" style={{ color: "var(--veil-accent)" }}>
          {revealed ? "已拆开的悄悄话" : "密语小纸条"}
        </span>
        {!revealed && (
          <span className="inline-flex items-center gap-1 text-[11px]" style={VEIL_MUTED}>
            <Eye className="w-3 h-3" />
            <span>轻点查看</span>
          </span>
        )}
      </div>
      <p className={`text-[13.5px] leading-[1.65] transition-all duration-300 ${revealed ? "blur-0 opacity-100" : "blur-[5px] opacity-65 select-none"}`}>
        {revealed ? whisper.secret : "•••• •••• ••••"}
      </p>
      {!revealed && whisper.hint && (
        <div className="mt-2 pt-2 text-[11.5px]" style={{ borderTop: "1px solid var(--veil-hairline)", color: "var(--veil-ink-muted)" }}>
          提示：{whisper.hint}
        </div>
      )}
    </button>
  );
}

function DecisionCard({ decision }: { decision: DecisionPayload }) {
  return (
    <div className="veil-card-strong w-[258px] sm:w-[276px] rounded-[20px] overflow-hidden" style={{ boxShadow: "var(--veil-shadow-bubble)" }}>
      <div className="px-4 pt-3.5 pb-3">
        <div className="text-[11.5px]" style={VEIL_MUTED}>{decision.question}</div>
        <div className="font-editorial text-[21px] font-medium mt-1 leading-snug" style={{ color: "var(--veil-accent)" }}>
          「{decision.result}」
        </div>
      </div>
      <div
        className="px-4 py-1.5 flex items-center justify-between text-[11px]"
        style={{ backgroundColor: "var(--veil-surface-muted)", borderTop: "1px solid var(--veil-hairline)", color: "var(--veil-ink-muted)" }}
      >
        <span>小决定抽签</span>
      </div>
    </div>
  );
}

export function ToolReasoningBlock({ steps, durationSec }: { steps: ReasoningStep[]; durationSec?: number }) {
  const [open, setOpen] = useState(false);
  const thought = steps.some((s) => s.type === "thought");
  const toolCount = steps.filter((s) => s.type === "tool").length;
  const secs = durationSec && durationSec > 0 ? Math.max(1, Math.round(durationSec)) : 0;
  const label = thought
    ? `${secs ? `思考了 ${secs} 秒` : "思考过程"}${toolCount ? ` · 用了 ${toolCount} 个工具` : ""}`
    : toolCount
      ? `用了 ${toolCount} 个工具${secs ? ` · ${secs} 秒` : ""}`
      : "思考过程";

  return (
    <div className="max-w-[calc(100vw-68px)] sm:max-w-[540px]">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[11.5px] transition-colors cursor-pointer hover:bg-black/[0.04]"
        style={{
          backgroundColor: open ? "var(--veil-accent-soft)" : "var(--veil-surface-muted)",
          color: open ? "var(--veil-accent)" : "var(--veil-ink-muted)",
        }}
      >
        <Sparkles className="w-3 h-3 shrink-0" />
        <span>{label}</span>
        <ChevronDown className={`w-3 h-3 transition-transform duration-200 ${open ? "rotate-180" : ""}`} />
      </button>

      {open && (
        <div className="veil-pop-enter veil-card mt-1.5 px-3 py-2.5 rounded-[16px] max-h-[260px] overflow-y-auto veil-scroll">
          <div className="relative pl-4 space-y-2.5">
            <div className="absolute left-[5px] top-1.5 bottom-1.5 w-px" style={{ backgroundColor: "var(--veil-hairline)" }} aria-hidden="true" />
            {steps.map((step) => {
              const isTool = step.type === "tool";
              return (
                <div key={step.id} className="relative">
                  <span
                    className="absolute -left-4 top-[6px] w-[11px] h-[11px] rounded-full flex items-center justify-center"
                    style={{
                      backgroundColor: isTool ? "var(--veil-accent-soft)" : "var(--veil-surface-strong)",
                      border: `1.5px solid ${isTool ? "var(--veil-accent)" : "var(--veil-border-strong)"}`,
                    }}
                    aria-hidden="true"
                  />
                  {isTool ? (
                    <div className="veil-card-strong inline-flex items-start gap-1.5 px-2.5 py-1.5 rounded-[12px] text-[12px] leading-relaxed" style={{ color: "var(--veil-accent)" }}>
                      <Wrench className="w-3 h-3 mt-1 shrink-0" />
                      <span className="whitespace-pre-wrap break-words">{step.text}</span>
                    </div>
                  ) : (
                    <p className="text-[12.5px] leading-relaxed whitespace-pre-wrap break-words" style={{ color: "var(--veil-ink-secondary)" }}>
                      {step.text}
                    </p>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
