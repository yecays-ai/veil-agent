import { useRef, type Dispatch, type SetStateAction } from "react";
import type { ChatMessage, ChatMedia, StickerPayload } from "./types/veil";
import { api, projectEvents, messageStamp } from "./liveChat";

type Owner = {
  lock: { current: boolean };
  setSending: Dispatch<SetStateAction<boolean>>;
  setMessages: Dispatch<SetStateAction<ChatMessage[]>>;
  setQuote: Dispatch<SetStateAction<ChatMessage | null>>;
  quote: ChatMessage | null;
  name: string;
  userName: string;
  fail: (error: unknown) => void;
  setError: (v: string) => void;
  flushReplies: { current: () => void };
  syncComposing: (active: boolean, activity?: boolean, renew?: boolean) => void;
  composerPresence: () => boolean;
};
export const encodeFile = (file: Blob) =>
  new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",")[1]);
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });

// Restore the native-audio contract: PCM WAV before upload, original if browser decoding fails.
async function voiceWav(blob: Blob) {
  try {
    const rate = 16000;
    const decoded = await new OfflineAudioContext(1, 1, rate).decodeAudioData(await blob.arrayBuffer());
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

// Submission owns optimistic rows, canonical acknowledgements and upload ids; the session owns input presence.
export function useChatDelivery({
  lock,
  setSending,
  setMessages,
  setQuote,
  quote,
  name,
  userName,
  fail,
  setError,
  flushReplies,
  syncComposing,
  composerPresence,
}: Owner) {
  const pending = useRef(new Map<string, string>()),
    sendingRequests = useRef(new Map<string, boolean>()),
    localUrls = useRef(new Map<string, string>()),
    stickerTail = useRef<Promise<unknown> | null>(null);
  const captionRequests = useRef(new Map<string, string>());
  const fileRequests = useRef(
    new WeakMap<File, { uploadId: string; requestId: string; mediaId?: string; sent?: boolean }>(),
  );
  function releaseUrl(id: string, delay = 0) {
    const url = localUrls.current.get(id);
    if (!url) return;
    localUrls.current.delete(id);
    if (delay) setTimeout(() => URL.revokeObjectURL(url), delay);
    else URL.revokeObjectURL(url);
  }
  function acknowledge(id: string) {
    if (sendingRequests.current.has(id)) sendingRequests.current.set(id, true);
    releaseUrl(id, 250);
  }
  function optimistic(id: string, content: string, media?: ChatMedia, pendingVoice = false) {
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
      pendingVoice,
      media,
    };
    setMessages((old) => (old.some((m) => m.id === id) ? old : [...old, message]));
  }
  function removeOptimistic(id: string) {
    setMessages((old) => old.filter((m) => m.id !== id || !m.pending));
    releaseUrl(id);
  }
  const quoted = (text: string) => {
    if (!quote) return text;
    const author = quote.sender === "peter" ? name : userName;
    return `> ${author}：\n> ${quote.content.split("\n").join("\n> ")}\n\n${text}`;
  };
  function beginSend() {
    lock.current = true;
    setSending(true);
    setError("");
    flushReplies.current();
  }
  function endSend() {
    lock.current = false;
    setSending(false);
    syncComposing(composerPresence());
  }
  async function deliver(body: { text: string; request_id: string; media?: { id: string } }) {
    sendingRequests.current.set(body.request_id, false);
    try {
      await api("/api/send", body);
    } catch (error) {
      if (!sendingRequests.current.get(body.request_id)) throw error;
    } finally {
      sendingRequests.current.delete(body.request_id);
    }
  }
  async function send(text: string, rich = false) {
    if (lock.current) return false;
    beginSend();
    const content = rich ? text : quoted(text);
    const id = pending.current.get(content) || crypto.randomUUID();
    pending.current.set(content, id);
    if (!content.startsWith("/")) optimistic(id, content);
    try {
      await deliver({ text: content, request_id: id });
      pending.current.delete(content);
      setQuote(null);
      return true;
    } catch (e) {
      removeOptimistic(id);
      fail(e);
      return false;
    } finally {
      endSend();
    }
  }

  function sendSticker(sticker: StickerPayload) {
    if (lock.current && !stickerTail.current) {
      setError("正在发送上一条消息");
      return;
    }
    const next = (stickerTail.current || Promise.resolve()).then(() =>
      send(sticker.sendText || "", true),
    );
    stickerTail.current = next;
    syncComposing(true, true);
    void next.finally(() => {
      if (stickerTail.current === next) {
        stickerTail.current = null;
        syncComposing(composerPresence());
      }
    });
  }
  function mediaKind(mime: string) {
    return mime.startsWith("image/") ? "image" : mime.startsWith("video/") ? "video" : "file";
  }
  async function sendFiles(files: File[], caption: string) {
    if (lock.current || !files.length) return false;
    const trimmedCaption = caption.trim();
    const captionText = trimmedCaption ? quoted(trimmedCaption) : "";
    if (captionText.trimStart().startsWith("/")) {
      setError("带附件的消息不能执行命令");
      return false;
    }
    beginSend();
    syncComposing(true);
    const group = crypto.randomUUID();
    const requests = files.map((file) => {
      const kind = mediaKind(file.type);
      let row = fileRequests.current.get(file);
      if (!row) {
        row = {
          uploadId: crypto.randomUUID().replaceAll("-", ""),
          requestId:
            kind === "image" ? "photo-" + group + "_" + crypto.randomUUID() : crypto.randomUUID(),
        };
        fileRequests.current.set(file, row);
      }
      const text = { image: "[图片]", video: "[视频]", file: "[PDF]" }[kind];
      return { file, row, kind, text };
    });
    for (const { file, row, kind, text } of requests)
      if (!row.sent) {
        const url = URL.createObjectURL(file);
        localUrls.current.set(row.requestId, url);
        optimistic(
          row.requestId,
          text,
          { id: row.requestId, localUrl: url, mime: file.type, kind, name: file.name },
        );
      }
    const captionKey = JSON.stringify([requests.map(({ row }) => row.requestId), captionText]);
    const textRequestId = captionText ? captionRequests.current.get(captionKey) || crypto.randomUUID() : "";
    if (captionText) {
      captionRequests.current.set(captionKey, textRequestId);
      optimistic(textRequestId, captionText);
    }
    try {
      for (const { file, row, text } of requests) {
        if (row.sent) continue;
        if (!row.mediaId) {
          const result = await api<{ media: { id: string } }>("/api/media", {
            mime: file.type,
            name: file.name,
            upload_id: row.uploadId,
            data: await encodeFile(file),
          });
          row.mediaId = result.media.id;
        }
        await deliver({ text, request_id: row.requestId, media: { id: row.mediaId } });
        row.sent = true;
      }
      if (captionText) {
        await deliver({ text: captionText, request_id: textRequestId });
        captionRequests.current.delete(captionKey);
      }
      setQuote(null);
      return true;
    } catch (e) {
      for (const { row } of requests) if (!row.sent) removeOptimistic(row.requestId);
      if (captionText && textRequestId) removeOptimistic(textRequestId);
      fail(e);
      return false;
    } finally {
      endSend();
    }
  }
  async function sendVoice(file: Blob, duration: number) {
    if (lock.current) return;
    beginSend();
    syncComposing(true);
    const temporary = crypto.randomUUID(),
      url = URL.createObjectURL(file);
    localUrls.current.set(temporary, url);
    optimistic(
      temporary,
      "[voice message]",
      { id: temporary, kind: "voice", mime: file.type, localUrl: url, duration },
      true,
    );
    let draftId = temporary;
    try {
      const recording = await voiceWav(file);
      const res = await api<{ media: ChatMedia }>("/api/voice", {
        mime: recording.type.split(";")[0],
        name: "voice-" + Date.now(),
        data: await encodeFile(recording),
        send_first: true,
        duration,
      });
      const requestId = "voice-send-" + res.media.id;
      draftId = "voice-draft-" + res.media.id;
      setMessages((old) =>
        projectEvents(
          old.filter((m) => m.id !== temporary),
          [
            {
              id: 0,
              kind: "voice_status",
              time: new Date().toISOString(),
              text: "",
              request_id: requestId,
              media: res.media,
            },
          ],
        ),
      );
      releaseUrl(temporary);
      await deliver({ text: "[voice message]", request_id: requestId, media: { id: res.media.id } });
    } catch (e) {
      setMessages((old) =>
        old.map((message) =>
          (message.id === temporary || message.id === draftId) && message.pending
            ? {
                ...message,
                pending: false,
                media: message.media && { ...message.media, delivery_error: "没能发送，可删除这条录音。" },
              }
            : message,
        ),
      );
      fail(e);
    } finally {
      endSend();
    }
  }

  return {
    send,
    sendSticker,
    sendFiles,
    sendVoice,
    acknowledge,
    discardLocal: removeOptimistic,
    stickerPending: () => !!stickerTail.current,
  };
}
