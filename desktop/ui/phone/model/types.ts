export type ThemeId = "mist" | "parchment" | "rose" | "midnight";

export type LayoutPresetId = "minimal" | "rich";

export type BuiltinAppId =
  | "messages"
  | "life"
  | "activity"
  | "memory"
  | "brain"
  | "bookkeeping"
  | "profile"
  | "characters"
  | "mcp"
  | "diagnostics"
  | "favorites"
  | "settings"
  | "appearance";

export type FolderId = `folder:${string}`;
export type TileId = BuiltinAppId | FolderId;

export interface GridItemPosition {
  id: TileId;
  page: number; // 0-based
  row: number; // 1..6
  col: number; // 1..4
}

export type WidgetKind =
  | "clock-minimal"
  | "polaroid"
  | "couple-days"
  | "message-strip"
  | "cassette"
  | "receipt"
  | "todo"
  | "vinyl"
  | "quote";

export type WidgetSize = "2x2" | "2x3" | "3x2" | "4x2";

export interface WidgetInstance {
  id: string;
  kind: WidgetKind;
  size: WidgetSize;
  page: number; // 0-based
  row: number; // 1..6
  col: number; // 1..4
}

export interface DesktopFolder {
  id: FolderId;
  name: string;
  apps: BuiltinAppId[];
}

export interface DesktopState {
  theme: ThemeId;
  preset: LayoutPresetId;
  pageCount: number;
  icons: GridItemPosition[];
  widgets: WidgetInstance[];
  dock: BuiltinAppId[];
  folders: Record<FolderId, DesktopFolder>;
}

export const GRID_COLS = 4;
export const GRID_ROWS = 6;
export const DOCK_MAX = 4;

export const WIDGET_SPAN: Record<WidgetSize, [rows: number, cols: number]> = {
  "2x2": [2, 2],
  "2x3": [3, 2],
  "3x2": [2, 3],
  "4x2": [2, 4],
};
