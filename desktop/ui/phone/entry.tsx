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

function PhoneApp() {
  const initialOverlay =
    new URLSearchParams(location.search).get("view") === "appearance" ? "appearance" : null;

  const [state, setState] = useState<DesktopState>(loadDesktopState);
  const [summary, setSummary] = useState<LivePhoneSummary>(INITIAL_LIVE_SUMMARY);
  const [currentPage, setCurrentPage] = useState(0);
  const [editMode, setEditMode] = useState(false);
  const [overlay, setOverlay] = useState<"messages" | "appearance" | null>(initialOverlay);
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
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      alive = false;
      document.removeEventListener("visibilitychange", onVisible);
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
    location.assign(phoneUrl(def.view));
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

      {overlay === "messages" && (
        <MessagesSheet summary={summary} onClose={() => setOverlay(null)} />
      )}

      {overlay === "appearance" && (
        <AppearanceSheet
          theme={state.theme}
          preset={state.preset}
          onClose={() => setOverlay(null)}
          onSelectTheme={handleSelectTheme}
          onSelectPreset={handleSelectPreset}
          onOpenWidgetPicker={() => setShowWidgetPicker(true)}
        />
      )}
    </PhoneViewportShell>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <PhoneApp />
  </StrictMode>,
);
