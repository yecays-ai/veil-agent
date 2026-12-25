import { ArrowUpRight } from "lucide-react";
import { APP_REGISTRY } from "../model/apps";
import type { BuiltinAppId, DesktopFolder } from "../model/types";
import { AppIconGraphic } from "./AppIconGraphic";

interface FolderModalProps {
  folder: DesktopFolder;
  iconImages?: Partial<Record<BuiltinAppId, string>>;
  editMode: boolean;
  onClose: () => void;
  onRename: (name: string) => void;
  onOpenApp: (appId: BuiltinAppId) => void;
  onExtractApp: (appId: BuiltinAppId) => void;
}

export function FolderModal({
  folder,
  iconImages,
  editMode,
  onClose,
  onRename,
  onOpenApp,
  onExtractApp,
}: FolderModalProps) {
  return (
    <div
      className="folder-overlay"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <input
        className="folder-title-input"
        value={folder.name}
        maxLength={20}
        readOnly={!editMode}
        onChange={(e) => onRename(e.target.value)}
        aria-label="文件夹名称"
      />

      <div className="folder-panel">
        {folder.apps.map((appId) => {
          const app = APP_REGISTRY[appId];
          return (
            <div key={appId} className="relative">
              <button type="button" className="app-tile" disabled={editMode} onClick={() => { onClose(); onOpenApp(appId); }}>
                <div className={`app-icon-box ${app.tone === "alt" ? "tone-alt" : ""}`}>
                  <AppIconGraphic id={appId} source={iconImages?.[appId]} />
                </div>
                <span className="app-icon-label">{app.name}</span>
              </button>
              {editMode && (
                <button
                  type="button"
                  className="widget-remove-btn"
                  title="移出文件夹"
                  onClick={(e) => { e.stopPropagation(); onExtractApp(appId); }}
                >
                  <ArrowUpRight size={12} />
                </button>
              )}
            </div>
          );
        })}
      </div>

      <div className="text-xs text-white/80">
        {editMode ? "点图标左上角箭头可移回桌面" : "轻触空白处收起"}
      </div>
    </div>
  );
}
