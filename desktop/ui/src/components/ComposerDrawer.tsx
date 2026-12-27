import React, { useRef, useState } from "react";
import { Check, ChevronLeft, SlidersHorizontal, Upload } from "lucide-react";
import type { ReasoningEffort, StickerPack, StickerPayload, VeilModel } from "../types/veil";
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

export type TrayTab = "main" | "stickers" | "media" | "transfer" | "gift" | "whisper" | "decision" | "sticky" | "models";

export interface MobileModelPickerProps {
  models: VeilModel[];
  providers: { id: string; name: string }[];
  activeModelId: string;
  selectedProvider: string | null;
  onSelectProvider: (id: string) => void;
  onSelectModel: (id: string) => void;
}

export interface DrawerActions {
  stickers?: StickerPayload[];
  stickerPacks?: StickerPack[];
  onStickerCatalog?: React.ComponentProps<typeof StickerTray>["change"];
  onStickerUpload?: React.ComponentProps<typeof StickerTray>["upload"];
  onSendSticker: (sticker: StickerPayload) => void;
  onSendTransfer: (amount: number, note: string) => Promise<boolean> | void;
  onSendGift: (emoji: string, content: string) => Promise<boolean> | void;
  onSendWhisper: (secret: string, hint: string, confirm: () => void) => Promise<boolean> | void;
  onSendDecision: (question: string, options: string[], confirm?: () => void) => Promise<boolean> | void;
  onAddStickyNote: (content: string) => Promise<boolean> | void;
}

const QUICK_AMOUNTS = [0.5, 1.0, 5.2, 13.14];
const GIFT_EMOJI_PRESETS = ["🎁", "💸", "🧾", "☕", "🍰", "💌", "🕷️", "🎀"];
const DECISION_PRESETS: { question: string; options: string[] }[] = [
  { question: "今天的纪律税怎么判？", options: ["免税放过他", "再罚 ¥0.50", "写三句好听的抵债"] },
  { question: "今晚什么时候睡觉？", options: ["立刻乖乖盖被子", "再聊最后十分钟", "听完一首歌就睡"] },
  { question: "明天零花钱加不加薪？", options: ["涨到 ¥1.50", "维持 ¥1.00", "先记账上观察一天"] },
];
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
  reasoningEffort,
  reasoningEffortOptions = [],
  onChangeReasoningEffort,
  modelPicker,
  onOpenChatSettings,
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
  reasoningEffort?: ReasoningEffort;
  reasoningEffortOptions?: ReasoningEffort[];
  onChangeReasoningEffort?: (effort: ReasoningEffort) => void;
  modelPicker?: MobileModelPickerProps;
  onOpenChatSettings?: () => void;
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

  const clearWhisper = () => {
    setWhisperSecret((value) => value === whisperSecret ? "" : value);
    setWhisperHint((value) => value === whisperHint ? "" : value);
  };
  const notePanel =
    trayTab === "gift"
      ? { title: "送一份礼物", value: giftContent, set: setGiftContent, placeholder: "写下礼物内容…", send: "送出礼物", submit: () => onSendGift(giftEmoji.trim() || "🎁", giftContent.trim()) }
      : trayTab === "whisper"
        ? { title: "悄悄话", value: whisperSecret, set: setWhisperSecret, placeholder: "写下悄悄话…", send: "折好发送", submit: () => onSendWhisper(whisperSecret.trim(), whisperHint.trim(), clearWhisper) }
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
            if (trayTab !== "whisper") notePanel.set("");
            setTrayTab("main");
          }
        : undefined;
  const Panel = submit ? "form" : "div";

  const activeModel = modelPicker?.models.find((m) => m.id === modelPicker.activeModelId);
  const activeProviderId = modelPicker
    ? (modelPicker.providers.some((p) => p.id === modelPicker.selectedProvider)
        ? modelPicker.selectedProvider
        : activeModel?.providerId || modelPicker.providers[0]?.id)
    : null;
  const providerModels = modelPicker
    ? modelPicker.models.filter((m) => m.providerId === activeProviderId)
    : [];

  return (
    <div className={`${compactMobile && trayTab === "main" ? "px-4 pt-3.5 pb-3" : "h-full px-4 py-3"} flex flex-col overflow-y-auto veil-scroll`}>
      {trayTab === "main" ? (
        <div className={`flex flex-col ${compactMobile ? "justify-start gap-2.5" : "flex-1 justify-center gap-2"}`}>
          <div className={`w-full grid grid-cols-4 ${compactMobile ? "gap-x-3 gap-y-3" : "gap-3"}`}>
            {[
              ...TRAY_TILES.filter((tile) => (compactMobile ? tile !== null : true)),
              ...(compactMobile && onOpenChatSettings ? ([["settings", "聊天设置", SlidersHorizontal]] as const) : []),
            ].map((tile, index) => {
              if (!tile) return <span key={index} aria-hidden="true" />;
              const [id, label, Icon] = tile;
              return (
                <button
                  key={id}
                  type="button"
                  onClick={() => (id === "settings" ? onOpenChatSettings?.() : setTrayTab(id))}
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
                        ? "veil-card-strong w-[48px] h-[48px] rounded-[15px] flex items-center justify-center transition-all duration-150 group-active:scale-92"
                        : "w-10 h-10 rounded-[13px] flex items-center justify-center shrink-0 transition-colors"
                    }
                    style={compactMobile ? tileShadow : { backgroundColor: "var(--veil-surface-muted)" }}
                  >
                    <Icon className="w-[19px] h-[19px]" />
                  </div>
                  <span
                    className={compactMobile ? "text-[11px] font-medium whitespace-nowrap" : "text-[13px] font-medium whitespace-nowrap truncate"}
                    style={{ color: compactMobile ? "var(--veil-ink-secondary)" : "var(--veil-ink)" }}
                  >
                    {label}
                  </span>
                </button>
              );
            })}
          </div>
        </div>
      ) : (
        <Panel key={trayTab} className="flex-1 flex flex-col min-h-0" onSubmit={submit}>
          <div className="flex items-center justify-between mb-2 shrink-0">
            <button type="button" onClick={() => setTrayTab("main")} className="inline-flex items-center gap-0.5 text-[12px] font-medium cursor-pointer" style={{ color: "var(--veil-ink-secondary)" }}>
              <ChevronLeft className="w-4 h-4" />
              <span>返回</span>
            </button>
            <span className="text-[12.5px] font-medium">
              {trayTab === "models"
                ? "切换中转站与模型"
                : notePanel?.title || TRAY_TILES.find((tile) => tile?.[0] === trayTab)?.[1] || ""}
            </span>
            <span className="w-10" aria-hidden="true" />
          </div>

          {trayTab === "models" && modelPicker && (
            <div className="flex-1 flex flex-col min-h-0 gap-2.5">
              {reasoningEffortOptions.length > 0 && onChangeReasoningEffort && (
                <div className="flex items-center gap-2 min-w-0 shrink-0">
                  <span className="text-[11.5px] font-medium shrink-0" style={VEIL_MUTED}>思考</span>
                  <div
                    className="flex-1 min-w-0 flex items-center gap-0.5 p-0.5 rounded-full overflow-x-auto veil-no-scrollbar"
                    style={{ backgroundColor: "var(--veil-surface-muted)", border: "1px solid var(--veil-hairline)" }}
                  >
                    {reasoningEffortOptions.map((opt) => {
                      const active = reasoningEffort === opt;
                      return (
                        <button
                          key={opt || "default"}
                          type="button"
                          onClick={() => onChangeReasoningEffort(opt)}
                          className="flex-1 min-w-[44px] h-7 px-2 rounded-full text-[11.5px] font-mono-num font-medium cursor-pointer whitespace-nowrap transition-all active:scale-95"
                          style={{
                            backgroundColor: active ? "var(--veil-surface-strong)" : "transparent",
                            color: active ? "var(--veil-accent)" : "var(--veil-ink-secondary)",
                            boxShadow: active ? "var(--veil-shadow-bubble)" : "none",
                          }}
                        >
                          {opt || "默认"}
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}
              <div className="flex items-center gap-1.5 overflow-x-auto veil-no-scrollbar shrink-0 pb-0.5">
                {modelPicker.providers.map((p) => {
                  const selected = p.id === activeProviderId;
                  return (
                    <button
                      key={p.id}
                      type="button"
                      data-provider-id={p.id}
                      onClick={() => modelPicker.onSelectProvider(p.id)}
                      className="px-3 h-7 rounded-full text-[12px] font-medium whitespace-nowrap shrink-0 cursor-pointer"
                      style={{
                        backgroundColor: selected ? "var(--veil-accent-soft)" : "var(--veil-surface-muted)",
                        color: selected ? "var(--veil-accent)" : "var(--veil-ink-secondary)",
                        border: selected ? "1px solid var(--veil-accent)" : "1px solid transparent",
                      }}
                    >
                      {p.name}
                    </button>
                  );
                })}
              </div>
              <div className="flex-1 overflow-y-auto veil-scroll space-y-1.5 pr-0.5">
                {!providerModels.length && <p className="py-5 text-center text-[12px]" style={VEIL_MUTED}>尚未接入模型</p>}
                {providerModels.map((m) => {
                  const selected = m.id === modelPicker.activeModelId;
                  return (
                    <button
                      key={m.id}
                      type="button"
                      data-model-id={m.id}
                      onClick={() => {
                        modelPicker.onSelectModel(m.id);
                        setTrayTab("main");
                      }}
                      className="w-full px-3.5 py-2.5 rounded-[14px] flex items-center justify-between gap-2 text-left cursor-pointer"
                      style={{
                        backgroundColor: selected ? "var(--veil-accent-soft)" : "var(--veil-surface-strong)",
                        border: "1px solid var(--veil-border)",
                        color: selected ? "var(--veil-accent)" : "var(--veil-ink)",
                      }}
                    >
                      <div className="min-w-0">
                        <div className="text-[13px] font-semibold truncate">{m.shortName}</div>
                        <div className="text-[11px] truncate" style={VEIL_MUTED}>{m.variant || m.provider}</div>
                        {m.billingNotice && <p className="text-[11px] leading-relaxed" style={VEIL_MUTED}>{m.billingNotice}</p>}
                      </div>
                      {selected && <Check className="w-4 h-4 shrink-0" />}
                    </button>
                  );
                })}
              </div>
            </div>
          )}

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
                  const clear = () => setCustomDecisionQ((value) => value === customDecisionQ ? "" : value);
                  const options = ["好呀，听你的", "再考虑五分钟", `交由 ${peterName} 买单`];
                  if ((await onSendDecision(customDecisionQ.trim(), options, clear)) === false) return;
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
