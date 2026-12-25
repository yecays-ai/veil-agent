export const APP_REGISTRY = [
  {"id": "messages", "label": "聊天", "href": "chat", "glyph": "M"},
  {"id": "bookkeeping", "label": "账本", "href": "bookkeeping", "glyph": "账"},
  {"id": "life", "label": "生活记录", "href": "life", "glyph": "☀"},
  {"id": "appearance", "label": "外观", "href": "appearance", "glyph": "A"},
  {"id": "profile", "label": "我的主页", "href": "me", "glyph": "U"},
  {"id": "characters", "label": "角色档案", "href": "peter", "glyph": "✦"},
  {"id": "activity", "label": "自主活动", "href": "activity", "glyph": "◷"},
  {"id": "settings", "label": "设置", "href": "more", "glyph": "S"},
  {"id": "memory", "label": "记忆", "href": "memory", "glyph": "✧"},
  {"id": "mcp", "label": "工具", "href": "mcp", "glyph": "⌘"},
  {"id":"favorites","label":"收藏","href":"favorites","glyph":"♡"},
  {"id": "brain", "label": "记忆引擎", "href": "brain-home", "glyph": "◇"},
  {"id": "diagnostics", "label": "诊断", "href": "diagnostics", "glyph": "＋"},
] as const;


export type AppId = (typeof APP_REGISTRY)[number]["id"];
export const APP_IDS: AppId[] = APP_REGISTRY.map((app) => app.id);
export function isAppId(value: unknown): value is AppId {
  return APP_IDS.includes(value as AppId);
}
