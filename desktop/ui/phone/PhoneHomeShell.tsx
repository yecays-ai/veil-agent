import { useEffect, useState } from "react";
import "./styles/tokens.css";
import "./styles/shell.css";
import "./styles/widgets.css";
import type { MobilePushState } from "../src/mobileTransport";
import type { BuiltinAppId, DesktopState, FolderId, LayoutPresetId, LivePhoneSummary, ThemeId } from "./model/types";
import { APP_REGISTRY } from "./model/apps";
import {
  addWidgetToDesktop,
  restoreShortcut,
  loadDesktopState,
  removeAppFromFolder,
  saveDesktopState,
} from "./model/layoutStore";
import { createPreset, type ThemeSnapshot } from "./model/presets";
import { migrateIconImages, savePhotos, usePhonePhoto } from "./lib/image-upload";
import { PhoneViewportShell } from "./shell/PhoneViewportShell";
import { DesktopWorkspace } from "./shell/DesktopWorkspace";
import { FolderModal } from "./shell/FolderModal";
import { WidgetPickerSheet } from "./shell/WidgetPickerSheet";
import { MessagesSheet } from "./apps/MessagesSheet";
import { AppearanceSheet } from "./apps/AppearanceSheet";

interface PhoneHomeShellProps {
  theme: ThemeId;
  summary: LivePhoneSummary;
  avatarUrl: string | null;
  phonePush: MobilePushState | null;
  onPhonePush?: (enabled: boolean) => void;
  onSelectTheme: (theme: ThemeId) => void;
  onOpenView: (view: string) => void;
  initialAppearance?: boolean;
  onCloseAppearance: () => void;
}

export function PhoneHomeShell({
  theme,
  summary,
  avatarUrl,
  phonePush,
  onPhonePush,
  onSelectTheme,
  onOpenView,
  initialAppearance = false,
  onCloseAppearance,
}: PhoneHomeShellProps) {
  const [state, setState] = useState<DesktopState>(() => loadDesktopState(theme));
  const [localWallpaper, setLocalWallpaper] = usePhonePhoto("wallpaper");
  const [layoutError, setLayoutError] = useState("");
  const [currentPage, setCurrentPage] = useState(0);
  const [editMode, setEditMode] = useState(false);
  const [overlay, setOverlay] = useState<"messages" | "appearance" | null>(
    initialAppearance ? "appearance" : null,
  );
  const [openFolderId, setOpenFolderId] = useState<FolderId | null>(null);
  const [showWidgetPicker, setShowWidgetPicker] = useState(false);

  useEffect(() => {
    setState((prev) => (prev.theme === theme ? prev : { ...prev, theme }));
  }, [theme]);

  useEffect(() => {
    if (!state.iconImages) return;
    let active = true;
    void migrateIconImages(state.iconImages).then(() => {
      if (active) setState(prev => ({ ...prev, iconImages: undefined }));
    }).catch(() => {
      if (active) setLayoutError("旧图标未迁移，原图仍保留，请检查存储空间。");
    });
    return () => { active = false; };
  }, [state.iconImages]);

  useEffect(() => {
    if (state.iconImages) return;
    try {
      saveDesktopState(state);
      setLayoutError("");
    } catch {
      setLayoutError("桌面布局未保存，请检查浏览器的可用存储空间。");
    }
  }, [state]);

  const handleSelectPreset = (preset: LayoutPresetId) => {
    setState((prev) => ({
      ...createPreset(preset, theme),
      iconImages: prev.iconImages,
      wallpaperFit: prev.wallpaperFit,
      legacyDecoration: prev.legacyDecoration,
      wallpaperBlur: prev.wallpaperBlur ?? 6,
      wallpaperScrim: prev.wallpaperScrim ?? 38,
    }));
    setCurrentPage(0);
    setOpenFolderId(null);
  };

  const handleApplyTheme = async ({ layout, photos }: ThemeSnapshot) => {
    saveDesktopState(layout);
    try { await savePhotos(photos); }
    catch (error) {
      saveDesktopState(state);
      throw error;
    }
    onSelectTheme(layout.theme);
    setState(layout);
    setCurrentPage(0);
    setOpenFolderId(null);
  };

  const handleOpenApp = (appId: BuiltinAppId) => {
    setEditMode(false);
    if (appId === "messages") {
      setOverlay("messages");
      return;
    }
    if (appId === "appearance") {
      setOverlay("appearance");
      return;
    }
    const def = APP_REGISTRY[appId];
    onOpenView(def.view);
  };

  const effectiveWallpaper = localWallpaper || summary.wallpaperUrl;
  const wallpaperBlur = state.wallpaperBlur ?? 6;
  const wallpaperScrim = state.wallpaperScrim ?? 38;
  const openFolder = openFolderId ? state.folders[openFolderId] ?? null : null;

  return (
    <PhoneViewportShell wallpaperUrl={effectiveWallpaper} wallpaperBlur={wallpaperBlur} wallpaperScrim={wallpaperScrim} wallpaperFit={state.wallpaperFit} legacyDecoration={state.legacyDecoration}>
      {layoutError && <p role="alert">{layoutError}</p>}
      <DesktopWorkspace
        state={state}
        summary={summary}
        currentPage={currentPage}
        editMode={editMode}
        onChangePage={setCurrentPage}
        onChangeEditMode={setEditMode}
        onUpdateState={setState}
        onOpenApp={handleOpenApp}
        onOpenFolder={(folderId) => setOpenFolderId(folderId)}
        onOpenWidgetPicker={() => setShowWidgetPicker(true)}
      />

      {openFolder && (
        <FolderModal
          folder={openFolder}
          iconImages={state.iconImages}
          editMode={editMode}
          onClose={() => setOpenFolderId(null)}
          onRename={(name) =>
            setState((prev) => ({
              ...prev,
              folders: {
                ...prev.folders,
                [openFolder.id]: { ...openFolder, name },
              },
            }))
          }
          onOpenApp={handleOpenApp}
          onExtractApp={(appId) => {
            const next = removeAppFromFolder(state, openFolder.id, appId, currentPage);
            if (next === state) {
              setLayoutError("桌面没有空位，请先移除一个图标或小组件。");
              return;
            }
            setState(next);
            if (openFolder.apps.length <= 2) setOpenFolderId(null);
          }}
        />
      )}

      {showWidgetPicker && (
        <WidgetPickerSheet
          theme={theme}
          preset={state.preset}
          onClose={() => setShowWidgetPicker(false)}
          onSelectTheme={onSelectTheme}
          onSelectPreset={handleSelectPreset}
          missingApps={(Object.keys(APP_REGISTRY) as BuiltinAppId[]).filter(id =>
            !state.dock.includes(id) && !state.icons.some(icon => icon.id === id) &&
            !Object.values(state.folders).some(folder => folder.apps.includes(id))
          )}
          onAddApp={(id) => {
            const added = restoreShortcut(state, id, currentPage);
            if (!added) return false;
            setState(added.state);
            setCurrentPage(added.addedPage);
            return true;
          }}
          onAddWidget={(kind, size) => {
            const added = addWidgetToDesktop(state, kind, size, currentPage);
            if (!added) return false;
            setState(added.state);
            setCurrentPage(added.addedPage);
            return true;
          }}
        />
      )}

      {overlay === "messages" && (
        <MessagesSheet
          summary={summary}
          avatarUrl={avatarUrl}
          onClose={() => setOverlay(null)}
          onOpenView={onOpenView}
        />
      )}

      {overlay === "appearance" && (
        <AppearanceSheet
          userName={summary.userName}
          theme={theme}
          preset={state.preset}
          desktopState={state}
          onApplyTheme={handleApplyTheme}
          wallpaperUrl={effectiveWallpaper}
          hasLocalWallpaper={Boolean(localWallpaper)}
          iconImages={state.iconImages}
          wallpaperBlur={wallpaperBlur}
          wallpaperScrim={wallpaperScrim}
          wallpaperFit={state.wallpaperFit}
          phonePush={phonePush}
          onPhonePush={onPhonePush}
          onClose={() => { setOverlay(null); onCloseAppearance(); }}
          onSelectTheme={onSelectTheme}
          onSelectPreset={handleSelectPreset}
          onChangeLocalWallpaper={setLocalWallpaper}
          onChangeWallpaperBlur={(blur) => setState((prev) => ({ ...prev, wallpaperBlur: blur }))}
          onChangeWallpaperScrim={(scrim) => setState((prev) => ({ ...prev, wallpaperScrim: scrim }))}
          onOpenWidgetPicker={() => setShowWidgetPicker(true)}
          onOpenView={onOpenView}
        />
      )}
    </PhoneViewportShell>
  );
}
