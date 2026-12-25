import {
  DOCK_MAX,
  GRID_COLS,
  GRID_ROWS,
  WIDGET_SPAN,
  type BuiltinAppId,
  type DesktopState,
  type FolderId,
  type ThemeId,
  type TileId,
  type WidgetKind,
  type WidgetSize,
} from "./types";
import { APP_REGISTRY, isFolderId } from "./apps";
import { createPreset, importLegacyLayout } from "./presets";

const STORAGE_KEY = "veil.phone.desktop.layout.v2";

function isKnownTile(id: string, folders: Record<string, unknown>): boolean {
  return id in APP_REGISTRY || (isFolderId(id) && id in folders);
}

export function loadDesktopState(defaultTheme: ThemeId = "mist"): DesktopState {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return importLegacyLayout(defaultTheme);
    const parsed = JSON.parse(raw) as DesktopState;
    if (!parsed || !Array.isArray(parsed.icons) || !Array.isArray(parsed.dock)) {
      return createPreset("minimal", defaultTheme);
    }
    const folders = parsed.folders && typeof parsed.folders === "object" ? parsed.folders : {};
    return {
      ...parsed,
      theme: defaultTheme,
      icons: parsed.icons.filter((i) => isKnownTile(i.id, folders)),
      dock: parsed.dock.filter((id) => id in APP_REGISTRY).slice(0, DOCK_MAX),
      folders,
      wallpaperBlur: typeof parsed.wallpaperBlur === "number" ? parsed.wallpaperBlur : 6,
      wallpaperScrim: typeof parsed.wallpaperScrim === "number" ? parsed.wallpaperScrim : 38,
    };
  } catch {
    return createPreset("minimal", defaultTheme);
  }
}

export function saveDesktopState(state: DesktopState): void {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
}

function buildOccupancy(
  state: DesktopState,
  page: number,
  exclude?: { type: "icon"; id: TileId } | { type: "widget"; id: string },
): (string | null)[][] {
  const grid: (string | null)[][] = Array.from({ length: GRID_ROWS }, () =>
    Array.from({ length: GRID_COLS }, () => null),
  );

  for (const w of state.widgets) {
    if (w.page !== page) continue;
    if (exclude?.type === "widget" && exclude.id === w.id) continue;
    const [rSpan, cSpan] = WIDGET_SPAN[w.size];
    for (let dr = 0; dr < rSpan; dr++) {
      for (let dc = 0; dc < cSpan; dc++) {
        const r = w.row - 1 + dr;
        const c = w.col - 1 + dc;
        if (r >= 0 && r < GRID_ROWS && c >= 0 && c < GRID_COLS) {
          grid[r][c] = `w:${w.id}`;
        }
      }
    }
  }

  for (const icon of state.icons) {
    if (icon.page !== page) continue;
    if (exclude?.type === "icon" && exclude.id === icon.id) continue;
    const r = icon.row - 1;
    const c = icon.col - 1;
    if (r >= 0 && r < GRID_ROWS && c >= 0 && c < GRID_COLS) {
      grid[r][c] = `i:${icon.id}`;
    }
  }

  return grid;
}

type Occupancy = ReturnType<typeof buildOccupancy>;

function fits(grid: Occupancy, row: number, col: number, height: number, width: number) {
  for (let y = row - 1; y < row - 1 + height; y++) {
    for (let x = col - 1; x < col - 1 + width; x++) {
      if (grid[y][x]) return false;
    }
  }
  return true;
}

// Search each page's grid once. When none fits, the first cell on a fresh page always does.
function firstSpace(state: DesktopState, firstPage: number, endPage: number, height = 1, width = 1) {
  for (let page = firstPage; page < endPage; page++) {
    const grid = buildOccupancy(state, page);
    for (let row = 1; row <= GRID_ROWS - height + 1; row++) {
      for (let col = 1; col <= GRID_COLS - width + 1; col++) {
        if (fits(grid, row, col, height, width)) return { page, row, col };
      }
    }
  }
  return { page: state.pageCount, row: 1, col: 1 };
}

export function restoreShortcut(state: DesktopState, id: BuiltinAppId, currentPage: number) {
  const cell = firstSpace(state, currentPage, state.pageCount);
  return {
    state: moveIconToCell(state, id, false, cell.page, cell.row, cell.col),
    addedPage: cell.page,
  };
}

export function moveIconToCell(
  state: DesktopState,
  sourceId: TileId,
  fromDock: boolean,
  targetPage: number,
  targetRow: number,
  targetCol: number,
): DesktopState {
  const clampedRow = Math.max(1, Math.min(GRID_ROWS, targetRow));
  const clampedCol = Math.max(1, Math.min(GRID_COLS, targetCol));
  const grid = buildOccupancy(state, targetPage, fromDock ? undefined : { type: "icon", id: sourceId });
  const occupant = grid[clampedRow - 1][clampedCol - 1];

  if (occupant?.startsWith("w:")) return state;

  const sourceIcon = state.icons.find((i) => i.id === sourceId);
  let nextIcons = state.icons.filter((i) => i.id !== sourceId);
  let nextDock = fromDock ? state.dock.filter((id) => id !== sourceId) : [...state.dock];

  if (occupant?.startsWith("i:")) {
    const otherId = occupant.slice(2) as TileId;
    if (fromDock) {
      if (isFolderId(otherId)) return state;
      const idx = state.dock.indexOf(sourceId as BuiltinAppId);
      nextDock = [...state.dock];
      if (idx >= 0) nextDock[idx] = otherId;
      nextIcons = nextIcons.filter((i) => i.id !== otherId);
    } else if (sourceIcon) {
      nextIcons = nextIcons.map((i) =>
        i.id === otherId
          ? { ...i, page: sourceIcon.page, row: sourceIcon.row, col: sourceIcon.col }
          : i,
      );
    }
  }

  nextIcons.push({ id: sourceId, page: targetPage, row: clampedRow, col: clampedCol });
  return {
    ...state,
    pageCount: Math.max(state.pageCount, targetPage + 1),
    icons: nextIcons,
    dock: nextDock,
  };
}

export function mergeIconsIntoFolder(
  state: DesktopState,
  sourceId: BuiltinAppId,
  fromDock: boolean,
  targetId: TileId,
): DesktopState {
  if (sourceId === targetId) return state;
  const targetIcon = state.icons.find((i) => i.id === targetId);
  if (!targetIcon) return state;

  const nextIcons = state.icons.filter((i) => i.id !== sourceId);
  const nextDock = fromDock ? state.dock.filter((id) => id !== sourceId) : [...state.dock];
  const nextFolders = { ...state.folders };

  if (isFolderId(targetId)) {
    const folder = nextFolders[targetId];
    if (!folder || folder.apps.includes(sourceId)) return state;
    nextFolders[targetId] = { ...folder, apps: [...folder.apps, sourceId] };
    return { ...state, icons: nextIcons, dock: nextDock, folders: nextFolders };
  }

  const newFolderId: FolderId = `folder:${Date.now().toString(36)}`;
  nextFolders[newFolderId] = {
    id: newFolderId,
    name: "新文件夹",
    apps: [targetId, sourceId],
  };

  const replacedIcons = nextIcons.map((i) =>
    i.id === targetId ? { ...i, id: newFolderId } : i,
  );

  return {
    ...state,
    icons: replacedIcons,
    dock: nextDock,
    folders: nextFolders,
  };
}

export function moveIconToDock(
  state: DesktopState,
  sourceId: TileId,
  insertIndex: number,
): DesktopState {
  if (isFolderId(sourceId)) return state;
  const inDock = state.dock.includes(sourceId);
  if (!inDock && state.dock.length >= DOCK_MAX) return state;

  const nextDock = state.dock.filter((id) => id !== sourceId);
  const clamped = Math.max(0, Math.min(nextDock.length, insertIndex));
  nextDock.splice(clamped, 0, sourceId);

  return {
    ...state,
    icons: state.icons.filter((i) => i.id !== sourceId),
    dock: nextDock,
  };
}

export function removeAppFromFolder(
  state: DesktopState,
  folderId: FolderId,
  appId: BuiltinAppId,
  activePage: number,
): DesktopState {
  const folder = state.folders[folderId];
  if (!folder) return state;
  const remaining = folder.apps.filter((a) => a !== appId);
  const nextFolders = { ...state.folders };
  let nextIcons = [...state.icons];

  if (remaining.length <= 1) {
    delete nextFolders[folderId];
    if (remaining.length === 1) {
      nextIcons = nextIcons.map((i) => (i.id === folderId ? { ...i, id: remaining[0] } : i));
    } else {
      nextIcons = nextIcons.filter((i) => i.id !== folderId);
    }
  } else {
    nextFolders[folderId] = { ...folder, apps: remaining };
  }

  const cell = firstSpace({ ...state, icons: nextIcons }, activePage, activePage + 1);
  nextIcons.push({ id: appId, ...cell });

  return {
    ...state,
    pageCount: Math.max(state.pageCount, cell.page + 1),
    icons: nextIcons,
    folders: nextFolders,
  };
}

export function moveWidgetToCell(
  state: DesktopState,
  widgetId: string,
  targetPage: number,
  targetRow: number,
  targetCol: number,
): DesktopState {
  const widget = state.widgets.find((w) => w.id === widgetId);
  if (!widget) return state;
  const [rSpan, cSpan] = WIDGET_SPAN[widget.size];
  const clampedRow = Math.max(1, Math.min(GRID_ROWS - rSpan + 1, targetRow));
  const clampedCol = Math.max(1, Math.min(GRID_COLS - cSpan + 1, targetCol));

  const grid = buildOccupancy(state, targetPage, { type: "widget", id: widgetId });
  if (!fits(grid, clampedRow, clampedCol, rSpan, cSpan)) {
    return state;
  }

  return {
    ...state,
    pageCount: Math.max(state.pageCount, targetPage + 1),
    widgets: state.widgets.map((w) =>
      w.id === widgetId ? { ...w, page: targetPage, row: clampedRow, col: clampedCol } : w,
    ),
  };
}

export function addWidgetToDesktop(
  state: DesktopState,
  kind: WidgetKind,
  size: WidgetSize,
  preferredPage: number,
): { state: DesktopState; addedPage: number } {
  const [rSpan, cSpan] = WIDGET_SPAN[size];
  const cell = firstSpace(state, preferredPage, state.pageCount, rSpan, cSpan);
  const widget = { id: `w-${kind}-${Date.now().toString(36)}`, kind, size, ...cell };
  return {
    state: {
      ...state,
      pageCount: Math.max(state.pageCount, cell.page + 1),
      widgets: [...state.widgets, widget],
    },
    addedPage: cell.page,
  };
}
