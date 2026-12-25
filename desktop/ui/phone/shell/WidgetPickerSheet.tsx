import { Plus, Sparkles, X } from "lucide-react";
import type { LayoutPresetId, ThemeId, WidgetKind, WidgetSize } from "../model/types";

interface WidgetPickerSheetProps {
  theme: ThemeId;
  preset: LayoutPresetId;
  onClose: () => void;
  onAddWidget: (kind: WidgetKind, size: WidgetSize) => void;
  onSelectPreset: (preset: LayoutPresetId) => void;
  onSelectTheme: (theme: ThemeId) => void;
}

const CATALOG: readonly {
  kind: WidgetKind;
  size: WidgetSize;
  title: string;
  desc: string;
}[] = [
  { kind: "clock-minimal", size: "2x3", title: "衬线大时钟", desc: "极简竖排时钟（2×3）" },
  { kind: "polaroid", size: "3x2", title: "胶带拍立得", desc: "和纸胶带胶片卡（3×2）" },
  { kind: "couple-days", size: "2x2", title: "双人陪伴天数", desc: "同步真实相伴天数（2×2）" },
  { kind: "message-strip", size: "4x2", title: "实时消息条", desc: "同步最近一句聊天（4×2）" },
  { kind: "cassette", size: "4x2", title: "立体磁带机", desc: "旋转卷轴 + 波形（4×2）" },
  { kind: "receipt", size: "2x2", title: "手撕账单小票", desc: "同步钱包余额 + 条形码（2×2）" },
  { kind: "todo", size: "2x2", title: "今日待办", desc: "桌面直接可勾选（2×2）" },
  { kind: "vinyl", size: "2x2", title: "旋转黑胶唱片", desc: "黑胶纹路 + 唱臂（2×2）" },
  { kind: "quote", size: "2x2", title: "暗夜摘抄卡", desc: "深色杂志语录卡（2×2）" },
];

const THEMES: readonly { id: ThemeId; label: string }[] = [
  { id: "mist", label: "晨雾灰白" },
  { id: "parchment", label: "暖羊皮纸" },
  { id: "rose", label: "暮玫瑰" },
  { id: "midnight", label: "午夜浓缩" },
];

export function WidgetPickerSheet({
  theme,
  preset,
  onClose,
  onAddWidget,
  onSelectPreset,
  onSelectTheme,
}: WidgetPickerSheetProps) {
  return (
    <div
      className="sheet-overlay"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="sheet-panel">
        <div className="sheet-handle" />

        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
          <div style={{ display: "flex", alignItems: "center", gap: 6, fontWeight: 600, fontSize: 15 }}>
            <Sparkles size={16} />
            <span>桌面与小组件</span>
          </div>
          <button
            type="button"
            onClick={onClose}
            style={{
              border: 0,
              background: "var(--veil-surface-muted)",
              color: "var(--veil-ink)",
              width: 28,
              height: 28,
              borderRadius: 999,
              display: "grid",
              placeItems: "center",
              cursor: "pointer",
            }}
            aria-label="关闭"
          >
            <X size={15} />
          </button>
        </div>

        <div>
          <div className="preview-section-label">一键切换桌面风格</div>
          <div className="preview-pill-row">
            <button
              type="button"
              className={`preview-pill ${preset === "minimal" ? "active" : ""}`}
              onClick={() => onSelectPreset("minimal")}
            >
              极简留白风
            </button>
            <button
              type="button"
              className={`preview-pill ${preset === "rich" ? "active" : ""}`}
              onClick={() => onSelectPreset("rich")}
            >
              精致小组件风
            </button>
          </div>
        </div>

        <div>
          <div className="preview-section-label">同步电脑端主题色</div>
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

        <div>
          <div className="preview-section-label">添加到当前桌面</div>
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
            {CATALOG.map((item) => (
              <button
                key={item.kind}
                type="button"
                onClick={() => {
                  onAddWidget(item.kind, item.size);
                  onClose();
                }}
                style={{
                  appearance: "none",
                  textAlign: "left",
                  padding: "11px 12px",
                  borderRadius: 16,
                  border: "1px solid var(--veil-border)",
                  background: "var(--veil-surface)",
                  color: "var(--veil-ink)",
                  cursor: "pointer",
                  display: "flex",
                  flexDirection: "column",
                  gap: 4,
                }}
              >
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                  <span style={{ fontSize: 13, fontWeight: 600 }}>{item.title}</span>
                  <Plus size={14} />
                </div>
                <span style={{ fontSize: 11, color: "var(--veil-ink-secondary)" }}>{item.desc}</span>
              </button>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
