import { useEffect, useRef, useState } from "react";
import type { Relationship, ChatMessage } from "./types/veil";
import type { Together } from "./components/LifeRecordsView";
import type { LiveContext } from "./components/ContextOverview";
import { api, changesQuote, isSubmission, projectEvents, type Snapshot, type TimelineEvent } from "./liveChat";

const immediates = new Set([
  "message_read", "message_processing", "message_removed", "message_recalled",
  "message_updated", "voice_status", "reset",
]);

export type TimelineSignals = { canonical?: (id: string) => void; error?: (e: unknown) => void; archive?: (events: TimelineEvent[]) => void };

// A single owner for the server timeline, reveal queue and shared projections.
export function useLiveTimeline(chatScope: boolean, signals: { current: TimelineSignals }, togetherScope = chatScope) {
  const [footprintRevision, setFootprintRevision] = useState(0);
  const [lifeRevision, setLifeRevision] = useState(0);
  const [relationship, setRelationship] = useState<Relationship | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [favoriteRevision, setFavoriteRevision] = useState(0);
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [together, setTogether] = useState<Together>({
    since: "",
    days: null,
    streak: 0,
    lit_today: false,
    today: "",
    activity: {} as Record<string, number>,
  });
  const [balance, setBalance] = useState<number | null>(null);
  const [queuedReplies, setQueuedReplies] = useState(0);
  const flushReplies = useRef(() => {});
  const cursor = useRef(0),
    started = useRef(0);
  useEffect(() => {
    let togetherDirty = true,
      nextWallet = 0;
    let stopped = false,
      polling = false,
      timer: ReturnType<typeof setTimeout>,
      nextFull = 0;
    // Existing chat-bubbles.js reveal cadence: immediate user messages, delayed assistant bubbles.
    let revealTimer: ReturnType<typeof setTimeout> | undefined,
      roundStartedAt = 0,
      roundHasReply = false;
    const revealQueue: TimelineEvent[] = [];
    function applyEvents(events: TimelineEvent[]) {
      // History and flushed queues can contain hundreds of rows. Project the ordered batch once.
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
      if (immediates.has(e.kind) && e.kind !== "reset" && !fromUser) {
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
      if (fromUser || e.history || e.footprint_group || immediates.has(e.kind)) {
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
        const reset = started.current !== 0 && started.current !== data.started_at;
        if (reset) {
          clearTimeout(revealTimer);
          revealTimer = undefined;
          revealQueue.length = 0;
          setQueuedReplies(0);
          cursor.current = 0;
          started.current = data.started_at;
          setMessages([]);
          nextFull = 0;
          togetherDirty = true;
          nextWallet = 0;
          return;
        }
        started.current = data.started_at;
        if (data.events.length) {
          if (chatScope) {
            if (!cursor.current) applyEvents(data.events);
            else data.events.forEach(receiveEvent);
          }
          cursor.current = data.events.at(-1)!.id;
          if (
            data.events.some(
              (e) => e.favorite !== undefined || e.character_favorite !== undefined || ["message_removed", "message_recalled"].includes(e.kind) || e.edited || e.reactions,
            )
          )
            setFavoriteRevision((v) => v + 1);
          const updatedRelationship = data.events
            .filter((e) => e.kind === "relationship_updated" && e.relationship)
            .at(-1)?.relationship;
          if (updatedRelationship) setRelationship(updatedRelationship);
          if (data.events.some(e => e.footprint_group || e.message_id?.startsWith("footprint-"))) setFootprintRevision(v => v + 1);
          if (data.events.some((e) => e.kind === "life_updated")) setLifeRevision((v) => v + 1);
          if (
            data.events.some((e) =>
              ["user", "assistant", "message_removed", "message_recalled", "reset"].includes(e.kind),
            )
          )
            togetherDirty = true;
          if (data.events.some((e) => e.kind === "notice" || e.kind === "interaction_activity" || e.virtual_card))
            nextWallet = 0;
        }
        setSnapshot((old) => ({ ...old, ...data, events: [] }));
        if (full) {
          nextFull = Date.now() + 5000;
          if (togetherScope && togetherDirty) {
            togetherDirty = false;
            void api<Together>("/api/chat/together")
              .then((value) => {
                if (!stopped) setTogether(value);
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
  const readContext = async () =>
    (await api<{ live_context?: LiveContext }>("/api/events?after=" + cursor.current)).live_context;
  return {
    readContext,
    messages,
    setMessages,
    snapshot,
    setSnapshot,
    together,
    setTogether,
    balance,
    queuedReplies,
    flushReplies,
    favoriteRevision,
    footprintRevision,
    lifeRevision,
    setLifeRevision,
    relationship,
    setRelationship,
  };
}
