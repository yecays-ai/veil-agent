import { useEffect, useRef, useState } from "react";
import type { Relationship, ChatMessage } from "./types/veil";
import type { Together } from "./components/lifeRecordsModel";
import type { LiveContext } from "./components/ContextOverview";
import { api, changesQuote, isSubmission, projectEvents, type Snapshot, type TimelineEvent } from "./liveChat";

const immediates = new Set([
  "message_read", "message_removed", "message_recalled",
  "message_updated", "voice_status", "reset",
]);

export type TimelineSignals = { canonical?: (id: string) => void; error?: (e: unknown) => void; archive?: (events: TimelineEvent[]) => void };

export function useLiveTimeline(chatScope: boolean, signals: { current: TimelineSignals }, togetherScope = chatScope) {
  const [lifeRevision, setLifeRevision] = useState(0);
  const [relationship, setRelationship] = useState<Relationship | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [archiveRevision, setArchiveRevision] = useState(0);
  const [favoritesRevision, setFavoritesRevision] = useState(0);
  const [viewEpoch, setViewEpoch] = useState(0);
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [together, setTogether] = useState<Together>({
    since: "",
    days: null,
    streak: 0,
    lit_today: false,
    today: "",
    activity: {} as Record<string, number>,
  });
  const togetherRequest = useRef(0);
  const [balance, setBalance] = useState<number | null>(null);
  const [queuedReplies, setQueuedReplies] = useState(0);
  const flushReplies = useRef(() => {});
  const cursor = useRef(0),
    started = useRef(0), petAction = useRef(0);
  useEffect(() => {
    let lifeVersion: number | undefined, ledgerVersion: number | undefined;
    let togetherDirty = true, today = new Date().toDateString(),
      nextWallet = 0;
    let stopped = false,
      polling = false,
      timer: ReturnType<typeof setTimeout>,
      nextFull = 0;
    let revealTimer: ReturnType<typeof setTimeout> | undefined,
      roundStartedAt = 0,
      roundHasReply = false;
    const revealQueue: TimelineEvent[] = [];
    function applyEvents(events: TimelineEvent[]) {
      if (!events.length) return;
      for (const e of events) {
        if (isSubmission(e)) {
          if (e.message_id) signals.current.canonical?.(e.message_id);
          roundStartedAt = Date.parse(e.time) || Date.now();
          roundHasReply = false;
        } else if (e.kind === "assistant") roundHasReply = true;
      }
      setMessages((old) => projectEvents(old, events));
      signals.current.archive?.(events);
    }
    function flushRevealQueue() {
      clearTimeout(revealTimer);
      revealTimer = undefined;
      applyEvents(revealQueue.splice(0));
      setQueuedReplies(0);
    }
    flushReplies.current = flushRevealQueue;
    function revealNext() {
      if (revealTimer !== undefined || !revealQueue.length) return;
      const e = revealQueue[0],
        n = Array.from(e.text || "").length;
      const delay =
        e.kind === "assistant"
          ? Math.max(
              0,
              (n <= 60 ? 1200 : n <= 200 ? 2400 : 3600) -
                (roundHasReply ? 0 : Math.max(0, Date.now() - roundStartedAt)),
            )
          : 0;
      const reveal = () => {
        revealTimer = undefined;
        const batch = [revealQueue.shift()!];
        while (revealQueue.length && immediates.has(revealQueue[0].kind)) batch.push(revealQueue.shift()!);
        applyEvents(batch);
        setQueuedReplies(revealQueue.length);
        revealNext();
      };
      if (delay) revealTimer = setTimeout(reveal, delay);
      else reveal();
    }
    function receiveEvent(e: TimelineEvent) {
      if (e.kind === "message_processing") return;
      const fromUser = isSubmission(e);
      if (e.kind === "reset") {
        clearTimeout(revealTimer);
        revealTimer = undefined;
        revealQueue.length = 0;
        setQueuedReplies(0);
        roundStartedAt = 0;
        roundHasReply = false;
      }
      if (!e.history && fromUser) flushRevealQueue();
      if (immediates.has(e.kind) && e.kind !== "reset") {
        if (e.message_id && changesQuote(e)) {
          for (const queued of revealQueue) {
            if (queued.reply_to === e.message_id) queued.quote_text = e.edited ? e.text : undefined;
          }
        }
        const related = (queued: TimelineEvent) => (e.message_id && queued.message_id === e.message_id) ||
          (e.kind === "voice_status" && e.media?.id && queued.media?.id === e.media.id);
        let index = revealQueue.length - 1;
        while (index >= 0 && !related(revealQueue[index])) index--;
        if (index >= 0) {
          // Apply edits/recall/removal in the same render as the still-hidden bubble.
          revealQueue.splice(index + 1, 0, e);
          return;
        }
      }
      if (fromUser || e.history || immediates.has(e.kind)) {
        applyEvents([e]);
        return;
      }
      revealQueue.push(e);
      setQueuedReplies(revealQueue.length);
      revealNext();
    }
    async function poll() {
      if (polling) return;
      polling = true;
      try {
        const full = Date.now() >= nextFull;
        const data = await api<Snapshot>(
          "/api/events?after=" + cursor.current + (full ? "&context=none" : "&compact=1"),
        );
        if (stopped) return;
        if (data.pet_action && data.pet_action.at > petAction.current) {
          petAction.current = data.pet_action.at;
          window.dispatchEvent(new CustomEvent("veil:pet-action", { detail: data.pet_action.action }));
        }
        const reset = started.current !== 0 && started.current !== data.started_at;
        if (reset) {
          clearTimeout(revealTimer);
          revealTimer = undefined;
          revealQueue.length = 0;
          setQueuedReplies(0);
          cursor.current = 0;
          started.current = data.started_at;
          setMessages([]);
          setLifeRevision((v) => v + 1);
          setArchiveRevision((v) => v + 1);
          setFavoritesRevision((v) => v + 1);
          setViewEpoch((v) => v + 1);
          setRelationship(null);
          nextFull = 0;
          togetherDirty = true;
          nextWallet = 0;
          return;
        }
        started.current = data.started_at;
        if (data.life_revision !== lifeVersion) {
          lifeVersion = data.life_revision;
          setLifeRevision((v) => v + 1);
        }
        if (data.ledger_revision !== ledgerVersion) {
          ledgerVersion = data.ledger_revision;
          nextWallet = 0;
        }
        if (data.events.length) {
          if (chatScope) {
            if (!cursor.current) applyEvents(data.events);
            else data.events.forEach(receiveEvent);
          }
          cursor.current = data.events.at(-1)!.id;
          let archiveChanged = false, favoritesChanged = false;
          for (const event of data.events) {
            const { kind } = event;
            if (kind === "relationship_updated" && event.relationship) setRelationship(event.relationship);
            if (kind === "together_updated") {
              ++togetherRequest.current;
              togetherDirty = true;
            }
            // User bubbles can arrive before their rows have been committed.
            if (["user", "assistant", "message_processing", "message_read"].includes(kind)) {
              togetherDirty = archiveChanged = true;
            }
            if (kind === "reset" || changesQuote(event)) togetherDirty = favoritesChanged = true;
            if (kind === "message_updated" || kind === "voice_status") favoritesChanged = true;
          }
          if (favoritesChanged) setFavoritesRevision((v) => v + 1);
          if (archiveChanged || favoritesChanged) setArchiveRevision((v) => v + 1);
        }
        setSnapshot((old) => ({ ...old, ...data, events: [] }));
        if (full) {
          nextFull = Date.now() + 5000;
          const day = new Date().toDateString();
          if (today !== day) {
            today = day;
            togetherDirty = true;
            setLifeRevision((v) => v + 1);
            setViewEpoch((v) => v + 1);
          }
          if (togetherScope && togetherDirty) {
            togetherDirty = false;
            const request = ++togetherRequest.current;
            void api<Together>("/api/chat/together")
              .then((value) => {
                if (!stopped && request === togetherRequest.current) setTogether(value);
                else if (!stopped) togetherDirty = true;
              })
              .catch(() => {
                togetherDirty = true;
              });
          }
          if (chatScope && Date.now() >= nextWallet) {
            nextWallet = Date.now() + 30000;
            void api<{ pocket_cents: number }>("/api/wallet")
              .then((v) => {
                if (!stopped && Number.isFinite(v.pocket_cents)) setBalance(v.pocket_cents / 100);
              })
              .catch(() => {});
          }
        }
      } catch (e) {
        if (!stopped) signals.current.error?.(e);
      } finally {
        polling = false;
        if (!stopped) timer = setTimeout(poll, document.hidden || !chatScope ? 5000 : 600);
      }
    }
    const onVisibility = () => {
      if (stopped || document.hidden) return;
      clearTimeout(timer);
      void poll();
    };
    document.addEventListener("visibilitychange", onVisibility);
    void poll();
    return () => {
      stopped = true;
      document.removeEventListener("visibilitychange", onVisibility);
      clearTimeout(timer);
      clearTimeout(revealTimer);
      flushReplies.current = () => {};
    };
  }, []);
  const appearanceExpires = snapshot?.chat_appearance?.expires_at;
  useEffect(() => {
    if (!appearanceExpires) return;
    const timer = setTimeout(() => setSnapshot(old => old?.chat_appearance?.expires_at === appearanceExpires
      ? {...old, chat_appearance: null} : old), Math.max(0, appearanceExpires * 1000 - Date.now()));
    return () => clearTimeout(timer);
  }, [appearanceExpires]);
  const readContext = async () =>
    (await api<{ live_context?: LiveContext }>("/api/events?after=" + cursor.current)).live_context;
  return {
    readContext,
    messages,
    setMessages,
    snapshot,
    setSnapshot,
    together,
    balance,
    queuedReplies,
    flushReplies,
    archiveRevision,
    favoritesRevision,
    lifeRevision,
    viewEpoch,
    relationship,
    setRelationship,
  };
}
