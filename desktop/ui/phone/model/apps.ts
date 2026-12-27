import {
  Activity, Footprints, BookOpen, Brain, Cpu, Heart, MessageCircle, Palette, Plug, Settings, Sparkles, Terminal, User, Wallet,
  type LucideIcon,
} from "lucide-react";
import type { BuiltinAppId } from "./types";

interface AppDefinition {
  icon: LucideIcon;
  name: string;
  /** 对应的 VEIL 真实路由 view 参数（与 desktop/ui/src/App.tsx mapView 对齐） */
  view: string;
  tone?: "alt";
}

export const APP_REGISTRY: Record<BuiltinAppId, AppDefinition> = {
  messages: { icon: MessageCircle, name: "信息", view: "chat" },
  life: { icon: BookOpen, name: "生活记录", view: "life", tone: "alt" },
  footprints: { icon: Footprints, name: "Footprints", view: "footprints", tone: "alt" },
  activity: { icon: Activity, name: "自主活动", view: "activity" },
  profile: { icon: User, name: "我的主页", view: "me", tone: "alt" },
  characters: { icon: Sparkles, name: "角色档案", view: "peter" },
  memory: { icon: Brain, name: "记忆库", view: "memory" },
  brain: { icon: Cpu, name: "记忆引擎", view: "brain-home", tone: "alt" },
  bookkeeping: { icon: Wallet, name: "账本预算", view: "bookkeeping" },
  favorites: { icon: Heart, name: "收藏", view: "favorites", tone: "alt" },
  mcp: { icon: Plug, name: "工具 MCP", view: "mcp", tone: "alt" },
  diagnostics: { icon: Terminal, name: "系统诊断", view: "diagnostics" },
  settings: { icon: Settings, name: "统一配置", view: "more", tone: "alt" },
  appearance: { icon: Palette, name: "外观", view: "appearance" },
};

export function isFolderId(id: string): id is `folder:${string}` {
  return id.startsWith("folder:");
}
