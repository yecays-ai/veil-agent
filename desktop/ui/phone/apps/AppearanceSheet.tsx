import { ChevronLeft } from "lucide-react";
import type { LayoutPresetId, ThemeId } from "../model/types";
import { phoneUrl } from "../lib/phone-url";

interface AppearanceSheetProps {
  theme: ThemeId;
  preset: LayoutPresetId;
  onClose: () => void;
  onSelectTheme: (theme: ThemeId) => void;
  onSelectPreset: (preset: LayoutPresetId) => void;
  onOpenWidgetPicker: () => void;
}

const THEMES: readonly { id: ThemeId; label: string }[] = [
  { id: "mist", label: "晨雾灰白" },
  { id: "parchment", label: "暖羊皮纸" },
  { id: "rose", label: "暮玫瑰" },
  { id: "midnight", label: "午夜浓缩" },
];

export function AppearanceSheet({
  theme,
  preset,
  onClose,
  onSelectTheme,
  onSelectPreset,
  onOpenWidgetPicker,
}: AppearanceSheetProps) {
  return (
    <div className="app-host">
      <header className="app-host-header">
        <button type="button" className="app-back-btn" onClick={onClose}>
          <ChevronLeft size={20} />
          <span>桌面</span>
        </button>
        <span style={{ fontSize: 15, fontWeight: 600 }}>外观与桌面</span>
        <span style={{ width: 52 }} />
      </header>

      <div className="imsg-scroll" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <div className="widget-surface" style={{ borderRadius: 22, padding: 16 }}>
          <div className="preview-section-label">桌面风格预设（随时可自由拖改）</div>
          <div className="preview-pill-row">
            <button
              type="button"
              className={`preview-pill ${preset === "minimal" ? "active" : ""}`}
              onClick={() => onSelectPreset("minimal")}
            >
              极简留白
            </button>
            <button
              type="button"
              className={`preview-pill ${preset === "rich" ? "active" : ""}`}
              onClick={() => onSelectPreset("rich")}
            >
              精致小组件
            </button>
          </div>
        </div>

        <div className="widget-surface" style={{ borderRadius: 22, padding: 16 }}>
          <div className="preview-section-label">主题色（与聊天页双向同步）</div>
          <div className="preview-pill-row">
            {THEMES.map((t) => (
              <button
                key={t.id}
                type="button"
                className={`preview-pill ${theme === t.id ? "active" : ""}`}
                onClick={() => onSelectTheme(t.id)}
              >
                {t.label}
              </button>
            ))}
          </div>
        </div>

        <button
          type="button"
          className="preview-pill active"
          style={{ width: "100%", padding: "13px 16px", borderRadius: 18 }}
          onClick={() => {
            onClose();
            onOpenWidgetPicker();
          }}
        >
          返回桌面并管理小组件
        </button>

        <button
          type="button"
          className="preview-pill"
          style={{ width: "100%", padding: "12px 16px", borderRadius: 18 }}
          onClick={() => location.assign(phoneUrl("more"))}
        >
          前往 VEIL 统一配置（推送 / 壁纸 / 模型）
        </button>
      </div>
    </div>
  );
}
