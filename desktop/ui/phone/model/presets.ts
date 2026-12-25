import type { DesktopState, LayoutPresetId, ThemeId } from "./types";

/**
 * 预设 1：极简留白风（衬线大时钟 + 右侧 2x3 图标 + 微倾拍立得 + 4 图标 Dock）
 */
export function createMinimalPreset(theme: ThemeId = "mist"): DesktopState {
  return {
    theme,
    preset: "minimal",
    pageCount: 2,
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
    ],
    dock: ["messages", "life", "memory", "settings"],
    folders: {},
  };
}

/**
 * 预设 2：精致小组件风（双人陪伴 + 拍立得 + 实时消息条 / 磁带 + 锯齿小票 + 暗夜摘抄）
 */
export function createRichPreset(theme: ThemeId = "mist"): DesktopState {
  return {
    theme,
    preset: "rich",
    pageCount: 2,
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
    ],
    dock: ["messages", "life", "settings"],
    folders: {},
  };
}

export function createPreset(preset: LayoutPresetId, theme: ThemeId): DesktopState {
  return preset === "minimal" ? createMinimalPreset(theme) : createRichPreset(theme);
}
