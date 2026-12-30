import { PhonePresetButtons, PhoneThemeButtons } from "./PhoneViewportShell";
import { useState } from "react";
import { Plus, Sparkles, X } from "lucide-react";
import { WIDGETS, type BuiltinAppId, type LayoutPresetId, type ThemeId, type DesktopAddition } from "../model/types";

import { APP_REGISTRY } from "../model/apps";

interface WidgetPickerSheetProps {
  missingApps: BuiltinAppId[];
  onAdd: (item: DesktopAddition) => boolean;
  theme: ThemeId;
  preset: LayoutPresetId;
  onClose: () => void;
  onSelectPreset: (preset: LayoutPresetId) => void;
  onSelectTheme: (theme: ThemeId) => void;
}

export function WidgetPickerSheet(props: WidgetPickerSheetProps) {
  const { onClose } = props;
  const [full, setFull] = useState(false);
  const add = (item: DesktopAddition) => props.onAdd(item) ? onClose() : setFull(true);
  return (
    <div className="sheet-overlay absolute inset-0 z-70 flex items-end touch-none overscroll-none" onClick={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="sheet-panel w-full bg-shell-solid flex flex-col gap-3.5 overflow-y-auto overscroll-contain touch-pan-y" role="dialog" aria-modal="true" aria-label="桌面与小组件"
        onKeyDown={e => { if (e.key === "Escape") onClose(); }}>
        <div className="sheet-handle w-9.5 h-1 bg-ink-faint" />

        <div className="flex items-center justify-between">
          <div className="flex items-center gap-1.5 font-semibold text-[15px]">
            <Sparkles size={16} /><span>桌面与小组件</span>
          </div>
          <button type="button" onClick={onClose} className="w-7 h-7 rounded-full grid place-items-center cursor-pointer" style={{ background: "var(--veil-surface-muted)", color: "var(--veil-ink)" }} aria-label="关闭" autoFocus>
            <X size={15} />
          </button>
        </div>

        <div>
          <div className="preview-section-label">一键切换桌面风格</div>
          <PhonePresetButtons preset={props.preset} onSelect={props.onSelectPreset} suffix="风" />
        </div>

        <div>
          <div className="preview-section-label">同步电脑端主题色</div>
          <PhoneThemeButtons theme={props.theme} onSelect={props.onSelectTheme} />
        </div>

        {props.missingApps.length > 0 && (
          <div>
            <div className="preview-section-label">添加应用</div>
            <div className="preview-pill-row">
              {props.missingApps.map((id) => (
                <button key={id} type="button" className="preview-pill" onClick={() => add(id)}>{APP_REGISTRY[id].name}</button>
              ))}
            </div>
          </div>
        )}

        {full && <p role="alert">桌面已满，请先移除一个图标或小组件。</p>}
        <div>
          <div className="preview-section-label">添加到当前桌面</div>
          <div className="grid grid-cols-2 gap-2.5">
            {WIDGETS.map((item) => (
              <button
                key={item.kind}
                type="button"
                onClick={() => add(item)}
                className="text-left px-3 py-[11px] rounded-2xl cursor-pointer flex flex-col gap-1"
                style={{ border: "1px solid var(--veil-border)", background: "var(--veil-surface)", color: "var(--veil-ink)" }}
              >
                <div className="flex justify-between items-center">
                  <span className="text-[13px] font-semibold">{item.title}</span>
                  <Plus size={14} />
                </div>
                <span className="text-[11px]" style={{ color: "var(--veil-ink-secondary)" }}>{item.size.replace("x", "×")}</span>
              </button>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
