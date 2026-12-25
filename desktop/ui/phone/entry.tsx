import { StrictMode, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import "./styles/tokens.css";
import "./styles/shell.css";
import "./styles/widgets.css";
import type { BuiltinAppId, DesktopState, FolderId, LayoutPresetId, ThemeId } from "./model/types";
import { APP_REGISTRY } from "./model/apps";
import {
  addWidgetToDesktop,
  loadDesktopState,
  removeAppFromFolder,
  saveDesktopState,
} from "./model/layoutStore";
import { createPreset } from "./model/presets";
import {
  fetchLivePhoneSummary,
  INITIAL_LIVE_SUMMARY,
  writeSyncedTheme,
  type LivePhoneSummary,
} from "./lib/veil-api";
import { phoneUrl } from "./lib/phone-url";
import { PhoneViewportShell } from "./shell/PhoneViewportShell";
import { StatusBar } from "./shell/StatusBar";
import { DesktopWorkspace } from "./shell/DesktopWorkspace";
import { FolderModal } from "./shell/FolderModal";
import { WidgetPickerSheet } from "./shell/WidgetPickerSheet";
import { MessagesSheet } from "./apps/MessagesSheet";
import { AppearanceSheet } from "./apps/AppearanceSheet";

type ActiveOverlay =
  | { kind: "messages" }
  | { kind: "appearance" }
  | { kind: "view"; view: string }
  | null;

function PhoneApp() {
  const initialOverlay: ActiveOverlay =
    new URLSearchParams(location.search).get("view") === "appearance"
      ? { kind: "appearance" }
      : null;

  const [state, setState] = useState<DesktopState>(loadDesktopState);
  const [summary, setSummary] = useState<LivePhoneSummary>(INITIAL_LIVE_SUMMARY);
  const [currentPage, setCurrentPage] = useState(0);
  const [editMode, setEditMode] = useState(false);
  const [overlay, setOverlay] = useState<ActiveOverlay>(initialOverlay);
  const [openFolderId, setOpenFolderId] = useState<FolderId | null>(null);
  const [showWidgetPicker, setShowWidgetPicker] = useState(false);

  useEffect(() => {
    saveDesktopState(state);
  }, [state]);

  useEffect(() => {
    let alive = true;
    const refresh = () => {
      void fetchLivePhoneSummary().then((next) => {
        if (alive) setSummary(next);
      });
    };
    refresh();
    const onVisible = () => {
      if (document.visibilityState === "visible") refresh();
    };
    const onMessage = (event: MessageEvent) => {
      if (event.origin !== location.origin) return;
      if (event.data?.type === "veil:phone-home") {
        setOverlay(null);
        refresh();
      }
    };
    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("message", onMessage);
    return () => {
      alive = false;
      document.removeEventListener("visibilitychange", onVisible);
      window.removeEventListener("message", onMessage);
    };
  }, []);

  const handleSelectTheme = (theme: ThemeId) => {
    writeSyncedTheme(theme);
    setState((prev) => ({ ...prev, theme }));
  };

  const handleSelectPreset = (preset: LayoutPresetId) => {
    setState((prev) => createPreset(preset, prev.theme));
    setCurrentPage(0);
    setOpenFolderId(null);
  };

  const handleOpenView = (view: string) => {
    setEditMode(false);
    // 真机手机端直接顶层进入 VEIL 原生手机页面（保留完整 env(safe-area-inset-top)、软键盘与推送能力）；
    // 电脑大屏预览时留在 393px 手机画框内嵌展示手机版 UI。
    if (window.matchMedia("(max-width: 500px)").matches) {
      location.assign(phoneUrl(view));
      return;
    }
    setOverlay({ kind: "view", view });
  };

  const handleOpenApp = (appId: BuiltinAppId) => {
    setEditMode(false);
    if (appId === "messages") {
      setOverlay({ kind: "messages" });
      return;
    }
    if (appId === "appearance") {
      setOverlay({ kind: "appearance" });
      return;
    }
    const def = APP_REGISTRY[appId];
    handleOpenView(def.view);
  };

  const openFolder = openFolderId ? state.folders[openFolderId] ?? null : null;

  return (
    <PhoneViewportShell
      theme={state.theme}
      preset={state.preset}
      editMode={editMode}
      wallpaperUrl={summary.wallpaperUrl}
      onSelectTheme={handleSelectTheme}
      onSelectPreset={handleSelectPreset}
      onToggleEditMode={() => setEditMode((v) => !v)}
      onOpenWidgetPicker={() => setShowWidgetPicker(true)}
    >
      <StatusBar />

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
            setState((prev) => removeAppFromFolder(prev, openFolder.id, appId, currentPage));
            if (openFolder.apps.length <= 2) setOpenFolderId(null);
          }}
        />
      )}

      {showWidgetPicker && (
        <WidgetPickerSheet
          theme={state.theme}
          preset={state.preset}
          onClose={() => setShowWidgetPicker(false)}
          onSelectTheme={handleSelectTheme}
          onSelectPreset={handleSelectPreset}
          onAddWidget={(kind, size) => {
            const { state: next, addedPage } = addWidgetToDesktop(state, kind, size, currentPage);
            setState(next);
            setCurrentPage(addedPage);
          }}
        />
      )}

      {overlay?.kind === "messages" && (
        <MessagesSheet
          summary={summary}
          onClose={() => setOverlay(null)}
          onOpenView={handleOpenView}
        />
      )}

      {overlay?.kind === "appearance" && (
        <AppearanceSheet
          theme={state.theme}
          preset={state.preset}
          onClose={() => setOverlay(null)}
          onSelectTheme={handleSelectTheme}
          onSelectPreset={handleSelectPreset}
          onOpenWidgetPicker={() => setShowWidgetPicker(true)}
          onOpenView={handleOpenView}
        />
      )}

      {overlay?.kind === "view" && (
        <div className="app-host" data-embedded-view={overlay.view}>
          <iframe
            className="phone-app-frame"
            title={overlay.view}
            src={phoneUrl(overlay.view)}
          />
        </div>
      )}
    </PhoneViewportShell>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <PhoneApp />
  </StrictMode>,
);
