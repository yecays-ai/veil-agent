import { useEffect, useState } from "react";
import { Bell, Footprints, ChevronLeft, Image as ImageIcon, Trash2 } from "lucide-react";
import type { MobilePushState } from "../../src/mobileTransport";
import { api } from "../../src/liveChat";
import type { BuiltinAppId, DesktopState, LayoutPresetId, ThemeId } from "../model/types";
import { POLAROID_CROP, usePhonePhoto } from "../lib/image-upload";
import { captureTheme, exportThemeFile, importThemeFile, loadNamedPresets, savePresetList, type NamedPreset, type ThemeSnapshot } from "../model/presets";
import { APP_REGISTRY } from "../model/apps";
import { ImageFilePicker, useImageCrop } from "../../src/components/ImagePicker";
import { RangeSliders, useAsyncTask } from "../../src/components/uiPrimitives";
import { PhonePresetButtons, PhoneThemeButtons, PhoneWallpaperBackdrop } from "../shell/PhoneViewportShell";

interface AppearanceSheetProps {
  userName: string;
  theme: ThemeId;
  preset: LayoutPresetId;
  desktopState: DesktopState;
  onApplyTheme: (snapshot: ThemeSnapshot) => Promise<void>;
  wallpaperUrl: string | null;
  hasLocalWallpaper: boolean;
  iconImages?: Partial<Record<BuiltinAppId, string>>;
  wallpaperBlur: number;
  wallpaperScrim: number;
  wallpaperFit?: "cover" | "contain";
  phonePush?: MobilePushState | null;
  onPhonePush?: (enabled: boolean) => void;
  onClose: () => void;
  onSelectTheme: (theme: ThemeId) => void;
  onSelectPreset: (preset: LayoutPresetId) => void;
  onChangeLocalWallpaper: (dataUrl: string | null) => Promise<void>;
  onChangeWallpaperBlur: (blur: number) => void;
  onChangeWallpaperScrim: (scrim: number) => void;
  onOpenWidgetPicker: () => void;
  onOpenView: (view: string) => void;
}

export function AppearanceSheet({
  userName,
  theme,
  preset,
  desktopState,
  onApplyTheme,
  wallpaperUrl,
  hasLocalWallpaper,
  iconImages,
  wallpaperBlur,
  wallpaperScrim,
  wallpaperFit,
  phonePush,
  onPhonePush,
  onClose,
  onSelectTheme,
  onSelectPreset,
  onChangeLocalWallpaper,
  onChangeWallpaperBlur,
  onChangeWallpaperScrim,
  onOpenWidgetPicker,
  onOpenView,
}: AppearanceSheetProps) {
  const [polaroidPhoto, setPolaroidPhoto] = usePhonePhoto("polaroid");
  const [iconId, setIconId] = useState<BuiltinAppId>("messages");
  const [iconPhoto, setIconPhoto] = usePhonePhoto(`icon:${iconId}`, iconImages?.[iconId]);
  const [clearError, setClearError] = useState("");
  const clearPhoto = async (save: (photo: null) => Promise<void>) => {
    setClearError("");
    try { await save(null); }
    catch (error) { setClearError(error instanceof Error ? error.message : "清除失败"); }
  };
  const crop = useImageCrop();
  const [notifMsg, setNotifMsg] = useState("");

  const uploadNotificationIcon = async (dataUrl: string) => {
    await api("/api/mobile/notification-icon", { data: dataUrl.split(",")[1] });
    setNotifMsg("图标已保存，主屏幕图标需重新添加网页。");
  };

  return (
    <div className="app-host">
      <header className="app-host-header">
        <button type="button" className="app-back-btn" onClick={onClose}>
          <ChevronLeft size={20} /><span>桌面</span>
        </button>
        <span className="text-[15px] font-semibold">外观与桌面</span>
        <span className="w-[52px]" />
      </header>

      {crop.dialog}
      {clearError && <p role="alert">{clearError}</p>}
      <div className="imsg-scroll flex flex-col gap-3.5">
        {phonePush && (
          <div className="widget-surface rounded-[22px] p-4 flex flex-col gap-3">
            <div className="flex items-center justify-between gap-3">
              <div className="flex items-center gap-2.5">
                <Bell size={18} className="shrink-0" style={{ color: "var(--veil-accent)" }} />
                <div>
                  <div className="text-[14px] font-semibold">手机消息通知</div>
                  <div className="text-[11.5px] mt-0.5" style={{ color: "var(--veil-ink-secondary)" }}>
                    {phonePush.message || (phonePush.enabled ? "已开启推送，新消息和审批会通知你" : "开启后可在锁屏收到消息通知")}
                  </div>
                </div>
              </div>
              <button
                type="button"
                disabled={phonePush.busy || !phonePush.available}
                onClick={() => onPhonePush?.(!phonePush.enabled)}
                className={`preview-pill shrink-0 !py-[7px] !px-[13px] !text-[12px] disabled:opacity-50 ${phonePush.enabled ? "active" : ""}`}
              >
                {phonePush.busy ? "处理中" : phonePush.enabled ? "已开启" : "开启"}
              </button>
            </div>
            <div className="flex items-center justify-between gap-2.5 pt-2" style={{ borderTop: "1px solid var(--veil-hairline)" }}>
              <div className="text-[12px]" style={{ color: "var(--veil-ink-secondary)" }}>
                {notifMsg || "自定义推送与主屏幕图标"}
              </div>
              <ImageFilePicker
                className="preview-pill shrink-0 !py-[5px] !px-2.5 !text-[12px]"
                label="换通知图标"
                ariaLabel="更换图标"
                onChoose={(file) => void crop.choose(file, { jpeg: true, title: "调整图标", alt: "裁剪图标预览", onSave: uploadNotificationIcon })}
              />
            </div>
          </div>
        )}

        <button type="button" className="widget-surface rounded-[22px] p-4 flex items-center gap-2.5"
          onClick={() => onOpenView("footprints")}>
          <Footprints size={18} style={{ color: "var(--veil-accent)" }} />
          <span className="text-[14px] font-semibold">{userName}’s Footprints</span>
          <span className="ml-auto text-[12px]">iPhone 活动感知 ›</span>
        </button>

        <div className="widget-surface rounded-[22px] p-4 flex flex-col gap-3">
          <div className="flex items-center justify-between">
            <div className="preview-section-label !mb-0">桌面壁纸 · 模糊与透明度</div>
            <div className="flex gap-2">
              <ImageFilePicker
                className="preview-pill !py-[5px] !px-2.5 !text-[12px] inline-flex items-center gap-1"
                label={wallpaperUrl ? "换图" : "上传壁纸"}
                onChoose={(file) => void crop.choose(file, { shape: "portrait", title: "调整壁纸", blur: wallpaperBlur, onBlur: onChangeWallpaperBlur, useOriginal: true, onSave: onChangeLocalWallpaper })}
              />
              {hasLocalWallpaper && (
                <button type="button" className="preview-pill !py-[5px] !px-[9px] !text-[12px] inline-flex items-center gap-1" onClick={() => void clearPhoto(onChangeLocalWallpaper)}>
                  <Trash2 size={12} /><span>清除</span>
                </button>
              )}
            </div>
          </div>

          <div
            className="relative h-[92px] rounded-2xl overflow-hidden flex items-center justify-center"
            style={{ border: "1px solid var(--veil-border)", background: "var(--veil-wallpaper)" }}
          >
            <PhoneWallpaperBackdrop wallpaperUrl={wallpaperUrl} wallpaperBlur={wallpaperBlur} wallpaperScrim={wallpaperScrim} wallpaperFit={wallpaperFit} inset="-16px" />
            <span className="relative z-2 text-[12.5px] font-semibold px-2.5 py-1 rounded-full" style={{ background: "var(--veil-glass-strong)", color: "var(--veil-ink)" }}>
              文字清晰度预览 · 模糊 {wallpaperBlur}px / 柔光 {wallpaperScrim}%
            </span>
          </div>

          <RangeSliders
            mutedLabel
            items={[
              ["背景模糊度", `${wallpaperBlur} px`, 0, 24, wallpaperBlur, onChangeWallpaperBlur],
              ["柔光蒙层透明度（越高字越清楚）", `${wallpaperScrim}%`, 0, 85, wallpaperScrim, onChangeWallpaperScrim],
            ]}
          />
        </div>

        <div className="widget-surface rounded-[22px] p-4 flex items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <div
              className="w-11 h-11 rounded-xl grid place-items-center shrink-0"
              style={{ border: "1px solid var(--veil-border)", background: polaroidPhoto ? `url(${polaroidPhoto}) center/cover` : "var(--veil-surface-muted)", color: "var(--veil-ink-muted)" }}
            >
              {!polaroidPhoto && <ImageIcon size={18} />}
            </div>
            <div>
              <div className="text-[13.5px] font-semibold">拍立得小组件照片</div>
              <div className="text-[11.5px]" style={{ color: "var(--veil-ink-secondary)" }}>也可直接在桌面拍立得右下角点相机更换</div>
            </div>
          </div>
          <div className="flex gap-1.5 shrink-0">
            <ImageFilePicker
              className="preview-pill !py-1.5 !px-[11px] !text-[12px]"
              label={polaroidPhoto ? "换图" : "上传"}
              onChoose={(file) => void crop.choose(file, { ...POLAROID_CROP, onSave: setPolaroidPhoto })}
            />
            {polaroidPhoto && (
              <button type="button" className="preview-pill !py-1.5 !px-[9px] !text-[12px]" onClick={() => void clearPhoto(setPolaroidPhoto)}>清除</button>
            )}
          </div>
        </div>

        <div className="widget-surface rounded-[22px] p-4">
          <div className="preview-section-label">应用图标</div>
          <div className="preview-pill-row">
            <select aria-label="选择应用图标" className="preview-pill" value={iconId} onChange={(e) => setIconId(e.target.value as BuiltinAppId)}>
              {Object.entries(APP_REGISTRY).map(([id, app]) => <option key={id} value={id}>{app.name}</option>)}
            </select>
            <ImageFilePicker
              className="preview-pill text-center"
              label="换图"
              ariaLabel="更换应用图标"
              onChoose={(file) => void crop.choose(file, { outputSize: 192, title: "调整应用图标", alt: "裁剪应用图标预览", onSave: setIconPhoto })}
            />
            {iconPhoto && (
              <button type="button" className="preview-pill" onClick={() => void clearPhoto(setIconPhoto)}>恢复默认</button>
            )}
          </div>
        </div>

        <div className="widget-surface rounded-[22px] p-4">
          <div className="preview-section-label">桌面风格预设（随时可自由拖改）</div>
          <PhonePresetButtons preset={preset} onSelect={onSelectPreset} />
          <NamedThemePresets state={desktopState} onApply={onApplyTheme} />
        </div>

        <div className="widget-surface rounded-[22px] p-4">
          <div className="preview-section-label">主题色（与聊天页双向同步）</div>
          <PhoneThemeButtons theme={theme} onSelect={onSelectTheme} />
        </div>

        <button
          type="button"
          className="preview-pill active w-full !py-[13px] !px-4 !rounded-[18px]"
          onClick={() => { onClose(); onOpenWidgetPicker(); }}
        >
          返回桌面并管理小组件
        </button>

        <button
          type="button"
          className="preview-pill w-full !py-3 !px-4 !rounded-[18px]"
          onClick={() => onOpenView("more")}
        >
          前往 VEIL 统一配置（推送 / 模型 / 聊天全局壁纸）
        </button>
      </div>
    </div>
  );
}


function NamedThemePresets({ state, onApply }: { state: DesktopState; onApply: (snapshot: ThemeSnapshot) => Promise<void> }) {
  const [presets, setPresets] = useState<NamedPreset[]>([]);
  const [name, setName] = useState("");
  const [ready, setReady] = useState(false);
  const [notice, setNotice] = useState("");
  const { busy, error, run } = useAsyncTask(true);
  const load = () => void run(async () => {
    setNotice("");
    setPresets(await loadNamedPresets(state.theme)); setReady(true);
  });
  useEffect(load, []);
  const persist = async (next: NamedPreset[]) => {
    setNotice(""); await savePresetList(next); setPresets(next);
  };
  return <div className="space-y-2 mt-3">
    <div className="preview-section-label">我的预设（{presets.length}/10）</div>
    <div className="flex gap-2">
      <input className="preview-pill min-w-0 flex-1 text-left" aria-label="预设名称" value={name} maxLength={60} placeholder="预设名称" onChange={e => setName(e.target.value)} />
      <button className="preview-pill" type="button" disabled={busy || !ready || !name.trim() || presets.length >= 10}
        onClick={() => void run(async () => {
          await persist([...presets, { id: crypto.randomUUID(), name: name.trim(), snapshot: await captureTheme(state) }]);
          setName(""); setNotice("预设已保存");
        })}>保存当前预设</button>
    </div>
    {presets.map(p => <div className="flex items-center gap-2" key={p.id}>
      <span className="flex-1 text-sm truncate">{p.name}</span>
      <button className="preview-pill" type="button" disabled={busy} aria-label={"应用预设 " + p.name}
        onClick={() => void run(async () => { setNotice(""); await onApply(p.snapshot); setNotice("已应用预设"); })}>应用</button>
      <button className="preview-pill" type="button" disabled={busy} aria-label={"删除预设 " + p.name}
        onClick={() => void run(async () => { await persist(presets.filter(item => item.id !== p.id)); setNotice("预设已删除"); })}>删除</button>
    </div>)}
    <div className="preview-pill-row">
      <button className="preview-pill" disabled={busy} type="button"
        onClick={() => void run(async () => { setNotice(""); exportThemeFile(await captureTheme(state)); })}>导出主题</button>
      <label className="preview-pill">导入主题<input type="file" className="sr-only" aria-label="导入主题" accept=".json,application/json" disabled={busy}
        onChange={e => {
          const file = e.target.files?.[0]; e.target.value = "";
          if (file) void run(async () => { setNotice(""); await onApply(await importThemeFile(file, state.theme)); setNotice("主题已导入"); });
        }} /></label>
    </div>
    {!ready && !busy && <button className="preview-pill" type="button" onClick={load}>重新读取预设</button>}
    {state.legacyDecoration && <p className="text-xs">旧版颜色已兼容；原字体、Dock 图片与圆角等装饰保留在主题文件中，预览沿用当前桌面风格。</p>}
    {error && <p role="alert" className="text-xs">{error}</p>}
    {notice && <p role="status" className="text-xs">{notice}</p>}
  </div>;
}
