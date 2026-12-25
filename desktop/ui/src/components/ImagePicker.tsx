import { useRef, useState, type CSSProperties } from "react";
import { ImageCropDialog, type CropShape } from "./ImageCropDialog";
import { encodeStoredImage } from "./imageProcessing";

export function ImageFilePicker({ label, ariaLabel, accept = "image/*", onChoose, className, style, disabled }: {
  label: string; ariaLabel?: string; accept?: string; onChoose: (file: File) => void;
  className: string; style?: CSSProperties; disabled?: boolean;
}) {
  return <label className={className + " focus-within:ring-2 focus-within:ring-[var(--veil-accent-ring)]"} style={style}>
    {label}
    <input type="file" accept={accept} aria-label={ariaLabel ?? label} className="sr-only" disabled={disabled}
      onChange={(e) => {
        const file = e.currentTarget.files?.[0];
        e.currentTarget.value = "";
        if (file) onChoose(file);
      }} />
  </label>;
}

async function loadImage(file: File, maxMB: number) {
  if (!file.type.startsWith("image/") || file.size > maxMB * 1024 * 1024)
    throw Error(`请选择不超过 ${maxMB} MB 的图片`);
  const url = URL.createObjectURL(file), image = new Image();
  try {
    await new Promise<void>((resolve,reject) => { image.onload = () => resolve(); image.onerror = () => reject(Error("图片格式无法读取")); image.src = url; });
    if (typeof image.decode === "function") await image.decode().catch(() => {});
    if (!image.naturalWidth || !image.naturalHeight || image.naturalWidth * image.naturalHeight > 40e6)
      throw Error("图片尺寸过大或无效");
    return { image, url };
  } catch (e) {
    URL.revokeObjectURL(url);
    throw e;
  }
}

type CropOptions = { shape?: CropShape; title?: string; alt?: string; outputSize?: number; jpeg?: boolean; png?: boolean; maxMB?: number; blur?: number; onBlur?: (value: number) => void; useOriginal?: boolean; onSave: (value: string) => void | Promise<void> };

// Original VEIL image processing, with the existing shared loader's file and pixel checks.
export function useImageCrop() {
  const [draft, setDraft] = useState<(CropOptions & {source: string}) | null>(null);
  const [error, setError] = useState("");
  const selection = useRef(0);
  const choose = async (file: File, options: CropOptions) => {
    const request = ++selection.current;
    setError("");
    try {
      const {image, url} = await loadImage(file, options.maxMB ?? 20);
      try {
        const canvas = document.createElement("canvas"), scale = Math.min(1, 1200 / Math.max(image.naturalWidth, image.naturalHeight));
        canvas.width = Math.max(1, Math.round(image.naturalWidth * scale)); canvas.height = Math.max(1, Math.round(image.naturalHeight * scale));
        const ctx = canvas.getContext("2d"); if (!ctx) throw Error("无法处理图片");
        ctx.drawImage(image, 0, 0, canvas.width, canvas.height);
        const source = await encodeStoredImage(canvas, file.type === "image/png" ? "image/png" : "image/jpeg");
        if (request === selection.current) setDraft({...options, source});
      } finally { URL.revokeObjectURL(url); }
    } catch(e) { if (request === selection.current) setError(e instanceof Error ? e.message : "图片读取失败"); }
  };
  const save = async (data: string, blur?: number) => {
    if (!draft) return;
    await draft.onSave(data);
    if (blur !== undefined) draft.onBlur?.(blur);
    setDraft(null);
  };
  const dialog = draft ? <ImageCropDialog {...draft} onSave={save} onUseOriginal={draft.useOriginal ? blur => save(draft.source, blur) : undefined} onCancel={() => setDraft(null)} /> : error ? <p role="alert">{error}</p> : null;
  return { choose, dialog };
}
