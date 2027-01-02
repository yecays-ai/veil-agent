import { useState } from "react";
import { RotateCcw } from "lucide-react";
import { ImageFilePicker, useImageCrop } from "./ImagePicker";
import { errorMessage, RangeSliders, Segments, VEIL_PANEL, VEIL_PANEL_STYLE } from "./uiPrimitives";
import type { DesktopAppearance } from "./VeilWallpaperLayer";

const cardStyle = { backgroundColor: "var(--veil-surface)", border: "1px solid var(--veil-border)" };

const CHAT_CSS_PRESETS = [
  ["圆润大气泡", ".veil-bubble-user, .veil-bubble-ai {\n  border-radius: 26px !important;\n  padding: 12px 18px !important;\n}"],
  ["柔和边框", ".veil-bubble-user, .veil-bubble-ai {\n  border: 1px solid var(--veil-border) !important;\n}"],
  ["双语译文放大", ".veil-bubble-translation {\n  font-size: 14px !important;\n  opacity: 0.92;\n}"],
];

const GLOBAL_CSS_PRESETS = [
  ["柔和圆角", ":root { --veil-accent: #b85d77; }\n.veil-glass, .veil-glass-strong { border-radius: 26px; }"],
  ["极简无边框", ".veil-glass, .veil-glass-strong { border-color: transparent !important; }"],
  ["暖纸高对比", ":root { --veil-ink-secondary: color-mix(in srgb, var(--veil-ink) 85%, transparent); }"],
];

function CustomCssSection({ chat, value, onChange }: {
  chat: boolean;
  value: string;
  onChange: (next: string) => void;
}) {
  const presets = chat ? CHAT_CSS_PRESETS : GLOBAL_CSS_PRESETS;
  const title = chat ? "聊天专属 CSS" : "全局自定义 CSS";
  return (
    <section className={chat ? "rounded-[20px] p-4 space-y-3" : `${VEIL_PANEL} space-y-3.5`} style={cardStyle}>
      <div className="flex items-start justify-between gap-2 flex-wrap">
        <h3 className="text-[14px] font-semibold">{title}</h3>
        {value && (
          <button
            type="button"
            onClick={() => onChange("")}
            className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full text-[11.5px] cursor-pointer shrink-0 veil-card-strong text-ink-secondary"
          >
            <RotateCcw className="w-3 h-3" />
            <span>清空</span>
          </button>
        )}
      </div>
      <div className="flex flex-wrap gap-1.5">
        {presets.map(([label, snippet]) => (
          <button
            key={label}
            type="button"
            onClick={() => onChange(value ? `${value.trimEnd()}\n\n${snippet}` : snippet)}
            className="px-2.5 py-1 rounded-full text-[11.5px] cursor-pointer transition-colors hover:brightness-95 bg-surface-muted text-ink-secondary"
          >
            + {label}
          </button>
        ))}
      </div>
      <textarea
        aria-label={title}
        rows={5}
        spellCheck={false}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={chat
          ? "/* 仅影响聊天室，覆盖全局样式 */\n.veil-bubble-user {\n  /* border-radius: 24px; */\n}"
          : "/* 示例：覆盖全局强调色或圆角 */\n:root {\n  /* --veil-accent: #9a7d4f; */\n}"}
        className="w-full rounded-[14px] px-3 py-2.5 font-mono-num text-[12px] leading-relaxed focus:outline-none resize-y veil-card-strong text-ink"
      />
    </section>
  );
}

export function AppearanceControls({
  chat = false,
  appearance,
  onChangeAppearance,
  wallpaperUrl,
  onChangeWallpaper,
}: {
  chat?: boolean;
  appearance: DesktopAppearance;
  onChangeAppearance: (next: DesktopAppearance) => void;
  wallpaperUrl: string | null;
  onChangeWallpaper?: (url: string | null) => void | Promise<void>;
}) {
  const crop = useImageCrop();
  const [wallpaperError, setWallpaperError] = useState("");
  const patch = (next: Partial<DesktopAppearance>) => onChangeAppearance({ ...appearance, ...next });
  const blur = appearance.wallpaperBlur;
  const setBlur = (wallpaperBlur: number) => patch({ wallpaperBlur });
  const blurSlider = ["背景模糊度", chat ? `${Math.round(blur)} px` : `${blur}px`, 0, 24, blur, setBlur] as const;
  function opacity(label: string, key: "wallpaperOpacity" | "surfaceOpacity" | "bubbleOpacity", min: number, max = 100) {
    const percent = Math.round(appearance[key] * 100);
    return [label, `${percent}%`, min, max, percent, (value: number) => patch({ [key]: value / 100 })] as const;
  }
  const wallpaperOpacity = opacity(chat ? "背景显示浓度" : "背景图可见度", "wallpaperOpacity", 10);
  const bubbleOpacity = opacity(chat ? "消息气泡不透明度" : "聊天气泡不透明度", "bubbleOpacity", 55);
  const cssKey = chat ? "chatCustomCss" : "globalCustomCss";
  const uploadLabel = chat ? "上传" : "上传背景图";
  const replaceLabel = chat ? "更换" : "更换背景图";

  return (
    <>
      <section className={chat ? "rounded-[20px] p-4 space-y-3" : `${VEIL_PANEL} space-y-4`} style={chat ? cardStyle : VEIL_PANEL_STYLE}>
        {crop.dialog}
        <div className="flex items-center justify-between gap-2 flex-wrap">
          <h3 className={chat ? "text-[13.5px] font-semibold" : "text-[14.5px] font-semibold"}>
            {chat ? "聊天专属背景" : "背景图片"}
          </h3>
          <div className="flex items-center gap-1.5 shrink-0">
            <ImageFilePicker
              className="px-3 py-1.5 rounded-full text-[12px] font-medium cursor-pointer bg-accent text-accent-ink"
              label={wallpaperUrl ? replaceLabel : uploadLabel}
              onChoose={(file) => void crop.choose(file, {
                shape: window.innerWidth < 600 ? "portrait" : "wide",
                title: "调整背景图片",
                maxMB: 10,
                blur,
                onBlur: setBlur,
                useOriginal: true,
                onSave: async (url) => {
                  setWallpaperError("");
                  await onChangeWallpaper?.(url);
                },
              })}
            />
            {wallpaperUrl && (
              <button
                type="button"
                onClick={() => {
                  setWallpaperError("");
                  void Promise.resolve(onChangeWallpaper?.(null)).catch((e) => setWallpaperError(errorMessage(e, "清除背景失败")));
                }}
                className="px-2.5 py-1.5 rounded-full text-[12px] cursor-pointer veil-card-strong"
              >
                {chat ? "恢复全局" : "清除背景"}
              </button>
            )}
          </div>
        </div>
        {wallpaperError && <p role="alert" className="text-xs text-danger">{wallpaperError}</p>}
        {wallpaperUrl && (
          <div className="space-y-4">
            <div
              className={`${chat ? "h-[88px]" : "h-[112px]"} w-full rounded-[14px] bg-cover bg-center overflow-hidden`}
              style={{ backgroundImage: `url("${wallpaperUrl}")`, border: "1px solid var(--veil-border)" }}
            />
            {!chat && (
              <RangeSliders
                className="grid grid-cols-1 sm:grid-cols-2 gap-4"
                labelClassName="space-y-1.5 text-[12.5px]"
                items={[wallpaperOpacity, blurSlider]}
              />
            )}
          </div>
        )}
      </section>

      {chat ? (
        <section className="rounded-[20px] p-4 space-y-3 veil-card">
          <h3 className="text-[13.5px] font-semibold">背景模糊与透明度（全局共享）</h3>
          <RangeSliders
            mutedLabel
            items={[blurSlider, wallpaperOpacity, bubbleOpacity]}
          />
        </section>
      ) : (
        <section className={`${VEIL_PANEL} space-y-5 veil-card-strong`}>
          <h2 className="text-[14.5px] font-semibold">通透度与阅读偏好</h2>
          <RangeSliders
            className="grid grid-cols-1 sm:grid-cols-2 gap-5"
            labelClassName="space-y-1.5 text-[12.5px]"
            items={[
              opacity("整体界面不透明度", "surfaceOpacity", 55, 98),
              bubbleOpacity,
            ]}
          />
          <div className="pt-4 flex items-center justify-between gap-3 flex-wrap border-t border-hairline">
            <div className="text-[13px] font-medium">聊天气泡字号</div>
            <div className="flex items-center gap-1.5 p-1 rounded-full bg-surface-muted">
              <Segments buttons accent value={appearance.fontSize} onChange={(fontSize) => patch({ fontSize })}
                items={[["compact", "紧凑"], ["normal", "标准"], ["large", "舒适"]]}
                className="px-3.5 py-1.5 rounded-full text-[12px]" />
            </div>
          </div>
        </section>
      )}

      <CustomCssSection chat={chat} value={appearance[cssKey]} onChange={(css) => patch({ [cssKey]: css })} />
    </>
  );
}
