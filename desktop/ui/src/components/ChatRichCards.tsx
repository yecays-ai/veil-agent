import React, { useState, useEffect } from "react";
import { ArrowLeftRight, Check, ChevronDown, ChevronRight, Disc3, Eye, ShieldCheck, Sparkles, Wrench, X } from "lucide-react";
import { LiveMedia, LiveAttachments } from "./LiveMedia";
import { ModalShell } from "./OverlayShells";
import { api } from "../liveChat";
import { CloseButton, formatShortTime, useAsyncTask, VEIL_ACCENT_STYLE } from "./uiPrimitives";
import type { Approval } from "./PendingApprovals";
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

export function StickerImage({ sticker, className }: { sticker: StickerPayload; className: string }) {
  const [src, setSrc] = useState<string | null>();
  useEffect(() => {
    let current = true;
    if (sticker.file) {
      void window.veilDesktop.stickerUrl(sticker.file).then(
        (url) => { if (current) setSrc(url); },
        () => { if (current) setSrc(null); },
      );
    }
    return () => { current = false; };
  }, [sticker.file]);
  if (src) return <img src={src} alt={sticker.label} loading="lazy" className={className} onError={() => setSrc(null)} />;
  if (sticker.file && src === undefined) return null;
  return <span>{sticker.label}（图片不可用）</span>;
}

export function StickerBubble({
  sticker,
  compact = false,
  onContextMenu,
}: {
  sticker: StickerPayload;
  compact?: boolean;
  onContextMenu?: (e: React.MouseEvent) => void;
}) {
  const isSvg = sticker.file?.endsWith(".svg");
  const imgClass = compact
    ? "w-[104px] h-[104px] object-contain drop-shadow-sm"
    : isSvg
      ? "w-[156px] max-w-[160px] max-h-[160px] h-auto object-contain drop-shadow-sm"
      : "max-w-[160px] max-h-[160px] min-w-[124px] min-h-[124px] w-auto h-auto object-contain drop-shadow-sm";
  return (
    <div onContextMenu={onContextMenu} className="relative p-1 select-none transition-transform duration-150 hover:scale-[1.03] cursor-pointer" title={sticker.label}>
      <StickerImage key={sticker.file} sticker={sticker} className={imgClass} />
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

function transferStatus(transfer: TransferPayload, peterName: string) {
  if (transfer.status === "pending") return "等待确认收款";
  if (transfer.status !== "received") return "已退回";
  return transfer.direction === "to-peter" ? `${peterName} 已收下` : "你已收下";
}

function TransactionCardShell(props: {
  settled?: boolean;
  icon: React.ReactNode;
  title: React.ReactNode;
  subtitle: string;
  footerLeft: string;
  footerRight: string;
  approvalId?: string;
  onClick: () => void;
}) {
  const { settled = false } = props;
  return (
    <button
      type="button"
      onClick={props.onClick}
      data-approval-id={props.approvalId}
      data-settled={settled || undefined}
      className="group/card veil-transaction-card veil-focus-ring text-left max-w-full w-[252px] sm:w-[268px] rounded-[20px] overflow-hidden transition-all duration-200 hover:-translate-y-0.5 active:scale-[0.985] cursor-pointer focus-visible:outline-none focus-visible:ring-2"
    >
      <div className="relative px-4 pt-3.5 pb-3 flex items-center gap-3.5">
        {!settled && (
          <div
            className="pointer-events-none absolute -right-5 -top-6 w-24 h-24 rounded-full"
            style={{ background: "radial-gradient(circle, rgba(255,255,255,0.16), transparent 70%)" }}
            aria-hidden="true"
          />
        )}
        <div className="veil-transaction-icon w-10 h-10 rounded-full flex items-center justify-center shrink-0">
          {props.icon}
        </div>
        <div className="min-w-0 flex-1">
          {props.title}
          <div className="text-[12px] truncate mt-0.5 text-ink-secondary">{props.subtitle}</div>
        </div>
      </div>
      <div className="veil-transaction-footer px-4 py-1.5 flex items-center justify-between text-[11px]">
        <span>{props.footerLeft}</span>
        <span className="flex items-center gap-0.5 opacity-90">
          <span>{props.footerRight}</span>
          <ChevronRight className="w-3 h-3 transition-transform group-hover/card:translate-x-0.5" />
        </span>
      </div>
    </button>
  );
}

function TransferCard({ transfer, peterName = "角色", onClick }: { transfer: TransferPayload; peterName?: string; onClick: () => void }) {
  const isReceived = transfer.status === "received";
  const pending = transfer.status === "pending";
  const prompt = transfer.direction === "to-peter" ? `待 ${peterName} 收款` : "待收款";
  const subtitle = pending ? transfer.note || prompt : transferStatus(transfer, peterName);

  return (
    <TransactionCardShell
      settled={!pending}
      onClick={onClick}
      icon={isReceived ? <Check className="w-[18px] h-[18px] stroke-[2.2]" /> : transfer.status === "declined" || transfer.status === "returned" ? <X className="w-[18px] h-[18px] stroke-[2]" /> : <ArrowLeftRight className="w-[17px] h-[17px] stroke-[1.9]" />}
      title={<div className="font-mono-num text-[18px] font-semibold leading-tight tracking-tight">¥{transfer.amount.toFixed(2)}</div>}
      subtitle={subtitle}
      footerLeft={transfer.receipt ? "转账回执" : "VEIL 转账"}
      footerRight={pending ? "待确认" : "查看凭证"}
    />
  );
}

export type ApprovalCardData = {
  key: string;
  approvalId?: string;
  receipt?: boolean;
  status: "pending" | "approved" | "denied" | "revoked" | "ended";
  title: string;
  subtitle: string;
  detail: string;
  statusText: string;
  rows: [string, string][];
  actionNote?: string;
  approveLabel?: string;
  denyLabel?: string;
  onDecide?: (accept: boolean) => Promise<void>;
};

const stripReq = (t: string) => {
  const sep = t.indexOf("：");
  return sep > 0 && sep <= 24 && t.slice(0, sep).includes("申请") ? t.slice(sep + 1) : t;
};

function parseDecision(msg: ChatMessage) {
  const sep = msg.content.indexOf("："), head = sep > 0 ? msg.content.slice(0, sep) : "";
  const body = sep > 0 ? msg.content.slice(sep + 1) : msg.content, text = head || msg.content;
  if (msg.id.endsWith(":revoked") || /撤销|停止重试/.test(text)) return { status: "revoked" as const, label: head || "已撤销", body };
  if (/拒绝|denied/i.test(text)) return { status: "denied" as const, label: head || "你已拒绝", body };
  if (/同意|approved/i.test(text)) return { status: "approved" as const, label: head || "你已同意", body };
  return { status: "ended" as const, label: head || "已处理", body };
}

function requestTitle(prompt: string, approval?: Approval) {
  if (approval?.kind === "budget") return `预算申请 ¥${approval.amount_cny || ""}`;
  if (approval?.kind === "enable") return approval.decided_at ? "等待开启确认" : "申请开启";
  if (approval?.kind === "extra_wake" || prompt.startsWith("今天多醒")) return "加醒申请";
  const budget = /^预算申请：.*?(¥[\d.]+)/.exec(prompt);
  return budget ? `预算申请 ${budget[1]}` : prompt.startsWith("开启") ? "申请开启" : "授权申请";
}

export function buildApprovalCards(
  messages: ChatMessage[],
  approvals: Approval[],
  pendingLiveId: number | null | undefined,
  localDecisions: Record<string, "approved" | "denied">,
  onDecide: (id: string, accept: boolean) => Promise<void>,
  onAnswerLive: (id: number, accept: boolean) => Promise<void>,
) {
  const pendingById = new Map(approvals.map((a) => [a.id, a]));
  const decisionById = new Map<string, ChatMessage>(), requestIds = new Set<string>();
  const stamp = (m?: ChatMessage) => m ? [m.dateKey, m.timestamp].filter(Boolean).join(" ") : "";
  for (const m of messages) {
    const match = /^approval:([^:]+):(request|decision|revoked)$/.exec(m.id);
    if (match) (match[2] === "request" ? requestIds.add(match[1]) : decisionById.set(match[1], m));
  }
  const makeRequest = (key: string, approval?: Approval, req?: ChatMessage, dec?: ChatMessage, local?: "approved" | "denied", live?: boolean, decide?: (ok: boolean) => Promise<void>): ApprovalCardData => {
    const detail = approval?.prompt || (req ? stripReq(req.content) : "");
    const pending = Boolean(approval || live), parsed = !pending && dec ? parseDecision(dec) : null;
    const status = pending ? "pending" : parsed?.status || local || "ended";
    const statusText = pending ? (approval?.decided_at ? "已同意，开启结果待确认" : "待确认")
      : parsed?.label || (local === "approved" ? "你已同意" : local === "denied" ? "你已拒绝" : "审批已结束");
    const rows: [string, string][] = [
      ...(stamp(req) || approval?.created_at ? [["发起时间", stamp(req) || formatShortTime(approval?.created_at)] as [string, string]] : []),
      ...(dec && stamp(dec) ? [["处理时间", stamp(dec)] as [string, string]] : []),
      ...(pending && approval?.expires_at ? [["到期时间", formatShortTime(approval.expires_at)] as [string, string]] : []),
    ];
    return {
      key, approvalId: pending ? approval?.id : undefined, status, detail, statusText, rows,
      title: requestTitle(detail, approval), subtitle: pending ? detail : statusText,
      actionNote: approval?.kind === "action" ? "这里只记录你的决定，执行前还会请你确认。" : undefined,
      approveLabel: approval?.decided_at ? "重试开启" : approval?.kind === "enable" ? "同意开启" : approval?.kind === "action" ? "我同意" : approval ? "同意一次" : "同意",
      denyLabel: approval?.decided_at ? "停止重试" : "拒绝",
      onDecide: pending ? decide : undefined,
    };
  };
  const cards = new Map<string, ApprovalCardData>();
  for (const m of messages) {
    const match = /^approval:([^:]+):(request|decision|revoked)$/.exec(m.id);
    if (match?.[2] === "request") {
      const id = match[1];
      cards.set(m.id, makeRequest(m.id, pendingById.get(id), m, decisionById.get(id), localDecisions[id], false, (ok) => onDecide(id, ok)));
    } else if (match) {
      const p = parseDecision(m);
      const title = p.label.length > 10 ? (p.status === "approved" ? "已表示同意" : p.status === "revoked" ? "已停止重试" : p.label) : p.label;
      cards.set(m.id, { key: m.id, receipt: true, status: p.status, title, subtitle: p.body, detail: p.body, statusText: p.label, rows: stamp(m) ? [["处理时间", stamp(m)]] : [] });
    } else if (m.approvalId !== undefined) {
      const liveId = m.approvalId;
      cards.set(m.id, makeRequest(m.id, undefined, m, undefined, localDecisions[`live:${liveId}`], liveId === pendingLiveId, (ok) => onAnswerLive(liveId, ok)));
    }
  }
  const orphans = approvals.filter((a) => !requestIds.has(a.id)).map((a) => {
    const card = makeRequest(`orphan:${a.id}`, a, undefined, undefined, undefined, false, (ok) => onDecide(a.id, ok));
    cards.set(card.key, card);
    return card;
  });
  return { cards, orphans };
}

const approvalIcon = (status: ApprovalCardData["status"], size: number) =>
  status === "approved" ? <Check size={size} strokeWidth={2.2} />
    : status === "denied" || status === "revoked" ? <X size={size} strokeWidth={2.1} />
      : <ShieldCheck size={size} strokeWidth={1.9} />;

export function ApprovalCard({ card, onClick }: { card: ApprovalCardData; onClick: () => void }) {
  const pending = card.status === "pending";
  return (
    <TransactionCardShell
      settled={!pending}
      approvalId={card.approvalId}
      onClick={onClick}
      icon={approvalIcon(card.status, 18)}
      title={<div className="text-[14.5px] font-semibold leading-tight truncate">{card.title}</div>}
      subtitle={card.subtitle}
      footerLeft={card.receipt ? "授权回执" : "VEIL 授权"}
      footerRight={pending ? "待确认" : "查看详情"}
    />
  );
}

export function ApprovalReceiptModal({ card, onClose }: { card: ApprovalCardData; onClose: () => void }) {
  const { busy, error, run } = useAsyncTask(true);
  const statusColor = card.status === "approved" ? "var(--veil-positive)"
    : card.status === "denied" ? "var(--veil-danger)"
      : card.status === "pending" ? "var(--veil-accent)" : "var(--veil-ink-muted)";
  const submit = (accept: boolean) => card.onDecide && void run(async () => { await card.onDecide!(accept); onClose(); });

  return (
    <ReceiptDialog onClose={() => !busy && onClose()} ariaLabel={card.receipt ? "授权回执" : "授权申请"}>
      <div className="flex flex-col items-center text-center pt-2">
        <div className="w-13 h-13 rounded-full flex items-center justify-center mb-3 bg-accent-soft" style={{ color: statusColor }}>
          {approvalIcon(card.status, 22)}
        </div>
        <div className="text-[15px] font-semibold">{card.receipt ? "授权回执" : card.title}</div>
        <div className="mt-1.5 text-[12.5px] font-medium" style={{ color: statusColor }}>{card.statusText}</div>
        {card.detail && (
          <p className="veil-card-strong w-full mt-4 p-3.5 rounded-[18px] text-left text-[13.5px] leading-[1.65] whitespace-pre-wrap [overflow-wrap:anywhere] max-h-[36vh] overflow-y-auto veil-scroll">
            {card.detail}
          </p>
        )}
        {card.actionNote && <p className="mt-2.5 text-[12px] text-ink-muted">{card.actionNote}</p>}
      </div>
      {card.rows.length > 0 && (
        <div className="mt-4 pt-3.5 space-y-2 text-[12.5px]" style={{ borderTop: "1px dashed var(--veil-border-strong)" }}>
          {card.rows.map(([label, value]) => (
            <div key={label} className="flex items-center justify-between gap-3">
              <span className="text-ink-muted">{label}</span>
              <span className="font-mono-num text-ink-secondary">{value}</span>
            </div>
          ))}
        </div>
      )}
      {card.status === "pending" && card.onDecide ? (
        <fieldset disabled={busy} className="mt-5 space-y-2 disabled:opacity-60">
          {error && <p role="alert" className="text-sm text-danger">{error}</p>}
          <ReceiptButton onClick={() => submit(true)} primary>{card.approveLabel || "同意"}</ReceiptButton>
          <ReceiptButton onClick={() => submit(false)}>{card.denyLabel || "拒绝"}</ReceiptButton>
        </fieldset>
      ) : (
        <div className="mt-5"><ReceiptButton onClick={onClose}>知道了</ReceiptButton></div>
      )}
    </ReceiptDialog>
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

function ReceiptDialog({ gift = false, ariaLabel, onClose, children }: { gift?: boolean; ariaLabel?: string; onClose: () => void; children: React.ReactNode }) {
  return (
    <ModalShell
      open
      onClose={onClose}
      ariaLabel={ariaLabel || (gift ? "礼物详情" : "转账凭证")}
      maxWidth={gift ? "max-w-[360px]" : "max-w-[348px]"}
      panelClassName={`rounded-[28px] p-6 ${gift ? "text-center" : ""}`}
    >
      <CloseButton onClose={onClose} className="absolute top-4 right-4" />
      {children}
    </ModalShell>
  );
}

type ReceiptProps = {
  message: ChatMessage;
  onClose: () => void;
  peterName?: string;
};

function ReceiptActions({ message, onClose }: ReceiptProps) {
  const { busy, error, run } = useAsyncTask(true);
  const card = message.gift || message.transfer!;
  const pending = card.direction === "from-peter" && card.status === "pending" && !message.deliveryRejected;
  function respond(action: "card_accept" | "card_receive" | "card_decline") {
    void run(async () => {
      await api("/api/message/action", { action, message_id: message.id });
      if (action !== "card_accept") onClose();
    });
  }
  if (!pending) return (
    <div className="mt-6">
      <ReceiptButton onClick={onClose}>{card.status === "accepted" ? "收好珍藏" : "知道了"}</ReceiptButton>
    </div>
  );
  return (
    <fieldset disabled={busy} className="mt-6 space-y-2 disabled:opacity-60">
      {error && <p role="alert" className="text-sm text-danger">{error}</p>}
      <ReceiptButton onClick={() => respond(message.gift ? "card_accept" : "card_receive")} primary>
        {message.transfer ? "确认收下 ¥" + message.transfer.amount.toFixed(2) : "领取礼物"}
      </ReceiptButton>
      <ReceiptButton onClick={() => respond("card_decline")}>退回</ReceiptButton>
    </fieldset>
  );
}

export function TransferReceiptModal(props: ReceiptProps) {
  const { message, onClose, peterName = "角色" } = props;
  const transfer = message.transfer;
  if (!transfer) return null;
  const rows: [string, string, boolean?][] = [
    ["转账附言", transfer.note || "无附言"],
    [transfer.receipt ? "回执时间" : "发起时间", [message.dateKey, message.timestamp].filter(Boolean).join(" "), true],
  ];

  return (
    <ReceiptDialog onClose={onClose}>
      <div className="flex flex-col items-center text-center pt-2">
        <div
          className="w-13 h-13 rounded-full flex items-center justify-center mb-3 bg-accent-soft text-accent"
        >
          {transfer.status === "received" ? <Check className="w-6 h-6" /> : <ArrowLeftRight className="w-5 h-5" />}
        </div>
        <div className="text-[12.5px] text-ink-muted">
          {transfer.direction === "to-peter" ? `你向 ${peterName} 转账` : `${peterName} 向你转账`}
        </div>
        <div className="font-mono-num text-[34px] font-semibold tracking-tight mt-1">¥{transfer.amount.toFixed(2)}</div>
        <div className="mt-1.5 text-[12px] font-medium" style={{ color: transfer.status === "received" ? "var(--veil-positive)" : "var(--veil-accent)" }}>
          {message.deliveryRejected ? "消息已拒收" : transferStatus(transfer, peterName)}
        </div>
      </div>

      <div className="mt-5 pt-4 space-y-2.5 text-[12.5px]" style={{ borderTop: "1px dashed var(--veil-border-strong)" }}>
        {rows.map(([label, value, mono]) => (
          <div key={label} className="flex items-center justify-between gap-3">
            <span className="text-ink-muted">{label}</span>
            <span className={mono ? "font-mono-num" : "font-medium text-right min-w-0 [overflow-wrap:anywhere]"} style={{ color: mono ? "var(--veil-ink-secondary)" : "var(--veil-ink)" }}>
              {value}
            </span>
          </div>
        ))}
      </div>

      <ReceiptActions {...props} />
    </ReceiptDialog>
  );
}

const giftAction = {
  unknown: "查看详情",
  pending: "查看礼物",
  accepted: "已收下",
  declined: "已退回",
  returned: "已退回",
} as const;

function giftStatus(gift: GiftPayload, peterName: string) {
  if (gift.status === "unknown") return "状态未知";
  const outgoing = gift.direction === "to-peter";
  if (gift.status === "pending") return outgoing ? `待 ${peterName} 领取` : "待领取";
  const recipient = outgoing ? `${peterName} ` : "你";
  return recipient + giftAction[gift.status];
}

function GiftCard({ gift, peterName = "角色", onClick }: { gift: GiftPayload; peterName?: string; onClick: () => void }) {
  const settled = gift.status !== "pending";
  const accepted = gift.status === "accepted";
  return (
    <button
      type="button"
      onClick={onClick}
      className="group/gift veil-focus-ring relative text-left max-w-full w-[258px] sm:w-[276px] rounded-[20px] overflow-hidden transition-all duration-200 hover:-translate-y-0.5 active:scale-[0.985] cursor-pointer focus-visible:outline-none focus-visible:ring-2"
      style={{
        backgroundColor: "var(--veil-surface-strong)",
        border: settled ? "1px solid var(--veil-border)" : "1px solid var(--veil-accent)",
        boxShadow: settled ? "var(--veil-shadow-bubble)" : "0 12px 26px -14px rgba(138, 102, 54, 0.32)",
      }}
    >
      <div className="pointer-events-none absolute top-0 right-5 w-3.5 h-full opacity-25 bg-accent" aria-hidden="true" />
      <div className="pointer-events-none absolute top-7 left-0 right-0 h-px opacity-20 bg-accent" aria-hidden="true" />
      <div className="relative px-4 pt-3.5 pb-3 flex items-center gap-3.5">
        <div
          className="w-12 h-12 rounded-[15px] overflow-hidden flex items-center justify-center shrink-0 text-[24px] leading-none select-none bg-accent-soft border border-hairline"
        >
          {gift.emoji || "🎁"}
        </div>
        <div className="min-w-0 flex-1 pr-2">
          <span className="block text-[14px] font-semibold truncate">{gift.name}</span>
          <div className="text-[12px] line-clamp-1 mt-0.5 text-ink-secondary">
            {accepted ? gift.note : giftStatus(gift, peterName)}
          </div>
        </div>
      </div>
      <div
        className="relative px-4 py-1.5 flex items-center justify-between text-[11px] bg-surface-muted border-t border-hairline text-ink-muted"
      >
        <span className="flex items-center gap-1">
          <Sparkles className="w-3 h-3 text-accent" />
          <span>{gift.direction === "from-peter" ? `${peterName} 的礼物` : `送给 ${peterName} 的礼物`}</span>
        </span>
        <span className="font-medium flex items-center gap-0.5" style={{ color: settled ? "var(--veil-ink-muted)" : "var(--veil-accent)" }}>
          <span>{giftAction[gift.status]}</span>
          <ChevronRight className="w-3 h-3 transition-transform group-hover/gift:translate-x-0.5" />
        </span>
      </div>
    </button>
  );
}

export function GiftRevealModal(props: ReceiptProps) {
  const { message, onClose, peterName = "角色" } = props;
  const gift = message.gift;
  if (!gift) return null;
  const accepted = gift.status === "accepted";

  return (
    <ReceiptDialog gift onClose={onClose}>
      <div className="pt-2 flex flex-col items-center">
        <div
          className="min-w-20 min-h-20 max-w-full p-2 break-all text-center rounded-[24px] flex items-center justify-center text-[38px] leading-none transition-transform duration-300 select-none bg-accent-soft border border-border"
        >
          {gift.emoji || "🎁"}
        </div>
        <div className="text-[11.5px] mt-4 tracking-wide text-ink-muted">
          {gift.direction === "from-peter" ? `来自 ${peterName} 的礼物` : `你送给 ${peterName} 的礼物`} · <span className="font-mono-num">{message.timestamp}</span>
        </div>
        <h3 className="font-editorial text-[24px] font-medium mt-1 [overflow-wrap:anywhere]">{gift.name}</h3>
        <div className="mt-1.5 text-[12px] font-medium" style={{ color: accepted ? "var(--veil-positive)" : "var(--veil-accent)" }}>
          {message.deliveryRejected ? "消息已拒收" : giftStatus(gift, peterName)}
        </div>
        {gift.note && (
          <p className="veil-card-strong w-full mt-4 p-4 rounded-[20px] text-left text-[14px] leading-[1.75] whitespace-pre-wrap [overflow-wrap:anywhere]">{gift.note}</p>
        )}
      </div>

      <ReceiptActions {...props} />
    </ReceiptDialog>
  );
}

function MusicCard({ music }: { music: MusicPayload }) {
  return (
    <div className="veil-card-strong max-w-full w-[268px] rounded-[20px] p-3.5 flex items-center gap-3">
      <div className="w-12 h-12 rounded-full grid place-items-center shrink-0 bg-accent-soft text-accent">
        <Disc3 size={24} />
      </div>
      <div className="min-w-0">
        <div className="text-xs text-ink-muted">分享音乐</div>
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
        <span className="text-[11px] font-medium text-accent">
          {revealed ? "已拆开的悄悄话" : "密语小纸条"}
        </span>
        {!revealed && (
          <span className="inline-flex items-center gap-1 text-[11px] text-ink-muted">
            <Eye className="w-3 h-3" />
            <span>轻点查看</span>
          </span>
        )}
      </div>
      <p className={`text-[13.5px] leading-[1.65] transition-all duration-300 ${revealed ? "blur-0 opacity-100" : "blur-[5px] opacity-65 select-none"}`}>
        {revealed ? whisper.secret : "•••• •••• ••••"}
      </p>
      {!revealed && whisper.hint && (
        <div className="mt-2 pt-2 text-[11.5px] border-t border-hairline text-ink-muted">
          提示：{whisper.hint}
        </div>
      )}
    </button>
  );
}

function DecisionCard({ decision }: { decision: DecisionPayload }) {
  return (
    <div className="veil-card-strong max-w-full w-[258px] sm:w-[276px] rounded-[20px] overflow-hidden" style={{ boxShadow: "var(--veil-shadow-bubble)" }}>
      <div className="px-4 pt-3.5 pb-3">
        <div className="text-[11.5px] text-ink-muted">{decision.question}</div>
        <div className="font-editorial text-[21px] font-medium mt-1 leading-snug text-accent">
          「{decision.result}」
        </div>
      </div>
      <div
        className="px-4 py-1.5 flex items-center justify-between text-[11px] bg-surface-muted border-t border-hairline text-ink-muted"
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
        <div role="list" aria-label="执行记录" className="veil-pop-enter veil-card mt-1.5 w-fit max-w-full px-3 py-1 rounded-xl max-h-[260px] overflow-y-auto veil-scroll divide-y divide-hairline">
          {steps.map((step) => (
            <div key={step.id} role="listitem" className="flex items-start gap-2 py-1.5 text-[12px] leading-relaxed text-ink-secondary">
              {step.type === "tool" && <Wrench className="w-3 h-3 mt-1 shrink-0 text-accent" />}
              <span className="min-w-0 whitespace-pre-wrap break-words">{step.text}</span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
