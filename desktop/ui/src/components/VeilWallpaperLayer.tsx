import type { ThemeId } from "../types/veil";

export const THEME_OPTIONS: {
  id: ThemeId; native: string; name: string; cardName: string; phoneName: string;
  swatch: string; accent: string; bg: string; ai: string; user: string; userInk: string; ink: string;
}[] = [
  { id: "parchment", native: "gold", name: "暖羊皮纸", cardName: "暖羊皮纸", phoneName: "暖羊皮纸", swatch: "#D6C5A7", accent: "#9A7D4F", bg: "#EFE7DA", ai: "#FFFDFA", user: "#E4D7BE", userInk: "#2B241D", ink: "#2B251F" },
  { id: "rose", native: "rose", name: "暮粉 Nocturne", cardName: "暮粉玫瑰", phoneName: "暮玫瑰", swatch: "#DFAAB8", accent: "#B85D77", bg: "#F2E2E7", ai: "#FFFCFD", user: "#C7748B", userInk: "#FFFAFB", ink: "#322227" },
  { id: "mist", native: "blue", name: "雾岚石青", cardName: "雾岚石青", phoneName: "晨雾灰白", swatch: "#B8C9DA", accent: "#547292", bg: "#E1E8F0", ai: "#FFFFFF", user: "#D6E1EE", userInk: "#1E2935", ink: "#1F2833" },
  { id: "midnight", native: "night", name: "深夜黑墨", cardName: "深夜黑墨", phoneName: "午夜浓缩", swatch: "#2E2822", accent: "#C5A46D", bg: "#1A1714", ai: "#2B2520", user: "#42362B", userInk: "#F4EDE2", ink: "#EFE9DF" },
];
export const PHONE_THEMES = (["mist", "parchment", "rose", "midnight"] as const).map((id) => THEME_OPTIONS.find((theme) => theme.id === id)!);

export const PROFILE_COVER =
  "radial-gradient(circle at 20% 25%, rgba(217, 179, 130, 0.45), transparent 56%), radial-gradient(circle at 82% 72%, rgba(182, 146, 102, 0.34), transparent 55%), linear-gradient(135deg, #ECE2D0 0%, #DFD0B8 100%)";

export interface DesktopAppearance {
  surfaceOpacity: number;
  bubbleOpacity: number;
  wallpaperBlur: number;
  wallpaperOpacity: number;
  fontSize: "compact" | "normal" | "large";
  globalCustomCss: string;
  chatCustomCss: string;
}

const DEFAULT_APPEARANCE: DesktopAppearance = {
  surfaceOpacity: 0.74,
  bubbleOpacity: 0.86,
  wallpaperBlur: 0,
  wallpaperOpacity: 0.42,
  fontSize: "normal",
  globalCustomCss: "",
  chatCustomCss: "",
};

export const APPEARANCE_KEY = "veil.desktop.appearance";

export function loadAppearance(): DesktopAppearance {
  try {
    const p = JSON.parse(localStorage.getItem(APPEARANCE_KEY) || "null");
    if (!p || typeof p !== "object") return DEFAULT_APPEARANCE;
    const num = (k: "surfaceOpacity" | "bubbleOpacity" | "wallpaperBlur" | "wallpaperOpacity") =>
      typeof p[k] === "number" ? p[k] : DEFAULT_APPEARANCE[k];
    return {
      surfaceOpacity: num("surfaceOpacity"),
      bubbleOpacity: num("bubbleOpacity"),
      wallpaperBlur: num("wallpaperBlur"),
      wallpaperOpacity: num("wallpaperOpacity"),
      fontSize: ["compact", "normal", "large"].includes(p.fontSize) ? p.fontSize : "normal",
      globalCustomCss: typeof p.globalCustomCss === "string" ? p.globalCustomCss : "",
      chatCustomCss: typeof p.chatCustomCss === "string" ? p.chatCustomCss : "",
    };
  } catch {
    return DEFAULT_APPEARANCE;
  }
}

export function saveAppearance(next: DesktopAppearance) {
  try {
    localStorage.setItem(APPEARANCE_KEY, JSON.stringify(next));
  } catch {}
}

export function VeilWallpaperLayer({
  imageUrl,
  opacity = 1,
  blur,
  scrim,
  fit = "cover",
  inset,
  readingPage = false,
}: {
  imageUrl: string | null;
  opacity?: number;
  blur: number;
  scrim?: number;
  fit?: "cover" | "contain";
  inset?: string;
  readingPage?: boolean;
}) {
  if (!imageUrl) return null;
  if (scrim !== undefined) {
    return (
      <>
        <div
          aria-hidden="true"
          className="absolute z-0 bg-cover bg-center pointer-events-none"
          style={{
            inset: inset ?? "-24px",
            backgroundSize: fit,
            backgroundRepeat: "no-repeat",
            backgroundImage: `url("${imageUrl}")`,
            filter: `blur(${blur}px)`,
            transform: "scale(1.04)",
          }}
        />
        <div
          aria-hidden="true"
          className="absolute inset-0 z-0 pointer-events-none"
          style={{ background: "var(--veil-canvas-bg)", opacity: Math.max(0, Math.min(0.88, scrim / 100)) }}
        />
      </>
    );
  }
  const stops = readingPage ? [76, 68, 78] : [48, 32, 52];
  return (
    <div className="pointer-events-none absolute inset-0 z-0 overflow-hidden" aria-hidden="true">
      <div
        className="w-full h-full bg-cover bg-center transition-all duration-300"
        style={{
          backgroundImage: `url("${imageUrl}")`,
          opacity: readingPage ? Math.min(opacity, 0.35) : opacity,
          filter: blur > 0 || readingPage ? `blur(${Math.max(blur, readingPage ? 6 : 0)}px)` : undefined,
          transform: blur > 0 || readingPage ? "scale(1.06)" : undefined,
        }}
      />
      <div
        className="absolute inset-0 transition-all duration-300"
        style={{
          background: `linear-gradient(180deg, color-mix(in srgb, var(--veil-shell-solid) ${stops[0]}%, transparent) 0%, color-mix(in srgb, var(--veil-shell-solid) ${stops[1]}%, transparent) 50%, color-mix(in srgb, var(--veil-shell-solid) ${stops[2]}%, transparent) 100%)`,
        }}
      />
    </div>
  );
}
