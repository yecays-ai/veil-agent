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

export const DEFAULT_APPEARANCE: DesktopAppearance = {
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
  opacity,
  blur,
  readingPage = false,
}: {
  imageUrl: string | null;
  opacity: number;
  blur: number;
  readingPage?: boolean;
}) {
  if (!imageUrl) return null;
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
