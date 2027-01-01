import {
  DOCK_MAX,
  PAGE_MAX,
  GRID_COLS,
  GRID_ROWS,
  WIDGET_SPAN,
  rectanglesOverlap,
  type GridRect,
  type BuiltinAppId,
  type DesktopState,
  type FolderId,
  type ThemeId,
  type TileId,
  type GridItemPosition,
  type WidgetInstance,
  type DesktopAddition,
} from "./types";
import { isFolderId } from "./apps";
import { createPreset, validateLayout } from "./presets";

const STORAGE_KEY = "veil.phone.desktop.layout.v2";

export function loadDesktopState(defaultTheme: ThemeId = "mist"): DesktopState {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    return raw ? validateLayout({ ...JSON.parse(raw), theme: defaultTheme }) : createPreset("minimal", defaultTheme);
  } catch {
    return createPreset("minimal", defaultTheme);
  }
}

export function saveDesktopState(state: DesktopState): void {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
}

type Tile = GridItemPosition | WidgetInstance;

function overlappingTile(state: DesktopState, rect: GridRect, exclude?: Tile) {
  return [...state.widgets, ...state.icons].find(tile => {
    const [height, width] = "kind" in tile ? WIDGET_SPAN[tile.size] : [1, 1];
    return tile !== exclude && rectanglesOverlap(rect, { ...tile, height, width });
  });
}

// Search each page's grid once. When none fits, the first cell on a fresh page always does.
function firstSpace(state: DesktopState, firstPage: number, height = 1, width = 1) {
  const pages = Array.from({ length: state.pageCount }, (_, page) => page);
  const candidates = pages.slice(firstPage);
  if (state.pageCount >= PAGE_MAX) candidates.push(...pages.slice(0, firstPage));
  for (const page of candidates) {
    for (let row = 1; row <= GRID_ROWS - height + 1; row++) {
      for (let col = 1; col <= GRID_COLS - width + 1; col++) {
        if (!overlappingTile(state, {page, row, col, height, width})) return { page, row, col };
      }
    }
  }
  return state.pageCount < PAGE_MAX ? { page: state.pageCount, row: 1, col: 1 } : null;
}

export function addToDesktop(state: DesktopState, item: DesktopAddition, currentPage: number) {
  const cell = typeof item === "string"
    ? firstSpace(state, currentPage)
    : firstSpace(state, currentPage, ...WIDGET_SPAN[item.size]);
  if (!cell) return null;
  const next = { ...state, pageCount: Math.max(state.pageCount, cell.page + 1) };
  if (typeof item === "string") {
    next.icons = [...state.icons, { id: item, ...cell }];
  } else {
    const { kind, size } = item;
    const id = `w-${kind}-${Date.now().toString(36)}`;
    next.widgets = [...state.widgets, { id, kind, size, ...cell }];
  }
  return { state: next, addedPage: cell.page };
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
  const sourceIcon = state.icons.find((i) => i.id === sourceId);
  const occupant = overlappingTile(state, {page: targetPage, row: clampedRow, col: clampedCol, height: 1, width: 1}, fromDock ? undefined : sourceIcon);
  if (occupant && "kind" in occupant) return state;

  let nextIcons = state.icons.filter((i) => i.id !== sourceId);
  let nextDock = state.dock;

  if (fromDock && !occupant) nextDock = state.dock.filter((id) => id !== sourceId);
  if (occupant) {
    const otherId = occupant.id;
    if (fromDock) {
      if (isFolderId(otherId)) return state;
      nextDock = state.dock.map(id => id === sourceId ? otherId : id);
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
  if (!state.icons.some((i) => i.id === targetId)) return state;

  const nextIcons = state.icons.filter((i) => i.id !== sourceId);
  const nextDock = fromDock ? state.dock.filter((id) => id !== sourceId) : state.dock;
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
  let nextIcons = state.icons;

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

  const next = { ...state, icons: nextIcons, folders: nextFolders };
  return addToDesktop(next, appId, activePage)?.state ?? state;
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

  if (overlappingTile(state, {page: targetPage, row: clampedRow, col: clampedCol, height: rSpan, width: cSpan}, widget)) {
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
