import type {
  ChatMessage,
  GiftPayload,
  TransferPayload,
  Relationship,
  StickerPayload,
} from "./types/veil";

export type TimelineEvent = {
  id: number;
  kind: string;
  text: string;
  time: string;
  message_id?: string;
  life_id?: string;
  calendar_undo_id?: string;
  undone?: string;
  queued_ids?: string[];
  media_id?: string;
  request_id?: string;
  input_message_ids?: string[];
  autonomous?: boolean;
  activity_texts?: Record<string, string>;
  reply_to?: string;
  quote_text?: string;
  quote_role?: "assistant" | "user";
  delivery_rejected?: string;
  relationship?: Relationship;
  optional_interaction?: boolean;
  pat_actor?: 'user' | 'character';
  pat_body?: string;
  history?: boolean;
  recalled?: boolean;
  favorite?: boolean;
  voice_state?: ChatMessage['voiceState'];
  character_favorite?: boolean;
  character_favorite_note?: string;
  reactions?: Record<string, string> | string[];
  edited?: boolean;
  has_heart?: boolean;
  trace?: "thought" | "tool";
  elapsed?: number;
  media?: ChatMessage["media"];
  attachments?: ChatMessage["attachments"];
  virtual_card?:
    | { type: "transfer"; status: TransferPayload["status"]; amount: string; note?: string }
    | { type: "gift"; status?: GiftPayload["status"]; icon?: string; content?: string };
  virtual_card_event?: { actor: "user" | "character" } & (
    | { type: "transfer"; action: "receive" | "decline" | "return"; amount: string; note?: string }
    | { type: "gift"; action: "accept" | "decline" | "return"; icon?: string; content?: string }
  );
};

export type ActivityStats = { runs: number; calls: number; most: { name: string; count: number } | null; least: { name: string; count: number } | null };

export type Snapshot = {
  events: TimelineEvent[];
  started_at: number;
  footprint_revision?: string;
  pet_action?: { action: string; at: number };
  chat_appearance?: { css: string; expires_at: number } | null;
  life_revision?: number;
  ledger_revision?: number;
  activity_stats?: ActivityStats;
  busy: boolean;
  message_action_busy?: boolean;
  supports_reply_to?: boolean;
  ready: boolean;
  transcribing_voice?: boolean;
  pending?: number | null;
  stopped?: boolean;
  activity_enabled?: boolean;
  name?: string;
  character_name?: string;
  role_id?: string | null;
  user_name?: string;
  models?: {
    revision?: string;
    use: { peter: string };
    request_options?: Record<string, Record<string, unknown>>;
    endpoints?: { id: string; name: string }[];
    models: {
      id: string;
      model: string;
      label?: string;
      builtin?: boolean;
      protocol?: string;
      billing?: "call" | "tokens" | "subscription";
      endpoint?: string;
      endpoint_name?: string;
      key_set?: boolean;
      max_input_tokens?: number;
    }[];
  };
};

declare global {
  interface Window {
    veilDesktop: {
      request: (path: string, body?: unknown, timeoutMs?: number) => Promise<{ ok: boolean; status?: number; data: any }>;
      mediaUrl: (name: string) => Promise<string>;
      stickerUrl: (name: string) => Promise<string>;
      chooseCharacter?: () => Promise<boolean>;
      getAvatar: () => Promise<string | null>;
      saveAvatar?: (data: string) => Promise<unknown>;
      clearAvatar?: () => Promise<boolean>;
      onAvatarChanged?: (cb: (data: string | null) => void) => void | (() => void);
      detachView?: (view: string, point?: { x: number; y: number }) => Promise<unknown>;
      mergeView?: (view: string) => Promise<unknown>;
      attachmentText?: (id: string) => Promise<string>;
      openAttachment?: (id: string, filename: string) => Promise<unknown>;
      getVisualTheme?: () => Promise<{ visualTheme?: string | null }>;
      saveTheme?: (theme: string) => Promise<unknown>;
      onThemeChanged?: (cb: (v: { visualTheme?: string | null }) => void) => void | (() => void);
      onShowView?: (cb: (view: string, target?: string) => void) => void | (() => void);
      onShowActivity?: (cb: () => void) => void | (() => void);
      onShowSettings?: (cb: () => void) => void | (() => void);
      onOpenApprovals?: (cb: (id?: string) => void) => void | (() => void);
      notifyApproval?: (item: unknown) => Promise<unknown>;
      openLifeRecord?: (id: string) => Promise<boolean>;
      onOpenLifeRecord?: (cb: (id: string) => void) => void | (() => void);
      openInstruction?: (id: string) => Promise<boolean>;
      onOpenInstruction?: (cb: (id: string) => void) => void | (() => void);
      copyText?: (text: string) => Promise<unknown>;
      openMcpPage?: (url: string) => Promise<unknown>;
      focusView?: (view: string, target?: string) => Promise<unknown>;
      getPinned?: (view: string) => Promise<boolean>;
      setPinned?: (view: string, pinned: boolean) => Promise<unknown>;
      windowControl: (action: "state" | "minimize" | "toggle-maximize" | "close") => Promise<boolean>;
      onWindowMaximized: (cb: (state: boolean) => void) => () => void;
    };
  }
}

export async function api<T = unknown>(path: string, body?: unknown): Promise<T> {
  const result = await window.veilDesktop.request(
    path,
    body,
    ["/api/brain/health/scan", "/api/stickers"].includes(path) && body !== undefined
      ? 120000
      : ["/api/stickers/upload", "/api/voice/retry", "/api/chat/translate"].includes(path)
        ? 60000
        : undefined,
  );
  if (!result.ok || result.data?.ok === false)
    throw Object.assign(Error(result.data?.message || result.data?.error || "请求没有成功"), {
      status: result.status,
      data: result.data,
    });
  return result.data;
}

// Keep the same request ID through navigation until the server confirms the write.
const pendingCreates = new Map<string, {id: string; sending: boolean}>();

export async function createRecord(action: "create_transfer" | "create_gift" | "life", data: Record<string, unknown>) {
  const key = JSON.stringify([action, data]);
  const retry = pendingCreates.get(key);
  const entry = retry ?? { id: crypto.randomUUID().replaceAll("-", ""), sending: false };
  if (entry.sending) return false;
  entry.sending = true;
  pendingCreates.set(key, entry);
  try {
    if (action === "life") await api("/api/life", { ...data, create_id: entry.id });
    else await api("/api/message/action", { action, card: { ...data, client_id: entry.id } });
    pendingCreates.delete(key);
    return true;
  } catch (e) {
    entry.sending = false;
    const status = (e as {status?: number})?.status;
    if (!retry && status && status < 500) pendingCreates.delete(key);
    throw e;
  }
}

// Memory vault and message inspector read the same versioned original file.
export async function readMemoryRaw(id: string, current: () => boolean): Promise<string | null> {
  let offset: number | null = 0, version = "", text = "";
  do {
    if (!current()) return null;
    const query = new URLSearchParams({ id, offset: String(offset) });
    if (version) query.set("version", version);
    const page = await api<{ text: string; version: string; next_offset: number | null }>("/api/memory/read?" + query);
    if (!current()) return null;
    if (typeof page.text !== "string" || typeof page.version !== "string" ||
        (version && version !== page.version) ||
        (page.next_offset !== null && (!Number.isFinite(page.next_offset) || page.next_offset <= offset)))
      throw Error("原始文件已变化或无法读取");
    version = page.version;
    text += page.text;
    offset = page.next_offset;
  } while (offset !== null);
  return text;
}

export async function copyText(text: string) {
  if (window.veilDesktop.copyText) {
    if ((await window.veilDesktop.copyText(text)) === false) throw Error("复制失败");
  } else await navigator.clipboard.writeText(text);
}

const localDay = new Intl.DateTimeFormat("sv-SE");
const localTime = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit" });

export function messageStamp(date: Date) {
  return Number.isNaN(date.getTime())
    ? { timestamp: "", dateKey: "" }
    : { timestamp: localTime.format(date), dateKey: localDay.format(date) };
}

const WHISPER_PREFIX = /^(?:\[Lan sent this on QQ; she is away from the computer\.\]\r?\n)?\[悄悄话\]\s*(?=\{)/;
export function encodeWhisper(secret: string, hint: string, original = "") {
  const prefix = WHISPER_PREFIX.exec(original)?.[0] ?? "[悄悄话]";
  return prefix + JSON.stringify({ secret, hint });
}

function whisperCard(text: string) {
  const prefix = WHISPER_PREFIX.exec(text);
  if (!prefix) return null;
  try {
    const { hint, secret } = JSON.parse(text.slice(prefix[0].length));
    if (typeof secret === "string") return { hint: typeof hint === "string" ? hint : "", secret };
  } catch { /* Archive quotes can end halfway through a whisper. */ }
  return { hint: "", secret: "" };
}

const STICKER_RE = /^\[表情包：([^\[\]\/\n]{1,30})\/([^\[\]\n]{1,40})\]\n?([\s\S]*)$/;

export function previewChatText(text: string): string {
  // A quote can arrive without its original card in the current page.
  const marker = /^\[VEIL(?:虚拟(转账|礼物)|(转账|礼物)结果) [a-f0-9]{32}\]/.exec(text);
  if (marker) return marker[1] ? `[${marker[1]}]` : `[${marker[2]}回执]`;
  const card = whisperCard(text);
  if (card) return card.hint || "悄悄话";
  const sticker = STICKER_RE.exec(text);
  if (sticker?.[3]) {
    const caption = sticker[3].trim();
    const safe = previewChatText(caption);
    if (safe !== caption) return `[表情包：${sticker[1]}/${sticker[2]}]\n${safe}`;
  }
  return sealQuotedText(text);
}

const INLINE_QUOTE_RE = /^> ([^\n]{1,100})：\n((?:>[^\n]*(?:\n|$))+)(?:\n)?([\s\S]*)$/;
export function splitInlineQuote(text: string): { quote?: { author: string; preview: string }; body: string } {
  const match = INLINE_QUOTE_RE.exec(text);
  if (!match) return { body: text };
  const preview = match[2]
    .split("\n")
    .filter((line) => line.startsWith(">"))
    .map((line) => line.slice(1).replace(/^ /, ""))
    .join("\n")
    .trim();
  return { quote: { author: match[1].trim(), preview }, body: match[3] };
}

function sealQuotedText(text: string): string {
  if (!text.startsWith("> ") || !text.includes("[悄悄话]")) return text;
  const { quote, body } = splitInlineQuote(text);
  if (!quote) return text;
  const preview = previewChatText(quote.preview);
  return preview === quote.preview ? text : "> " + quote.author + "：\n> " + preview.split("\n").join("\n> ") + "\n\n" + body;
}

export function isConversationMessage(message: ChatMessage) {
  return message.sender !== "system" && message.deliveryRejected !== "unsent";
}

export function decorateChatMessage(
  message: ChatMessage,
  stickers: StickerPayload[],
  stickerHistory: Record<string, string>,
  revealedWhispers?: Set<string>,
): ChatMessage {
  const card = whisperCard(message.content);
  if (card) return { ...message, kind: "whisper", whisper: { ...card, revealed: !!revealedWhispers?.has(message.id) } };
  const rich = /^\[(一起听|小决定)\](\{[\s\S]*\})$/.exec(message.content);
  if (rich) {
    try {
      const data = JSON.parse(rich[2]);
      if (rich[1] === "一起听" && typeof data.title === "string" && typeof data.url === "string" && /^https?:\/\//i.test(data.url))
        return { ...message, kind: "music", music: { title: data.title, artist: typeof data.artist === "string" ? data.artist : "", url: data.url } };
      if (rich[1] === "小决定" && typeof data.question === "string" && Array.isArray(data.options) && data.options.every((o: unknown) => typeof o === "string") && data.options.includes(data.result))
        return { ...message, kind: "decision", decision: { question: data.question, options: data.options, result: data.result } };
    } catch {}
  }
  const match = STICKER_RE.exec(message.content);
  if (!match) return message;
  const tag = `[表情包：${match[1]}/${match[2]}]`;
  const caption = match[3]?.trim() ? previewChatText(match[3].trim()) : undefined;
  const sticker = stickers.find((s) => s.sendText?.toLowerCase() === tag.toLowerCase());
  return {
    ...message,
    kind: "sticker",
    sticker: { id: sticker?.id || message.id, label: match[2], url: sticker?.url, file: sticker?.url && sticker.file === stickerHistory[tag] ? undefined : stickerHistory[tag], caption },
  };
}

function recalledMessage({ id, timelineId, sender, timestamp, dateKey, sentAt, requestId, inputMessageIds }: ChatMessage): ChatMessage {
  return { id, timelineId, sender, timestamp, dateKey, sentAt, requestId, inputMessageIds, kind: "text", content: "已撤回这条消息", recalled: true };
}

const receiptStatus = {
  receive: "received",
  accept: "accepted",
  decline: "declined",
  return: "returned",
} as const;

function applyCard(message: ChatMessage, event: TimelineEvent) {
  const receipt = event.virtual_card_event;
  const card = receipt || event.virtual_card;
  if (!card) return;

  // A receipt is sent by the recipient of the original card.
  const userReceives = receipt ? receipt.actor === "user" : message.sender !== "user";
  const direction = userReceives ? "from-peter" : "to-peter";
  message.kind = card.type;
  if (card.type === "transfer") {
    const amount = Number(card.amount);
    message.content = `[${receipt ? "转账回执" : "转账"}] ¥${amount.toFixed(2)}`;
    message.transfer = {
      amount,
      note: card.note || "",
      direction,
      status: "action" in card ? receiptStatus[card.action] : card.status,
      ...(receipt && { receipt: true }),
    };
  } else {
    const name = receipt ? "礼物回执" : "礼物";
    message.content = `[${name}]`;
    message.gift = {
      name,
      emoji: card.icon || "🎁",
      note: card.content ?? "",
      direction,
      status: "action" in card ? receiptStatus[card.action] : card.status ?? "unknown",
    };
  }
}

export const isSubmission = (e: TimelineEvent) => e.kind === "user" || e.kind === "media_pending";

export const changesQuote = (e: TimelineEvent) => e.edited || e.kind === "message_removed" || e.kind === "message_recalled";

// The ledger records microseconds; Date.parse alone rounds them to milliseconds.
function timelineInstant(value?: string): number {
  return Date.parse(value ?? "") * 1000 + Number((value?.match(/\.\d{3}(\d{1,3})/)?.[1] ?? "").padEnd(3, "0"));
}

export function projectEvents(previous: ChatMessage[], events: TimelineEvent[]): ChatMessage[] {
  let rows = new Map(previous.map((m) => [m.id, m]));
  const insertNotice = (notice: ChatMessage) => {
    const entries = [...rows];
    const at = timelineInstant(notice.sentAt);
    const before = entries.findIndex(([, row]) => !row.pending && timelineInstant(row.sentAt) > at);
    if (before < 0) rows.set(notice.id, notice);
    else {
      entries.splice(before, 0, [notice.id, notice]);
      rows = new Map(entries);
    }
  };
  for (const e of events) {
    const interaction = e.kind === "interaction_activity";
    const id = (!interaction && e.message_id) || "event-" + e.id;
    if (e.kind === "trace" && e.trace) {
      let block: ChatMessage | undefined;
      for (const row of Array.from(rows.values()).reverse()) {
        if (row.reasoningSteps) {
          if (row.requestId === e.request_id) block = row;
          break;
        }
        if (row.sender !== "system") break;
      }
      const item = { id, type: e.trace, text: e.trace === "tool" ? e.text.replace(/^🔧\s*/, "") : e.text };
      rows.set(
        block ? block.id : id,
        block
          ? {
              ...block,
              reasoningSteps: [...block.reasoningSteps!, item],
              reasoningDurationSec: Math.max(block.reasoningDurationSec || 0, e.elapsed || 0),
            }
          : {
              id,
              timelineId: e.id,
              sender: "system",
              kind: "system",
              content: "",
              timestamp: "",
              requestId: e.request_id,
              reasoningSteps: [item],
              reasoningDurationSec: e.elapsed,
            },
      );
      continue;
    }
    if (e.kind === "voice_status" && e.media?.id) {
      const existing = [...rows.values()].find((m) => m.media?.id === e.media!.id);
      if (existing) {
        const media = { ...existing.media, ...e.media };
        rows.set(existing.id, { ...existing, media, pending: existing.pendingVoice && !media.delivery_error });
      }
      continue;
    }
    if (e.kind === "reset") {
      const queued = new Set(e.queued_ids);
      for (const [key, row] of rows) {
        if (row.sender !== "user" || !queued.has(row.requestId ?? key)) rows.delete(key);
      }
      continue;
    }
    if (e.kind === "life_updated" && e.undone) {
      for (const row of rows.values()) {
        if (row.life?.undo === e.undone) rows.set(row.id, { ...row, content: "已撤销自动入历", life: undefined });
      }
      continue;
    }
    for (const [key, text] of Object.entries(e.activity_texts ?? {})) {
      const activity = rows.get("event-" + key);
      if (activity) rows.set(activity.id, { ...activity, content: text, interactionTarget: undefined });
    }
    const old = rows.get(id);
    if (changesQuote(e)) {
      const preview = e.edited ? previewChatText(e.text).slice(0, 200) : "原消息不可用";
      for (const row of rows.values()) {
        if (!e.edited && row.interactionTarget === id) rows.set(row.id, { ...row, interactionTarget: undefined });
        if (row.quote?.id === id) rows.set(row.id, { ...row, quote: e.edited ? { ...row.quote, preview } : { preview } });
      }
    }
    if (e.kind === "message_removed") {
      rows.delete(id);
      const mediaId = e.media_id || e.media?.id;
      if (mediaId) for (const row of rows.values())
        if (row.pendingVoice && row.media?.id === mediaId) rows.delete(row.id);
      continue;
    }
    if (e.kind === "message_recalled") {
      if (old) rows.set(id, recalledMessage(old));
      continue;
    }
    if (old?.recalled && !e.recalled) continue;
    if (e.kind === "message_processing" || e.kind === "message_read") {
      if (old?.sender === "user" && old.receipt !== "read") {
        rows.set(id, { ...old, receipt: e.kind === "message_read" ? "read" : "processing" });
      }
      continue;
    }
    const update = e.kind === "message_updated",
      system = ["system", "notice", "interaction_activity", "error", "approval"].includes(e.kind);
    if (update && !old) continue;
    const fromUser = isSubmission(e);
    if (!update && !system && !fromUser && e.kind !== "assistant") continue;
    const sender = fromUser ? "user" : e.kind === "assistant" ? "peter" : "system";
    const msg: ChatMessage = old
      ? { ...old, id }
      : {
          id,
          timelineId: e.id,
          sender,
          sentAt: e.time,
          requestId: e.request_id,
          optionalInteraction: e.optional_interaction,
          interactionTarget: interaction ? e.message_id : undefined,
          content: e.text || "",
          ...messageStamp(new Date(e.time)),
          kind: interaction ? "interaction" : system ? "system" : "text",
          ...(e.life_id && { life: { id: e.life_id, undo: e.calendar_undo_id } }),
          ...(e.pat_actor && { pat: { actor: e.pat_actor, body: e.pat_body || "", history: !!e.history } }),
        };
    if (fromUser) {
      const preview = e.kind === "media_pending";
      // Order local drafts by admission. A media commit replaces its preview in place.
      if (old?.pending && (preview || !old.media)) rows.delete(id);
      msg.timelineId = preview ? undefined : e.id;
      msg.pending = preview && !e.media?.delivery_error;
      msg.pendingVoice = preview && e.media?.kind === "voice";
      msg.requestId = e.request_id;
      msg.content = e.text || "";
    } else if (e.kind === "assistant" && e.request_id) {
      msg.requestId = e.request_id;
      msg.inputMessageIds = e.input_message_ids;
      msg.autonomous = e.autonomous;
    }
    if (e.edited) msg.content = e.text;
    msg.content = sealQuotedText(msg.content);
    if (e.has_heart !== undefined) msg.hasHeart = e.has_heart;
    if (e.kind === "approval") msg.approvalId = e.id;
    if (fromUser || e.delivery_rejected) msg.deliveryRejected = e.delivery_rejected;
    if (msg.deliveryRejected) msg.receipt = undefined;
    if (e.reply_to) {
      const quote = rows.get(e.reply_to);
      msg.quote = quote?.recalled || (!quote && !e.quote_text) ? { preview: "原消息不可用" } : {
        id: e.reply_to,
        sender: quote?.sender === "peter" || e.quote_role === "assistant" ? "peter" : "user",
        preview: previewChatText(quote?.content || e.quote_text || "").slice(0, 200),
      };
    }
    if (e.favorite !== undefined) msg.bookmarkedByUser = e.favorite;
    if (e.voice_state) msg.voiceState = e.voice_state;
    if (e.character_favorite !== undefined) msg.bookmarkedByPeter = e.character_favorite;
    if (e.character_favorite_note !== undefined) msg.peterBookmarkNote = e.character_favorite_note;
    if (e.reactions) {
      msg.reactions = Array.isArray(e.reactions) ? e.reactions : Object.values(e.reactions).filter((x) => typeof x === "string");
      msg.userReaction = Array.isArray(e.reactions) ? undefined : e.reactions.user;
    }
    if (e.attachments) msg.attachments = e.attachments;
    if (e.media)
      msg.media = {
        ...e.media,
        kind: e.media.kind || (e.media.mime?.startsWith("audio/") ? "voice" : e.media.mime?.startsWith("image/") ? "image" : "file"),
      };
    if (id.startsWith("phone-screen-") && msg.media?.kind === "image") msg.content = "";
    applyCard(msg, e);
    const projected = e.recalled ? recalledMessage(msg) : msg;
    if (interaction && !old) insertNotice(projected);
    else {
      rows.set(id, projected);
      if ((fromUser || e.kind === "assistant") && (!old || old.pending) && !projected.pending) {
        // A saved reply can be revealed after a later interaction. Reposition only the notices;
        // preserve the existing order of ordinary bubbles, drafts and trace blocks.
        const at = timelineInstant(projected.sentAt);
        const later = [...rows.values()].filter(row => row.kind === "interaction" && timelineInstant(row.sentAt) > at);
        for (const notice of later) rows.delete(notice.id);
        for (const notice of later) insertNotice(notice);
      }
    }
  }
  return [...rows.values()];
}

type ArchiveItem = {
  has_heart?: boolean;
  reactions?: TimelineEvent["reactions"];
  id: string;
  sender: "user" | "assistant";
  time: string;
  text: string;
  favorite?: boolean;
  voice_state?: ChatMessage['voiceState'];
  character_favorite?: boolean;
  character_favorite_note?: string;
  delivery_rejected?: string;
  reply_to?: string;
  quote_text?: string;
  quote_role?: "assistant" | "user";
  media?: ChatMessage["media"];
  attachments?: ChatMessage["attachments"];
  virtual_card?: TimelineEvent["virtual_card"];
  virtual_card_event?: TimelineEvent["virtual_card_event"];
};

function archiveMessages(items: ArchiveItem[]): ChatMessage[] {
  return projectEvents(
    [],
    items.map((r, i) => ({
      id: i + 1,
      kind: r.sender,
      text: r.text,
      time: r.time,
      message_id: r.id,
      has_heart: r.has_heart,
      reactions: r.reactions,
      favorite: r.favorite,
      voice_state: r.voice_state,
      character_favorite: r.character_favorite,
      character_favorite_note: r.character_favorite_note,
      delivery_rejected: r.delivery_rejected,
      reply_to: r.reply_to,
      quote_text: r.quote_text,
      quote_role: r.quote_role,
      media: r.media,
      attachments: r.attachments,
      virtual_card: r.virtual_card,
      virtual_card_event: r.virtual_card_event,
    })),
  ).map((m) => ({ ...m, timelineId: undefined }));
}

export async function fetchArchive(query: URLSearchParams, offset = 0, count = 1) {
  const items: ChatMessage[] = [];
  let more = false;
  let total: number | undefined;
  do {
    query.set("offset", String(offset + items.length));
    const page = await api<{ items: ArchiveItem[]; more?: boolean; total?: number }>("/api/chat/search?" + query);
    items.push(...archiveMessages(page.items));
    total = page.total;
    more = !!page.more && page.items.length > 0;
  } while (more && items.length < count);
  return { items, more, total: total ?? items.length };
}
