import { useRef, useState, type Dispatch, type SetStateAction } from "react";
import type { ChatMessage, ChatMedia, ChatUploads, StickerPayload } from "./types/veil";
import { api, createRecord, encodeWhisper, messageStamp } from "./liveChat";
import { errorMessage } from "./components/uiPrimitives";

export type SelectedQuote = ChatMessage & { selection: symbol };
type SendSource = "draft" | "action" | "file" | "decision" | "whisper";
type Decision = { question: string; options: string[] };
type Submission = {
  id: string; content: string; key?: string; afterMedia?: string; stickerId?: string;
  quote?: SelectedQuote | null; confirm?: (late: boolean) => void;
};

// Compare the submitted part as it goes over the wire. Preserve edits to the next draft verbatim.
function remainingDraft(value: string, original: string) {
  const text = value.trimStart();
  const boundary = text.indexOf("\n", original.length);
  const submitted = boundary < 0 ? text : text.slice(0, boundary);
  if (submitted.trimEnd() === original) return boundary < 0 ? "" : text.slice(boundary + 1);
}

function deliveryUncertain(error: unknown) {
  const status = (error as { status?: number })?.status;
  return !status || status >= 500;
}

function draw(decision: Decision) {
  const { options } = decision;
  const value = crypto.getRandomValues(new Uint32Array(1))[0];
  return "[小决定]" + JSON.stringify({ ...decision, result: options[value % options.length] });
}

export function useChatDraft() {
  const text = useState("");
  const files = useState<File[]>([]);
  const [quote, setQuote] = useState<SelectedQuote | null>(null);
  const [sending, setSending] = useState(false);
  const lock = useRef(false);
  const currentQuote = useRef(quote);
  currentQuote.current = quote;
  const retries = useRef(new Map<SendSource, Submission>()),
    sendError = useRef<{ id: string; text: string } | null>(null),
    inFlight = useRef<{ id: string; resolve: () => void } | null>(null),
    localUrls = useRef(new Map<string, string>()),
    stickerTail = useRef<Promise<unknown> | null>(null);
  const fileRequests = useRef(
    new WeakMap<File, { uploadId: string; requestId: string; mediaId?: string; afterMedia?: string }>(),
  );
  return { text, files, quote, setQuote, sending, setSending, lock, currentQuote, retries, sendError, inFlight, localUrls, stickerTail, fileRequests };
}

type Owner = {
  draft: ReturnType<typeof useChatDraft>;
  setMessages: Dispatch<SetStateAction<ChatMessage[]>>;
  supportsReplyTo?: boolean;
  setError: Dispatch<SetStateAction<string>>;
  flushReplies: { current: () => void };
  syncComposing: (active?: boolean, reason?: "input" | "sent") => void;
};
export const encodeFile = (file: Blob) =>
  new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",")[1]);
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });

const maxVoiceBytes = 10 * 1024 * 1024;

async function voiceWav(blob: Blob) {
  try {
    const rate = 16000;
    const decoded = await new OfflineAudioContext(1, 1, rate).decodeAudioData(await blob.arrayBuffer());
    // A backgrounded tab can miss the stop timer. Keep the compressed original intact.
    if (44 + decoded.length * 2 > maxVoiceBytes) return blob;
    const channels = Array.from({ length: decoded.numberOfChannels }, (_, i) => decoded.getChannelData(i));
    const frames = decoded.length, header = new DataView(new ArrayBuffer(44));
    for (const [offset, text] of [[0, "RIFF"], [8, "WAVEfmt "], [36, "data"]] as const)
      for (let i = 0; i < text.length; i++) header.setUint8(offset + i, text.charCodeAt(i));
    for (const [offset, value] of [[4, 36 + 2 * frames], [16, 16], [24, rate], [28, 2 * rate], [40, 2 * frames]])
      header.setUint32(offset, value, true);
    for (const [offset, value] of [[20, 1], [22, 1], [32, 2], [34, 16]])
      header.setUint16(offset, value, true);
    const pcm = new DataView(new ArrayBuffer(2 * frames));
    for (let frame = 0; frame < frames; frame++) {
      let sum = 0;
      for (const channel of channels) sum += channel[frame];
      const sample = Math.max(-1, Math.min(1, sum / channels.length));
      pcm.setInt16(frame * 2, Math.round(sample * (sample < 0 ? 32768 : 32767)), true);
    }
    return new Blob([header, pcm], { type: "audio/wav" });
  } catch {
    return blob;
  }
}

export function useChatDelivery({
  draft,
  setMessages,
  supportsReplyTo,
  setError,
  flushReplies,
  syncComposing,
}: Owner) {
  const { lock, setSending, setQuote, currentQuote, retries, sendError, inFlight, localUrls, stickerTail, fileRequests } = draft;
  function releaseUrl(id: string, delay = 0) {
    const url = localUrls.current.get(id);
    if (!url) return;
    localUrls.current.delete(id);
    if (delay) setTimeout(() => URL.revokeObjectURL(url), delay);
    else URL.revokeObjectURL(url);
  }
  function releaseQuote(selected: Submission["quote"]) {
    if (selected && currentQuote.current?.selection === selected.selection) {
      currentQuote.current = null;
      setQuote(null);
    }
  }
  function confirmSubmission(message: Submission, late: boolean) {
    releaseQuote(message.quote);
    message.confirm?.(late);
  }
  function acknowledge(id: string) {
    if (inFlight.current?.id === id) inFlight.current.resolve();
    const error = sendError.current;
    if (error?.id === id) {
      setError((current) => current === error.text ? "" : current);
      sendError.current = null;
    }
    for (const [source, retry] of retries.current) {
      if (retry.id !== id) continue;
      retries.current.delete(source);
      confirmSubmission(retry, true);
    }
    releaseUrl(id, 250);
  }
  function optimistic(id: string, content: string, media?: ChatMedia) {
    const at = new Date();
    const message: ChatMessage = {
      id,
      requestId: id,
      sender: "user",
      kind: "text",
      content,
      ...messageStamp(at),
      sentAt: at.toISOString(),
      pending: true,
      pendingVoice: media?.kind === "voice",
      media,
    };
    setMessages((old) => (old.some((m) => m.id === id) ? old : [...old, message]));
  }
  function preview(id: string, text: string, data: Blob, media: Pick<ChatMedia, "kind" | "name" | "duration">) {
    const localUrl = URL.createObjectURL(data);
    localUrls.current.set(id, localUrl);
    optimistic(id, text, { ...media, id, localUrl, mime: data.type });
  }
  function removeOptimistic(id: string) {
    setMessages((old) => old.filter((m) => m.id !== id || !m.pending || (m.media && !m.media.localUrl)));
    releaseUrl(id);
  }
  function beginSend(selected?: SelectedQuote | null) {
    if (selected && !supportsReplyTo) {
      setError("当前服务不支持引用，请更新并重启服务，或取消引用后发送。");
      return false;
    }
    lock.current = true;
    setSending(true);
    sendError.current = null;
    setError("");
    flushReplies.current();
    return true;
  }
  function endSend(sentDraft = false) {
    lock.current = false;
    setSending(false);
    syncComposing(undefined, sentDraft ? "sent" : undefined);
  }
  async function deliver(body: { text: string; request_id: string; reply_to?: string; after_media?: string; sticker_id?: string; media?: { id: string } }) {
    const received = new Promise<void>((resolve) => {
      inFlight.current = { id: body.request_id, resolve };
    });
    try {
      await Promise.race([api("/api/send", body), received]);
    } finally {
      inFlight.current = null;
    }
  }
  async function sendFile(file: File, group: string, accepted: () => void, afterMedia?: string, quote?: SelectedQuote | null) {
    const kind = file.type.startsWith("image/") ? "image" : file.type.startsWith("video/") ? "video" : "file";
    let row = fileRequests.current.get(file);
    const retry = retries.current.get("file");
    if (row && retry?.id === row.requestId && retry.quote?.id !== quote?.id)
      row = undefined;
    if (!row) {
      row = {
        uploadId: crypto.randomUUID().replaceAll("-", ""),
        requestId: kind === "image" ? "photo-" + group + "_" + crypto.randomUUID() : crypto.randomUUID(),
        afterMedia,
      };
      fileRequests.current.set(file, row);
    }
    const text = { image: "[图片]", video: "[视频]", file: "[PDF]" }[kind];
    if (!row.mediaId) {
      preview(row.requestId, text, file, { kind, name: file.name });
      try {
        const result = await api<{ media: { id: string } }>("/api/media", {
          mime: file.type, name: file.name, upload_id: row.uploadId, data: await encodeFile(file),
        });
        row.mediaId = result.media.id;
      } catch (e) {
        removeOptimistic(row.requestId);
        setError(file.name + " · " + errorMessage(e));
        return false;
      }
    }
    const message = {
      content: text, id: row.requestId, afterMedia: row.afterMedia, confirm: accepted,
      quote,
    };
    return (await sendPart("file", message, file)) && row.requestId;
  }

  async function send(
    input: string | Decision | StickerPayload, source: SendSource = "action", onConfirmed?: (late: boolean) => void, uploads?: ChatUploads,
  ): Promise<boolean> {
    if (lock.current) return false;
    if (uploads && typeof input === "string" && input.trimStart().startsWith("/")) {
      setError("带附件的消息不能执行命令");
      return false;
    }
    const stickerId = typeof input === "object" && "id" in input ? input.id : undefined;
    const selected = source === "draft" || stickerId ? currentQuote.current : null;
    if (!beginSend(selected)) return false;
    try {
      let afterMedia: string | undefined;
      if (source === "draft" || uploads) syncComposing(true, "input");
      if (uploads) {
        const group = crypto.randomUUID();
        for (const file of uploads.files) {
          const quote = !input && !afterMedia ? selected : null;
          const id = await sendFile(file, group, () => uploads.accepted(file), afterMedia, quote);
          if (!id) return false;
          afterMedia = id;
        }
      }
      if (!input) return true;
      const retry = retries.current.get(source);
      const key = typeof input === "string" ? input : JSON.stringify(input);
      // A retry can belong to an older conversation. Only its server event may put it back here.
      if (!uploads && retry?.key === key && retry.quote?.id === selected?.id)
        return await sendPart(source, { ...retry, quote: selected, confirm: onConfirmed });
      const content = typeof input === "string" ? input : "options" in input ? draw(input) : input.sendText || "";
      const message = { id: crypto.randomUUID(), content, key, afterMedia, stickerId, quote: selected, confirm: onConfirmed };
      if (!content.startsWith("/")) optimistic(message.id, content);
      return await sendPart(source, message);
    } finally {
      endSend(source === "draft");
    }
  }

  async function sendPart(source: SendSource, message: Submission, file?: File): Promise<boolean> {
    const { content, id } = message;
    const upload = file && fileRequests.current.get(file);
    const awaitingOriginal = retries.current.get(source)?.id === id;
    retries.current.delete(source);
    try {
      await deliver({
        text: content, request_id: id, after_media: message.afterMedia, sticker_id: message.stickerId, reply_to: message.quote?.id,
        media: upload?.mediaId ? { id: upload.mediaId } : undefined,
      });
    } catch (e) {
      removeOptimistic(id);
      if (upload && (e as { data?: { code?: string } })?.data?.code === "media_missing") delete upload.mediaId;
      sendError.current = { id, text: file ? file.name + " · " + errorMessage(e) : errorMessage(e) };
      setError(sendError.current.text);
      // The server checks duplicate and in-flight submissions before validating a quote.
      if ((e as { data?: { error?: string } })?.data?.error === "quote") releaseQuote(message.quote);
      else if (awaitingOriginal || deliveryUncertain(e)) retries.current.set(source, message);
      return false;
    }
    confirmSubmission(message, false);
    return true;
  }

  function editDraft(text: string) {
    const original = retries.current.get("draft")?.key;
    if (original && remainingDraft(text, original) === undefined) retries.current.delete("draft");
  }

  async function sendText(value: string, setText: Dispatch<SetStateAction<string>>, uploads?: ChatUploads) {
    if (lock.current) return;
    const restore = (value: string) => setText((next) => next ? value + "\n" + next : value);
    const retry = retries.current.get("draft");
    const pending = retry?.quote?.id === currentQuote.current?.id ? retry?.key : undefined;
    const remaining = pending ? remainingDraft(value, pending) : undefined;
    const confirm = (text: string) => (late: boolean) => {
      if (late) setText((current) => remainingDraft(current, text) ?? current);
    };
    setText("");
    if (pending && remaining !== undefined) {
      const confirmed = await send(pending, "draft", confirm(pending));
      if (!confirmed) return restore(value.trim());
    }
    const text = (remaining ?? value).trim();
    if (!text && !uploads) return;
    if (!(await send(text, "draft", confirm(text), uploads)) && text) restore(text);
  }

  function sendSticker(sticker: StickerPayload) {
    if (lock.current && !stickerTail.current) {
      setError("正在发送上一条消息");
      return;
    }
    const next = (stickerTail.current || Promise.resolve()).then(() => send(sticker));
    stickerTail.current = next;
    syncComposing(true, "input");
    void next.finally(() => {
      if (stickerTail.current === next) {
        stickerTail.current = null;
        syncComposing();
      }
    });
  }
  function discardRecording(id: string) {
    return api("/api/message/action", { action: "delete", media_id: id });
  }

  async function sendVoice(file: Blob, duration: number) {
    const selected = currentQuote.current;
    if (lock.current || !beginSend(selected)) return file;
    syncComposing(true);
    const temporary = crypto.randomUUID();
    preview(temporary, "[voice message]", file, { kind: "voice", duration });
    let requestId: string = temporary;
    try {
      const recording = await voiceWav(file);
      if (!localUrls.current.has(temporary)) return;
      if (recording.size > maxVoiceBytes) {
        removeOptimistic(temporary);
        setError("录音超过 10 MB，请保存到本机。");
        return file;
      }
      const data = await encodeFile(recording);
      if (!localUrls.current.has(temporary)) return;
      const res = await api<{ media: ChatMedia }>("/api/voice", {
        mime: recording.type.split(";")[0],
        name: "voice-" + Date.now(),
        data,
        send_first: true,
        duration,
      });
      if (!localUrls.current.has(temporary)) {
        await discardRecording(res.media.id).catch((error) => setError(errorMessage(error)));
        return;
      }
      requestId = "voice-send-" + res.media.id;
      setMessages((old) => old.map((m) =>
        m.id === temporary ? { ...m, id: requestId, requestId, media: res.media } : m,
      ));
      releaseUrl(temporary);
      releaseQuote(selected);
      await deliver({ text: "[voice message]", request_id: requestId, media: { id: res.media.id }, reply_to: selected?.id });
    } catch (e) {
      if (requestId === temporary) {
        if (!localUrls.current.has(temporary)) return;
        removeOptimistic(temporary);
        setError("语音上传失败，录音已保留。");
        return file;
      }
      const uncertain = deliveryUncertain(e) &&
        (e as { data?: { error?: string } })?.data?.error !== "media_storage";
      if (uncertain) {
        setMessages((old) => old.map((m) => m.id === requestId && m.pending && m.media
          ? { ...m, pending: false, media: { ...m.media, delivery_error: "语音发送结果尚未确认。" } }
          : m));
      } else {
        releaseUrl(temporary);
        setMessages((old) => old.filter((m) => m.id !== requestId || !m.pending));
        setError("语音未发送，请重新录制。");
      }
    } finally {
      endSend();
    }
  }

  function record(action: Parameters<typeof createRecord>[0], data: Record<string, unknown>) {
    return createRecord(action, data).catch((error) => {
      setError(errorMessage(error));
      return false;
    });
  }

  return {
    send,
    sendTransfer: (amount: number, note: string) => record("create_transfer", {amount: amount.toFixed(2), note}),
    sendGift: (icon: string, content: string) => record("create_gift", {icon, content}),
    addStickyNote: (content: string) => record("life", {kind: "sticky", content}),
    sendText,
    editDraft,
    sendWhisper: (secret: string, hint: string, confirm: () => void) =>
      send(encodeWhisper(secret, hint), "whisper", confirm),
    sendDecision: async (question: string, options: string[], confirm?: () => void) =>
      options.length > 0 && send({ question, options }, "decision", confirm),
    sendSticker,
    sendVoice,
    acknowledge,
    discardLocal: removeOptimistic,
    discardRecording,
    stickerPending: () => !!stickerTail.current,
  };
}
