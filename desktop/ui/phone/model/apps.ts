import type { BuiltinAppId } from "./types";

export interface AppDefinition {
  id: BuiltinAppId;
  name: string;
  /** 对应的 VEIL 真实路由 view 参数（与 desktop/ui/src/App.tsx mapView 对齐） */
  view: string;
  tone?: "light" | "alt";
}

export const APP_REGISTRY: Record<BuiltinAppId, AppDefinition> = {
  messages: { id: "messages", name: "信息", view: "chat", tone: "light" },
  life: { id: "life", name: "生活记录", view: "life", tone: "alt" },
  activity: { id: "activity", name: "自主活动", view: "activity", tone: "light" },
  profile: { id: "profile", name: "我的主页", view: "me", tone: "alt" },
  characters: { id: "characters", name: "角色档案", view: "peter", tone: "light" },
  memory: { id: "memory", name: "记忆库", view: "memory", tone: "light" },
  brain: { id: "brain", name: "记忆引擎", view: "brain-home", tone: "alt" },
  bookkeeping: { id: "bookkeeping", name: "账本预算", view: "bookkeeping", tone: "light" },
  favorites: { id: "favorites", name: "收藏", view: "favorites", tone: "alt" },
  mcp: { id: "mcp", name: "工具 MCP", view: "mcp", tone: "alt" },
  diagnostics: { id: "diagnostics", name: "系统诊断", view: "diagnostics", tone: "light" },
  settings: { id: "settings", name: "统一配置", view: "more", tone: "alt" },
  appearance: { id: "appearance", name: "外观", view: "appearance", tone: "light" },
};

export function isFolderId(id: string): id is `folder:${string}` {
  return id.startsWith("folder:");
}
