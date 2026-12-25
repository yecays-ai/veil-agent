import { PhonePresetButtons, PhoneThemeButtons } from "./PhoneViewportShell";
import { Plus, Sparkles, X } from "lucide-react";
import { WIDGETS, type BuiltinAppId, type LayoutPresetId, type ThemeId, type WidgetKind, type WidgetSize } from "../model/types";

import { APP_REGISTRY } from "../model/apps";

interface WidgetPickerSheetProps {
  missingApps: BuiltinAppId[];
  onAddApp: (id: BuiltinAppId) => void;
  theme: ThemeId;
  preset: LayoutPresetId;
  onClose: () => void;
  onAddWidget: (kind: WidgetKind, size: WidgetSize) => void;
  onSelectPreset: (preset: LayoutPresetId) => void;
  onSelectTheme: (theme: ThemeId) => void;
}

export function WidgetPickerSheet({
  theme,
  preset,
  onClose,
  onAddWidget,
  missingApps,
  onAddApp,
  onSelectPreset,
  onSelectTheme,
}: WidgetPickerSheetProps) {
  return (
    <div className="sheet-overlay" onClick={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="sheet-panel">
        <div className="sheet-handle" />

        <div className="flex items-center justify-between">
          <div className="flex items-center gap-1.5 font-semibold text-[15px]">
            <Sparkles size={16} /><span>桌面与小组件</span>
          </div>
          <button type="button" onClick={onClose} className="w-7 h-7 rounded-full grid place-items-center cursor-pointer" style={{ background: "var(--veil-surface-muted)", color: "var(--veil-ink)" }} aria-label="关闭">
            <X size={15} />
          </button>
        </div>

        <div>
          <div className="preview-section-label">一键切换桌面风格</div>
          <PhonePresetButtons preset={preset} onSelect={onSelectPreset} suffix="风" />
        </div>

        <div>
          <div className="preview-section-label">同步电脑端主题色</div>
          <PhoneThemeButtons theme={theme} onSelect={onSelectTheme} />
        </div>

        {missingApps.length > 0 && (
          <div>
            <div className="preview-section-label">添加应用</div>
            <div className="preview-pill-row">
              {missingApps.map((id) => (
                <button key={id} type="button" className="preview-pill" onClick={() => { onAddApp(id); onClose(); }}>{APP_REGISTRY[id].name}</button>
              ))}
            </div>
          </div>
        )}

        <div>
          <div className="preview-section-label">添加到当前桌面</div>
          <div className="grid grid-cols-2 gap-2.5">
            {WIDGETS.map((item) => (
              <button
                key={item.kind}
                type="button"
                onClick={() => { onAddWidget(item.kind, item.size); onClose(); }}
                className="text-left px-3 py-[11px] rounded-2xl cursor-pointer flex flex-col gap-1"
                style={{ border: "1px solid var(--veil-border)", background: "var(--veil-surface)", color: "var(--veil-ink)" }}
              >
                <div className="flex justify-between items-center">
                  <span className="text-[13px] font-semibold">{item.title}</span>
                  <Plus size={14} />
                </div>
                <span className="text-[11px]" style={{ color: "var(--veil-ink-secondary)" }}>{item.desc}</span>
              </button>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
