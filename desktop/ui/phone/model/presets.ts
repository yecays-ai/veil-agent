import { WIDGETS, WIDGET_SPAN, GRID_ROWS, GRID_COLS, DOCK_MAX, type GridItemPosition, type WidgetInstance, type DesktopState, type LayoutPresetId, type ThemeId, type BuiltinAppId } from "./types";
import { APP_REGISTRY, isFolderId } from "./apps";
import { imageSource, readAsset, writeAssets, readPhoto, readPresetList, savePresetList, type Slot } from "../lib/image-upload";

const PRESETS: Record<LayoutPresetId, Omit<DesktopState, "theme" | "preset" | "pageCount" | "folders">> = {
  minimal: {
    widgets: [
      { id: "w-clock", kind: "clock-minimal", size: "2x3", page: 0, row: 1, col: 1 },
      { id: "w-polaroid", kind: "polaroid", size: "3x2", page: 0, row: 4, col: 2 },
      { id: "w-msg", kind: "message-strip", size: "4x2", page: 1, row: 1, col: 1 },
    ],
    icons: [
      { id: "life", page: 0, row: 1, col: 3 },
      { id: "activity", page: 0, row: 1, col: 4 },
      { id: "memory", page: 0, row: 2, col: 3 },
      { id: "brain", page: 0, row: 2, col: 4 },
      { id: "favorites", page: 0, row: 3, col: 3 },
      { id: "characters", page: 0, row: 3, col: 4 },
      { id: "bookkeeping", page: 0, row: 4, col: 1 },
      { id: "profile", page: 0, row: 5, col: 1 },
      { id: "mcp", page: 0, row: 6, col: 1 },
      { id: "diagnostics", page: 0, row: 6, col: 2 },
      { id: "appearance", page: 1, row: 3, col: 1 },
      { id: "footprints", page: 1, row: 3, col: 2 },
    ],
    dock: ["messages", "life", "memory", "settings"],
  },
  rich: {
    widgets: [
      { id: "w-couple", kind: "couple-days", size: "2x2", page: 0, row: 1, col: 1 },
      { id: "w-polaroid", kind: "polaroid", size: "2x2", page: 0, row: 1, col: 3 },
      { id: "w-msg", kind: "message-strip", size: "4x2", page: 0, row: 3, col: 1 },
      { id: "w-cassette", kind: "cassette", size: "4x2", page: 1, row: 1, col: 1 },
      { id: "w-receipt", kind: "receipt", size: "2x2", page: 1, row: 3, col: 1 },
      { id: "w-quote", kind: "quote", size: "2x2", page: 1, row: 3, col: 3 },
    ],
    icons: [
      { id: "life", page: 0, row: 5, col: 1 },
      { id: "memory", page: 0, row: 5, col: 2 },
      { id: "activity", page: 0, row: 5, col: 3 },
      { id: "favorites", page: 0, row: 5, col: 4 },
      { id: "profile", page: 0, row: 6, col: 1 },
      { id: "characters", page: 0, row: 6, col: 2 },
      { id: "bookkeeping", page: 1, row: 5, col: 1 },
      { id: "brain", page: 1, row: 5, col: 2 },
      { id: "mcp", page: 1, row: 5, col: 3 },
      { id: "diagnostics", page: 1, row: 5, col: 4 },
      { id: "appearance", page: 1, row: 6, col: 1 },
      { id: "footprints", page: 1, row: 6, col: 2 },
    ],
    dock: ["messages", "life", "settings"],
  },
};

export function createPreset(preset: LayoutPresetId, theme: ThemeId = "mist"): DesktopState {
  const base = PRESETS[preset];
  return { theme, preset, pageCount: 2, widgets: [...base.widgets], icons: [...base.icons], dock: [...base.dock], folders: {} };
}

function importLegacyLayout(defaultTheme: ThemeId, old: any, exact = false): DesktopState {
  const next = createPreset("minimal", defaultTheme);
  if (!old) return next;
  const oldDefault = ["appearance", "characters", "activity", "settings", "memory", "mcp", "favorites", "brain", "diagnostics"];
  const expected = oldDefault.map((id, index) => `${id}:1:${3 + Math.floor(index / 4)}:${1 + index % 4}`).sort().join("|");
  const key = (row: { id: string; page: number; row: number; col: number }) =>
     `${row.id}:${row.page}:${row.row}:${row.col}`;
  if (
    Array.isArray(old.iconLayout) && Array.isArray(old.dockLayout) && Array.isArray(old.widgets) &&
    (
      exact || old.iconLayout.map(key).sort().join("|") !== expected ||
      old.dockLayout.join("|") !== "messages|bookkeeping|life|profile" ||
      old.widgets.length !== 1 || old.widgets[0]?.id !== "here-there-default" ||
      key(old.widgets[0]) !== "here-there-default:1:1:1" ||
      old.widgets[0].size !== "4x2" || old.pageCount !== 2
    )
  ) {
    next.icons = old.iconLayout
      .filter((i: GridItemPosition) => Object.hasOwn(APP_REGISTRY, i.id))
      .map((i: GridItemPosition) => ({ ...i, page: i.page - 1 }));
    next.dock = old.dockLayout.filter((id: BuiltinAppId) => Object.hasOwn(APP_REGISTRY, id)).slice(0, DOCK_MAX);
    next.widgets = old.widgets
      .filter((w: { type: string }) => w.type === "here-there" || w.type === "clock")
      .map(({ id, type, size, page, row, col }: WidgetInstance & { type: string }) => ({
        id, kind: type === "here-there" ? "couple-days" : "clock-minimal", size, page: page - 1, row, col,
      }));
    next.pageCount = Math.max(1, Math.min(8, Number(old.pageCount) || 2));
  }
  if (typeof old.profile?.wallpaper?.blur === "number") next.wallpaperBlur = Math.max(0, Math.min(24, old.profile.wallpaper.blur));
  if (typeof old.profile?.wallpaper?.opacity === "number") next.wallpaperScrim = Math.max(0, Math.min(85, Math.round(100 * (1 - old.profile.wallpaper.opacity))));
  if (old.profile?.wallpaper?.fit === "contain") next.wallpaperFit = "contain";
  if (old.profile) next.legacyDecoration = legacyDecoration(old.profile);
  return next;
}

const slots: Slot[] = ["wallpaper", "polaroid", ...Object.keys(APP_REGISTRY).map(id => "icon:" + id as Slot)];
export type ThemeSnapshot = { layout: DesktopState; photos: Record<Slot, string | null> };
export type NamedPreset = { id: string; name: string; snapshot: ThemeSnapshot };
const maxPackage = 20_000_000;
const record = (value: unknown): Record<string, unknown> =>
  value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
const knownApp = (id: unknown): id is BuiltinAppId => typeof id === "string" && Object.hasOwn(APP_REGISTRY, id);
const validTheme = (theme: unknown): theme is ThemeId => ["mist", "parchment", "rose", "midnight"].includes(theme as string);
// Existing v2 exports may contain custom colors. Never apply arbitrary CSS from an import.
function legacyDecoration(raw: unknown) {
  const p = record(raw), colors = record(p.colors), dock = record(p.dock), text = record(p.text), css = record(p.cssOverrides), wallpaper = record(p.wallpaper);
  const color = (value: unknown) => typeof value === "string" && /^#[0-9a-f]{6}$/i.test(value) ? value : undefined;
  const num = (value: unknown, min: number, max: number) => typeof value === "number" && value >= min && value <= max ? value : undefined;
  return {
    colors: Object.fromEntries(["background", "surface", "text", "accent"].map(key => [key, color(colors[key])])),
    dock: { background: color(dock.background), radius: num(dock.radius, 0, 40), image: imageSource(dock.image) },
    wallpaper: { opacity: num(wallpaper.opacity, 0, 1) },
    text: { font: ["system", "serif", "monospace"].includes(text.font as string) ? text.font : undefined,
      size: num(text.size, 12, 24), weight: num(text.weight, 400, 700) },
    cssOverrides: Object.fromEntries(["--theme-background", "--theme-surface", "--theme-text", "--theme-accent", "--theme-dock-background", "--theme-font-size", "--theme-icon-radius"].map(key => [
      key, key.endsWith("size") || key.endsWith("radius") ?
        typeof css[key] === "string" && /^\d{1,2}(\.\d+)?px$/.test(css[key] as string) ? css[key] : undefined : color(css[key])
    ])),
  };
}

export function legacyThemeColors(decoration: unknown) {
  const p = record(decoration), colors = record(p.colors), dock = record(p.dock), css = record(p.cssOverrides);
  const style: Record<string, string> = {};
  for (const [value, original, variable] of [
    [css["--theme-background"] ?? colors.background, "#fafafa", "--veil-canvas-bg"],
    [css["--theme-surface"] ?? colors.surface, "#ffffff", "--veil-surface"],
    [css["--theme-text"] ?? colors.text, "#171717", "--veil-ink"],
    [css["--theme-accent"] ?? colors.accent, "#2563eb", "--veil-accent"],
    [css["--theme-dock-background"] ?? dock.background, "#e9e9ec", "--veil-glass-dock"],
  ]) {
    if (typeof value === "string" && /^#[0-9a-f]{6}$/i.test(value) && value.toLowerCase() !== original)
      style[variable as string] = value;
  }
  return style;
}

export function validateLayout(value: unknown): DesktopState {
  const layout = record(value);
  const { theme, preset, pageCount, icons, widgets, dock, folders } = layout;
  if (!validTheme(theme) || (preset !== "minimal" && preset !== "rich") ||
      typeof pageCount !== "number" || !Number.isInteger(pageCount) || pageCount < 1 || pageCount > 32 ||
      !Array.isArray(icons) || !Array.isArray(widgets) || !Array.isArray(dock) || dock.length > DOCK_MAX || !dock.every(knownApp) ||
      new Set(dock).size !== dock.length || !folders || typeof folders !== "object" || Array.isArray(folders))
    throw Error("主题布局格式不正确。");
  const safeFolders: DesktopState["folders"] = {};
  for (const [id, value] of Object.entries(folders)) {
    const folder = record(value);
    if (!isFolderId(id) || folder.id !== id || typeof folder.name !== "string" ||
        !Array.isArray(folder.apps) || folder.apps.length < 2 || !folder.apps.every(knownApp) ||
        new Set(folder.apps).size !== folder.apps.length) throw Error("主题文件夹格式不正确。");
    safeFolders[id] = { id, name: folder.name.slice(0, 60), apps: folder.apps };
  }
  const cells = new Set<string>(), ids = new Set<string>();
  function placement(value: unknown, height: number, width: number) {
    const { id, page, row, col } = record(value);
    if (typeof id !== "string" || !id || id.length > 100 || ids.has(id) ||
        typeof page !== "number" || typeof row !== "number" || typeof col !== "number" ||
        ![page, row, col].every(Number.isInteger) || page < 0 || page >= (pageCount as number) ||
        row < 1 || col < 1 || row + height - 1 > GRID_ROWS || col + width - 1 > GRID_COLS) throw Error("主题位置无效。");
    ids.add(id);
    for (let r = row; r < row + height; r++) for (let c = col; c < col + width; c++) {
      const key = [page, r, c].join(":");
      if (cells.has(key)) throw Error("主题布局存在重叠。");
      cells.add(key);
    }
    return { id, page, row, col };
  }
  const safeWidgets = widgets.map(value => {
    const { size, kind } = record(value), widget = WIDGETS.find(w => w.kind === kind);
    if (!widget || typeof size !== "string" || !Object.hasOwn(WIDGET_SPAN, size)) throw Error("主题小组件无效。");
    const span = size as keyof typeof WIDGET_SPAN;
    return { ...placement(value, ...WIDGET_SPAN[span]), kind: widget.kind, size: span };
  });
  const safeIcons = icons.map(value => {
    const placed = placement(value, 1, 1), { id } = placed;
    if (!knownApp(id) && !(isFolderId(id) && Object.hasOwn(safeFolders, id))) throw Error("主题应用不存在。");
    return { ...placed, id };
  });
  const decoration = layout.legacyDecoration ? legacyDecoration(layout.legacyDecoration) : undefined;
  return {
    theme, preset, pageCount, icons: safeIcons, widgets: safeWidgets, dock, folders: safeFolders,
    wallpaperBlur: typeof layout.wallpaperBlur === "number" ? Math.max(0, Math.min(24, layout.wallpaperBlur)) : 6,
    wallpaperScrim: typeof layout.wallpaperScrim === "number" ? Math.max(0, Math.min(85, layout.wallpaperScrim)) : 38,
    wallpaperFit: layout.wallpaperFit === "contain" ? "contain" : "cover",
    ...(decoration ? { legacyDecoration: decoration } : {}),
  };
}

function validateSnapshot(value: unknown): ThemeSnapshot {
  const { layout: rawLayout, photos: rawPhotos } = record(value);
  const layout = validateLayout(rawLayout);
  const photos = record(rawPhotos), safePhotos = {} as ThemeSnapshot["photos"];
  for (const slot of slots) {
    if (!Object.hasOwn(photos, slot)) throw Error("主题图片项不完整。");
    const source = imageSource(photos[slot]);
    if (photos[slot] && !source) throw Error("主题含有无效图片地址。");
    safePhotos[slot] = source;
  }
  return { layout, photos: safePhotos };
}

// One-time upgrade before the homepage can read or write the v2 stores.
const layoutKey = "veil.phone.desktop.layout.v2";
const migratedKey = "veil.phone.appearance.migrated.v2";
async function legacyPhoto(value: unknown) {
  if (typeof value !== "string" || !/^appearance-asset:[a-f0-9]{64}$/.test(value)) return imageSource(value);
  const blob = (await readAsset(value.slice(17)))?.blob;
  if (!blob) return null;
  const source = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(blob);
  });
  return imageSource(source);
}
async function upgradeDecoration(layout: DesktopState, profile: unknown) {
  const dock = record(layout.legacyDecoration?.dock);
  if (Object.keys(dock).length) dock.image = await legacyPhoto(record(record(profile).dock).image);
}

export async function migratePhoneAppearance(theme: ThemeId) {
  if (localStorage.getItem(migratedKey)) return;
  const parse = (raw: string | null) => { try { return record(JSON.parse(raw ?? "null")); } catch { return {}; } };
  const rawLayout = localStorage.getItem(layoutKey);
  const layout = parse(rawLayout), legacy = parse(localStorage.getItem("companion-phone.appearance.v1"));
  const current = record(legacy.current), profile = record(current.profile);
  const wallpaper = localStorage.getItem("veil.phone.desktop.wallpaper.v1");
  const polaroid = localStorage.getItem("veil.phone.polaroid.photo.v1");
  const values: Record<string, unknown> = {};
  async function missingPhoto(slot: Slot, source: unknown) {
    const id = "phone:" + slot;
    if (source == null || await readAsset(id)) return;
    const photo = await legacyPhoto(source);
    if (photo || source === "") values[id] = photo;
  }
  // The old separate key takes priority; an empty string explicitly cleared wallpaper.
  if ((wallpaper !== null || record(profile.wallpaper).source) && !await readAsset("phone:wallpaper"))
    await missingPhoto("wallpaper", wallpaper === "" ? "" : await legacyPhoto(wallpaper) ?? record(profile.wallpaper).source);
  await missingPhoto("polaroid", polaroid);
  for (const [id, source] of Object.entries(record(rawLayout !== null ? layout.iconImages : profile.icons))) {
    if (knownApp(id)) await missingPhoto(`icon:${id}`, source);
  }
  if (Array.isArray(legacy.presets) && !await readAsset("phone:theme-presets")) {
    const presets: NamedPreset[] = [];
    for (const value of legacy.presets.slice(0, 10)) {
      const p = record(value), old = record(p.snapshot), oldProfile = record(old.profile);
      if (oldProfile.version !== 1 || !Array.isArray(old.iconLayout) || !Array.isArray(old.widgets) || !Array.isArray(old.dockLayout)) continue;
      let oldLayout: DesktopState;
      try { oldLayout = validateLayout(importLegacyLayout(theme, old, true)); } catch { continue; }
      await upgradeDecoration(oldLayout, oldProfile);
      const photos = {} as ThemeSnapshot["photos"];
      let complete = true;
      for (const slot of slots) {
        const source = slot === "wallpaper" ? record(oldProfile.wallpaper).source :
          slot === "polaroid" ? null : record(oldProfile.icons)[slot.slice(5)];
        photos[slot] = await legacyPhoto(source);
        if (source && !photos[slot]) complete = false;
      }
      if (!complete) continue; // Leave damaged original presets intact instead of fabricating missing images.
      presets.push({ id: typeof p.id === "string" ? p.id : crypto.randomUUID(), name: String(p.name || "旧主题").slice(0, 60),
        snapshot: { layout: oldLayout, photos } });
    }
    if (presets.length || legacy.presets.length === 0) values["phone:theme-presets"] = presets;
  }
  let nextLayout: DesktopState | undefined;
  if (rawLayout === null && legacy.current) {
    try { nextLayout = validateLayout(importLegacyLayout(theme, current)); } catch { /* Invalid layouts remain in the original storage. */ }
    if (nextLayout) await upgradeDecoration(nextLayout, profile);
  }
  const dockSource = record(record(layout.legacyDecoration).dock).image;
  const dockPhoto = typeof dockSource === "string" && dockSource.startsWith("appearance-asset:") ? await legacyPhoto(dockSource) : null;
  if (Object.keys(values).length) await writeAssets(values, true);
  const latestRaw = localStorage.getItem(layoutKey);
  if (nextLayout && latestRaw === null) localStorage.setItem(layoutKey, JSON.stringify(nextLayout));
  else if (dockPhoto && latestRaw !== null) {
    const latest = parse(latestRaw), dock = record(record(latest.legacyDecoration).dock);
    if (dock.image === dockSource) {
      dock.image = dockPhoto; // Only convert the same reference; preserve any concurrent edits.
      localStorage.setItem(layoutKey, JSON.stringify(latest));
    }
  }
  localStorage.setItem(migratedKey, "1");
}

export async function captureTheme(layout: DesktopState): Promise<ThemeSnapshot> {
  const photos = Object.fromEntries(await Promise.all(slots.map(async slot => [slot, await readPhoto(slot)])));
  return validateSnapshot({ layout, photos });
}

export async function loadNamedPresets(): Promise<NamedPreset[]> {
  return (await readPresetList<NamedPreset[]>()) ?? [];
}
export { savePresetList };

export async function importThemeFile(file: File) {
  if (file.size > maxPackage) throw Error("主题文件超过 20 MB。");
  const raw = record(JSON.parse(await file.text()));
  if (raw.schema !== "companion-phone.theme") throw Error("不是 VEIL 主题文件。");
  if (raw.version === 2) return validateSnapshot(raw.snapshot);
  throw Error("主题文件版本不受支持。");
}
export function exportThemeFile(snapshot: ThemeSnapshot) {
  const json = JSON.stringify({ schema: "companion-phone.theme", version: 2, snapshot }, null, 2);
  const file = new Blob([json], { type: "application/json" });
  if (file.size > maxPackage) throw Error("主题文件超过 20 MB，无法导出。");
  const url = URL.createObjectURL(file);
  const anchor = Object.assign(document.createElement("a"), { href: url, download: "companion-phone-theme.json" });
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
}
