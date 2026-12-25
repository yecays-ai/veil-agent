import {
  Activity,
  BookOpen,
  Brain,
  Cpu,
  Heart,
  MessageCircle,
  Palette,
  Plug,
  Settings,
  Sparkles,
  Terminal,
  User,
  Wallet,
} from "lucide-react";
import type { BuiltinAppId } from "../model/types";

export function AppIconGraphic({ id, size = 24 }: { id: BuiltinAppId; size?: number }) {
  const strokeWidth = 1.75;
  switch (id) {
    case "messages":
      return <MessageCircle size={size} strokeWidth={strokeWidth} />;
    case "life":
      return <BookOpen size={size} strokeWidth={strokeWidth} />;
    case "activity":
      return <Activity size={size} strokeWidth={strokeWidth} />;
    case "memory":
      return <Brain size={size} strokeWidth={strokeWidth} />;
    case "brain":
      return <Cpu size={size} strokeWidth={strokeWidth} />;
    case "bookkeeping":
      return <Wallet size={size} strokeWidth={strokeWidth} />;
    case "profile":
      return <User size={size} strokeWidth={strokeWidth} />;
    case "characters":
      return <Sparkles size={size} strokeWidth={strokeWidth} />;
    case "favorites":
      return <Heart size={size} strokeWidth={strokeWidth} />;
    case "mcp":
      return <Plug size={size} strokeWidth={strokeWidth} />;
    case "diagnostics":
      return <Terminal size={size} strokeWidth={strokeWidth} />;
    case "settings":
      return <Settings size={size} strokeWidth={strokeWidth} />;
    case "appearance":
      return <Palette size={size} strokeWidth={strokeWidth} />;
  }
}
