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

export function FolderModal(props: FolderModalProps) {
  const { editMode } = props;
  return (
    <div
      className="folder-overlay absolute inset-0 z-60 flex flex-col items-center justify-center gap-4.5 p-6 touch-none overscroll-none"
      onClick={(e) => {
        if (e.target === e.currentTarget) props.onClose();
      }}
    >
      <input
        className="folder-title-input appearance-none border-0 bg-transparent text-white text-[20px] font-semibold text-center py-1 px-3 rounded-xl"
        value={props.folder.name}
        maxLength={20}
        readOnly={!editMode}
        onChange={(e) => props.onRename(e.target.value)}
        aria-label="文件夹名称"
      />

      <div className="folder-panel py-6 px-5 border border-border grid justify-items-center">
        {props.folder.apps.map((appId) => {
          const app = APP_REGISTRY[appId];
          return (
            <div key={appId} className="relative">
              <button type="button" className="app-tile" disabled={editMode} onClick={() => { props.onClose(); props.onOpenApp(appId); }}>
                <AppIconGraphic id={appId} source={props.iconImages?.[appId]} />
                <span className="app-icon-label">{app.name}</span>
              </button>
              {editMode && (
                <button
                  type="button"
                  className="widget-remove-btn"
                  title="移出文件夹"
                  onClick={(e) => { e.stopPropagation(); props.onExtractApp(appId); }}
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
