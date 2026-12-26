import type {
  ChatMessage,
  ReasoningEffort,
  Relationship,
  StickerCatalog,
  StickerPayload,
  VeilModel,
} from "./types/veil";

export type TimelineEvent = {
  id: number;
  kind: string;
  text: string;
  time: string;
  message_id?: string;
  media_id?: string;
  request_id?: string;
  reply_to?: string;
  quote_text?: string;
  delivery_rejected?: string;
  relationship?: Relationship;
  optional_interaction?: boolean;
  pat_actor?: 'user' | 'character';
  pat_body?: string;
  history?: boolean;
  recalled?: boolean;
  favorite?: boolean;
  character_favorite?: boolean;
  character_favorite_note?: string;
  reactions?: Record<string, string> | string[];
  edited?: boolean;
  has_heart?: boolean;
  trace?: "thought" | "tool";
  elapsed?: number;
  media?: ChatMessage["media"];
  attachments?: ChatMessage["attachments"];
  virtual_card?: { type: string; status: string; amount: string; note: string; icon: string; content: string };
  virtual_card_event?: {
    type: "transfer" | "gift";
    actor: "user" | "character";
    action: keyof typeof receiptStatus;
    amount?: string;
    note?: string;
    icon?: string;
    content?: string;
  };
};

export type Snapshot = {
  events: TimelineEvent[];
  started_at: number;
  busy: boolean;
  message_action_busy?: boolean;
  ready: boolean;
  transcribing_voice?: boolean;
  pending?: number | null;
  stopped?: boolean;
  activity_enabled?: boolean;
  name?: string;
  character_name?: string;
  user_name?: string;
  models?: {
    use: { peter: string };
    request_options?: Record<string, Record<string, unknown>>;
    endpoints?: { id: string; name: string }[];
    models: {
      id: string;
      model: string;
      label?: string;
      builtin?: boolean;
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
      getAvatar: () => Promise<string | null>;
      getBackground?: () => Promise<string | null>;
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
    ["/api/brain/consolidation/run", "/api/brain/health/scan", "/api/stickers"].includes(path) && body !== undefined
      ? 120000
      : ["/api/stickers/upload", "/api/voice/retry"].includes(path)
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

export function patWording(value: string, actor: string, target: string) {
  const text = value.trim();
  const prefix = [actor, "你"].find((name) => name && text.startsWith(name));
  return ((prefix ? text.slice(prefix.length).trimStart() : text) || "拍了拍{name}").replaceAll("{name}", target);
}

export function messageStamp(date: Date) {
  return Number.isNaN(date.getTime())
    ? { timestamp: "", dateKey: "" }
    : { timestamp: localTime.format(date), dateKey: localDay.format(date) };
}

const WHISPER_PREFIX = /^(?:\[Lan sent this on QQ; she is away from the computer\.\]\r?\n)?\[悄悄话\]\s*(?=\{)/;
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

// Single authoritative message decorator for live chat, search archives, and favorites.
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

const VALID_EFFORTS: ReasoningEffort[] = ["", "none", "minimal", "low", "medium", "high", "xhigh", "max"];

export function deriveModelCatalog(view: Snapshot["models"]) {
  const models: VeilModel[] = (view?.models || []).map((m) => ({
    id: m.id,
    shortName: m.label || m.model,
    variant: m.model,
    provider: m.builtin ? "内置" : m.endpoint_name || "未命名中转站",
    providerId: m.builtin ? "builtin" : m.endpoint || m.endpoint_name || "unregistered",
    iconKey: /gemini/i.test(m.model) ? "gemini" : /claude/i.test(m.model) ? "claude" : /grok/i.test(m.model) ? "grok" : "gpt",
  }));
  const providers = [
    ...(view?.endpoints || []),
    ...(models.some((m) => m.providerId === "builtin") ? [{ id: "builtin", name: "内置" }] : []),
  ];
  for (const model of models)
    if (model.providerId && !providers.some((p) => p.id === model.providerId))
      providers.push({ id: model.providerId, name: model.provider });
  const activeModelId = view?.use?.peter || "";
  const activeModel = models.find((m) => m.id === activeModelId);
  const rawEffort = String(view?.request_options?.peter?.reasoning_effort || "");
  const reasoningEffort: ReasoningEffort = VALID_EFFORTS.includes(rawEffort as ReasoningEffort) ? (rawEffort as ReasoningEffort) : "";
  const baseEfforts: ReasoningEffort[] =
    activeModel?.iconKey === "gemini"
      ? ["", "minimal", "low", "medium", "high"]
      : activeModel?.iconKey === "claude"
        ? ["", "low", "medium", "high", "max"]
        : ["", "none", "low", "medium", "high", "xhigh"];
  const effortOptions = reasoningEffort && !baseEfforts.includes(reasoningEffort) ? [...baseEfforts, reasoningEffort] : baseEfforts;
  return { models, providers, activeModelId, reasoningEffort, effortOptions };
}

type StickerApiResult = {
  packs: { id: string; name: string; stickers: { id: string; name: string; file: string }[] }[];
  history?: Record<string, string>;
  pack?: { id: string };
  rows?: { name: string; url: string }[];
  failed?: { name: string; url: string }[];
  added?: number;
  skipped?: unknown[];
};

let cachedStickers: StickerCatalog = { packs: [], history: {} };
let stickerRev = 0;
const stickerListeners = new Set<(c: StickerCatalog) => void>();

export const getStickerCatalog = () => cachedStickers;
export function subscribeStickerCatalog(listener: (c: StickerCatalog) => void) {
  stickerListeners.add(listener);
  return () => {
    stickerListeners.delete(listener);
  };
}

export async function fetchStickerCatalog(body?: Record<string, unknown>, upload = false) {
  const rev = ++stickerRev;
  const data = await api<StickerApiResult>(upload ? "/api/stickers/upload" : "/api/stickers", body);
  const packs = await Promise.all(
    data.packs.map(async (pack) => ({
      id: pack.id || pack.name,
      name: pack.name,
      stickers: await Promise.all(
        pack.stickers.map(async (sticker) => ({
          id: sticker.id,
          label: sticker.name,
          file: sticker.file,
          url: await window.veilDesktop.stickerUrl(sticker.file).catch(() => undefined),
          sendText: "[表情包：" + pack.name + "/" + sticker.name + "]",
        })),
      ),
    })),
  );
  if (rev === stickerRev) {
    cachedStickers = { packs, history: data.history || {} };
    stickerListeners.forEach((fn) => fn(cachedStickers));
  }
  return data;
}

function recalledMessage({ id, timelineId, sender, timestamp, dateKey, sentAt }: ChatMessage): ChatMessage {
  return { id, timelineId, sender, timestamp, dateKey, sentAt, kind: "text", content: "已撤回这条消息", recalled: true };
}

const receiptStatus = {
  receive: "received",
  accept: "accepted",
  decline: "declined",
  return: "returned",
} as const;

export function projectEvents(previous: ChatMessage[], events: TimelineEvent[]): ChatMessage[] {
  const rows = new Map(previous.map((m) => [m.id, m]));
  for (const e of events) {
    const id = e.kind === "interaction_activity" || e.kind === "interaction_notice" ? "event-" + e.id : e.message_id || "event-" + e.id;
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
        rows.set(existing.id, { ...existing, media: { ...existing.media, ...e.media } });
      } else if (e.request_id) {
        const local = [...rows.values()].find((m) => m.pendingVoice && m.pending && m.media?.localUrl);
        if (local) rows.delete(local.id);
        const draft = projectEvents([], [{ ...e, kind: "user", message_id: "voice-draft-" + e.media.id, text: "[voice message]" }])[0];
        rows.set(draft.id, { ...draft, pendingVoice: true, pending: true });
      }
      continue;
    }
    if (e.kind === "reset") {
      rows.clear();
      continue;
    }
    const pending =
      e.kind === "user" && e.request_id ? [...rows.values()].find((m) => m.pending && m.requestId === e.request_id) : undefined;
    const old = rows.get(id) || pending;
    if (pending && pending.id !== id) rows.delete(pending.id);
    if (e.kind === "message_removed") {
      rows.delete(id);
      if (e.media_id || e.media?.id) rows.delete("voice-draft-" + (e.media_id || e.media?.id));
      continue;
    }
    if (e.kind === "message_recalled") {
      if (old) rows.set(id, recalledMessage(old));
      continue;
    }
    if (old?.recalled && !e.recalled) continue;
    if (e.kind === "message_read" || e.kind === "message_processing") {
      if (old && old.sender === "user")
        rows.set(id, { ...old, ...(e.kind === "message_read" ? { read: true } : { processing: true }) });
      continue;
    }
    const update = e.kind === "message_updated",
      system = ["system", "notice", "interaction_activity", "interaction_notice", "error", "approval"].includes(e.kind);
    if (update && !old) continue;
    if (!update && !system && !["user", "assistant"].includes(e.kind)) continue;
    const sender = e.kind === "user" ? "user" : e.kind === "assistant" ? "peter" : "system";
    const msg: ChatMessage = old
      ? { ...old, id }
      : {
          id,
          timelineId: e.id,
          sender,
          sentAt: e.time,
          requestId: e.request_id,
          optionalInteraction: e.optional_interaction,
          content: e.text || "",
          ...messageStamp(new Date(e.time)),
          kind: system ? "system" : "text",
          ...(e.pat_actor && { pat: { actor: e.pat_actor, body: e.pat_body || "", history: !!e.history } }),
        };
    if (e.kind === "user") {
      msg.timelineId = e.id;
      msg.pending = false;
      msg.pendingVoice = false;
      msg.requestId = e.request_id;
      msg.content = e.text || "";
    } else if (e.kind === "assistant" && e.request_id) {
      msg.requestId = e.request_id;
    }
    if (e.edited) msg.content = e.text;
    msg.content = sealQuotedText(msg.content);
    if (e.has_heart !== undefined) msg.hasHeart = e.has_heart;
    if (e.kind === "approval") msg.approvalId = e.id;
    if (e.delivery_rejected === "blocked") {
      msg.deliveryRejected = true;
      msg.read = false;
      msg.processing = false;
    }
    if (e.reply_to) {
      const quote = rows.get(e.reply_to);
      msg.quote = {
        id: e.reply_to,
        sender: quote?.sender === "peter" ? "peter" : "user",
        preview: previewChatText(quote?.content || e.quote_text || "原消息不可用").slice(0, 200),
      };
    }
    if (e.favorite !== undefined) msg.bookmarkedByUser = e.favorite;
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
    const receipt = e.virtual_card_event;
    const card = receipt ? { ...receipt, status: receiptStatus[receipt.action] } : e.virtual_card;
    // The receipt is sent by the recipient of the original card.
    const userReceives = receipt ? receipt.actor === "user" : msg.sender !== "user";
    const direction = userReceives ? "from-peter" : "to-peter";
    if (card?.type === "transfer") {
      msg.kind = "transfer";
      const amount = Number(card.amount);
      msg.content = `[${receipt ? "转账回执" : "转账"}] ¥${amount.toFixed(2)}`;
      msg.transfer = {
        amount,
        note: card.note || "",
        direction,
        ...(receipt && { receipt: true }),
        status: card.status as NonNullable<ChatMessage["transfer"]>["status"],
      };
    }
    if (card?.type === "gift") {
      msg.kind = "gift";
      msg.content = receipt ? "[礼物回执]" : "[礼物]";
      msg.gift = {
        emoji: card.icon || "🎁",
        name: receipt ? "礼物回执" : "礼物",
        note: card.content || "",
        direction,
        opened: card.status === "accepted",
        declined: card.status === "declined" || card.status === "returned",
      };
    }
    if (e.kind === "user" && e.media?.id) rows.delete("voice-draft-" + e.media.id);
    rows.set(id, e.recalled ? recalledMessage(msg) : msg);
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
  character_favorite?: boolean;
  character_favorite_note?: string;
  delivery_rejected?: string;
  reply_to?: string;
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
      character_favorite: r.character_favorite,
      character_favorite_note: r.character_favorite_note,
      delivery_rejected: r.delivery_rejected,
      reply_to: r.reply_to,
      media: r.media,
      attachments: r.attachments,
      virtual_card: r.virtual_card,
      virtual_card_event: r.virtual_card_event,
    })),
  ).map((m) => ({ ...m, timelineId: undefined }));
}

export async function fetchArchivePage(query: URLSearchParams, offset = 0) {
  query.set("offset", String(offset));
  const page = await api<{ items: ArchiveItem[]; more?: boolean; total?: number }>("/api/chat/search?" + query);
  return { items: archiveMessages(page.items), more: !!page.more, total: page.total };
}

export async function fetchArchive(query: URLSearchParams, all = false): Promise<ChatMessage[]> {
  const items: ChatMessage[] = [];
  for (;;) {
    const page = await fetchArchivePage(query, items.length);
    items.push(...page.items);
    if (!all || !page.more || !page.items.length) return items;
  }
}
