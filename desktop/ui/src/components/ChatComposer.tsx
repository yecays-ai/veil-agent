import { useEffect, useRef, useState } from "react";
import { AudioRecorder, useAudioRecorder } from "./vendor/audio-recorder";
import "./voice-recorder-theme.css";
import { ChevronDown, Plus, Sparkles, Square, X } from "lucide-react";
import type { ChatMessage, ReasoningEffort } from "../types/veil";
import { RequestReplyStarIcon, SendSoftIcon, TranslateSoftIcon } from "./icons/VeilIcons";
import { prepareChatFile } from "./LiveMedia";
import { ComposerDrawer, type DrawerActions, type MobileModelPickerProps, type TrayTab } from "./ComposerDrawer";
import { errorMessage, VEIL_ACCENT_STYLE, VEIL_MUTED } from "./uiPrimitives";

interface ChatComposerProps extends DrawerActions {
  onSend: (text: string) => Promise<boolean> | void;
  onSendFiles?: (files: File[], caption: string) => Promise<boolean>;
  onSendVoice?: (blob: Blob, duration: number) => Promise<void>;
  onRequestReply: () => void;
  onTrayOpenChange: (open: boolean) => void;
  showTranslation: boolean;
  onToggleTranslation: () => void;
  reasoningEffort: ReasoningEffort;
  reasoningEffortOptions: ReasoningEffort[];
  onChangeReasoningEffort: (effort: ReasoningEffort) => void;
  quotedMessage: ChatMessage | null;
  onClearQuote: () => void;
  disabled?: boolean;
  isBusy?: boolean;
  compactMobile?: boolean;
  peterName?: string;
  modelPicker?: MobileModelPickerProps;
  onOpenChatSettings?: () => void;
}

const effortLabel = (effort: ReasoningEffort) => effort || "默认";

function FilePreview({ file, remove }: { file: File; remove: () => void }) {
  const [url, setUrl] = useState("");
  useEffect(() => {
    if (!file.type.startsWith("image/")) return;
    const next = URL.createObjectURL(file);
    setUrl(next);
    return () => URL.revokeObjectURL(next);
  }, [file]);
  return (
    <div className="relative shrink-0 w-16 h-16 rounded-xl overflow-hidden" style={{ background: "var(--veil-surface-muted)" }}>
      {url ? <img src={url} alt={file.name} className="w-full h-full object-cover" /> : <span className="block text-xs p-1 break-all">{file.name}</span>}
      <button type="button" aria-label={`移除 ${file.name}`} onClick={remove} className="absolute top-0 right-0 rounded-full bg-black/60 text-white w-5 h-5">
        ×
      </button>
    </div>
  );
}

export function ChatComposer({
  onSend,
  onSendFiles,
  onSendVoice,
  onRequestReply,
  onTrayOpenChange,
  showTranslation,
  onToggleTranslation,
  reasoningEffort,
  reasoningEffortOptions,
  onChangeReasoningEffort,
  quotedMessage,
  onClearQuote,
  disabled,
  isBusy = false,
  compactMobile = false,
  peterName = "Peter",
  modelPicker,
  onOpenChatSettings,
  ...drawerActions
}: ChatComposerProps) {
  const [text, setText] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [sendingFiles, setSendingFiles] = useState(false);
  const [preparingFiles, setPreparingFiles] = useState(false);
  const [fileError, setFileError] = useState("");
  const [keyboardVisible, setKeyboardVisible] = useState(false);
  const [trayOpen, setTrayOpen] = useState(false);
  const [trayTab, setTrayTab] = useState<TrayTab>("main");
  const [depthMenuOpen, setDepthMenuOpen] = useState(false);
  const [voiceSending, setVoiceSending] = useState(false);
  const [voiceError, setVoiceError] = useState("");
  const voiceIntent = useRef<"start" | "send" | null>(null);
  const voiceDuration = useRef(0);
  const choosingFiles = useRef(false);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const depthRef = useRef<HTMLDivElement>(null);
  const composerRef = useRef<HTMLDivElement>(null);

  const controls = useAudioRecorder((e) => {
    voiceIntent.current = null;
    setVoiceSending(false);
    setVoiceError(e.message);
    onTrayOpenChange(false);
  }, async (blob) => {
    const intent = voiceIntent.current;
    voiceIntent.current = null;
    if (intent !== "send") {
      if (intent) onTrayOpenChange(false);
      return;
    }
    try {
      await onSendVoice?.(blob, Math.max(1, voiceDuration.current));
    } finally {
      setVoiceSending(false);
      onTrayOpenChange(false);
    }
  });
  const voiceActive = controls.isRecording || voiceSending;

  useEffect(() => {
    if (!compactMobile) return;
    const update = () => setKeyboardVisible(document.documentElement.classList.contains("phone-draft-keyboard-open"));
    const observer = new MutationObserver(update);
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
    update();
    return () => observer.disconnect();
  }, [compactMobile]);

  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.max(compactMobile ? 24 : 44, Math.min(el.scrollHeight, compactMobile ? 104 : 152))}px`;
  }, [text, compactMobile, voiceActive]);

  // Match #701 mobile-bridge.js: sync tray/composing BEFORE blur so switching keyboard -> panel never triggers premature reply.
  const setTrayState = (nextOpen: boolean, nextTab: TrayTab = "main") => {
    onTrayOpenChange(nextOpen);
    setTrayOpen(nextOpen);
    if (nextOpen) setTrayTab(nextTab);
    else window.setTimeout(() => setTrayTab("main"), 240);
    if (nextOpen && compactMobile) textareaRef.current?.blur();
  };

  // Keep iOS soft keyboard open when tapping composer buttons while editing draft (#701 keepDraftFocus).
  const keepDraftFocus = (e: React.PointerEvent | React.MouseEvent) => {
    if (compactMobile && e.button === 0 && document.activeElement === textareaRef.current) e.preventDefault();
  };
  const focusGuard = { onPointerDown: keepDraftFocus, onMouseDown: keepDraftFocus };

  useEffect(() => {
    if (!depthMenuOpen && !trayOpen) return;
    const handleOutside = (e: MouseEvent) => {
      if (depthRef.current && !depthRef.current.contains(e.target as Node)) setDepthMenuOpen(false);
      if (trayOpen && composerRef.current && !composerRef.current.contains(e.target as Node)) setTrayState(false);
    };
    document.addEventListener("pointerdown", handleOutside);
    return () => document.removeEventListener("pointerdown", handleOutside);
  }, [depthMenuOpen, trayOpen, onTrayOpenChange]);

  const submit = async () => {
    if (voiceActive) return;
    const trimmed = text.trim();
    if ((!trimmed && !files.length) || disabled || sendingFiles || preparingFiles) return;
    if (files.length) {
      if (!onSendFiles) return setFileError("文件发送暂不可用");
      setSendingFiles(true);
      setFileError("");
      try {
        if (!(await onSendFiles(files, trimmed))) return setFileError("发送失败，请重试");
      } catch {
        return setFileError("发送失败，请重试");
      } finally {
        setSendingFiles(false);
      }
      setFiles((current) => current.filter((file) => !files.includes(file)));
      setText((prev) => (prev.trim() === trimmed ? "" : prev));
    } else {
      setText("");
      if ((await onSend(trimmed)) === false) return setText((prev) => (prev ? trimmed + "\n" + prev : trimmed));
    }
    if (textareaRef.current) textareaRef.current.style.height = compactMobile ? "24px" : "44px";
  };

  const chooseFiles = async (selected: File[]) => {
    if (!selected.length || choosingFiles.current) return;
    choosingFiles.current = true;
    setPreparingFiles(true);
    setFileError("");
    let err = "";
    try {
      const room = Math.max(0, 6 - files.length), ready: File[] = [];
      if (selected.length > room) err = "一次最多 6 个文件";
      for (const file of selected.slice(0, room)) {
        try {
          ready.push(await prepareChatFile(file));
        } catch (e) {
          err = errorMessage(e);
        }
      }
      setFiles((old) => [...old, ...ready]);
      if (err) setFileError(err);
      if (ready.length) setTrayTab("main");
    } finally {
      choosingFiles.current = false;
      setPreparingFiles(false);
    }
  };

  const canSend = (!!text.trim() || files.length > 0) && !disabled && !voiceActive && !sendingFiles && !preparingFiles;

  const voiceRecorder = (
    <div
      className={`veil-voice-recorder ${voiceActive ? "flex-1 min-w-0" : "shrink-0"}`}
      data-sending={(voiceSending && !controls.isRecording) || undefined}
    >
      <AudioRecorder
        controls={controls}
        onMic={() => {
          if (!controls.isRecording) {
            if (disabled || voiceSending || voiceIntent.current === "start" || controls.mediaRecorder) return;
            voiceIntent.current = "start";
            setVoiceError("");
            setTrayOpen(false);
            setDepthMenuOpen(false);
            onTrayOpenChange(true);
            controls.startRecording();
          } else {
            voiceIntent.current = "send";
            voiceDuration.current = controls.recordingTime;
            setVoiceSending(true);
            controls.stopRecording();
          }
        }}
        onCancel={() => {
          voiceIntent.current = null;
          onTrayOpenChange(false);
          controls.stopRecording();
        }}
      />
      {voiceSending && !controls.isRecording && <span className="text-sm" role="status">正在发送语音…</span>}
    </div>
  );

  const trayButton = (
    <button
      type="button"
      {...focusGuard}
      onClick={() => setTrayState(!trayOpen, "main")}
      disabled={voiceActive}
      aria-expanded={trayOpen}
      className="w-9 h-9 rounded-full inline-flex items-center justify-center shrink-0 cursor-pointer transition-all active:scale-92 hover:bg-black/[0.04]"
      style={{ backgroundColor: trayOpen ? "var(--veil-accent-soft)" : "transparent", color: trayOpen ? "var(--veil-accent)" : "var(--veil-ink-secondary)" }}
      aria-label={compactMobile ? "更多功能" : trayOpen ? "收起面板" : "展开面板"}
    >
      <Plus className={`w-[19px] h-[19px] transition-transform duration-200 ${trayOpen ? "rotate-45" : ""}`} />
    </button>
  );

  const replyButton = (
    <button
      type="button"
      {...focusGuard}
      onClick={() => { if (trayOpen) setTrayState(false); onRequestReply(); }}
      disabled={disabled}
      className="relative w-9 h-9 rounded-full inline-flex items-center justify-center shrink-0 cursor-pointer disabled:opacity-40 transition-all active:scale-95 hover:bg-black/[0.04]"
      style={{ color: "var(--veil-ink-secondary)" }}
      aria-label={compactMobile ? "立刻回复" : `让 ${peterName} 立刻回复`}
      title={`让 ${peterName} 立刻回复`}
    >
      <RequestReplyStarIcon className="w-[18px] h-[18px]" />
    </button>
  );

  const showStopMode = isBusy && !text.trim() && files.length === 0 && !voiceActive && !disabled;
  const sendButton = (
    <button
      type="button"
      {...focusGuard}
      onClick={showStopMode ? onRequestReply : submit}
      disabled={!showStopMode && !canSend}
      data-mode={showStopMode ? "stop" : "send"}
      className="w-9 h-9 rounded-full inline-flex items-center justify-center shrink-0 transition-all duration-150 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed hover:brightness-105 active:scale-95"
      style={{
        ...VEIL_ACCENT_STYLE,
        boxShadow: (canSend || showStopMode) && !compactMobile ? "0 4px 12px -4px color-mix(in srgb, var(--veil-accent) 60%, transparent)" : "none",
      }}
      aria-label={showStopMode ? "停止回复" : compactMobile ? "发送" : "发送消息"}
      title={showStopMode ? "停止回复" : "发送消息"}
    >
      {showStopMode ? <Square className="w-3.5 h-3.5 fill-current" /> : <SendSoftIcon className="w-4 h-4" />}
    </button>
  );

  const translationControl = (
    <button
      type="button"
      onClick={onToggleTranslation}
      aria-pressed={showTranslation}
      className="h-9 px-2.5 sm:px-3 rounded-full inline-flex items-center gap-1.5 text-[12.5px] font-medium transition-colors cursor-pointer whitespace-nowrap shrink-0"
      style={{ backgroundColor: showTranslation ? "var(--veil-accent-soft)" : "transparent", color: showTranslation ? "var(--veil-accent)" : "var(--veil-ink-muted)" }}
      title="双语译文"
    >
      <TranslateSoftIcon className="w-[15px] h-[15px] shrink-0" />
      <span className="hidden sm:inline leading-none">双语译文</span>
    </button>
  );

  const depthControl = (
    <div ref={depthRef} className="relative">
      <button
        type="button"
        onClick={() => setDepthMenuOpen((v) => !v)}
        className="h-9 px-2 sm:px-2.5 rounded-full inline-flex items-center gap-1 text-[12.5px] font-medium transition-colors cursor-pointer whitespace-nowrap shrink-0 hover:bg-black/[0.04]"
        style={{ color: "var(--veil-ink-secondary)", backgroundColor: depthMenuOpen ? "var(--veil-surface-muted)" : "transparent" }}
        aria-expanded={depthMenuOpen}
        title="思考强度"
      >
        <span className="leading-none font-mono-num">{effortLabel(reasoningEffort)}</span>
        <ChevronDown className="w-3.5 h-3.5 opacity-70 shrink-0" />
      </button>
      {depthMenuOpen && (
        <div className="veil-pop-enter veil-glass-strong absolute bottom-[calc(100%+10px)] right-0 min-w-[116px] rounded-[16px] p-1 z-40">
          {reasoningEffortOptions.map((opt) => (
            <button
              key={opt || "default"}
              type="button"
              onClick={() => { onChangeReasoningEffort(opt); setDepthMenuOpen(false); }}
              className="w-full text-left px-3 py-1.5 rounded-xl text-[12.5px] font-mono-num cursor-pointer hover:bg-black/[0.04]"
              style={{
                backgroundColor: reasoningEffort === opt ? "var(--veil-accent-soft)" : "transparent",
                color: reasoningEffort === opt ? "var(--veil-accent)" : "var(--veil-ink)",
                fontWeight: reasoningEffort === opt ? 600 : 400,
              }}
            >
              {effortLabel(opt)}
            </button>
          ))}
        </div>
      )}
    </div>
  );

  const draftInput = (
    <textarea
      data-chat-draft
      ref={textareaRef}
      onPaste={(e) => {
        const selected = Array.from(e.clipboardData.files || []);
        if (selected.length) { e.preventDefault(); void chooseFiles(selected); }
      }}
      onFocus={() => { if (compactMobile && trayOpen) setTrayState(false); }}
      disabled={voiceActive}
      rows={compactMobile ? 1 : 2}
      value={text}
      onChange={(e) => setText(e.target.value)}
      onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); void submit(); } }}
      placeholder={`和 ${peterName} 说点什么…`}
      className={
        compactMobile
          ? "flex-1 min-w-0 resize-none bg-transparent text-[16px] leading-[1.45] focus:outline-none max-h-[104px] veil-scroll"
          : "block w-full min-h-[44px] max-h-[152px] resize-none bg-transparent text-[14.5px] leading-[1.6] focus:outline-none veil-scroll"
      }
      style={{ color: "var(--veil-ink)" }}
      aria-label={compactMobile ? undefined : `输入给 ${peterName} 的消息`}
    />
  );

  const noticesAndPreviews = (
    <>
      {quotedMessage && (
        <div
          className={
            compactMobile
              ? "veil-card-strong mb-2 flex items-center justify-between gap-2 px-3 py-1.5 rounded-2xl text-[12px]"
              : "flex items-center justify-between gap-3 px-4 pt-3 pb-2 text-[12px]"
          }
          style={{ ...(compactMobile ? {} : { borderBottom: "1px solid var(--veil-hairline)" }), color: "var(--veil-ink-secondary)" }}
        >
          <div className="min-w-0 flex-1 pl-2.5 py-0.5 border-l-[3px] rounded-r-md" style={{ borderColor: "var(--veil-accent)", backgroundColor: "color-mix(in srgb, var(--veil-accent) 7%, transparent)" }}>
            <div className="text-[11px] font-semibold truncate" style={{ color: "var(--veil-ink)" }}>
              {quotedMessage.sender === "peter" ? peterName : "我"}
            </div>
            <div className="truncate opacity-80">{quotedMessage.content.replace(/^> [^\n]+：\n(?:>[^\n]*(?:\n|$))+\n?/, "")}</div>
          </div>
          <button
            type="button"
            onPointerDown={keepDraftFocus}
            onClick={onClearQuote}
            className={(compactMobile ? "w-7 h-7" : "w-6 h-6 hover:bg-black/5") + " rounded-full flex items-center justify-center shrink-0 cursor-pointer"}
            style={VEIL_MUTED}
            aria-label="取消引用"
          >
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      )}
      {voiceError && (
        <div role="alert" className={compactMobile ? "text-xs" : "px-4 text-xs"} style={{ color: "var(--veil-danger)" }}>
          {voiceError} <button onClick={() => setVoiceError("")}>×</button>
        </div>
      )}
      {files.length > 0 && (
        <div className="flex gap-2 overflow-x-auto px-3 py-2">
          {files.map((file, index) => (
            <FilePreview key={`${file.name}-${index}`} file={file} remove={() => setFiles((cur) => cur.filter((_, i) => i !== index))} />
          ))}
        </div>
      )}
      {fileError && <div role="alert" className="px-4.5 pt-2 text-[12px]" style={{ color: "var(--veil-danger)" }}>{fileError}</div>}
    </>
  );

  const panelHeight = compactMobile
    ? "min(var(--phone-keyboard-height, 310px), calc(var(--phone-viewport-height,100lvh) - 110px))"
    : "216px";
  const panelMaxHeight = !trayOpen || (compactMobile && keyboardVisible)
    ? "0px"
    : compactMobile && trayTab === "main" ? "340px" : panelHeight;

  const activeModel = modelPicker?.models.find((m) => m.id === modelPicker.activeModelId);
  const compactModelLabel =
    activeModel?.shortName?.replace(/^\[[^\]]+\]\s*/, "").trim() || activeModel?.shortName || "选择模型";
  const mobileModelButton =
    compactMobile && modelPicker && modelPicker.models.length > 0 ? (
      <button
        type="button"
        disabled={voiceActive}
        {...focusGuard}
        onClick={() => setTrayState(!(trayOpen && trayTab === "models"), "models")}
        className="h-8 max-w-[205px] px-2.5 rounded-full inline-flex items-center gap-1.5 text-[12px] font-medium cursor-pointer transition-all active:scale-95 min-w-0"
        style={{
          backgroundColor: trayOpen && trayTab === "models" ? "var(--veil-accent-soft)" : "var(--veil-surface-muted)",
          color: trayOpen && trayTab === "models" ? "var(--veil-accent)" : "var(--veil-ink-secondary)",
          border: trayOpen && trayTab === "models" ? "1px solid var(--veil-accent)" : "1px solid var(--veil-hairline)",
        }}
        aria-label="切换模型"
      >
        <Sparkles className="w-3.5 h-3.5 shrink-0" style={{ color: "var(--veil-accent)" }} />
        <span className="truncate font-medium" style={{ color: trayOpen && trayTab === "models" ? "var(--veil-accent)" : "var(--veil-ink)" }}>
          {compactModelLabel}
        </span>
        {reasoningEffort && <span className="text-[10.5px] opacity-75 shrink-0 font-mono-num">{reasoningEffort}</span>}
      </button>
    ) : null;

  const drawerRegion = (
    <div
      className={`overflow-hidden transition-[max-height,opacity] duration-220 ease-out ${compactMobile ? "rounded-b-[26px]" : "rounded-b-[24px]"}`}
      inert={!trayOpen}
      aria-hidden={!trayOpen}
      style={{
        height: trayOpen && (!compactMobile || (trayTab !== "main" && !keyboardVisible))
          ? panelHeight
          : undefined,
        maxHeight: panelMaxHeight,
        opacity: trayOpen ? 1 : 0,
        borderTop: trayOpen ? "1px solid var(--veil-hairline)" : "none",
        backgroundColor: compactMobile ? "transparent" : "var(--veil-surface)",
      }}
    >
      <ComposerDrawer
        {...drawerActions}
        trayTab={trayTab}
        setTrayTab={setTrayTab}
        onChooseFiles={(picked) => void chooseFiles(picked)}
        compactMobile={compactMobile}
        peterName={peterName}
        reasoningEffort={reasoningEffort}
        reasoningEffortOptions={reasoningEffortOptions}
        onChangeReasoningEffort={onChangeReasoningEffort}
        modelPicker={modelPicker}
        onOpenChatSettings={onOpenChatSettings && (() => {
          setTrayState(false);
          onOpenChatSettings();
        })}
      />
    </div>
  );

  return (
    <div
      ref={composerRef}
      onDragOver={(e) => { if (!compactMobile && e.dataTransfer.types.includes("Files")) e.preventDefault(); }}
      onDrop={(e) => {
        if (compactMobile || !e.dataTransfer.files.length) return;
        e.preventDefault();
        if (!disabled && !voiceActive) void chooseFiles(Array.from(e.dataTransfer.files));
      }}
      className={compactMobile ? "shrink-0 bg-transparent" : "shrink-0 px-4 sm:px-8 pb-4 pt-1.5"}
    >
      <div className={compactMobile ? `px-3 pt-1 ${keyboardVisible ? "pb-1" : "pb-2"}` : "max-w-[820px] mx-auto"}>
        {compactMobile && noticesAndPreviews}
        <div
          className={
            compactMobile
              ? "rounded-[26px] overflow-hidden transition-shadow duration-200"
              : "veil-glass-strong veil-focus-ring relative z-20 rounded-[24px] transition-all duration-200 focus-within:ring-2 overflow-visible"
          }
          style={
            compactMobile
              ? {
                  backgroundColor: "color-mix(in srgb, var(--veil-glass-strong) 86%, transparent)",
                  border: "1px solid var(--veil-border)",
                  backdropFilter: "blur(26px) saturate(165%)",
                  WebkitBackdropFilter: "blur(26px) saturate(165%)",
                  boxShadow: "var(--veil-glass-rim), var(--veil-shadow-float)",
                }
              : undefined
          }
        >
          {!compactMobile && noticesAndPreviews}
          <div className={compactMobile ? "px-4 pt-3 pb-1 flex items-center" : "px-4.5 pt-3.5 pb-1.5"} hidden={voiceActive}>
            {draftInput}
          </div>
          <div className={`flex items-center justify-between min-w-0 ${compactMobile ? "gap-1 px-2.5 pb-2 pt-0.5" : "gap-1.5 px-3 pb-2.5 pt-1"}`}>
            {!voiceActive && (
              <div className="flex items-center gap-1 min-w-0">
                {trayButton}
                {compactMobile ? mobileModelButton : translationControl}
              </div>
            )}
            <div className={[
              "flex items-center",
              compactMobile ? "gap-0.5" : "gap-1 sm:gap-1.5",
              voiceActive ? "flex-1 min-w-0" : "shrink-0",
              voiceActive && compactMobile ? "py-1 px-1" : "",
            ].join(" ")}>
              {!compactMobile && !voiceActive && depthControl}
              {voiceRecorder}
              {!voiceActive && replyButton}
              {!voiceActive && sendButton}
            </div>
          </div>
          {drawerRegion}
        </div>
        {compactMobile && <div className="veil-safe-bottom" />}
      </div>
    </div>
  );
}
