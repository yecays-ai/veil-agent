import { useRef, useState } from "react";
import { Camera } from "lucide-react";
import { useImageCrop } from "../../src/components/ImagePicker";
import { POLAROID_CROP, usePhonePhoto } from "../lib/image-upload";

const CAPTIONS = ["quiet afternoon", "warm coffee & rain", "sunset by the window"];

export function PolaroidWidget({ name }: { name: string }) {
  const [sceneIdx, setSceneIdx] = useState(0);
  const [polaroidPhoto, setPolaroidPhoto] = usePhonePhoto("polaroid");
  const polaroidInputRef = useRef<HTMLInputElement>(null);
  const crop = useImageCrop();

  return (
    <div
      className="widget-card-inner w-polaroid-wrap flex items-center justify-center p-1"
      onClick={(e) => {
        e.stopPropagation();
        if (e.target instanceof Element && e.target.closest("dialog,input")) return;
        if (!polaroidPhoto) polaroidInputRef.current?.click();
        else setSceneIdx((n) => (n + 1) % CAPTIONS.length);
      }}
    >
      {crop.dialog}
      <input
        ref={polaroidInputRef}
        type="file"
        accept="image/*"
        hidden
        onChange={(e) => {
          const file = e.target.files?.[0];
          e.target.value = "";
          if (file) void crop.choose(file, { ...POLAROID_CROP, onSave: setPolaroidPhoto });
        }}
      />
      <div className="wf-polaroid-frame relative flex flex-col">
        <div className="wf-washi-tape absolute top-[-7px] w-11.5 h-3.5 z-3" />
        <div
          className={`wf-polaroid-film flex-1 relative overflow-hidden flex items-end justify-between py-[7px] px-2 scene-${sceneIdx}`}
          style={polaroidPhoto ? { backgroundImage: `url(${polaroidPhoto})`, backgroundSize: "cover", backgroundPosition: "center" } : undefined}
        >
          {!polaroidPhoto && (
            <span className="text-[9.5px] text-white/92 tracking-[0.08em] z-[2]" style={{ textShadow: "0 1px 4px rgba(0,0,0,0.35)" }}>
              轻点上传照片
            </span>
          )}
          <button
            type="button"
            aria-label="更换拍立得照片"
            onPointerDown={(e) => e.stopPropagation()}
            onClick={(e) => { e.stopPropagation(); polaroidInputRef.current?.click(); }}
            className="ml-auto w-[22px] h-[22px] rounded-full bg-black/42 text-white grid place-items-center cursor-pointer z-[3]"
          >
            <Camera size={11} />
          </button>
        </div>
        <div className="w-polaroid-caption mt-[5px] text-[10px] text-right italic">
          {polaroidPhoto ? `${name} · instant` : CAPTIONS[sceneIdx]}
        </div>
      </div>
    </div>
  );
}
