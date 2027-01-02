import { PHONE_THEMES, VeilWallpaperLayer } from "../../src/components/VeilWallpaperLayer";
import type { ReactNode } from "react";
import type { LayoutPresetId, ThemeId } from "../model/types";

export interface PhoneWallpaper {
  wallpaperUrl: string | null;
  wallpaperBlur: number;
  wallpaperScrim: number;
  wallpaperFit?: "cover" | "contain";
}

interface PhoneViewportShellProps {
  wallpaper: PhoneWallpaper;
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

export function PhoneViewportShell({ wallpaper, children }: PhoneViewportShellProps) {
  return (
    <div className="stage-root">
      <div className="phone-screen" data-phone-screen data-has-wallpaper={wallpaper.wallpaperUrl ? "true" : undefined}>
        <VeilWallpaperLayer
          imageUrl={wallpaper.wallpaperUrl}
          blur={wallpaper.wallpaperBlur}
          scrim={wallpaper.wallpaperScrim}
          fit={wallpaper.wallpaperFit}
        />
        {children}
      </div>
    </div>
  );
}
