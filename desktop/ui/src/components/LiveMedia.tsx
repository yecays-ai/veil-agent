import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Play, Pause } from "lucide-react";
import type { ChatMessage, ChatMedia, ChatAttachment } from "../types/veil";
import { api } from "../liveChat";
import { errorMessage, useAsyncTask } from "./uiPrimitives";
import { createPhotoStack } from "./vendor/chat-photo-stack.js";
import "./vendor/chat-photo-stack.css";

const voiceTranscript = (message: ChatMessage) => {
  const text = message.media?.transcript || message.content;
  return text && !/^\[(voice message|语音)\]$/i.test(text) ? text : "";
};

const isPhoto = (media?: ChatMedia) =>
  !!media && (media.kind === "image" || media.mime?.startsWith("image/") || /\.(png|jpe?g|gif|webp)$/i.test(media.filename || ""));
const isVoice = (media?: ChatMedia) => !!media && (media.kind === "voice" || !!media.mime?.startsWith("audio/"));
const isVideo = (media?: ChatMedia) =>
  !!media && (media.kind === "video" || !!media.mime?.startsWith("video/") || /\.(mp4|webm|mov)$/i.test(media.filename || ""));

export const photoGroup = (message?: ChatMessage) =>
  message &&
  isPhoto(message.media) &&
  [message.requestId, message.id].map((id) => /^photo-([a-z0-9-]+)_[a-z0-9-]+$/i.exec(id || "")?.[1]).find(Boolean);

// Retry only on the explicit menu action. The server's voice_status event remains authoritative.
export function useVoiceTranscripts(messages: ChatMessage[]) {
  const [open, setOpen] = useState<Set<string>>(() => new Set());
  const [status, setStatus] = useState<Record<string, string>>({});
  const pending = useRef(new Set<string>());
  const toggle = async (id: string) => {
    const message = messages.find((m) => m.id === id),
      media = message?.media;
    if (!message || !media) return;
    if (voiceTranscript(message)) {
      setOpen((old) => {
        const next = new Set(old);
        next.has(id) ? next.delete(id) : next.add(id);
        return next;
      });
      return;
    }
    setOpen((old) => new Set(old).add(id));
    if (media.transcription_pending || pending.current.has(media.id)) return;
    if (message.pendingVoice || !media.id) {
      setStatus((old) => ({ ...old, [id]: "原录音不可用" }));
      return;
    }
    pending.current.add(media.id);
    setStatus((old) => ({ ...old, [id]: "正在转写…" }));
    try {
      const result = await api<{ transcript?: string; transcription_error?: string }>("/api/voice/retry", { media_id: media.id });
      setStatus((old) => ({
        ...old,
        [id]: result.transcription_error || (!result.transcript ? "暂未获得转写" : "正在更新…"),
      }));
    } catch (e) {
      setStatus((old) => ({ ...old, [id]: errorMessage(e, "转写失败") }));
    } finally {
      pending.current.delete(media.id);
    }
  };
  return { open, status, toggle };
}

function ImageLightbox({
  items,
  index,
  onClose,
  onNavigate,
}: {
  items: { src: string; alt: string }[];
  index: number;
  onClose: () => void;
  onNavigate?: (step: number) => void;
}) {
  const swipe = useRef<number | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const element = dialog.current;
    element?.showModal();
    return () => element?.close();
  }, []);
  const current = items[index];
  if (!current?.src) return null;
  return createPortal(
    <dialog
      ref={dialog}
      aria-label="查看发送图片"
      className="fixed inset-0 m-0 w-full h-full max-w-none max-h-none open:flex flex-col items-center justify-center bg-black/85 backdrop:bg-transparent p-4"
      style={{
        touchAction: "none",
        paddingTop: "calc(env(safe-area-inset-top, 0px) + 16px)",
        paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 16px)",
        paddingLeft: "calc(env(safe-area-inset-left, 0px) + 16px)",
        paddingRight: "calc(env(safe-area-inset-right, 0px) + 16px)",
      }}
      onCancel={e => { e.preventDefault(); onClose(); }}
      onKeyDown={e => {
        if (onNavigate && e.key === "ArrowLeft") onNavigate(-1);
        else if (onNavigate && e.key === "ArrowRight") onNavigate(1);
      }}
      onClick={e => { e.stopPropagation(); onClose(); }}
    >
      <button
        type="button"
        aria-label="关闭"
        className="absolute w-11 h-11 rounded-full bg-white/15 backdrop-blur-md text-white text-2xl flex items-center justify-center cursor-pointer active:scale-95 transition-transform"
        style={{ top: "calc(env(safe-area-inset-top, 0px) + 12px)", right: "calc(env(safe-area-inset-right, 0px) + 16px)" }}
        autoFocus
        onClick={e => { e.stopPropagation(); onClose(); }}
      >
        ×
      </button>
      <img
        className="max-w-full max-h-[80dvh] object-contain select-none"
        src={current.src}
        alt={current.alt}
        onClick={(e) => e.stopPropagation()}
        onPointerDown={(e) => {
          swipe.current = e.clientX;
        }}
        onPointerUp={(e) => {
          if (onNavigate && swipe.current !== null && Math.abs(swipe.current - e.clientX) > 32)
            onNavigate(swipe.current > e.clientX ? 1 : -1);
          swipe.current = null;
        }}
      />
      {onNavigate && items.length > 1 && (
        <nav className="flex gap-6 items-center text-white p-3" onClick={(e) => e.stopPropagation()}>
          <button type="button" aria-label="上一张" className="w-10 h-10 rounded-full bg-white/15 flex items-center justify-center text-xl cursor-pointer active:scale-95" onClick={() => onNavigate(-1)}>‹</button>
          <span className="font-mono-num text-sm">{index + 1} / {items.length}</span>
          <button type="button" aria-label="下一张" className="w-10 h-10 rounded-full bg-white/15 flex items-center justify-center text-xl cursor-pointer active:scale-95" onClick={() => onNavigate(1)}>›</button>
        </nav>
      )}
    </dialog>,
    document.body,
  );
}

export function LiveAttachments({ message }: { message: ChatMessage }) {
  return (
    <div className="flex flex-col gap-1 mt-1">
      {message.attachments
        ?.filter((a) => /^[a-f0-9]{32}$/i.test(a.id))
        .map((attachment) => (
          <AttachmentCard key={attachment.id} message={message} attachment={attachment} />
        ))}
    </div>
  );
}

function AttachmentCard({ message, attachment: a }: { message: ChatMessage; attachment: ChatAttachment }) {
  const [text, setText] = useState<string | null>(null);
  const { busy, error, setError, run } = useAsyncTask(true);
  const act = (read: boolean) =>
    void run(async () => {
      try {
        if (read && window.veilDesktop.attachmentText) setText(await window.veilDesktop.attachmentText(a.id));
        else if (!read && window.veilDesktop.openAttachment) await window.veilDesktop.openAttachment(a.id, a.filename);
        else throw Error("附件入口不可用");
      } catch {
        setError("附件读取失败");
      }
    });
  if (a.view === "image" && ["image/png", "image/jpeg", "image/gif", "image/webp"].includes(a.mime))
    return <LiveMedia message={{ ...message, media: { ...a, kind: "image" } }} />;
  return (
    <section
      className="rounded-[18px] p-3 max-w-[280px] bg-surface-strong border border-hairline"
    >
      <div className="flex gap-2 justify-between items-baseline">
        <strong className="text-sm break-all">{a.name || "附件"}</strong>
        <span className="text-xs whitespace-nowrap">{a.size >= 1024 ? `${(a.size / 1024).toFixed(1)} KB` : `${a.size} B`}</span>
      </div>
      {a.view === "html" && a.mime === "text/html" ? (
        <button type="button" disabled={busy} className="text-sm mt-2 text-accent" onClick={() => act(false)}>
          在浏览器中打开
        </button>
      ) : a.view === "text" && a.mime === "text/plain" ? (
        <details onToggle={(e) => { if (e.currentTarget.open && text === null) act(true); }}>
          <summary className="cursor-pointer text-sm mt-2">在聊天里查看</summary>
          <pre className="max-h-[240px] overflow-auto whitespace-pre-wrap break-all text-xs mt-2">{text ?? (busy ? "正在读取…" : "")}</pre>
        </details>
      ) : (
        <LiveMedia message={{ ...message, media: { ...a, kind: "file" } }} />
      )}
      {error && <span role="alert" className="text-xs">{error}</span>}
    </section>
  );
}

export function PhotoAlbum({
  messages,
  caption,
  highlighted,
  onPhotoMenu,
  onPhotoSelect,
}: {
  messages: ChatMessage[];
  caption?: string;
  highlighted?: string | null;
  onPhotoMenu?: (message: ChatMessage, event: React.MouseEvent, anchor: HTMLElement) => void;
  onPhotoSelect?: (message: ChatMessage) => void;
}) {
  const photos = messages.flatMap((message) =>
    [message.media!, ...(message.media?.album || [])].filter(isPhoto).map((media) => ({ message, media })),
  );
  const sourceKey = JSON.stringify(photos.map(({ media }) => [media.id, media.filename, media.localUrl]));
  const [urls, setUrls] = useState<string[]>([]);
  const [gallery, setGallery] = useState<number | null>(null);
  const stage = useRef<HTMLDivElement>(null);
  const view = useRef<ReturnType<typeof createPhotoStack> | null>(null);
  const latest = useRef({ photos, onPhotoSelect });
  latest.current = { photos, onPhotoSelect };

  useEffect(() => {
    let active = true;
    setUrls([]);
    Promise.all(
      photos.map(({ media }) =>
        media.localUrl ? Promise.resolve(media.localUrl) : media.filename ? window.veilDesktop.mediaUrl(media.filename).catch(() => "") : Promise.resolve(""),
      ),
    ).then((result) => {
      if (active) setUrls(result);
    });
    return () => {
      active = false;
    };
  }, [sourceKey]);

  useEffect(() => {
    if (!stage.current || urls.length !== photos.length || urls.some((url) => !url)) return;
    view.current = createPhotoStack(stage.current, {
      images: urls.map((src, i) => ({ src, alt: photos[i].media.name || "图片" })),
      side: messages[0].sender === "user" ? "right" : "left",
      onPhotoClick(index) {
        const { photos, onPhotoSelect } = latest.current;
        if (onPhotoSelect) onPhotoSelect(photos[index].message);
        else setGallery(index);
      },
    });
    return () => {
      view.current?.destroy();
      view.current = null;
    };
  }, [urls, sourceKey]);

  useEffect(() => {
    const index = photos.findIndex(({ message }) => message.id === highlighted);
    if (index >= 0) view.current?.show(index);
  }, [highlighted, urls]);

  const go = (step: number) =>
    setGallery((current) => {
      if (current === null) return null;
      let next = current;
      do {
        next = (next + step + photos.length) % photos.length;
      } while (!urls[next] && next !== current);
      return next;
    });

  return (
    <div className="flex flex-col gap-1" style={{ alignItems: messages[0].sender === "user" ? "flex-end" : "flex-start" }}>
      <div
        ref={stage}
        aria-label="图片组"
        onContextMenu={(e) => {
          const button = (e.target as HTMLElement).closest<HTMLElement>(".cps-photo[data-index]");
          const photo = button ? photos[Number(button.dataset.index)] : undefined;
          if (button && photo && onPhotoMenu) {
            e.stopPropagation();
            e.preventDefault();
            onPhotoMenu(photo.message, e, button);
          }
        }}
      />
      {urls.some((url) => !url) &&
        photos.map(({ message, media }, i) => (
          <button
            key={`${message.id}-${media.id}`}
            type="button"
            className="text-xs rounded-xl overflow-hidden"
            onClick={() => (onPhotoSelect ? onPhotoSelect(message) : urls[i] && setGallery(i))}
            onContextMenu={(e) => onPhotoMenu?.(message, e, e.currentTarget)}
          >
            {urls[i] ? (
              <img src={urls[i]} alt={media.name || "图片"} className="max-w-[200px] max-h-[240px] object-contain" />
            ) : (
              <span role="status">{media.name || "图片"}读取失败</span>
            )}
          </button>
        ))}
      {caption && !/^\[(图片|image)\]$/i.test(caption) && <span className="text-sm whitespace-pre-wrap">{caption}</span>}
      {gallery !== null && (
        <ImageLightbox
          items={photos.map((p, i) => ({ src: urls[i] || "", alt: p.media.name || "发送图片" }))}
          index={gallery}
          onClose={() => setGallery(null)}
          onNavigate={go}
        />
      )}
    </div>
  );
}

type MediaProps = {
  message: ChatMessage;
  compact?: boolean;
  showTranscript?: boolean;
  transcriptStatus?: string;
};

export function LiveMedia(props: MediaProps) {
  const {message, compact, showTranscript} = props;
  const album = message.media?.album;
  if (album?.length && isPhoto(message.media) && album.every(isPhoto))
    return <PhotoAlbum messages={[message]} caption={compact ? message.content : undefined} />;
  if (album?.length)
    return (
      <div className="flex flex-wrap gap-1">
        {[message.media!, ...album].map((media, i) => (
          <LiveMediaItem
            key={media.id || i}
            message={{ ...message, media: { ...media, album: undefined } }}
            compact={compact}
            showTranscript={showTranscript}
          />
        ))}
      </div>
    );
  return <LiveMediaItem {...props} />;
}

const formatClock = (seconds: number) => {
  if (!Number.isFinite(seconds) || seconds <= 0) return "--:--";
  const n = Math.max(1, Math.floor(seconds));
  return `${Math.floor(n / 60)}:${String(n % 60).padStart(2, "0")}`;
};

function LiveMediaItem({message, compact, showTranscript, transcriptStatus}: MediaProps) {
  const media = message.media!;
  const [url, setUrl] = useState("");
  const [expanded, setExpanded] = useState(false);
  const [playing, setPlaying] = useState(false);
  const [duration, setDuration] = useState(media.duration || 0);
  const [remaining, setRemaining] = useState<number | null>(null);
  const [failed, setFailed] = useState(false);
  const audio = useRef<HTMLAudioElement>(null);
  const [syncFailed, setSyncFailed] = useState(false);

  useEffect(() => {
    let alive = true;
    setUrl("");
    setFailed(false);
    setDuration(media.duration || 0);
    setRemaining(null);
    if (media.localUrl) setUrl(media.localUrl);
    else if (media.filename)
      window.veilDesktop
        .mediaUrl(media.filename)
        .then((v) => { if (alive) setUrl(v); })
        .catch(() => { if (alive) setFailed(true); });
    return () => { alive = false; };
  }, [media.filename, media.duration, media.localUrl]);

  const updateClock = (el: HTMLAudioElement) => {
    if (Number.isFinite(el.duration) && el.duration > 0) {
      setDuration(el.duration);
      setRemaining(
        !el.ended && (!el.paused || el.currentTime > 0)
          ? Math.min(Math.max(1, Math.floor(el.duration)), Math.max(0, Math.round(el.duration - el.currentTime)))
          : null,
      );
    }
  };
  const reportVoice = (state: "played_complete" | "played_partial" | "transcript_viewed") => {
    if (message.sender === "peter")
      void api("/api/message/action", { action: "voice_state", message_id: message.id, state }).catch(() => setSyncFailed(true));
  };
  const transcript = voiceTranscript(message);
  useEffect(() => {
    if (showTranscript && transcript && message.sender === "peter") reportVoice("transcript_viewed");
  }, [showTranscript, message.id, Boolean(transcript)]);

  if (isVoice(media)) {
    const voiceStatus = message.voiceState;
    const receipt = voiceStatus && [
      voiceStatus.play_state === 'complete' ? `已完整播放 ${voiceStatus.play_count} 次` :
        voiceStatus.play_state === 'partial' ? '已播放部分' : '无播放记录',
      voiceStatus.transcript_viewed && '已查看转文字',
    ].filter(Boolean).join(' · ');
    return (
      <div className={`max-w-full min-w-0 flex flex-col gap-1.5 ${message.sender === "user" ? "items-end" : "items-start"}`} data-voice-transcript-available={Boolean(transcript) || undefined}>
        <div
          className="inline-flex items-center gap-3 rounded-[18px] px-3 py-2 bg-surface-strong border border-hairline text-ink"
        >
          <button
            type="button"
            aria-label={playing ? "暂停语音" : "播放语音"}
            title={playing ? "暂停语音" : "播放语音"}
            disabled={!url || failed}
            className="w-8 h-8 rounded-full grid place-items-center shrink-0 cursor-pointer disabled:opacity-40 text-accent-ink bg-accent"
            onClick={() => {
              const el = audio.current;
              if (el) el.paused ? void el.play().catch(() => setFailed(true)) : el.pause();
            }}
          >
            {playing ? <Pause size={14} fill="currentColor" /> : <Play size={14} fill="currentColor" />}
          </button>
          <span className="flex items-center gap-0.5" aria-hidden="true">
            {[7, 13, 18, 10, 16, 8, 12, 5].map((h, i) => (
              <span key={i} className="w-[2px] rounded-full" style={{ height: h, backgroundColor: "var(--veil-accent)", opacity: playing ? 1 : 0.65 }} />
            ))}
          </span>
          <span data-voice-clock data-voice-play-state={message.voiceState?.play_state} data-voice-transcript-viewed={message.voiceState?.transcript_viewed} className="text-[11px] tabular-nums whitespace-nowrap text-ink-muted">
            {remaining === 0 ? "0:00" : formatClock(remaining ?? duration)}
          </span>
          <audio
            ref={audio}
            src={url || undefined}
            preload="metadata"
            onLoadedMetadata={(e) => updateClock(e.currentTarget)}
            onDurationChange={(e) => updateClock(e.currentTarget)}
            onTimeUpdate={(e) => updateClock(e.currentTarget)}
            onPlay={(e) => { setPlaying(true); updateClock(e.currentTarget); }}
            onPause={(e) => {
              setPlaying(false);
              updateClock(e.currentTarget);
              if (e.currentTarget.currentTime > 0 && !e.currentTarget.ended) reportVoice("played_partial");
            }}
            onEnded={() => { setPlaying(false); setRemaining(null); reportVoice("played_complete"); }}
            onError={() => setFailed(true)}
          />
          {media.delivery_error && <span role="status" className="text-[11px] text-danger">{media.delivery_error}</span>}
          {failed && <span role="status" className="text-[11px] text-danger">录音不可用</span>}
        </div>
        {syncFailed && <span role="status" className="text-xs text-danger">有语音互动记录未同步</span>}
        {receipt && !compact && <span className="text-[11px] text-ink-muted">{receipt}</span>}
        {!compact && showTranscript && (
          <p data-voice-transcript className={`max-w-full rounded-[18px] px-4 py-2.5 chat-bubble-content leading-[1.6] whitespace-pre-wrap break-words ${message.sender === "user" ? "veil-bubble-user" : "veil-bubble-ai"}`}>
            {transcript || transcriptStatus || (media.transcription_pending ? "正在转写…" : media.transcription_error || "暂无转写")}
          </p>
        )}
      </div>
    );
  }
  if (!url) return <span>{media.name || "媒体"}</span>;
  if (isPhoto(media))
    return (
      <>
        <img
          className="max-w-[280px] max-h-[320px] rounded-[18px] object-contain cursor-zoom-in"
          src={url}
          alt={media.name || "图片"}
          onClick={() => setExpanded(true)}
        />
        {expanded && <ImageLightbox items={[{ src: url, alt: media.name || "发送图片" }]} index={0} onClose={() => setExpanded(false)} />}
      </>
    );
  if (isVideo(media))
    return <video controls preload="metadata" className="max-w-[280px] max-h-[320px] rounded-[18px]" src={url} />;
  return <a href={url} download={media.name || media.filename} className="text-sm">{media.name || "附件"}</a>;
}

const MIME_BY_EXT: Record<string, string> = {
  png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", gif: "image/gif", webp: "image/webp",
  pdf: "application/pdf", mp4: "video/mp4", webm: "video/webm", mov: "video/quicktime",
};
const IMAGE_MIMES = new Set(["image/png", "image/jpeg", "image/gif", "image/webp"]);

export async function prepareChatFile(file: File): Promise<File> {
  const mime = file.type || MIME_BY_EXT[file.name.toLowerCase().split(".").at(-1) || ""] || "";
  if (!IMAGE_MIMES.has(mime) && !["application/pdf", "video/mp4", "video/webm", "video/quicktime"].includes(mime))
    throw Error("只支持图片、PDF 或 MP4/WebM/MOV 视频");
  const max = mime.startsWith("video/") ? 20 : 5;
  if (!IMAGE_MIMES.has(mime)) {
    if (file.size > max * 1024 * 1024) throw Error(`${mime.startsWith("video/") ? "视频" : "PDF"} 最大 ${max} MB`);
    return file.type === mime ? file : new File([file], file.name, { type: mime });
  }
  if (file.size > 25 * 1024 * 1024) throw Error("原图超过 25 MB");
  if (file.size <= 4.8 * 1024 * 1024) return file.type === mime ? file : new File([file], file.name, { type: mime });
  const bitmap = await createImageBitmap(file);
  try {
    if (bitmap.width * bitmap.height > 40000000) throw Error("图片像素过大");
    const canvas = document.createElement("canvas"),
      ctx = canvas.getContext("2d", { alpha: false });
    if (!ctx) throw Error("图片读不了");
    for (const edge of [2048, 1792, 1536, 1280, 1024, 896, 768]) {
      const scale = Math.min(1, edge / Math.max(bitmap.width, bitmap.height));
      canvas.width = Math.max(1, Math.round(bitmap.width * scale));
      canvas.height = Math.max(1, Math.round(bitmap.height * scale));
      ctx.fillStyle = "#fff";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
      for (const quality of [0.9, 0.82, 0.74, 0.66, 0.58, 0.5, 0.42, 0.34]) {
        const blob = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, "image/jpeg", quality));
        if (blob && blob.size <= 4.8 * 1024 * 1024)
          return Object.assign(new File([blob], (file.name.replace(/\.[^.]*$/, "").slice(0, 100) || "photo") + ".jpg", { type: "image/jpeg" }), { convertedFrom: file.name });
      }
    }
    throw Error("图片压缩后仍过大");
  } finally {
    bitmap.close();
  }
}
