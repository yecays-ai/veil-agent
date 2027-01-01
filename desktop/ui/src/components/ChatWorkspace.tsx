import { useEffect, useMemo, useRef, useState, type Dispatch, type SetStateAction } from "react";
import type { ChatMessage, NavId, StickerCatalog } from "../types/veil";
import type { MobilePushState } from "../mobileTransport";
import type { DesktopAppearance } from "./VeilWallpaperLayer";
import type { TimelineSignals, useLiveTimeline } from "../useLiveTimeline";
import { api, changesQuote, isConversationMessage, projectEvents, decorateChatMessage, previewChatText, fetchArchive } from "../liveChat";
import { useChatDelivery, type useChatDraft } from "../useChatDelivery";
import type { ModelPickerProps } from "./TopModelIsland";
import { ChatStage } from "./ChatStage";
import { ChatComposer } from "./ChatComposer";
import { ChatSettingsDrawer } from "./ChatSettingsDrawer";
import type { usePendingApprovals } from "./PendingApprovals";
import { ConfirmDialog } from "./OverlayShells";
import { useStoredString } from "./uiPrimitives";

export type ChatIntentPayload =
  | { type: "date"; day: string }
  | { type: "message"; id: string }
  | { type: "notification"; id?: string }
  | { type: "clearArchive" };
export type ChatIntent = (ChatIntentPayload & { seq: number }) | null;

export interface ChatWorkspaceProps {
  draft: ReturnType<typeof useChatDraft>;
  chatScope: boolean;
  mobile: boolean;
  onBackMobile?: () => void;
  isEditingMobileDraft?: () => boolean;
  timeline: ReturnType<typeof useLiveTimeline>;
  characterStyle: boolean;
  onCharacterStyle: (enabled: boolean) => void;
  stickerCatalog: StickerCatalog;
  signals: { current: TimelineSignals };
  pendingApprovals: ReturnType<typeof usePendingApprovals>;
  modelPicker: ModelPickerProps;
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
  onOpenLifeRecord: (id: string) => void;
  onToggleFavorite: (id: string, favorite: boolean) => Promise<boolean>;
  phonePush?: MobilePushState | null;
  onPhonePush?: (enabled: boolean) => void;
  fail: (e: unknown) => void;
  setError: Dispatch<SetStateAction<string>>;
}

export function ChatWorkspace(props: ChatWorkspaceProps) {
  const { draft, chatScope, mobile, timeline, stickerCatalog, signals, pendingApprovals,
    intent, onNavigate, setError, fail, displayName, userName, isEditingMobileDraft } = props;
  const { messages, setMessages, snapshot, setSnapshot, together, balance, revealing,
    flushReplies, relationship, setRelationship } = timeline;
  const { approvals, approvalError, refreshApprovals, decideApproval } = pendingApprovals;
  const [revealedWhispers, setRevealedWhispers] = useState<Set<string>>(() => new Set());
  const [searchDate, setSearchDate] = useState<string | null>(null);
  const [archiveContext, setArchiveContext] = useState<ChatMessage[] | null>(null);
  const [jumpTo, setJumpTo] = useState<string | null>(null);
  const [approvalTarget, setApprovalTarget] = useState<string | null>(null);
  const { setQuote, lock, sending, setSending } = draft;
  const [translationRaw, setTranslationRaw] = useStoredString("veil.chat.translation");
  const translation = translationRaw === "1";
  const toggleTranslation = () => setTranslationRaw(translation ? "0" : "1");
  const [deleteTarget, setDeleteTarget] = useState<string[] | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [chatSettingsOpen, setChatSettingsOpen] = useState(false);
  const [confirmNew, setConfirmNew] = useState(false);
  const [showInteractionRaw, setShowInteractionRaw] = useStoredString("veil-show-interaction-activity");
  const showInteraction = showInteractionRaw === "true";
  const [petRaw, setPetRaw] = useStoredString("veil.chat.pet");
  const showPet = snapshot?.role_id === "peter" ? petRaw !== "0" : undefined;

  const tray = useRef(false);
  const locateSeq = useRef(0);
  const quoteRefresh = useRef(0);
  const client = useRef(crypto.randomUUID());
  const seq = useRef(0);
  const composing = useRef<boolean | undefined>(false);

  const ime = useRef(false);
  const composerPresence = () => {
    const field = document.activeElement;
    const editing = field instanceof HTMLTextAreaElement && field.matches("[data-chat-draft]") &&
      (isEditingMobileDraft?.() ?? document.hasFocus()) && (ime.current || !!field.value.trim());
    const keyboard = mobile && document.documentElement.classList.contains("phone-keyboard-open");
    return lock.current || delivery.stickerPending() || (!document.hidden && (keyboard || tray.current || editing));
  };

  function syncComposing(active = composerPresence(), reason?: "input" | "sent" | "renew") {
    if (!chatScope || (active === composing.current && !reason)) return;
    composing.current = active;
    const revision = ++seq.current;
    void api("/api/composing", {
      composing: active, client_id: client.current, seq: revision, activity: reason === "input", sent: reason === "sent",
    }).catch(() => {
      if (seq.current === revision) composing.current = undefined;
    });
  }

  const delivery = useChatDelivery({
    draft,
    setMessages,
    supportsReplyTo: snapshot?.supports_reply_to,
    setError,
    flushReplies,
    syncComposing,
  });
  signals.current = { canonical: delivery.acknowledge, error: fail, archive: (events) => {
    if (events.some((e) => e.message_id?.startsWith("approval:"))) void refreshApprovals();
    if (!events.length || events.some((e) => e.kind === "reset")) {
      ++locateSeq.current;
      const revision = ++quoteRefresh.current;
      const selected = draft.currentQuote.current;
      if (events.length) setQuote(null);
      else if (selected) {
        const refresh = (row?: ChatMessage) => setQuote((old) =>
          revision !== quoteRefresh.current || old?.selection !== selected.selection
            ? old : row ? { ...old, content: previewChatText(row.content) } : null);
        void fetchArchive(new URLSearchParams({ id: selected.id })).then(
          ({ items }) => refresh(items.find((row) => row.id === selected.id)),
          (error) => {
            if (revision === quoteRefresh.current && draft.currentQuote.current?.selection === selected.selection)
              error.status === 404 ? refresh() : fail(error);
          },
        );
      }
      setArchiveContext(null);
      setJumpTo(null);
      return;
    }
    for (const e of events.filter(changesQuote)) {
      if (draft.currentQuote.current?.id === e.message_id) ++quoteRefresh.current;
      setQuote((old) => {
        if (!old || old.id !== e.message_id) return old;
        return e.edited ? { ...old, content: previewChatText(e.text) } : null;
      });
    }
    setArchiveContext((old) => {
      if (!old) return null;
      const updates = events.filter((e) => e.kind === "voice_status" || e.kind.startsWith("message_") || changesQuote(e));
      return updates.length ? projectEvents(old, updates) : old;
    });
  } };

  useEffect(() => {
    const update = () => syncComposing();
    const activity = (event: Event) => {
      if (!(event.target instanceof HTMLElement && event.target.matches("[data-chat-draft]"))) return update();
      if (event.type === "compositionstart") ime.current = true;
      if (event.type === "compositionend" || event.type === "focusout") ime.current = false;
      const active = composerPresence();
      if (!active && composing.current === false && (event.type === "pointerdown" || event.type === "focusin")) return;
      syncComposing(active, "input");
    };
    const timer = setInterval(() => {
      if (composing.current || composerPresence()) syncComposing(undefined, "renew");
    }, 23000);
    const sub = new AbortController();
    for (const ev of ["focusin", "focusout", "input", "compositionstart", "compositionend", "pointerdown"])
      document.addEventListener(ev, activity, { signal: sub.signal });
    document.addEventListener("visibilitychange", update, { signal: sub.signal });
    for (const ev of ["blur", "focus", "veil:composer-visibility"]) window.addEventListener(ev, update, { signal: sub.signal });
    return () => {
      clearInterval(timer);
      sub.abort();
      syncComposing(false, "input");
    };
  }, []);

  async function locateMessage(id: string) {
    const sequence = ++locateSeq.current;
    try {
      const rows = messages.some((m) => m.id === id) ? null : (await fetchArchive(new URLSearchParams({ id }))).items;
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
    ++locateSeq.current;
    setArchiveContext(null);
    setChatSettingsOpen(false);
    setSearchDate(intent.type === "date" ? intent.day : null);
    const id = intent.type === "notification" ? intent.id : undefined;
    const live = id && id.startsWith("live-");
    setApprovalTarget(id && !live ? id : null);
    setJumpTo(live ? "event-" + id.slice(5) : null);
    if (intent.type === "message") void locateMessage(intent.id);
  }, [intent?.seq]);

  function failed(error: unknown) {
    fail(error);
    return false;
  }
  function action(action: string, message_id?: string, emoji?: string) {
    return api("/api/message/action", {action, message_id, emoji}).then(() => true, failed);
  }

  const replying = !!snapshot?.busy;
  const chatOccupied = replying || snapshot?.message_action_busy || revealing;
  const reply = async (action: "request-reply" | "stop") => {
    if (lock.current) return;
    if (action === "request-reply" && revealing) return flushReplies.current();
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
      syncComposing();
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

  const newConversationDisabled = !snapshot?.ready || snapshot.stopped || snapshot.message_action_busy || sending;
  const latestUser = messages.filter((m) => m.sender === "user" && isConversationMessage(m)).at(-1);
  const typing =
    (replying || revealing) &&
    !snapshot?.stopped &&
    !snapshot?.transcribing_voice &&
    !sending &&
    (!latestUser || !!(latestUser.receipt || latestUser.recalled)) &&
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
          className="text-xs self-center rounded-full px-3 py-1 cursor-pointer text-accent bg-accent-soft"
          onClick={() => { ++locateSeq.current; setArchiveContext(null); setJumpTo(null); }}
        >
          返回当前聊天
        </button>
      )}
      <ChatStage
        onBackMobile={props.onBackMobile}
        messages={visibleMessages}
        arrivalReady={!!snapshot && !archiveContext}
        onOpenLifeRecord={props.onOpenLifeRecord}
        onUndoCalendar={(id) => void api("/api/life", { undo_auto: id }).catch(fail)}
        approvals={archiveContext ? [] : approvals}
        approvalError={archiveContext ? "" : approvalError}
        approvalTarget={archiveContext ? null : approvalTarget}
        onDecideApproval={decideApproval}
        jumpToMessageId={jumpTo}
        onClearJumpToMessage={() => setJumpTo(null)}
        onLocateArchive={locateMessage}
        together={together}
        showTranslation={translation}
        translationRevision={snapshot?.models?.revision}
        autonomousMode={!!snapshot?.activity_enabled}
        onToggleAutonomous={() => void api("/api/activity", { enabled: !snapshot?.activity_enabled }).catch(fail)}
        allowanceBalance={balance}
        isPeterTyping={!archiveContext && typing}
        compactMobile={mobile}
        searchOpen={searchDate !== null}
        searchInitialDateKey={searchDate || null}
        onToggleSearch={() => setSearchDate((v) => (v === null ? "" : null))}
        onToggleBookmark={props.onToggleFavorite}
        archiveRevision={timeline.archiveRevision}
        pendingApprovalId={snapshot?.pending}
        onAnswerApproval={async (id, answer) => {
          await api("/api/approve", { id, answer });
          setSnapshot(old => old?.pending === id ? {...old, pending: null} : old);
        }}
        onQuoteMessage={(message) => { ++locateSeq.current; setQuote({ ...message, selection: Symbol(), content: previewChatText(message.content) }); setArchiveContext(null); setJumpTo(null); }}
        onReactMessage={(id, emoji) => void action("react", id, emoji)}
        onDeleteMessage={(ids) => setDeleteTarget(Array.isArray(ids) ? ids : [ids])}
        onRecallMessage={(id) => void action("recall", id)}
        onRegenerateMessage={archiveContext || chatOccupied ? undefined : (id) => void action("regenerate", id)}
        onRevealWhisper={(id) => setRevealedWhispers((old) => new Set(old.has(id) ? [...old].filter((value) => value !== id) : [...old, id]))}
        onNudgePeter={() => action("pat")}
        onOpenLedger={() => onNavigate("ledger")}
        onOpenFavorites={() => onNavigate("favorites")}
        onOpenJournal={() => onNavigate("journal")}
        userName={userName}
        peterName={displayName}
        peterAvatarUrl={props.avatar}
        patEnabled={!!relationship}
        isBlocked={!!relationship?.user.blocked}
        onOpenPeterProfile={() => onNavigate("profile")}
        onOpenChatSettings={() => setChatSettingsOpen(true)}
      />
      {!archiveContext && (
        <ChatComposer
          draft={draft}
          delivery={delivery}
          onReplyAction={reply}
          onTrayOpenChange={(open) => {
            tray.current = open;
            syncComposing(undefined, "input");
          }}
          compactMobile={mobile}
          modelPicker={props.modelPicker}
          onOpenChatSettings={mobile ? () => setChatSettingsOpen(true) : undefined}
          showTranslation={translation}
          onToggleTranslation={toggleTranslation}
          disabled={!snapshot?.ready || sending}
          isBusy={replying && typing}
          showPet={showPet}
          peterName={displayName}
        />
      )}
      <ConfirmDialog open={!!deleteTarget} label="删除消息" confirm="删除" danger busy={deleting}
        title={deleteTarget?.length === 1 ? "删除这条消息？" : "删除所选 " + deleteTarget?.length + " 条消息？"}
        onClose={() => setDeleteTarget(null)} onConfirm={deleteMessage} />
      <ConfirmDialog open={confirmNew} onClose={() => setConfirmNew(false)} label="新对话"
        title="开启新对话？" confirm="开始" disabled={newConversationDisabled}
        onConfirm={() => {
          if (newConversationDisabled || lock.current) return;
          setConfirmNew(false);
          setChatSettingsOpen(false);
          void delivery.send("/new");
        }}>
        {replying ? "当前回复结束后开启新对话，历史聊天会保留。" : "历史聊天会保留，只重置当前对话上下文。"}
      </ConfirmDialog>
      <ChatSettingsDrawer
        {...props}
        showInteraction={showInteraction}
        onToggleInteraction={(enabled) => setShowInteractionRaw(String(enabled))}
        showPet={showPet}
        onTogglePet={() => setPetRaw(showPet ? "0" : "1")}
        onNewConversation={() => setConfirmNew(true)}
        newConversationDisabled={newConversationDisabled}
        open={chatSettingsOpen}
        onClose={() => setChatSettingsOpen(false)}
        peterName={props.characterName}
        relationship={relationship}
        onRelationshipChange={setRelationship}
        showTranslation={translation}
        onToggleTranslation={toggleTranslation}
        temporaryCss={snapshot?.chat_appearance}
      />
    </div>
  );
}
