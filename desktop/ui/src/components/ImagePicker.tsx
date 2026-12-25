import type { CSSProperties } from "react";

export function ImageFilePicker({ label, accept = "image/*", onChoose, className, style, disabled }: {
  label: string; accept?: string; onChoose: (file: File) => void;
  className: string; style?: CSSProperties; disabled?: boolean;
}) {
  return <label className={className + " focus-within:ring-2 focus-within:ring-[var(--veil-accent-ring)]"} style={style}>
    {label}
    <input type="file" accept={accept} aria-label={label} className="sr-only" disabled={disabled}
      onChange={(e) => {
        const file = e.currentTarget.files?.[0];
        e.currentTarget.value = "";
        if (file) onChoose(file);
      }} />
  </label>;
}

export async function loadImage(file: File, maxMB: number) {
  if (!file.type.startsWith("image/") || file.size > maxMB * 1024 * 1024)
    throw Error(`请选择不超过 ${maxMB} MB 的图片`);
  const url = URL.createObjectURL(file), image = new Image();
  try {
    image.src = url;
    await image.decode();
    if (!image.naturalWidth || !image.naturalHeight || image.naturalWidth * image.naturalHeight > 40e6)
      throw Error("图片尺寸过大或无效");
    return { image, url };
  } catch (e) {
    URL.revokeObjectURL(url);
    throw e;
  }
}

export function squareImage(image: HTMLImageElement, x: number, y: number, side: number, mime: "image/png" | "image/jpeg", size: number) {
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = size;
  const ctx = canvas.getContext("2d");
  if (!ctx) throw Error("图片处理失败");
  if (mime === "image/jpeg") {
    ctx.fillStyle = "#fff";
    ctx.fillRect(0, 0, size, size);
  }
  ctx.drawImage(image, x - side / 2, y - side / 2, side, side, 0, 0, size, size);
  return canvas.toDataURL(mime, 0.88);
}

export async function resizeImageToDataUrl(file: File, maxMB = 10, maxEdge = 1920, quality = 0.88) {
  const { image, url } = await loadImage(file, maxMB);
  try {
    const scale = Math.min(1, maxEdge / Math.max(image.naturalWidth, image.naturalHeight, 1));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(image.naturalWidth * scale));
    canvas.height = Math.max(1, Math.round(image.naturalHeight * scale));
    canvas.getContext("2d")?.drawImage(image, 0, 0, canvas.width, canvas.height);
    return canvas.toDataURL("image/jpeg", quality);
  } finally {
    URL.revokeObjectURL(url);
  }
}
