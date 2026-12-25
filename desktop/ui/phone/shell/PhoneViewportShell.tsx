import { useEffect, type ReactNode } from "react";
import type { LayoutPresetId, ThemeId } from "../model/types";

interface PhoneViewportShellProps {
  theme: ThemeId;
  preset: LayoutPresetId;
  editMode: boolean;
  wallpaperUrl: string | null;
  onSelectTheme: (theme: ThemeId) => void;
  onSelectPreset: (preset: LayoutPresetId) => void;
  onToggleEditMode: () => void;
  onOpenWidgetPicker: () => void;
  children: ReactNode;
}

const THEMES: readonly { id: ThemeId; label: string }[] = [
  { id: "mist", label: "晨雾灰白" },
  { id: "parchment", label: "暖羊皮纸" },
  { id: "rose", label: "暮玫瑰" },
  { id: "midnight", label: "午夜浓缩" },
];

export function PhoneViewportShell({
  theme,
  preset,
  editMode,
  wallpaperUrl,
  onSelectTheme,
  onSelectPreset,
  onToggleEditMode,
  onOpenWidgetPicker,
  children,
}: PhoneViewportShellProps) {
  useEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
    const meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
    if (meta) {
      const colors: Record<ThemeId, string> = {
        mist: "#eaecef",
        parchment: "#f3ede2",
        rose: "#f7eef1",
        midnight: "#161310",
      };
      meta.content = colors[theme];
    }
  }, [theme]);

  useEffect(() => {
    const vv = window.visualViewport;
    if (!vv) return;
    const root = document.documentElement;
    let rafId = 0;

    const syncViewport = () => {
      rafId = 0;
      const active = document.activeElement;
      const isEditable =
        active instanceof HTMLInputElement || active instanceof HTMLTextAreaElement;
      const keyboardHeight = Math.max(0, Math.round(window.innerHeight - vv.height));

      if (isEditable && keyboardHeight > 90) {
        root.dataset.keyboardOpen = "true";
        root.style.setProperty("--vv-height", `${Math.round(vv.height)}px`);
        root.style.setProperty("--vv-top", `${Math.max(0, Math.round(vv.offsetTop))}px`);
      } else {
        delete root.dataset.keyboardOpen;
        root.style.removeProperty("--vv-height");
        root.style.removeProperty("--vv-top");
      }
    };

    const scheduleSync = () => {
      if (rafId) window.cancelAnimationFrame(rafId);
      rafId = window.requestAnimationFrame(syncViewport);
    };

    vv.addEventListener("resize", scheduleSync);
    vv.addEventListener("scroll", scheduleSync);
    document.addEventListener("focusin", scheduleSync);
    document.addEventListener("focusout", scheduleSync);

    return () => {
      if (rafId) window.cancelAnimationFrame(rafId);
      vv.removeEventListener("resize", scheduleSync);
      vv.removeEventListener("scroll", scheduleSync);
      document.removeEventListener("focusin", scheduleSync);
      document.removeEventListener("focusout", scheduleSync);
      delete root.dataset.keyboardOpen;
      root.style.removeProperty("--vv-height");
      root.style.removeProperty("--vv-top");
    };
  }, []);

  return (
    <div className="stage-root">
      <div className="phone-device-frame">
        <div
          className="phone-screen"
          data-phone-screen
          style={
            wallpaperUrl
              ? {
                  backgroundImage: `url(${wallpaperUrl})`,
                  backgroundSize: "cover",
                  backgroundPosition: "center",
                }
              : undefined
          }
        >
          {children}
          <div className="phone-home-indicator" aria-hidden="true" />
        </div>
      </div>

      {/* 桌面端浏览时的辅助控制卡（真机手机端自动隐藏） */}
      <aside className="desktop-preview-panel" aria-label="手机桌面控制">
        <div>
          <h1 className="preview-panel-title font-editorial">VEIL Phone</h1>
          <p className="preview-panel-sub">
            已接入 VEIL 实时数据与路由。在 iPhone Safari 添加到主屏幕即可全屏使用。
          </p>
        </div>

        <div>
          <div className="preview-section-label">布局风格</div>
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

        <div>
          <div className="preview-section-label">主题同步</div>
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
          <div className="preview-section-label">桌面编辑</div>
          <div className="preview-pill-row">
            <button
              type="button"
              className={`preview-pill ${editMode ? "active" : ""}`}
              onClick={onToggleEditMode}
            >
              {editMode ? "完成编辑" : "抖动编辑"}
            </button>
            <button type="button" className="preview-pill" onClick={onOpenWidgetPicker}>
              + 小组件库
            </button>
          </div>
        </div>
      </aside>
    </div>
  );
}
