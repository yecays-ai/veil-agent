import { useEffect, useMemo, useRef, useState, type ComponentProps, type Dispatch, type SetStateAction } from "react";
import type { ChatMessage, NavId, ReasoningEffort, StickerCatalog } from "../types/veil";
import type { MobilePushState } from "../mobileTransport";
import type { DesktopAppearance } from "./VeilWallpaperLayer";
import type { TimelineSignals, useLiveTimeline } from "../useLiveTimeline";
import { api, changesQuote, isConversationMessage, projectEvents, decorateChatMessage, previewChatText, fetchArchive } from "../liveChat";
import { fetchStickerCatalog } from "../stickerCatalog";
import { encodeFile, useChatDelivery, type SelectedQuote } from "../useChatDelivery";
import { TopModelIsland } from "./TopModelIsland";
import { ChatStage } from "./ChatStage";
import { ChatComposer } from "./ChatComposer";
import { ChatSettingsDrawer } from "./ChatSettingsDrawer";
import { PendingApprovalCards, type usePendingApprovals } from "./PendingApprovals";
import { ModalShell } from "./OverlayShells";
import { useStoredString } from "./uiPrimitives";

export type ChatIntentPayload =
  | { type: "date"; day: string }
  | { type: "message"; id: string }
  | { type: "approval"; id: string }
  | { type: "clearArchive" };
export type ChatIntent = (ChatIntentPayload & { seq: number }) | null;

interface ChatWorkspaceProps {
  chatScope: boolean;
  mobile: boolean;
  onBackMobile?: () => void;
  isEditingMobileDraft?: () => boolean;
  timeline: ReturnType<typeof useLiveTimeline>;
  stickerCatalog: StickerCatalog;
  signals: { current: TimelineSignals };
  pendingApprovals: ReturnType<typeof usePendingApprovals>;
  modelIsland: ComponentProps<typeof TopModelIsland>;
  reasoningEffort: ReasoningEffort;
  effortOptions: ReasoningEffort[];
  onChangeEffort: (next: ReasoningEffort) => void;
  userName: string;
  characterName: string;
  displayName: string;
  avatar: string | null;
  appearance: DesktopAppearance;
  onChangeAppearance: (next: DesktopAppearance) => void;
  chatWallpaperUrl: string | null;
  onChangeChatWallpaper: (url: string | null) => void;
  intent: ChatIntent;
  onNavigate: (id: NavId) => void;
  onOpenMemoryReview: () => void;
  onToggleFavorite: (id: string, favorite?: boolean) => void;
  phonePush?: MobilePushState | null;
  onPhonePush?: (enabled: boolean) => void;
  fail: (e: unknown) => void;
  setError: Dispatch<SetStateAction<string>>;
}

export function ChatWorkspace({
  chatScope,
  mobile,
  onBackMobile,
  isEditingMobileDraft,
  timeline,
  stickerCatalog,
  signals,
  pendingApprovals,
  modelIsland,
  reasoningEffort,
  effortOptions,
  onChangeEffort,
  userName,
  characterName,
  displayName,
  avatar,
  appearance,
  onChangeAppearance,
  chatWallpaperUrl,
  onChangeChatWallpaper,
  intent,
  onNavigate,
  onOpenMemoryReview,
  onToggleFavorite,
  phonePush,
  onPhonePush,
  fail,
  setError,
}: ChatWorkspaceProps) {
  const { messages, setMessages, snapshot, setSnapshot, together, balance, queuedReplies,
    flushReplies, setLifeRevision, relationship, setRelationship } = timeline;
  const { approvals, approvalError, decideApproval } = pendingApprovals;
  const [revealedWhispers, setRevealedWhispers] = useState<Set<string>>(() => new Set());
  const [searchDate, setSearchDate] = useState<string | null>(null);
  const [archiveContext, setArchiveContext] = useState<ChatMessage[] | null>(null);
  const [jumpTo, setJumpTo] = useState<string | null>(null);
  const [approvalTarget, setApprovalTarget] = useState<string | null>(null);
  const [quote, setQuote] = useState<SelectedQuote | null>(null);
  const [translationRaw, setTranslationRaw] = useStoredString("veil.chat.translation");
  const translation = translationRaw === "1";
  const toggleTranslation = () => setTranslationRaw(translation ? "0" : "1");
  const [sending, setSending] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<string[] | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [chatSettingsOpen, setChatSettingsOpen] = useState(false);
  const [confirmNew, setConfirmNew] = useState(false);
  const [showInteractionRaw, setShowInteractionRaw] = useStoredString("veil-show-interaction-activity");
  const showInteraction = showInteractionRaw === "true";

  const tray = useRef(false);
  const lock = useRef(false);
  const locateSeq = useRef(0);
  const stickyRequest = useRef(new Map<string, string>());
  const cardRequests = useRef(new Map<string, string>());
  const cardInFlight = useRef(new Set<string>());
  const client = useRef(crypto.randomUUID());
  const seq = useRef(0);
  const composing = useRef<boolean | undefined>(false);

  const composerPresence = () =>
    lock.current ||
    delivery.stickerPending() ||
    (!document.hidden &&
      (tray.current ||
        (isEditingMobileDraft
          ? isEditingMobileDraft()
          : document.hasFocus() && !!document.activeElement?.matches("[data-chat-draft]"))));

  function syncComposing(active: boolean, activity = false, renew = false) {
    if (!chatScope) return;
    if (active === composing.current && !activity && !renew) return;
    composing.current = active;
    const revision = ++seq.current;
    void api("/api/composing", { composing: active, client_id: client.current, seq: revision, activity }).catch(() => {
      if (seq.current === revision) composing.current = undefined;
    });
  }

  const delivery = useChatDelivery({
    lock,
    setSending,
    setMessages,
    setQuote,
    quote,
    supportsReplyTo: snapshot?.supports_reply_to,
    setError,
    flushReplies,
    syncComposing,
    composerPresence,
  });
  signals.current = { canonical: delivery.acknowledge, error: fail, archive: (events) => {
    if (events.some((e) => e.kind === "reset")) {
      ++locateSeq.current;
      setQuote(null);
      setArchiveContext(null);
      setJumpTo(null);
      return;
    }
    for (const e of events.filter(changesQuote)) {
      setQuote((old) => {
        if (!old || old.id !== e.message_id) return old;
        return e.edited ? { ...old, content: previewChatText(e.text) } : null;
      });
    }
    setArchiveContext((old) => old && projectEvents(old, events.filter((e) => e.kind === "voice_status" || (e.message_id &&
      old.some((m) => m.id === e.message_id || (m.quote?.id === e.message_id && changesQuote(e)))))));
  } };

  useEffect(() => {
    const update = () => syncComposing(composerPresence());
    const activity = (event: Event) =>
      event.target instanceof HTMLElement && event.target.matches("[data-chat-draft]")
        ? syncComposing(composerPresence(), true)
        : update();
    const timer = setInterval(() => {
      if (composing.current || composerPresence()) syncComposing(composerPresence(), false, true);
    }, 23000);
    const sub = new AbortController();
    for (const ev of ["focusin", "input", "pointerdown"]) document.addEventListener(ev, activity, { signal: sub.signal });
    for (const ev of ["focusout", "visibilitychange"]) document.addEventListener(ev, update, { signal: sub.signal });
    for (const ev of ["blur", "focus", "veil:composer-visibility"]) window.addEventListener(ev, update, { signal: sub.signal });
    return () => {
      clearInterval(timer);
      sub.abort();
      syncComposing(false, true);
    };
  }, []);

  async function locateMessage(id: string) {
    const sequence = ++locateSeq.current;
    try {
      const rows = messages.some((m) => m.id === id) ? null : await fetchArchive(new URLSearchParams({ id }));
      if (sequence !== locateSeq.current) return;
      if (rows && !rows.some((m) => m.id === id)) throw Error("找不到原消息");
      setArchiveContext(rows);
      setJumpTo(id);
    } catch (e) {
      if (sequence === locateSeq.current) fail(e);
    }
  }

  useEffect(() => {
    if (!intent) return;
    if (intent.type === "clearArchive") {
      ++locateSeq.current;
      setArchiveContext(null);
    } else if (intent.type === "date") {
      ++locateSeq.current;
      setArchiveContext(null);
      setSearchDate(intent.day);
    } else if (intent.type === "approval") {
      if (intent.id.startsWith("live-")) setJumpTo("event-" + intent.id.slice(5));
      else setApprovalTarget(intent.id);
    } else if (intent.type === "message") {
      void locateMessage(intent.id);
    }
  }, [intent?.seq]);

  async function action(act: string, id: string, extra: Record<string, unknown> = {}) {
    try {
      await api("/api/message/action", { action: act, message_id: id, ...extra });
      return true;
    } catch (e) {
      fail(e);
      return false;
    }
  }

  async function sendCard(act: string, payload: Record<string, string>) {
    const key = JSON.stringify([act, payload]);
    if (cardInFlight.current.has(key)) return false;
    const client_id = cardRequests.current.get(key) || crypto.randomUUID();
    cardRequests.current.set(key, client_id);
    cardInFlight.current.add(key);
    try {
      await api("/api/message/action", { action: act, card: { ...payload, client_id } });
      cardRequests.current.delete(key);
      return true;
    } catch (e) {
      fail(e);
      return false;
    } finally {
      cardInFlight.current.delete(key);
    }
  }

  const replying = !!snapshot?.busy;
  const chatOccupied = replying || snapshot?.message_action_busy || queuedReplies > 0;
  const reply = async (action: "request-reply" | "stop") => {
    if (lock.current) return;
    if (action === "request-reply" && queuedReplies) return flushReplies.current();
    lock.current = true;
    setSending(true);
    try {
      await api("/api/" + action, action === "stop" ? { scope: "reply" } : {});
      if (action === "stop") flushReplies.current();
    } catch (e) {
      fail(e);
    } finally {
      lock.current = false;
      setSending(false);
      syncComposing(composerPresence());
    }
  };

  async function deleteMessage() {
    const ids = deleteTarget;
    if (!ids?.length || deleting) return;
    setDeleting(true);
    const removed = new Set<string>(), persisted: string[] = [];
    try {
      for (const id of ids) {
        const target = (archiveContext || messages).find((m) => m.id === id);
        if (!target?.pendingVoice) { persisted.push(id); continue; }
        if (target.media?.localUrl) delivery.discardLocal(id);
        else if (target.media?.id) await delivery.discardRecording(target.media.id);
        removed.add(id);
      }
      if (persisted.length) {
        await api("/api/message/action", { action: "delete", ...(persisted.length === 1 ? { message_id: persisted[0] } : { message_ids: persisted }) });
        persisted.forEach((id) => removed.add(id));
      }
    } catch (e) {
      fail(e);
    } finally {
      setMessages((old) => old.filter((m) => !removed.has(m.id)));
      setArchiveContext((old) => old?.filter((m) => !removed.has(m.id)) || null);
      const remaining = ids.filter((id) => !removed.has(id));
      setDeleteTarget(remaining.length ? remaining : null);
      setDeleting(false);
    }
  }

  const stickers = useMemo(() => stickerCatalog.packs.flatMap((pack) => pack.stickers), [stickerCatalog]);
  const pageMessages = archiveContext || messages;
  const visibleMessages = useMemo(
    () => pageMessages.filter((m) => showInteraction || !m.optionalInteraction).map((m) => decorateChatMessage(m, stickers, stickerCatalog.history, revealedWhispers)),
    [pageMessages, stickers, stickerCatalog.history, revealedWhispers, showInteraction],
  );

  const newConversationDisabled = !snapshot?.ready || snapshot.stopped || chatOccupied || sending;
  const latestUser = messages.filter((m) => m.sender === "user" && isConversationMessage(m)).at(-1);
  const typing =
    (replying || queuedReplies > 0) &&
    !snapshot?.stopped &&
    !snapshot?.transcribing_voice &&
    !sending &&
    (!latestUser || !!(latestUser.read || latestUser.processing || latestUser.recalled)) &&
    !latestUser?.pendingVoice &&
    !latestUser?.pending &&
    !latestUser?.deliveryRejected;

  return (
    <div
      className="flex-1 flex flex-col min-w-0 min-h-0 veil-stage-enter"
    >
      {archiveContext && (
        <button
          type="button"
          className="text-xs self-center rounded-full px-3 py-1 cursor-pointer"
          style={{ color: "var(--veil-accent)", background: "var(--veil-accent-soft)" }}
          onClick={() => { ++locateSeq.current; setArchiveContext(null); setJumpTo(null); }}
        >
          返回当前聊天
        </button>
      )}
      <ChatStage
        onBackMobile={onBackMobile}
        messages={visibleMessages}
        arrivalReady={!!snapshot && !archiveContext}
        onOpenMemoryReview={onOpenMemoryReview}
        approvalSlot={
          !archiveContext ? (
            <PendingApprovalCards approvals={approvals} error={approvalError} onDecide={decideApproval} target={approvalTarget} />
          ) : undefined
        }
        jumpToMessageId={jumpTo}
        onClearJumpToMessage={() => setJumpTo(null)}
        onLocateArchive={locateMessage}
        chatActivity={together.activity}
        showTranslation={translation}
        autonomousMode={!!snapshot?.activity_enabled}
        onToggleAutonomous={() => void api("/api/activity", { enabled: !snapshot?.activity_enabled }).catch(fail)}
        allowanceBalance={balance}
        isPeterTyping={!archiveContext && typing}
        compactMobile={mobile}
        searchOpen={searchDate !== null}
        searchInitialDateKey={searchDate || null}
        onToggleSearch={() => setSearchDate((v) => (v === null ? "" : null))}
        onToggleBookmark={(id, favorite) => archiveContext ? void action("favorite", id, { favorite: favorite ?? !archiveContext.find((m) => m.id === id)?.bookmarkedByUser }) : onToggleFavorite(id, favorite)}
        pendingApprovalId={snapshot?.pending}
        onAnswerApproval={async (id, answer) => {
          try {
            await api("/api/approve", { id, answer });
            setSnapshot((old) => old && { ...old, pending: null });
          } catch (e) {
            fail(e);
          }
        }}
        onQuoteMessage={(message) => { ++locateSeq.current; setQuote({ ...message, selection: Symbol(), content: previewChatText(message.content) }); setArchiveContext(null); setJumpTo(null); }}
        onReactMessage={(id, emoji) => void action("react", id, { emoji })}
        onEditMessage={(id, content) => action("edit", id, { content })}
        onDeleteMessage={(ids) => setDeleteTarget(Array.isArray(ids) ? ids : [ids])}
        onRecallMessage={(id) => void action("recall", id)}
        onRegenerateMessage={archiveContext || chatOccupied ? undefined : (id) => void action("regenerate", id)}
        onAcceptTransfer={(id) => void action("card_receive", id)}
        onOpenGift={(id) => void action("card_accept", id)}
        onDeclineCard={(id) => void action("card_decline", id)}
        onRevealWhisper={(id) => setRevealedWhispers((old) => new Set(old.has(id) ? [...old].filter((value) => value !== id) : [...old, id]))}
        onNudgePeter={() => api("/api/message/action", { action: "pat" }).then(() => true).catch((e) => { fail(e); return false; })}
        onOpenLedger={() => onNavigate("ledger")}
        onOpenFavorites={() => onNavigate("favorites")}
        onOpenJournal={() => onNavigate("journal")}
        daysTogether={together.days || 0}
        streakDays={together.streak}
        streakLitToday={together.lit_today}
        todayMessageCount={together.activity?.[together.today] || 0}
        userName={userName}
        peterName={displayName}
        peterAvatarUrl={avatar}
        patEnabled={!!relationship}
        isBlocked={!!relationship?.user.blocked}
        onOpenPeterProfile={() => onNavigate("profile")}
        onOpenChatSettings={() => setChatSettingsOpen(true)}
      />
      {!archiveContext && (
        <ChatComposer
          onSend={delivery.sendText}
          onDraftChange={delivery.editDraft}
          onSendSticker={delivery.sendSticker}
          stickerPacks={stickerCatalog.packs}
          onStickerCatalog={fetchStickerCatalog}
          onStickerUpload={async (file, pack) =>
            fetchStickerCatalog({ pack, name: file.name.replace(/\.[^.]+$/, "").slice(0, 10) || "表情", data: await encodeFile(file) }, true)
          }
          stickers={stickers}
          onSendVoice={delivery.sendVoice}
          onSendTransfer={(amount, note) => sendCard("create_transfer", { amount: amount.toFixed(2), note })}
          onSendGift={(icon, content) => sendCard("create_gift", { icon, content })}
          onSendWhisper={delivery.sendWhisper}
          onSendDecision={delivery.sendDecision}
          onAddStickyNote={async (content) => {
            const id = stickyRequest.current.get(content) || crypto.randomUUID().replaceAll("-", "");
            stickyRequest.current.set(content, id);
            try {
              await api("/api/life", { create_id: id, kind: "sticky", content });
              stickyRequest.current.delete(content);
              setLifeRevision((v) => v + 1);
              return true;
            } catch (e) {
              fail(e);
              return false;
            }
          }}
          onReplyAction={reply}
          onTrayOpenChange={(open) => {
            tray.current = open;
            syncComposing(composerPresence(), true);
          }}
          compactMobile={mobile}
          modelPicker={mobile ? modelIsland : undefined}
          onOpenChatSettings={mobile ? () => setChatSettingsOpen(true) : undefined}
          showTranslation={translation}
          onToggleTranslation={toggleTranslation}
          reasoningEffort={reasoningEffort}
          reasoningEffortOptions={effortOptions}
          onChangeReasoningEffort={onChangeEffort}
          quotedMessage={quote}
          onClearQuote={() => setQuote(null)}
          disabled={!snapshot?.ready || sending}
          isBusy={replying}
          peterName={displayName}
        />
      )}
      <ModalShell open={Boolean(deleteTarget)} onClose={() => !deleting && setDeleteTarget(null)} ariaLabel="删除消息" maxWidth="max-w-[320px]" zIndex="z-[90]" role="alertdialog">
        <h2 className="text-base font-medium">{deleteTarget?.length === 1 ? "删除这条消息？" : "删除所选 " + deleteTarget?.length + " 条消息？"}</h2>
        <div className="flex justify-end gap-2 mt-5">
          <button type="button" className="px-4 py-2 rounded-full text-sm cursor-pointer" disabled={deleting} onClick={() => setDeleteTarget(null)}>
            取消
          </button>
          <button
            type="button"
            className="px-4 py-2 rounded-full text-sm cursor-pointer"
            style={{ color: "var(--veil-danger)", background: "var(--veil-surface-muted)" }}
            disabled={deleting}
            onClick={deleteMessage}
          >
            删除
          </button>
        </div>
      </ModalShell>
      <ModalShell open={confirmNew} onClose={() => setConfirmNew(false)} ariaLabel="新对话" maxWidth="max-w-[320px]" zIndex="z-[90]" role="alertdialog">
        <h2 className="text-base font-medium">开启新对话？</h2>
        <p className="mt-2 text-sm" style={{color:"var(--veil-ink-muted)"}}>历史聊天会保留，只重置当前对话上下文。</p>
        <div className="flex justify-end gap-2 mt-4">
          <button type="button" onClick={() => setConfirmNew(false)} className="px-4 py-2 rounded-full text-sm">取消</button>
          <button type="button" disabled={newConversationDisabled} onClick={() => { if (newConversationDisabled || lock.current) return; setConfirmNew(false); setChatSettingsOpen(false); void delivery.send("/new"); }} className="px-4 py-2 rounded-full text-sm" style={{background:"var(--veil-accent-soft)",color:"var(--veil-accent)"}}>开始</button>
        </div>
      </ModalShell>
      <ChatSettingsDrawer
        showInteraction={showInteraction}
        onToggleInteraction={(enabled) => setShowInteractionRaw(String(enabled))}
        onNewConversation={() => setConfirmNew(true)}
        newConversationDisabled={newConversationDisabled}
        open={chatSettingsOpen}
        mobile={mobile}
        onClose={() => setChatSettingsOpen(false)}
        peterName={characterName}
        userName={userName}
        relationship={relationship}
        onRelationshipChange={setRelationship}
        appearance={appearance}
        onChangeAppearance={onChangeAppearance}
        chatWallpaperUrl={chatWallpaperUrl}
        onChangeChatWallpaper={onChangeChatWallpaper}
        showTranslation={translation}
        onToggleTranslation={toggleTranslation}
        onFootprints={() => onNavigate("footprints")}
        phonePush={phonePush}
        onPhonePush={onPhonePush}
      />
    </div>
  );
}
