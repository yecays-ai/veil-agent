import { useEffect, useRef, useState, type CSSProperties } from "react";
import Cropper, { type Area } from "react-easy-crop";
import "react-easy-crop/react-easy-crop.css";
import { Minus, Plus } from "lucide-react";
import { encodeStoredImage } from "./imageProcessing";

export type CropShape = "square" | "portrait" | "wide";

const OUTPUT = {
  square: { width: 512, height: 512 },
  portrait: { width: 720, height: 1120 },
  wide: { width: 900, height: 360 },
};

type ImageCropDialogProps = {
  source: string;
  shape?: CropShape;
  jpeg?: boolean;
  png?: boolean;
  blur?: number;
  outputSize?: number;
  title?: string;
  alt?: string;
  onSave: (value: string, blur?: number) => void | Promise<void>;
  onUseOriginal?: (blur?: number) => void | Promise<void>;
  onCancel: () => void;
};

export function ImageCropDialog(props: ImageCropDialogProps) {
  return <CropDialogBody key={props.source} {...props} />;
}

function CropDialogBody({
  source, shape = "square", jpeg = false, png = false, blur: initialBlur,
  outputSize, title = "调整图片", alt = "裁剪预览", onSave, onUseOriginal, onCancel,
}: ImageCropDialogProps) {
  const dialog = useRef<HTMLDialogElement>(null);
  const image = useRef<HTMLImageElement | null>(null);
  const pixels = useRef<Area | null>(null);
  const [crop, setCrop] = useState({ x: 0, y: 0 });
  const [zoom, setZoom] = useState(1);
  const [blur, setBlur] = useState(initialBlur ?? 0);
  const [loaded, setLoaded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const output = OUTPUT[shape], aspect = output.width / output.height;

  useEffect(() => { dialog.current?.showModal(); }, []);

  async function run(action: () => void | Promise<void>) {
    setBusy(true);
    setError("");
    try { await action(); }
    catch (error) { setError(error instanceof Error ? error.message : "图片保存失败"); }
    finally { setBusy(false); }
  }

  function exportCrop() {
    void run(async () => {
      const rect = pixels.current;
      if (!image.current || !rect) throw Error("图片尚未加载");
      const canvas = document.createElement("canvas");
      canvas.width = outputSize ?? output.width;
      canvas.height = outputSize ?? output.height;
      const context = canvas.getContext("2d");
      if (!context) throw Error("无法处理图片");
      context.drawImage(image.current, rect.x, rect.y, rect.width, rect.height, 0, 0, canvas.width, canvas.height);
      await onSave(png ? canvas.toDataURL("image/png") : jpeg ? canvas.toDataURL("image/jpeg", 0.9) :
        await encodeStoredImage(canvas, shape === "portrait" ? "image/jpeg" : "image/png"), blur);
    });
  }

  return (
    <dialog className="avatar-dialog" ref={dialog} aria-labelledby="image-crop-title"
      onCancel={e => { e.preventDefault(); if (!busy) onCancel(); }}>
      <header className="crop-header">
        <button type="button" disabled={busy} onClick={onCancel} autoFocus>取消</button>
        <h2 id="image-crop-title">{title}</h2>
        <button className="primary-button" type="button" disabled={!loaded || busy} onClick={exportCrop}>{busy ? "保存中…" : "完成"}</button>
      </header>
      <div className="avatar-crop-area" style={{ "--crop-aspect": aspect } as CSSProperties} aria-busy={busy}>
        <Cropper image={source} crop={crop} zoom={zoom} aspect={aspect} minZoom={1} maxZoom={3}
          objectFit="cover" showGrid={false} onCropChange={setCrop} onZoomChange={setZoom}
          onCropAreaChange={(_, rect) => { pixels.current = rect; }}
          onMediaLoaded={() => setLoaded(true)}
          setImageRef={ref => { image.current = ref.current; }}
          mediaProps={{ alt, onError: () => { setLoaded(false); setError("无法读取图片"); } }}
          cropperProps={{ "aria-label": alt, role: "group" }}
          style={{ mediaStyle: initialBlur === undefined ? undefined : { filter: `blur(${blur}px)` } }}
          disableAutomaticStylesInjection />
      </div>
      <div className="crop-controls">
        <button type="button" aria-label="缩小" disabled={busy || zoom <= 1} onClick={() => setZoom(z => Math.max(1, z - .2))}><Minus size={18} /></button>
        <button type="button" aria-label="放大" disabled={busy || zoom >= 3} onClick={() => setZoom(z => Math.min(3, z + .2))}><Plus size={18} /></button>
        {onUseOriginal && <button className="crop-original" type="button" disabled={!loaded || busy} onClick={() => void run(() => onUseOriginal(blur))}>使用原图</button>}
      </div>
      {initialBlur !== undefined && <label className="crop-zoom">模糊 <input aria-label="模糊程度" type="range" min="0" max="24" step="1" value={blur} disabled={busy} onChange={e => setBlur(Number(e.target.value))} /></label>}
      {error && <p role="alert">{error}</p>}
    </dialog>
  );
}
