import { useState } from "react";
import type { MobilePushState } from "../mobileTransport";
import { api } from "../liveChat";
import type { ThemeId } from "../types/veil";
import { THEME_OPTIONS, type DesktopAppearance } from "./VeilWallpaperLayer";
import {
  CustomCssSection,
  HairlineSwitch,
  RangeSliders,
  VEIL_ACCENT_STYLE,
  VEIL_BUTTON,
  VEIL_MUTED,
  VEIL_PANEL,
  VEIL_PANEL_STYLE,
  WallpaperPickerCard,
  useAsyncTask,
} from "./uiPrimitives";

type ConfigObservation = { status?: string; value?: unknown; source?: string | null };

export type ConfigOverviewEntry = {
  key: string;
  label: string;
  configured?: ConfigObservation;
  effective?: ConfigObservation;
  apply_mode?: string;
  pending_restart?: boolean | null;
  readiness?: string;
  sensitive?: boolean;
};

export type ConfigOverviewState = {
  entries: ConfigOverviewEntry[] | null;
  busy: boolean;
  error: string;
  onLoad: () => void;
};

const CONFIG_SOURCE: Record<string, string> = {
  runtime: "运行时",
  startup: "启动时",
  saved: "用户选择",
  settings_default: "默认选择",
};

const CONFIG_TIMING: Record<string, string> = {
  immediate: "立即",
  next_request: "下一轮",
  next_task: "下次任务",
  restart: "重启",
  unknown: "未核实",
};

function describeConfigObs(entry: ConfigOverviewEntry, obs?: ConfigObservation) {
  if (entry.sensitive || obs?.status === "redacted") return "不显示";
  if (obs?.status === "known") return `${obs.value}（${CONFIG_SOURCE[obs.source || ""] || "来源未核实"}）`;
  return obs?.status === "unset" ? "未设置" : "无法核实";
}

function formatConfigEntry(entry: ConfigOverviewEntry) {
  const ready = entry.readiness === "configured"
    ? "凭据已配置（未探测）"
    : entry.readiness === "missing" ? "缺少凭据" : "凭据未核实";
  return [
    `配置：${describeConfigObs(entry, entry.configured)}`,
    `实际生效：${describeConfigObs(entry, entry.effective)}`,
    `生效时机：${CONFIG_TIMING[entry.apply_mode || ""] || "未核实"}`,
    entry.readiness && ready,
    entry.pending_restart === true && "待重启",
  ].filter(Boolean).join("；");
}

type WindowsApp = { app_id: string; label: string; text_input?: boolean };
type WindowsAppList = Record<"builtin" | "apps" | "candidates", WindowsApp[]>;

function WindowsAppsCard() {
  const [list, setList] = useState<WindowsAppList | null>(null);
  const { busy, error, run } = useAsyncTask(true);
  const load = (change?: { add: string } | { remove: string }) =>
    void run(async () => setList(await api<WindowsAppList>("/api/windows-apps", change)));
  const button = (label: string, click: () => void) => (
    <button type="button" className={VEIL_BUTTON} disabled={busy} onClick={click}>{label}</button>
  );
  const headings = { builtin: "内置软件", apps: "已允许", candidates: "当前可添加" };
  return (
    <section className={VEIL_PANEL} style={VEIL_PANEL_STYLE} aria-label="可操作的软件">
      <div className="flex items-center justify-between gap-2">
        <h2 className="text-sm font-medium">可操作的软件</h2>
        {button(list ? "刷新软件列表" : "查看软件列表", () => load())}
      </div>
      <p className="text-xs mt-1" style={VEIL_MUTED}>先在电脑上打开软件，再为它添加或撤销操作权限。</p>
      {error && <p role="alert">{error}</p>}
      {list && (["builtin", "apps", "candidates"] as const).map((group) => (
        <div key={group} className="mt-3 text-sm">
          <h3>{headings[group]}</h3>
          {!list[group].length && <p className="text-xs" style={VEIL_MUTED}>暂无</p>}
          {list[group].map((app) => (
            <div key={app.app_id} className="flex items-center gap-2 py-1">
              <span className="flex-1">{app.label || app.app_id}</span>
              {group === "apps" && !app.text_input && button("允许普通输入", () => load({ add: app.app_id }))}
              {group === "apps" && button("撤销", () => load({ remove: app.app_id }))}
              {group === "candidates" && button("允许点击和普通输入", () => load({ add: app.app_id }))}
            </div>
          ))}
        </div>
      ))}
    </section>
  );
}

type Props = {
  theme: ThemeId;
  phonePush?: MobilePushState | null;
  onPhonePush?: (enabled: boolean) => void;
  onSelectTheme?: (theme: ThemeId) => void;
  appearance?: DesktopAppearance;
  onChangeAppearance?: (next: DesktopAppearance) => void;
  wallpaperUrl?: string | null;
  onChangeWallpaper?: (dataUrl: string | null) => void;
  configOverview: ConfigOverviewState;
};

export function SettingsAppearanceTab({
  theme,
  phonePush,
  onPhonePush,
  onSelectTheme,
  appearance,
  onChangeAppearance,
  wallpaperUrl,
  onChangeWallpaper,
  configOverview,
}: Props) {
  const patchAppearance = (next: Partial<DesktopAppearance>) => {
    if (appearance) onChangeAppearance?.({ ...appearance, ...next });
  };

  return (
    <div className="space-y-5">
      {phonePush === undefined && <WindowsAppsCard />}
      {phonePush && (
        <div className={`${VEIL_PANEL} flex items-center justify-between gap-3`} style={VEIL_PANEL_STYLE}>
          <div>
            <h2 className="text-sm font-medium">手机通知</h2>
            {phonePush.message && <p className="text-xs mt-1" style={VEIL_MUTED}>{phonePush.message}</p>}
          </div>
          <HairlineSwitch
            checked={phonePush.enabled}
            disabled={phonePush.busy || !phonePush.available}
            ariaLabel="手机通知"
            onChange={() => onPhonePush?.(!phonePush.enabled)}
          />
        </div>
      )}

      <section className={`${VEIL_PANEL} space-y-4`} style={VEIL_PANEL_STYLE}>
        <div>
          <h2 className="text-[14.5px] font-semibold">主题风格</h2>
          <p className="text-[12px] mt-0.5" style={VEIL_MUTED}>切换全站色彩与聊天气泡基调</p>
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
          {THEME_OPTIONS.map((card) => {
            const active = theme === card.id;
            return (
              <button
                key={card.id}
                type="button"
                aria-pressed={active}
                onClick={() => onSelectTheme?.(card.id)}
                className="text-left rounded-[20px] p-3.5 transition-all cursor-pointer veil-press"
                style={{ backgroundColor: "var(--veil-surface)", border: active ? "2px solid var(--veil-accent)" : "1px solid var(--veil-border)" }}
              >
                <div className="h-[74px] rounded-[14px] p-2.5 flex flex-col justify-between mb-3" style={{ backgroundColor: card.bg }}>
                  <div className="flex justify-start">
                    <span
                      className="px-2.5 py-1 rounded-xl text-[10px]"
                      style={{ backgroundColor: card.ai, color: card.ink }}>今天过得怎么样？</span>
                  </div>
                  <div className="flex justify-end">
                    <span
                      className="px-2.5 py-1 rounded-xl text-[10px]"
                      style={{ backgroundColor: card.user, color: card.userInk }}>刚换好新主题 ✨</span>
                  </div>
                </div>
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[13.5px] font-semibold" style={{ color: "var(--veil-ink)" }}>{card.cardName}</span>
                  <span className="w-3 h-3 rounded-full shrink-0" style={{ backgroundColor: card.accent }} />
                </div>
                <p className="text-[11.5px] mt-0.5" style={VEIL_MUTED}>{card.desc}</p>
              </button>
            );
          })}
        </div>
      </section>

      {appearance && onChangeAppearance && (
        <>
          <WallpaperPickerCard
            strong
            className={`${VEIL_PANEL} space-y-4`}
            title="背景图片"
            description="上传自定义背景照片，支持调节透明度与高斯模糊"
            imageUrl={wallpaperUrl || null}
            onChange={(url) => onChangeWallpaper?.(url)}
            blur={appearance.wallpaperBlur}
            onBlur={(wallpaperBlur) => patchAppearance({ wallpaperBlur })}
            uploadLabel="上传背景图"
            replaceLabel="更换背景图"
            clearLabel="清除背景"
          >
            <RangeSliders
              className="grid grid-cols-1 sm:grid-cols-2 gap-4"
              labelClassName="space-y-1.5 text-[12.5px]"
              items={[
                ["背景图可见度", `${Math.round(appearance.wallpaperOpacity * 100)}%`, 15, 100,
                  Math.round(appearance.wallpaperOpacity * 100), (v) => patchAppearance({ wallpaperOpacity: v / 100 }),
                ],
                ["背景模糊度", `${appearance.wallpaperBlur}px`, 0, 24, appearance.wallpaperBlur, (wallpaperBlur) => patchAppearance({ wallpaperBlur })],
              ]}
            />
          </WallpaperPickerCard>

          <section className={`${VEIL_PANEL} space-y-5`} style={VEIL_PANEL_STYLE}>
            <h2 className="text-[14.5px] font-semibold">通透度与阅读偏好</h2>
            <RangeSliders
              className="grid grid-cols-1 sm:grid-cols-2 gap-5"
              labelClassName="space-y-1.5 text-[12.5px]"
              items={[
                ["整体界面不透明度", `${Math.round(appearance.surfaceOpacity * 100)}%`, 55, 98,
                  Math.round(appearance.surfaceOpacity * 100), (v) => patchAppearance({ surfaceOpacity: v / 100 }),
                ],
                ["聊天气泡不透明度", `${Math.round(appearance.bubbleOpacity * 100)}%`, 60, 100,
                  Math.round(appearance.bubbleOpacity * 100), (v) => patchAppearance({ bubbleOpacity: v / 100 }),
                ],
              ]}
            />
            <div
              className="pt-4 flex items-center justify-between gap-3 flex-wrap"
              style={{ borderTop: "1px solid var(--veil-hairline)" }}>
              <div>
                <div className="text-[13px] font-medium">聊天气泡字号</div>
                <div className="text-[11.5px] mt-0.5" style={VEIL_MUTED}>调节聊天正文的阅读大小</div>
              </div>
              <div className="flex items-center gap-1.5 p-1 rounded-full" style={{ backgroundColor: "var(--veil-surface-muted)" }}>
                {([["compact", "紧凑"], ["normal", "标准"], ["large", "舒适"]] as const).map(([id, label]) => (
                  <button
                    key={id}
                    type="button"
                    onClick={() => patchAppearance({ fontSize: id })}
                    className="px-3.5 py-1.5 rounded-full text-[12px] font-medium cursor-pointer transition-colors"
                    style={appearance.fontSize === id ? VEIL_ACCENT_STYLE : { backgroundColor: "transparent", color: "var(--veil-ink-secondary)" }}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>
          </section>

          <CustomCssSection
            className={`${VEIL_PANEL} space-y-3.5`}
            title="全局自定义 CSS"
            description="作用于全站界面；聊天室内的「聊天专属 CSS」可单独覆盖此处样式"
            value={appearance.globalCustomCss}
            onChange={(globalCustomCss) => patchAppearance({ globalCustomCss })}
            presets={[
              ["柔和圆角", ":root { --veil-accent: #b85d77; }\n.veil-glass, .veil-glass-strong { border-radius: 26px; }"],
              ["极简无边框", ".veil-glass, .veil-glass-strong { border-color: transparent !important; }"],
              ["暖纸高对比", ":root { --veil-ink-secondary: color-mix(in srgb, var(--veil-ink) 85%, transparent); }"],
            ]}
            placeholder={"/* 示例：覆盖全局强调色或圆角 */\n:root {\n  /* --veil-accent: #9a7d4f; */\n}"}
          />
        </>
      )}

      <section className={`${VEIL_PANEL} space-y-3`} style={VEIL_PANEL_STYLE}>
        <div className="flex items-center justify-between gap-3">
          <div>
            <h2 className="text-[14.5px] font-semibold">配置总览</h2>
            <p className="text-[12px] mt-0.5" style={VEIL_MUTED}>按需核对当前角色的配置与运行时生效状态</p>
          </div>
          <button
            type="button"
            className={VEIL_BUTTON}
            style={VEIL_PANEL_STYLE}
            disabled={configOverview.busy}
            onClick={configOverview.onLoad}
          >
            {configOverview.entries ? "刷新配置" : "读取配置"}
          </button>
        </div>
        {configOverview.error && (
          <p role="alert" className="text-xs" style={{ color: "var(--veil-danger)" }}>
            {configOverview.error}
          </p>
        )}
        {configOverview.entries && (
          configOverview.entries.length ? (
            <ul className="space-y-2">
              {configOverview.entries.map((entry) => (
                <li key={entry.key} className="rounded-[14px] px-3 py-2 text-xs" style={{ background: "var(--veil-surface-muted)" }}>
                  <strong className="block font-medium">{entry.label}</strong>
                  <p className="mt-0.5" style={VEIL_MUTED}>{formatConfigEntry(entry)}</p>
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-xs" style={VEIL_MUTED}>没有可显示的配置项。</p>
          )
        )}
      </section>
    </div>
  );
}
