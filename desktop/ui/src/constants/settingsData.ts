import type { ThemeId } from "../types/veil";

// Persist the native theme key; only the two swatch colors are drawn by the rail.
type ThemeChoice = { id: ThemeId; native: string; name: string; swatch: string; accent: string };
export const THEME_OPTIONS: ThemeChoice[] = [
  { id: "parchment", native: "gold", name: "暖羊皮纸", swatch: "#D6C5A7", accent: "#9A7D4F" },
  { id: "rose", native: "rose", name: "暮粉 Nocturne", swatch: "#DFAAB8", accent: "#B85D77" },
  { id: "mist", native: "blue", name: "雾岚石青", swatch: "#B8C9DA", accent: "#547292" },
  { id: "midnight", native: "night", name: "深夜黑墨", swatch: "#2E2822", accent: "#C5A46D" },
];
