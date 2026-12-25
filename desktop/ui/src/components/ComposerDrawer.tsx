import React, { useRef, useState } from "react";
import { ChevronLeft, Upload } from "lucide-react";
import { DECISION_PRESETS, GIFT_EMOJI_PRESETS } from "../constants/initialData";
import type { StickerPack, StickerPayload } from "../types/veil";
import {
  CoinDecisionIcon,
  GiftTrayIcon,
  JournalSoftIcon,
  MediaFileIcon,
  StickerPackIcon,
  TransferTrayIcon,
  WhisperEnvelopeIcon,
} from "./icons/VeilIcons";
import { StickerTray } from "./StickerTray";
import { VEIL_ACCENT_STYLE, VEIL_MUTED } from "./uiPrimitives";

export type TrayTab = "main" | "stickers" | "media" | "transfer" | "gift" | "whisper" | "decision" | "sticky";

export interface DrawerActions {
  stickers?: StickerPayload[];
  stickerPacks?: StickerPack[];
  onStickerCatalog?: React.ComponentProps<typeof StickerTray>["change"];
  onStickerUpload?: React.ComponentProps<typeof StickerTray>["upload"];
  onSendSticker: (sticker: StickerPayload) => void;
  onSendTransfer: (amount: number, note: string) => Promise<boolean> | void;
  onSendGift: (emoji: string, content: string) => Promise<boolean> | void;
  onSendWhisper: (secret: string, hint: string) => Promise<boolean> | void;
  onSendDecision: (question: string, options: string[]) => Promise<boolean> | void;
  onAddStickyNote: (content: string) => Promise<boolean> | void;
}

const QUICK_AMOUNTS = [0.5, 1.0, 5.2, 13.14];
const TRAY_TILES = [
  ["stickers", "表情包", StickerPackIcon],
  ["media", "媒体 / 文件", MediaFileIcon],
  ["transfer", "转账", TransferTrayIcon],
  ["gift", "礼物", GiftTrayIcon],
  null,
  ["whisper", "悄悄话", WhisperEnvelopeIcon],
  ["decision", "小决定", CoinDecisionIcon],
  ["sticky", "贴便签", JournalSoftIcon],
] as const;
const tileShadow = { boxShadow: "var(--veil-shadow-bubble)" };
const FIELD = "veil-card-strong focus:outline-none min-w-0";

export function ComposerDrawer({
  trayTab,
  setTrayTab,
  onChooseFiles,
  compactMobile,
  peterName,
  translationControl,
  depthControl,
  stickers = [],
  stickerPacks,
  onStickerCatalog,
  onStickerUpload,
  onSendSticker,
  onSendTransfer,
  onSendGift,
  onSendWhisper,
  onSendDecision,
  onAddStickyNote,
}: DrawerActions & {
  trayTab: TrayTab;
  setTrayTab: (tab: TrayTab) => void;
  onChooseFiles: (files: File[]) => void;
  compactMobile: boolean;
  peterName: string;
  translationControl: React.ReactNode;
  depthControl: React.ReactNode;
}) {
  const [transferAmount, setTransferAmount] = useState("1.00");
  const [transferNote, setTransferNote] = useState("今日零花钱");
  const [giftEmoji, setGiftEmoji] = useState("🎁");
  const [giftContent, setGiftContent] = useState("");
  const [whisperSecret, setWhisperSecret] = useState("");
  const [whisperHint, setWhisperHint] = useState("");
  const [customDecisionQ, setCustomDecisionQ] = useState("");
  const [stickyText, setStickyText] = useState("");
  const fileInputRef = useRef<HTMLInputElement>(null);

  const notePanel =
    trayTab === "gift"
      ? { title: "送一份礼物", value: giftContent, set: setGiftContent, placeholder: "写下礼物内容…", send: "送出礼物", submit: () => onSendGift(giftEmoji.trim() || "🎁", giftContent.trim()) }
      : trayTab === "whisper"
        ? { title: "悄悄话", value: whisperSecret, set: setWhisperSecret, placeholder: "写下悄悄话…", send: "折好发送", submit: () => onSendWhisper(whisperSecret.trim(), whisperHint.trim()) }
        : trayTab === "sticky"
          ? { title: "贴便签", value: stickyText, set: setStickyText, placeholder: "写一张便签，会同步贴进生活记录…", send: "贴上去", submit: () => onAddStickyNote(stickyText.trim()) }
          : null;

  const submit =
    trayTab === "transfer"
      ? async (e: React.FormEvent) => {
          e.preventDefault();
          const parsed = parseFloat(transferAmount);
          if (Number.isNaN(parsed) || parsed <= 0) return;
          if ((await onSendTransfer(Number(parsed.toFixed(2)), transferNote.trim() || "零花钱")) === false) return;
          setTransferAmount("");
          setTransferNote("");
          setTrayTab("main");
        }
      : notePanel
        ? async (e: React.FormEvent) => {
            e.preventDefault();
            if (!notePanel.value.trim() || (await notePanel.submit()) === false) return;
            notePanel.set("");
            if (trayTab === "whisper") setWhisperHint("");
            setTrayTab("main");
          }
        : undefined;
  const Panel = submit ? "form" : "div";

  return (
    <div className="h-full px-4 py-3.5 flex flex-col overflow-hidden">
      {trayTab === "main" ? (
        <div className="flex-1 flex flex-col justify-center gap-2">
          {compactMobile && (
            <div className="flex items-center justify-center gap-2">
              {translationControl}
              {depthControl}
            </div>
          )}
          <div className={`w-full grid grid-cols-4 ${compactMobile ? "gap-x-3 gap-y-4" : "gap-3"}`}>
            {TRAY_TILES.map((tile, index) => {
              if (!tile) return <span key={index} aria-hidden="true" />;
              const [id, label, Icon] = tile;
              return (
              <button
                key={id}
                type="button"
                onClick={() => setTrayTab(id)}
                className={
                  compactMobile
                    ? "group flex flex-col items-center gap-1.5 cursor-pointer focus-visible:outline-none"
                    : "veil-card-strong group h-[74px] px-3.5 rounded-[18px] flex items-center gap-3 transition-all duration-150 cursor-pointer hover:-translate-y-0.5 active:scale-[0.98] focus-visible:outline-none text-left"
                }
                style={compactMobile ? undefined : tileShadow}
              >
                <div
                  className={
                    compactMobile
                      ? "veil-card-strong w-[54px] h-[54px] rounded-[17px] flex items-center justify-center transition-all duration-150 group-active:scale-95"
                      : "w-10 h-10 rounded-[13px] flex items-center justify-center shrink-0 transition-colors"
                  }
                  style={compactMobile ? tileShadow : { backgroundColor: "var(--veil-surface-muted)" }}
                >
                  <Icon className="w-[21px] h-[21px]" />
                </div>
                <span
                  className={compactMobile ? "text-[11.5px] font-medium whitespace-nowrap" : "text-[13px] font-medium whitespace-nowrap truncate"}
                  style={{ color: compactMobile ? "var(--veil-ink-secondary)" : "var(--veil-ink)" }}
                >
                  {label}
                </span>
              </button>
            ); })}
          </div>
        </div>
      ) : (
        <Panel key={trayTab} className="flex-1 flex flex-col min-h-0" onSubmit={submit}>
          <div className="flex items-center justify-between mb-2 shrink-0">
            <button type="button" onClick={() => setTrayTab("main")} className="inline-flex items-center gap-0.5 text-[12px] font-medium cursor-pointer" style={{ color: "var(--veil-ink-secondary)" }}>
              <ChevronLeft className="w-4 h-4" />
              <span>返回</span>
            </button>
            <span className="text-[12.5px] font-medium">{notePanel?.title || TRAY_TILES.find((tile) => tile?.[0] === trayTab)?.[1] || ""}</span>
            <span className="w-10" aria-hidden="true" />
          </div>

          {trayTab === "stickers" && (
            <StickerTray
              packs={stickerPacks || [{ id: "all", name: "全部", stickers }]}
              send={onSendSticker}
              change={onStickerCatalog}
              upload={onStickerUpload}
            />
          )}

          {trayTab === "transfer" && (
            <div className="flex-1 flex flex-col justify-center gap-2.5">
              <div className="flex items-center gap-2">
                <div className="veil-card-strong flex-1 flex items-baseline gap-1.5 px-3.5 py-2 rounded-[14px]">
                  <span className="font-mono-num text-[18px] font-semibold" style={{ color: "var(--veil-accent)" }}>¥</span>
                  <input
                    type="number"
                    step="0.01"
                    min="0.01"
                    value={transferAmount}
                    onChange={(e) => setTransferAmount(e.target.value)}
                    className="w-full bg-transparent font-mono-num text-[22px] font-semibold focus:outline-none min-w-0"
                    aria-label="转账金额"
                  />
                </div>
                <div className="flex items-center gap-1 shrink-0">
                  {QUICK_AMOUNTS.slice(0, compactMobile ? 3 : 4).map((amt) => (
                    <button
                      key={amt}
                      type="button"
                      onClick={() => setTransferAmount(amt.toFixed(2))}
                      className="px-2 py-1.5 rounded-full font-mono-num text-[11px] cursor-pointer"
                      style={{
                        backgroundColor: Number(transferAmount) === amt ? "var(--veil-accent-soft)" : "var(--veil-surface-strong)",
                        border: "1px solid var(--veil-border)",
                        color: Number(transferAmount) === amt ? "var(--veil-accent)" : "var(--veil-ink-secondary)",
                      }}
                    >
                      ¥{amt}
                    </button>
                  ))}
                </div>
              </div>
              <div className="flex items-center gap-2">
                <input type="text" value={transferNote} onChange={(e) => setTransferNote(e.target.value)} placeholder="附言" className={`${FIELD} flex-1 px-3.5 py-2.5 rounded-[14px] text-[13px]`} />
                <button type="submit" className="h-10 px-5 rounded-full text-[13px] font-medium cursor-pointer shrink-0 transition-opacity hover:opacity-90" style={{ background: "linear-gradient(135deg, #D59852, #B47434)", color: "#FFFDF8" }}>
                  转账
                </button>
              </div>
            </div>
          )}

          {notePanel && (
            <>
              {trayTab === "gift" && (
                <div className="flex items-center gap-2 mb-2 shrink-0">
                  <input
                    type="text"
                    value={giftEmoji}
                    onChange={(e) => setGiftEmoji(e.target.value.slice(0, 4))}
                    className="w-10 h-10 rounded-[12px] text-center text-[19px] focus:outline-none shrink-0"
                    style={{ backgroundColor: "var(--veil-surface-strong)", border: "1px solid var(--veil-accent)" }}
                    aria-label="礼物表情或记号"
                  />
                  <div className="flex items-center gap-0.5 overflow-x-auto veil-no-scrollbar flex-1 min-w-0">
                    {GIFT_EMOJI_PRESETS.map((em) => (
                      <button
                        key={em}
                        type="button"
                        onClick={() => setGiftEmoji(em)}
                        className="w-8 h-8 rounded-full flex items-center justify-center text-[16px] cursor-pointer transition-transform hover:scale-110 shrink-0"
                        style={{ backgroundColor: giftEmoji === em ? "var(--veil-accent-soft)" : "transparent" }}
                      >
                        {em}
                      </button>
                    ))}
                  </div>
                </div>
              )}
              <textarea
                value={notePanel.value}
                onChange={(e) => notePanel.set(e.target.value)}
                placeholder={notePanel.placeholder}
                className={`${FIELD} flex-1 w-full px-3.5 py-2.5 rounded-[15px] text-[13.5px] leading-relaxed resize-none veil-scroll`}
              />
              <div className={trayTab === "sticky" ? "flex justify-end mt-2 shrink-0" : `flex items-center gap-2 mt-2 shrink-0 ${trayTab === "gift" ? "justify-between" : ""}`}>
                {trayTab === "gift" && (
                  <button
                    type="button"
                    onClick={() => { setGiftEmoji("💸"); setGiftContent("-¥200.00 欠条一张"); }}
                    className="veil-card-strong px-3 h-8 rounded-full text-[11.5px] cursor-pointer transition-colors hover:bg-black/[0.04]"
                    style={VEIL_MUTED}
                  >
                    💸 -¥200 欠条
                  </button>
                )}
                {trayTab === "whisper" && (
                  <input type="text" value={whisperHint} onChange={(e) => setWhisperHint(e.target.value)} placeholder="封口提示（可选）" className={`${FIELD} flex-1 px-3.5 py-1.5 rounded-full text-[12px]`} />
                )}
                <button
                  type="submit"
                  disabled={!notePanel.value.trim()}
                  className={`h-8 rounded-full text-[12.5px] font-medium cursor-pointer disabled:opacity-40 ${trayTab === "whisper" ? "px-4 shrink-0" : "px-5"} ${trayTab === "gift" ? "shrink-0 transition-opacity hover:opacity-90" : ""}`}
                  style={VEIL_ACCENT_STYLE}
                >
                  {notePanel.send}
                </button>
              </div>
            </>
          )}

          {trayTab === "media" && (
            <>
              <input
                ref={fileInputRef}
                type="file"
                multiple
                accept="image/png,image/jpeg,image/gif,image/webp,application/pdf,video/mp4,video/webm,video/quicktime"
                className="hidden"
                onChange={(e) => {
                  const selected = Array.from(e.target.files || []);
                  e.target.value = "";
                  onChooseFiles(selected);
                }}
              />
              <div className="flex-1 flex items-center justify-center py-1">
                <button
                  type="button"
                  onClick={() => fileInputRef.current?.click()}
                  className="w-full max-w-[360px] h-full min-h-[112px] p-4 rounded-[18px] flex flex-col items-center justify-center gap-2 cursor-pointer transition-colors hover:bg-black/[0.03]"
                  style={{ backgroundColor: "var(--veil-surface-strong)", border: "1px dashed var(--veil-border-strong)" }}
                >
                  <Upload className="w-5 h-5" style={{ color: "var(--veil-accent)" }} />
                  <span className="text-[13px] font-medium">选择本地图片、视频或 PDF</span>
                  <span className="text-[11.5px]" style={VEIL_MUTED}>支持多选上传</span>
                </button>
              </div>
            </>
          )}

          {trayTab === "decision" && (
            <div className="flex-1 flex flex-col justify-between gap-2 min-h-0">
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-2 overflow-y-auto veil-scroll">
                {DECISION_PRESETS.map((preset) => (
                  <button
                    key={preset.question}
                    type="button"
                    onClick={async () => { if ((await onSendDecision(preset.question, preset.options)) !== false) setTrayTab("main"); }}
                    className="veil-card-strong p-2.5 rounded-[14px] text-left cursor-pointer hover:bg-black/[0.03]"
                  >
                    <div className="text-[12px] font-medium">{preset.question}</div>
                    <div className="text-[11px] mt-0.5 truncate" style={VEIL_MUTED}>{preset.options.join(" / ")}</div>
                  </button>
                ))}
              </div>
              <form
                onSubmit={async (e) => {
                  e.preventDefault();
                  if (!customDecisionQ.trim()) return;
                  if ((await onSendDecision(customDecisionQ.trim(), ["好呀，听你的", "再考虑五分钟", `交由 ${peterName} 买单`])) === false) return;
                  setCustomDecisionQ("");
                  setTrayTab("main");
                }}
                className="flex items-center gap-2 shrink-0"
              >
                <input type="text" value={customDecisionQ} onChange={(e) => setCustomDecisionQ(e.target.value)} placeholder="自定义问题…" className={`${FIELD} flex-1 px-3.5 py-1.5 rounded-full text-[12.5px]`} />
                <button type="submit" disabled={!customDecisionQ.trim()} className="h-8 px-4 rounded-full text-[12.5px] font-medium cursor-pointer shrink-0 disabled:opacity-40" style={VEIL_ACCENT_STYLE}>
                  抽签
                </button>
              </form>
            </div>
          )}
        </Panel>
      )}
    </div>
  );
}
