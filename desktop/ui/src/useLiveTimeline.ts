import { useEffect, useMemo, useRef, useState } from "react";
import { fetchStickerCatalog } from "./stickerCatalog";
import type { Relationship, ChatMessage } from "./types/veil";
import type { Together } from "./components/lifeRecordsModel";
import type { LiveContext } from "./components/ContextOverview";
import { api, changesQuote, isSubmission, projectEvents, type Snapshot, type TimelineEvent } from "./liveChat";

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
  const [hiddenFrom, setHiddenFrom] = useState<number>();
  const visible = useMemo(() => hiddenFrom === undefined ? messages :
    messages.filter((m) => m.timelineId === undefined || m.timelineId < hiddenFrom), [messages, hiddenFrom]);
  const flushReplies = useRef(() => {});
  const cursor = useRef(0),
    started = useRef(0), petAction = useRef(0);
  useEffect(() => {
    let stickerVersion: string | undefined;
    let lifeVersion: number | undefined, ledgerVersion: number | undefined;
    let togetherDirty = true, today = new Date().toDateString(),
      nextWallet = 0;
    let stopped = false,
      polling = false,
      timer: ReturnType<typeof setTimeout>,
      nextFull = 0;
    // Apply every event immediately. Only the display boundary waits for typing.
    const reveals = new Map<number, ReturnType<typeof setTimeout>>();
    let firstInputAt: number | undefined = 0, revealAt = 0;
    function flush() {
      reveals.forEach(clearTimeout);
      reveals.clear();
      revealAt = 0;
      setHiddenFrom(undefined);
    }
    flushReplies.current = flush;

    function applyEvents(events: TimelineEvent[]) {
      for (const event of events) {
        if (event.kind === "reset") {
          flush();
          firstInputAt = 0;
        } else if (isSubmission(event)) {
          if (event.message_id) signals.current.canonical?.(event.message_id);
          if (!event.history) flush();
          firstInputAt = Date.parse(event.time) || Date.now();
        } else if (event.kind === "assistant") {
          if (cursor.current && !event.history) {
            const now = Date.now(), n = Array.from(event.text || "").length;
            const start = firstInputAt === undefined ? Math.max(now, revealAt) : Math.min(now, firstInputAt);
            revealAt = start + (n <= 60 ? 1200 : n <= 200 ? 2400 : 3600);
            if (revealAt > now) {
              const { id } = event;
              reveals.set(id, setTimeout(() => {
                reveals.delete(id);
                setHiddenFrom(reveals.keys().next().value);
              }, revealAt - now));
            }
          }
          firstInputAt = undefined;
        }
      }
      setHiddenFrom(reveals.keys().next().value);
      setMessages((old) => projectEvents(old, events));
      signals.current.archive?.(events);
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
        if (data.event_gap || (started.current !== 0 && started.current !== data.started_at)) {
          flush();
          firstInputAt = 0;
          cursor.current = 0;
          started.current = data.started_at;
          setMessages((old) => old.filter((m) => m.pending && !m.timelineId));
          signals.current.archive?.([]);
          setLifeRevision((v) => v + 1);
          setArchiveRevision((v) => v + 1);
          setFavoritesRevision((v) => v + 1);
          setViewEpoch((v) => v + 1);
          setRelationship(null);
          nextFull = 0;
          togetherDirty = true;
          nextWallet = 0;
          if (!data.event_gap) return;
        }
        started.current = data.started_at;
        if (chatScope && data.sticker_revision && data.sticker_revision !== stickerVersion && (full || stickerVersion)) {
          stickerVersion = data.sticker_revision;
          void fetchStickerCatalog().catch((error) => {
            if (stopped || stickerVersion !== data.sticker_revision) return;
            stickerVersion = undefined; // Retry on the next full poll.
            signals.current.error?.(error);
          });
        }
        if (data.life_revision !== lifeVersion) {
          lifeVersion = data.life_revision;
          setLifeRevision((v) => v + 1);
        }
        if (data.ledger_revision !== ledgerVersion) {
          ledgerVersion = data.ledger_revision;
          nextWallet = 0;
        }
        if (data.events.length) {
          if (chatScope) applyEvents(data.events);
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
      reveals.forEach(clearTimeout);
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
    messages: visible,
    setMessages,
    snapshot,
    setSnapshot,
    together,
    balance,
    revealing: hiddenFrom !== undefined,
    flushReplies,
    archiveRevision,
    favoritesRevision,
    lifeRevision,
    viewEpoch,
    relationship,
    setRelationship,
  };
}
