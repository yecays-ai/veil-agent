import type { ActivityStats } from "../../src/liveChat";
import type { ThemeId } from "../../src/types/veil";
export type { ThemeId } from "../../src/types/veil";

export type LayoutPresetId = "minimal" | "rich";

export type BuiltinAppId = keyof typeof import("./apps").APP_REGISTRY;
export type DesktopAddition = BuiltinAppId | Pick<WidgetInstance, "kind" | "size">;
export type FolderId = `folder:${string}`;
export type TileId = BuiltinAppId | FolderId;

export interface GridItemPosition {
  id: TileId;
  page: number; // 0-based
  row: number; // 1..6
  col: number; // 1..4
}

export type WidgetSize = "2x2" | "2x3" | "3x2" | "4x2";

export const WIDGETS = [
  { kind: "clock-minimal", size: "2x3", title: "衬线大时钟" },
  { kind: "polaroid", size: "3x2", title: "胶带拍立得" },
  { kind: "couple-days", size: "2x2", title: "双人陪伴天数", opens: "life" },
  { kind: "message-strip", size: "4x2", title: "实时消息条", opens: "messages" },
  { kind: "cassette", size: "4x2", title: "立体磁带机" },
  { kind: "receipt", size: "2x2", title: "手撕账单小票", opens: "bookkeeping" },
  { kind: "duo-stats", size: "4x2", title: "双人今日统计" },
  { kind: "todo", size: "2x2", title: "今日待办" },
  { kind: "vinyl", size: "2x2", title: "旋转黑胶唱片" },
  { kind: "quote", size: "2x2", title: "暗夜摘抄卡" },
] as const satisfies readonly {
  kind: string;
  size: WidgetSize;
  title: string;
  opens?: BuiltinAppId;
}[];

export type WidgetKind = (typeof WIDGETS)[number]["kind"];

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
  wallpaperFit?: "cover" | "contain";
  legacyDecoration?: Record<string, unknown>;
  wallpaperBlur?: number; // 0..24 px
  wallpaperScrim?: number; // 0..85 %
}

export interface LivePhoneSummary {
  characterName: string;
  userName: string;
  daysTogether: number | null;
  sinceDate: string;
  balanceYuan: number | null;
  lastMessageText: string;
  quotes: string[];
  lifeRevision: number;
  footprintRevision?: string;
  activityStats?: ActivityStats;
  lastMessageTime: string;
  lastMessageAuthor: string;
  wallpaperUrl: string | null;
  connected: boolean;
}

export const GRID_COLS = 4;
export const GRID_ROWS = 6;
export const DOCK_MAX = 4;
export const PAGE_MAX = 5;

export const WIDGET_SPAN: Record<WidgetSize, [rows: number, cols: number]> = {
  "2x2": [2, 2],
  "2x3": [3, 2],
  "3x2": [2, 3],
  "4x2": [2, 4],
};

export type GridRect = Pick<GridItemPosition, "page" | "row" | "col"> & { height: number; width: number };

export function rectanglesOverlap(a: GridRect, b: GridRect) {
  return a.page === b.page && a.row < b.row + b.height && b.row < a.row + a.height
    && a.col < b.col + b.width && b.col < a.col + a.width;
}
