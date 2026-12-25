import React, { useState, useEffect, useLayoutEffect, useRef } from "react";
import { createPortal } from "react-dom";
import {
  Copy,
  Pencil,
  Eye,
  Quote,
  Brain,
  CircleCheck,
  Star,
  Trash2,
  Undo,
  RefreshCw,
  Download,
  FileText,
  X,
  SmilePlus,
  ChevronDown,
} from "lucide-react";
import type { ChatMessage } from "../types/veil";
import { PeterAvatar } from "./icons/VeilIcons";
import { api, readMemoryRaw } from "../liveChat";
import { ModalShell } from "./OverlayShells";
import { errorMessage, useDismiss, VEIL_ACCENT_STYLE, VEIL_MUTED } from "./uiPrimitives";
import "./message-actions.css";

export type MessageInspectorKind = "mood" | "memory" | "request" | "edit";
const QUICK_EMOJIS = ["❤️", "😂", "🥺", "😡", "👍", "🫂"];

interface MessageActionMenuProps {
  message: ChatMessage;
  anchor: HTMLElement | null;
  scrollRoot: HTMLElement | null;
  onClose: () => void;
  onReact: (id: string, emoji: string) => void;
  onCopy: (message: ChatMessage) => void;
  onQuote: (message: ChatMessage) => void;
  onToggleBookmark: (id: string) => void;
  onDelete: (id: string) => void;
  onRecall?: (id: string) => void;
  alreadyAnswered?: boolean;
  onRegenerate?: (id: string) => void;
  onToggleTranscript?: (id: string) => void;
  onToggleSelectMode: (id: string) => void;
  onOpenInspector: (message: ChatMessage, kind: MessageInspectorKind) => void;
}

export function MessageActionMenu({
  message,
  anchor,
  scrollRoot,
  onClose,
  onReact,
  onCopy,
  onQuote,
  onToggleBookmark,
  onDelete,
  onRecall,
  alreadyAnswered,
  onRegenerate,
  onToggleTranscript,
  onToggleSelectMode,
  onOpenInspector,
}: MessageActionMenuProps) {
  const selectedRef = useRef<HTMLDivElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const barRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef(onClose);
  closeRef.current = onClose;

  useDismiss(true, () => closeRef.current());

  useLayoutEffect(() => {
    const selected = selectedRef.current, menu = menuRef.current, bar = barRef.current;
    if (!anchor || !scrollRoot || !selected || !menu || !bar) return;
    const clone = anchor.cloneNode(true) as HTMLElement;
    selected.replaceChildren(clone);
    const position = () => {
      if (!anchor.isConnected) return closeRef.current();
      const area = scrollRoot.getBoundingClientRect(), bubble = anchor.getBoundingClientRect();
      if (bubble.bottom <= area.top || bubble.top >= area.bottom) return closeRef.current();
      const margin = 8, gap = 8, safeTop = area.top + margin, safeBottom = area.bottom - margin;
      const align = (width: number) =>
        Math.max(area.left + margin, Math.min(message.sender === "user" ? bubble.right - width : bubble.left, area.right - margin - width));
      menu.style.maxWidth = bar.style.maxWidth = Math.max(0, area.width - 2 * margin) + "px";
      const minTop = safeTop + bar.offsetHeight + gap;
      const usable = Math.max(0, safeBottom - minTop - gap);
      const menuHeight = Math.min(menu.scrollHeight + 2, Math.max(usable * 0.38, usable - bubble.height));
      const height = Math.min(bubble.height, Math.max(0, safeBottom - minTop - menuHeight - gap));
      const top = Math.max(minTop, Math.min(bubble.top, safeBottom - menuHeight - gap - height));
      Object.assign(selected.style, {
        left: bubble.left + "px", top: top + "px", width: bubble.width + "px",
        maxHeight: height + "px", overflow: height < bubble.height ? "hidden" : "visible",
      });
      clone.style.width = bubble.width + "px";
      Object.assign(bar.style, { left: align(bar.offsetWidth) + "px", top: top - gap - bar.offsetHeight + "px" });
      Object.assign(menu.style, {
        left: align(menu.offsetWidth) + "px", top: top + height + gap + "px",
        maxHeight: Math.max(0, menuHeight) + "px", overflowY: menu.scrollHeight + 2 > menuHeight ? "auto" : "visible",
      });
    };
    position();
    window.addEventListener("resize", position);
    window.addEventListener("scroll", position, true);
    return () => {
      window.removeEventListener("resize", position);
      window.removeEventListener("scroll", position, true);
      selected.replaceChildren();
    };
  }, [anchor, scrollRoot, message.sender]);

  const user = message.sender === "user";
  const voice = message.media?.kind === "voice" || message.media?.mime?.startsWith("audio/");
  const inspect = (kind: MessageInspectorKind) => () => onOpenInspector(message, kind);
  const choose = (emoji: string) => onReact(message.id, message.userReaction === emoji ? "" : emoji);
  const recallAllowed = user && !!onRecall && !!message.sentAt && Date.now() >= Date.parse(message.sentAt) && Date.now() - Date.parse(message.sentAt) <= 120000 && !alreadyAnswered;

  type Item = { label: string; icon: React.ReactNode; disabled?: boolean; danger?: boolean; action: () => void };
  const item = (label: string, Icon: React.ElementType, action: () => void, disabled = false, danger = false): Item => ({
    label, icon: <Icon className="lucide-icon" />, action, disabled, danger,
  });

  const actions: Item[] = message.recalled ? [item("删除", Trash2, () => onDelete(message.id), false, true)] : voice
    ? [
        item("转文字", FileText, () => onToggleTranscript?.(message.id), !onToggleTranscript),
        item(message.bookmarkedByUser ? "取消收藏" : "收藏", Star, () => onToggleBookmark(message.id)),
        item("下载", Download, () => {
          if (message.media?.filename)
            void window.veilDesktop.mediaUrl(message.media.filename).then((src) => {
              const link = document.createElement("a");
              link.href = src;
              link.download = message.media?.filename || "voice";
              link.click();
            });
        }, !message.media?.filename),
        item("本次请求", Eye, inspect("request")),
        item("删除", Trash2, () => onDelete(message.id), false, true),
      ]
    : [
        item("复制", Copy, () => onCopy(message), !message.content.trim() || !!message.media),
        item("编辑", Pencil, inspect("edit"), !!message.media || ["transfer", "gift", "sticker"].includes(message.kind || "") || !message.content.trim()),
        item("引用", Quote, () => onQuote(message), !message.content.trim()),
        item("记忆召回", Brain, inspect("memory"), user),
        item("本次请求", Eye, inspect("request")),
        item("多选", CircleCheck, () => onToggleSelectMode(message.id)),
        item(message.bookmarkedByUser ? "取消收藏" : "收藏", Star, () => onToggleBookmark(message.id)),
        item("删除", Trash2, () => onDelete(message.id), false, true),
      ];

  if (!message.recalled && !user) actions.splice(2, 0, item("偷看心情", Eye, inspect("mood")));
  if (onRegenerate) actions.splice(actions.length - 1, 0, item("重新生成", RefreshCw, () => onRegenerate(message.id)));
  if (!message.recalled && user && onRecall) actions.splice(actions.length - 1, 0, item("撤回", Undo, () => onRecall(message.id), !recallAllowed));

  return createPortal(
    <div className="chat-action-layer" role="dialog" aria-label="消息操作菜单">
      <button type="button" className="chat-action-backdrop" aria-label="关闭消息操作" onClick={onClose} />
      <div ref={selectedRef} className="chat-action-selected" aria-hidden="true" />
      <div ref={barRef} className="chat-reaction-bar is-floating" role="group" aria-label="快速表情回应">
        {QUICK_EMOJIS.map((emoji) => (
          <button
            key={emoji}
            type="button"
            className={"chat-reaction-choice" + (message.userReaction === emoji ? " active" : "")}
            disabled={message.recalled}
            onClick={() => { onClose(); choose(emoji); }}
            aria-label={"贴表情 " + emoji}
          >
            {emoji}
          </button>
        ))}
        <button
          type="button"
          className="chat-reaction-choice chat-reaction-more"
          aria-label="更多表情"
          disabled={message.recalled}
          onClick={() => {
            onClose();
            if (anchor) void import("./legacyReactionPicker.js").then((m) => m.openReactionPicker(anchor, choose));
          }}
        >
          <SmilePlus size={18} />
        </button>
      </div>
      <div ref={menuRef} className="chat-message-actions" role="menu" aria-label="消息操作">
        {actions.map((a) => (
          <button
            key={a.label}
            type="button"
            role="menuitem"
            className={"chat-action-item" + (a.danger ? " danger" : "")}
            disabled={a.disabled}
            onClick={() => { onClose(); a.action(); }}
          >
            {a.icon}
            <small>{a.label}</small>
          </button>
        ))}
      </div>
    </div>,
    document.body,
  );
}

function AccordionCard({
  open,
  onToggle,
  header,
  children,
}: {
  open: boolean;
  onToggle: () => void;
  header: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <div className="veil-card-strong rounded-[18px] overflow-hidden">
      <button type="button" onClick={onToggle} className="w-full px-3.5 py-3 flex items-center justify-between gap-2 text-left cursor-pointer">
        <div className="min-w-0">{header}</div>
        <ChevronDown className={`w-3.5 h-3.5 shrink-0 transition-transform ${open ? "rotate-180" : ""}`} style={VEIL_MUTED} />
      </button>
      {open && (
        <div className="px-3.5 pb-3.5 pt-2.5" style={{ borderTop: "1px solid var(--veil-hairline)" }}>
          {children}
        </div>
      )}
    </div>
  );
}

export function MessageInspectorModal({
  message,
  kind,
  peterName = "Peter",
  peterAvatarUrl = null,
  onClose,
  onSaveEdit,
}: {
  message: ChatMessage;
  kind: MessageInspectorKind;
  peterName?: string;
  peterAvatarUrl?: string | null;
  onClose: () => void;
  onSaveEdit?: (messageId: string, nextContent: string) => Promise<boolean>;
}) {
  const [draft, setDraft] = useState(message.content);
  const [saving, setSaving] = useState(false);
  const [detail, setDetail] = useState<any>(null);
  const [detailError, setDetailError] = useState("");
  const [expandedIndex, setExpandedIndex] = useState<number | null>(null);

  useEffect(() => {
    if (kind === "edit") return;
    let alive = true;
    setDetail(null);
    setDetailError("");
    setExpandedIndex(null);
    void (async () => {
      try {
        if (kind === "request") {
          const value = await api<{ steps?: any[] }>("/api/request-snapshot?message_id=" + encodeURIComponent(message.id));
          if (alive) {
            const steps = value.steps || [];
            setDetail(steps);
            if (steps.length) setExpandedIndex(steps.length - 1);
          }
          return;
        }
        const value = await api<any>("/api/message/action", { action: kind === "mood" ? "heart" : "memory", message_id: message.id });
        if (kind === "mood") {
          if (alive) setDetail(value);
          return;
        }
        const records = await Promise.all(
          (value.items || []).map(async (id: string) => {
            try {
              const text = await readMemoryRaw(id, () => alive);
              return { id, text: text ?? "", kind: value.kinds?.[id] };
            } catch (e) {
              return { id, text: errorMessage(e, "读取失败"), kind: value.kinds?.[id] };
            }
          }),
        );
        if (alive) setDetail(records);
      } catch (e) {
        if (alive) setDetailError(errorMessage(e));
      }
    })();
    return () => { alive = false; };
  }, [kind, message.id]);

  const meta = {
    mood: ["偷看心情", `${peterName} 悄悄写于 ${message.timestamp}`],
    memory: ["记忆召回", "本条回复触发的记忆与上下文"],
    request: ["本次请求详情", "模型线路与上下文估算"],
    edit: ["编辑消息", "编辑后将直接更新气泡内容"],
  }[kind];

  return (
    <ModalShell open onClose={onClose} ariaLabel="消息详情">
      <div className="flex items-center justify-between mb-4">
        <div className="flex items-center gap-2.5">
          {kind === "mood" && <PeterAvatar src={peterAvatarUrl} name={peterName} className="w-8 h-8 rounded-full" />}
          <div>
            <h3 className="font-editorial text-[21px] leading-tight font-medium">{meta[0]}</h3>
            <p className="text-[11px] mt-0.5" style={VEIL_MUTED}>{meta[1]}</p>
          </div>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="w-8 h-8 rounded-full flex items-center justify-center cursor-pointer transition-colors hover:bg-black/[0.05]"
          style={{ backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-secondary)" }}
          aria-label="关闭"
        >
          <X className="w-4 h-4" />
        </button>
      </div>

      {kind === "edit" ? (
        <div className="space-y-3">
          <textarea
            rows={4}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            className="veil-card-strong w-full p-3.5 rounded-[18px] text-[13.5px] leading-relaxed resize-none focus:outline-none"
          />
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={onClose}
              className="px-4 py-2 rounded-full text-[12.5px] cursor-pointer"
              style={{ backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-secondary)" }}
            >
              取消
            </button>
            <button
              type="button"
              disabled={saving || !draft.trim()}
              onClick={async () => {
                if (!onSaveEdit || saving) return;
                setSaving(true);
                try { if (await onSaveEdit(message.id, draft.trim())) onClose(); }
                finally { setSaving(false); }
              }}
              className="px-4 py-2 rounded-full text-[12.5px] font-medium cursor-pointer"
              style={VEIL_ACCENT_STYLE}
            >
              保存修改
            </button>
          </div>
        </div>
      ) : (
        <div className="space-y-3 max-h-[58vh] overflow-y-auto veil-scroll pr-0.5">
          {detailError ? (
            <p className="text-[13px] px-1" style={{ color: "var(--veil-danger)" }}>{detailError}</p>
          ) : detail === null ? (
            <p className="text-[13px] px-1" style={VEIL_MUTED}>读取中…</p>
          ) : kind === "mood" ? (
            <div className="space-y-3">
              <div className="veil-card-strong p-4 rounded-[20px] space-y-2.5 text-[14px] leading-[1.75] whitespace-pre-wrap">
                <p>{detail.note || (detail.note === "" ? "放下了之前的心事。" : "当时没有留下新的心情。")}</p>
                {[detail.idea, detail.followup?.note].filter(Boolean).map((line, i) => (
                  <p key={i} className="pt-2.5 text-[13px]" style={{ borderTop: "1px solid var(--veil-hairline)", color: "var(--veil-ink-secondary)" }}>
                    {line}
                  </p>
                ))}
              </div>
              {message.content && <div className="px-1 text-[11.5px] line-clamp-2" style={VEIL_MUTED}>对应气泡：“{message.content}”</div>}
            </div>
          ) : kind === "memory" ? (
            detail.length ? (
              detail.map((r: any, idx: number) => (
                <AccordionCard
                  key={r.id}
                  open={expandedIndex === idx}
                  onToggle={() => setExpandedIndex(expandedIndex === idx ? null : idx)}
                  header={
                    <>
                      <span className="text-[11px] font-medium px-2 py-0.5 rounded-full mr-2" style={{ backgroundColor: "var(--veil-accent-soft)", color: "var(--veil-accent)" }}>
                        {r.kind || "关联记忆"}
                      </span>
                      <span className="font-mono-num text-[11.5px]" style={VEIL_MUTED}>{r.id}</span>
                    </>
                  }
                >
                  <div className="text-[13px] leading-relaxed whitespace-pre-wrap break-words" style={{ color: "var(--veil-ink-secondary)" }}>
                    {r.text}
                  </div>
                </AccordionCard>
              ))
            ) : (
              <div className="veil-card-strong p-4 rounded-[18px] text-[13px] leading-relaxed" style={{ color: "var(--veil-ink-secondary)" }}>
                这条回复延续了当前对话的自然上下文，未额外命中长期记忆库的新条目。
              </div>
            )
          ) : detail.length ? (
            detail.map((r: any, i: number) => (
              <AccordionCard
                key={i}
                open={expandedIndex === i}
                onToggle={() => setExpandedIndex(expandedIndex === i ? null : i)}
                header={
                  <>
                    <div className="text-[13px] font-medium truncate">第 {i + 1} 次请求 · {r.model || "未记录"}</div>
                    <div className="font-mono-num text-[11px] mt-0.5" style={VEIL_MUTED}>
                      约 {r.estimated_tokens ?? "—"} tok · {Array.isArray(r.tools) ? r.tools.length : 0} 项工具
                    </div>
                  </>
                }
              >
                {Array.isArray(r.blocks) && (
                  <div className="space-y-2">
                    {r.blocks.map((block: any, j: number) => (
                      <div key={j} className="p-2.5 rounded-[12px]" style={{ backgroundColor: "var(--veil-surface-muted)" }}>
                        <div className="text-[11px] font-medium mb-1" style={{ color: "var(--veil-accent)" }}>
                          {block.role || block.kind || "上下文"}
                        </div>
                        <p className="text-[12px] leading-relaxed whitespace-pre-wrap break-words max-h-[160px] overflow-y-auto veil-scroll" style={{ color: "var(--veil-ink-secondary)" }}>
                          {typeof block.text === "string" ? block.text : JSON.stringify(block, null, 2)}
                        </p>
                      </div>
                    ))}
                  </div>
                )}
              </AccordionCard>
            ))
          ) : (
            <p className="text-[13px] px-1" style={VEIL_MUTED}>没有这一轮的快照记录。</p>
          )}
        </div>
      )}
    </ModalShell>
  );
}
