import type { MobilePushState } from "../mobileTransport";
import { useEffect, useState } from "react";
import { RefreshCw } from "lucide-react";
import { api } from "../liveChat";
import type { ThemeId } from "../types/veil";
import type { DesktopAppearance } from "./VeilWallpaperLayer";
import {
  UnderlineTabs,
  VEIL_BUTTON,
  VEIL_MUTED,
  VEIL_PANEL_STYLE,
  errorMessage,
  useAsyncTask,
} from "./uiPrimitives";
import {
  SettingsModelsTab,
  pickEndpoint,
  type ModelsTabState,
  type SettingsView,
} from "./SettingsModelsTab";
import {
  SettingsRoutingTab,
  type RoutingTabState,
} from "./SettingsRoutingTab";
import {
  SettingsAppearanceTab,
  type ConfigOverviewEntry,
} from "./SettingsAppearanceTab";

type ConfigOverviewResponse = { schema_version?: unknown; entries?: unknown };

type Props = {
  theme?: ThemeId;
  phonePush?: MobilePushState | null;
  onPhonePush?: (enabled: boolean) => void;
  onSelectTheme?: (theme: ThemeId) => void;
  appearance?: DesktopAppearance;
  onChangeAppearance?: (next: DesktopAppearance) => void;
  wallpaperUrl?: string | null;
  onChangeWallpaper?: (dataUrl: string | null) => void;
};

const SETTINGS_TABS = [
  ["models", "模型与中转站"],
  ["routing", "场景分配"],
  ["appearance", "外观与偏好"],
] as const;

export function UnifiedSettingsView({
  theme = "parchment",
  phonePush,
  onPhonePush,
  onSelectTheme,
  appearance,
  onChangeAppearance,
  wallpaperUrl,
  onChangeWallpaper,
}: Props) {
  const [view, setView] = useState<SettingsView | null>(null);
  const [tab, setTab] = useState<"models" | "routing" | "appearance">("models");
  const [modelsState, setModelsState] = useState<ModelsTabState>({ selected: "", form: null, fetched: [] });
  const [routingState, setRoutingState] = useState<RoutingTabState>({ role: "peter", options: "", presetName: "" });
  const [overview, setOverview] = useState<ConfigOverviewEntry[] | null>(null);
  const task = useAsyncTask();
  const overviewTask = useAsyncTask(true);
  const { busy, error } = task;

  async function load() {
    task.setError("");
    try {
      const data = await api<{ models: SettingsView }>("/api/events?after=999999999999&context=none");
      if (!data.models) throw Error("模型设置尚未就绪");
      setView(data.models);
      setModelsState((prev) => ({ ...prev, selected: pickEndpoint(prev.selected, data.models.endpoints) }));
    } catch (e) {
      task.setError(errorMessage(e));
    }
  }

  useEffect(() => { void load(); }, []);
  useEffect(() => {
    const nextOptions = JSON.stringify(view?.request_options?.[routingState.role] || {}, null, 2);
    setRoutingState((prev) => (prev.options === nextOptions ? prev : { ...prev, options: nextOptions }));
  }, [view, routingState.role]);

  async function save(change: Record<string, unknown>, path = "/api/models") {
    if (busy) return false;
    return Boolean(
      await task.run(async () => {
        try {
          const replacesList = "endpoints" in change || "builtin_overrides" in change || "presets" in change;
          const body = replacesList && view?.revision ? { ...change, revision: view.revision } : change;
          const data = await api<{ models: SettingsView }>(path, body);
          setView(data.models);
          return true;
        } catch (e) {
          const conflict = e as { status?: number; data?: { models?: SettingsView } };
          const latest = conflict.data?.models;
          if (conflict.status === 409 && latest) {
            setView(latest);
            setModelsState((prev) => ({ ...prev, selected: pickEndpoint(prev.selected, latest.endpoints), form: null }));
          }
          throw e;
        }
      }),
    );
  }

  async function loadOverview() {
    await overviewTask.run(async () => {
      try {
        const data = await api<ConfigOverviewResponse>("/api/config/overview");
        if (data?.schema_version !== 1 || !Array.isArray(data.entries)) {
          throw Error("配置总览格式不受支持");
        }
        setOverview(data.entries as ConfigOverviewEntry[]);
      } catch (e) {
        setOverview(null);
        throw e;
      }
    });
  }

  return (
    <section className="flex-1 min-h-0 flex flex-col overflow-hidden" style={{ color: "var(--veil-ink)" }}>
      <header className="shrink-0 px-4 pt-3 md:px-10 md:pt-7" style={{ borderBottom: "1px solid var(--veil-hairline)" }}>
        <div className="max-w-[980px] mx-auto">
          <div className="flex items-baseline justify-between gap-4 pb-5">
            <div className="flex items-baseline gap-3 flex-wrap">
              <h1 className="font-editorial text-[28px] leading-none font-medium tracking-tight">统一配置</h1>
              {view && (
                <span className="font-mono-num text-[12px]" style={{ color: "var(--veil-ink-faint)" }}>
                  {view.endpoints.length} 接口 · {view.models.length} 模型
                </span>
              )}
            </div>
            <button type="button" className={VEIL_BUTTON} style={VEIL_PANEL_STYLE} onClick={() => void load()} aria-label="刷新设置">
              <RefreshCw size={16} />
            </button>
          </div>
          <UnderlineTabs
            tabs={SETTINGS_TABS}
            active={tab}
            onSelect={setTab}
            className="flex items-center gap-6 overflow-x-auto veil-no-scrollbar"
          />
        </div>
      </header>

      <div
        className={`flex-1 min-h-0 ${tab === "models" ? "overflow-hidden flex flex-col" : "overflow-y-auto veil-scroll px-4 md:px-10 py-6"}`}
        style={tab !== "models" ? { paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 32px)" } : undefined}
      >
        <div className={`max-w-[980px] w-full mx-auto ${tab === "models" ? "flex-1 min-h-0 flex flex-col" : "space-y-4"}`}>
          {error && <p role="alert" className="text-sm" style={{ color: "var(--veil-danger)" }}>{error}</p>}
          {!view && !error && <p className="text-sm" style={VEIL_MUTED}>读取中…</p>}

          {view && tab === "models" && (
            <SettingsModelsTab
              view={view}
              busy={busy}
              state={modelsState}
              onStateChange={setModelsState}
              onSave={save}
              onRunTask={task.run}
            />
          )}

          {view && tab === "routing" && (
            <SettingsRoutingTab
              view={view}
              busy={busy}
              state={routingState}
              onStateChange={setRoutingState}
              onSave={save}
              onError={task.setError}
            />
          )}

          {tab === "appearance" && (
            <SettingsAppearanceTab
              theme={theme}
              phonePush={phonePush}
              onPhonePush={onPhonePush}
              onSelectTheme={onSelectTheme}
              appearance={appearance}
              onChangeAppearance={onChangeAppearance}
              wallpaperUrl={wallpaperUrl}
              onChangeWallpaper={onChangeWallpaper}
              configOverview={{
                entries: overview,
                busy: overviewTask.busy,
                error: overviewTask.error,
                onLoad: () => void loadOverview(),
              }}
            />
          )}
        </div>
      </div>
    </section>
  );
}
