import { PHONE_THEMES } from "../../src/components/VeilWallpaperLayer";
import type { CSSProperties, ReactNode } from "react";
import { legacyThemeColors } from "../model/presets";
import type { LayoutPresetId, ThemeId } from "../model/types";

export interface PhoneWallpaper {
  wallpaperUrl: string | null;
  wallpaperBlur: number;
  wallpaperScrim: number;
  wallpaperFit?: "cover" | "contain";
}

interface PhoneViewportShellProps {
  wallpaper: PhoneWallpaper;
  legacyDecoration?: Record<string, unknown>;
  children: ReactNode;
}

export function PhoneThemeButtons({ theme, onSelect }: { theme: ThemeId; onSelect: (theme: ThemeId) => void }) {
  return (
    <div className="preview-pill-row">
      {PHONE_THEMES.map((t) => (
        <button key={t.id} type="button" className={"preview-pill " + (theme === t.id ? "active" : "")} onClick={() => onSelect(t.id)}>
          {t.phoneName}
        </button>
      ))}
    </div>
  );
}

export function PhonePresetButtons({ preset, onSelect, suffix = "" }: { preset: LayoutPresetId; onSelect: (preset: LayoutPresetId) => void; suffix?: string }) {
  return (
    <div className="preview-pill-row">
      {([["minimal", "极简留白"], ["rich", "精致小组件"]] as const).map(([id, label]) => (
        <button key={id} type="button" className={"preview-pill " + (preset === id ? "active" : "")} onClick={() => onSelect(id)}>
          {label}{suffix}
        </button>
      ))}
    </div>
  );
}

export function PhoneWallpaperBackdrop({
  wallpaperUrl,
  wallpaperBlur,
  wallpaperScrim,
  wallpaperFit = "cover",
  inset = "-24px",
}: PhoneWallpaper & { inset?: string }) {
  if (!wallpaperUrl) return null;
  return (
    <>
      <div
        aria-hidden="true"
        className="absolute z-0 bg-cover bg-center pointer-events-none"
        style={{ inset, backgroundSize: wallpaperFit, backgroundRepeat: "no-repeat", backgroundImage: `url("${wallpaperUrl}")`, filter: `blur(${wallpaperBlur}px)`, transform: "scale(1.04)" }}
      />
      <div
        aria-hidden="true"
        className="absolute inset-0 z-0 pointer-events-none"
        style={{ background: "var(--veil-canvas-bg)", opacity: Math.max(0, Math.min(0.88, wallpaperScrim / 100)) }}
      />
    </>
  );
}

export function PhoneViewportShell({ wallpaper, legacyDecoration, children }: PhoneViewportShellProps) {
  return (
    <div className="stage-root">
      <div className="phone-screen" style={legacyThemeColors(legacyDecoration) as CSSProperties} data-phone-screen data-has-wallpaper={wallpaper.wallpaperUrl ? "true" : undefined}>
        <PhoneWallpaperBackdrop {...wallpaper} />
        {children}
      </div>
    </div>
  );
}
