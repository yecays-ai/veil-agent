import { useEffect, useState } from "react";
import { Check } from "lucide-react";
import type { Relationship } from "../types/veil";
import { api, patWording } from "../liveChat";
import type { DesktopAppearance } from "./VeilWallpaperLayer";
import type { MobilePushState } from "../mobileTransport";
import { DrawerShell } from "./OverlayShells";
import {
  CustomCssSection,
  HairlineSwitch,
  RangeSliders,
  useAsyncTask,
  VEIL_ACCENT_STYLE,
  VEIL_CARD_STYLE,
  VEIL_MUTED,
  VEIL_PANEL_STYLE,
  WallpaperPickerCard,
} from "./uiPrimitives";

interface ChatSettingsDrawerProps {
  open: boolean;
  mobile?: boolean;
  onClose: () => void;
  showInteraction: boolean;
  onToggleInteraction: (enabled: boolean) => void;
  onNewConversation: () => void;
  newConversationDisabled: boolean;
  peterName: string;
  userName: string;
  relationship: Relationship | null;
  onRelationshipChange: (next: Relationship) => void;
  appearance: DesktopAppearance;
  onChangeAppearance: (next: DesktopAppearance) => void;
  chatWallpaperUrl: string | null;
  onChangeChatWallpaper: (dataUrl: string | null) => void;
  showTranslation?: boolean;
  onToggleTranslation?: () => void;
  onFootprints: () => void;
  phonePush?: MobilePushState | null;
  onPhonePush?: (enabled: boolean) => void;
}

const CHAT_CSS_PRESETS: readonly (readonly [string, string])[] = [
  ["圆润大气泡", ".veil-bubble-user, .veil-bubble-ai {\n  border-radius: 26px !important;\n  padding: 12px 18px !important;\n}"],
  ["柔和边框", ".veil-bubble-user, .veil-bubble-ai {\n  border: 1px solid var(--veil-border) !important;\n}"],
  ["双语译文放大", ".veil-bubble-translation {\n  font-size: 14px !important;\n  opacity: 0.92;\n}"],
];

function SettingInputRow({
  label,
  value,
  placeholder,
  disabled,
  onChange,
  onSave,
}: {
  label: string;
  value: string;
  placeholder: string;
  disabled: boolean;
  onChange: (next: string) => void;
  onSave: () => void;
}) {
  return (
    <div className="space-y-1.5">
      <label className="text-[12px]" style={VEIL_MUTED}>{label}</label>
      <div className="flex gap-2">
        <input
          aria-label={label}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          placeholder={placeholder}
          className="flex-1 min-w-0 rounded-[14px] px-3 py-2 text-[13px] outline-none"
          style={{ ...VEIL_PANEL_STYLE, color: "var(--veil-ink)" }}
        />
        <button
          type="button"
          disabled={disabled}
          onClick={onSave}
          className="px-3.5 py-2 rounded-full text-[12px] font-medium cursor-pointer shrink-0 disabled:opacity-40"
          style={VEIL_ACCENT_STYLE}
        >
          保存
        </button>
      </div>
    </div>
  );
}

export function ChatSettingsDrawer({
  open,
  mobile = false,
  onClose,
  showInteraction,
  onToggleInteraction,
  onNewConversation,
  newConversationDisabled,
  peterName,
  userName,
  relationship,
  onRelationshipChange,
  appearance,
  onChangeAppearance,
  chatWallpaperUrl,
  onChangeChatWallpaper,
  showTranslation,
  onToggleTranslation,
  phonePush,
  onFootprints,
  onPhonePush,
}: ChatSettingsDrawerProps) {
  const [remark, setRemark] = useState("");
  const [signature, setSignature] = useState("");
  const [patText, setPatText] = useState("");
  const [notice, setNotice] = useState("");
  const { busy, error, setError, run } = useAsyncTask();

  useEffect(() => {
    if (!open) return;
    setRemark(relationship?.user.remark || "");
    setSignature(relationship?.user.signature || "");
    setPatText(relationship?.user.pat_text || "");
    setNotice("");
    setError("");
  }, [open, !!relationship, setError]);

  const blocked = !!relationship?.user.blocked;
  const patchAppearance = (next: Partial<DesktopAppearance>) => onChangeAppearance({ ...appearance, ...next });
  const updateRelation = (payload: Record<string, unknown>, okText: string) =>
    void run(async () => {
      setNotice("");
      const res = await api<{ relationship?: Relationship }>("/api/message/action", payload);
      if (res.relationship) onRelationshipChange(res.relationship);
      setNotice(okText);
    });

  return (
    <DrawerShell
      open={open}
      mobileFullPage={mobile}
      onClose={onClose}
      title="聊天设置"
      subtitle={`与 ${peterName} 的聊天设置`}
      ariaLabel="聊天设置"
    >
      <div className="space-y-4">
        {error && <p role="alert" className="text-[12.5px] px-1" style={{ color: "var(--veil-danger)" }}>{error}</p>}
        {notice && (
          <p role="status" className="text-[12.5px] px-1 flex items-center gap-1" style={{ color: "var(--veil-positive)" }}>
            <Check className="w-3.5 h-3.5" />
            <span>{notice}</span>
          </p>
        )}

        {(onToggleTranslation || phonePush) && (
          <section className="rounded-[20px] p-4 space-y-3.5" style={VEIL_CARD_STYLE}>
            <h3 className="text-[13.5px] font-semibold">翻译与手机通知</h3>
            {onToggleTranslation && (
              <div className="flex items-center justify-between gap-3">
                <div>
                  <div className="text-[13px] font-medium">双语译文</div>
                  <p className="text-[11.5px] mt-0.5" style={VEIL_MUTED}>在英文回复下方自动显示中文译文</p>
                </div>
                <HairlineSwitch
                  checked={!!showTranslation}
                  ariaLabel="双语译文"
                  onChange={onToggleTranslation}
                />
              </div>
            )}
            {phonePush && (
              <div className="flex items-center justify-between gap-3 pt-2.5" style={{ borderTop: onToggleTranslation ? "1px solid var(--veil-hairline)" : undefined }}>
                <div className="min-w-0">
                  <div className="text-[13px] font-medium">手机消息通知</div>
                  <p className="text-[11.5px] mt-0.5" style={VEIL_MUTED}>
                    {phonePush.message || (phonePush.enabled ? "已开启锁屏与后台推送通知" : "开启后可收到消息和审批通知")}
                  </p>
                </div>
                <HairlineSwitch
                  checked={phonePush.enabled}
                  disabled={phonePush.busy || !phonePush.available}
                  ariaLabel="手机消息通知"
                  onChange={() => onPhonePush?.(!phonePush.enabled)}
                />
              </div>
            )}
          </section>
        )}

        {phonePush && <button type="button" onClick={onFootprints}
          className="w-full flex items-center justify-between rounded-[20px] p-4 text-sm font-semibold" style={VEIL_CARD_STYLE}>
          {userName}’s Footprints <span style={VEIL_MUTED}>›</span>
        </button>}

        <section className="rounded-[20px] p-4 space-y-3.5" style={VEIL_CARD_STYLE}>
          <div className="flex items-center justify-between">
            <span className="text-[13.5px] font-semibold">互动通知</span>
            <HairlineSwitch ariaLabel="互动通知" checked={showInteraction} onChange={() => onToggleInteraction(!showInteraction)} />
          </div>
          <button type="button" disabled={newConversationDisabled} onClick={onNewConversation} className="text-[13px] cursor-pointer disabled:opacity-40" style={VEIL_ACCENT_STYLE}>新对话</button>
        </section>
        <section className="rounded-[20px] p-4 space-y-3.5" style={VEIL_CARD_STYLE}>
          <h3 className="text-[13.5px] font-semibold">备注与称呼</h3>
          <SettingInputRow
            label={`我给 ${peterName} 的备注名`}
            value={remark}
            placeholder="留空则显示角色原名"
            disabled={busy}
            onChange={setRemark}
            onSave={() => updateRelation({ action: "remark", value: remark.trim() }, "备注名已保存")}
          />
          <SettingInputRow
            label="我的个性签名"
            value={signature}
            placeholder="写一句签名…"
            disabled={busy}
            onChange={setSignature}
            onSave={() => updateRelation({ action: "signature", value: signature.trim() }, "签名已保存")}
          />
        </section>

        <section className="rounded-[20px] p-4 space-y-2.5" style={VEIL_CARD_STYLE}>
          <h3 className="text-[13.5px] font-semibold">拍一拍</h3>
          <p className="text-[12px]" style={VEIL_MUTED}>
            双击头像触发 · 发出：你{patWording(relationship?.character.pat_text || "", userName, peterName)}
          </p>
          <p className="text-[12px]" style={VEIL_MUTED}>收到：{peterName}{patWording(patText, peterName, userName)} · 不填写发起者，{"{name}"} 是我的名字。</p>
          <SettingInputRow
            label="我的拍一拍文案"
            value={patText}
            placeholder="例如：揉了揉{name}的脑袋"
            disabled={busy}
            onChange={setPatText}
            onSave={() => updateRelation({ action: "pat_text", value: patText.trim() }, "拍一拍文案已保存")}
          />
        </section>

        <WallpaperPickerCard
          title="聊天专属背景"
          description="图片仅覆盖聊天页；模糊程度与全局共享"
          imageUrl={chatWallpaperUrl}
          onChange={onChangeChatWallpaper}
          blur={appearance.wallpaperBlur}
          onBlur={(wallpaperBlur) => patchAppearance({ wallpaperBlur })}
          uploadLabel="上传"
          replaceLabel="更换"
          clearLabel="恢复全局"
          previewHeight="h-[88px]"
        />

        <section className="rounded-[20px] p-4 space-y-3" style={VEIL_CARD_STYLE}>
          <h3 className="text-[13.5px] font-semibold">背景模糊与透明度（全局共享）</h3>
          <RangeSliders
            mutedLabel
            items={[
              [
                "背景模糊度", `${Math.round(appearance.wallpaperBlur)} px`, 0, 24,
                appearance.wallpaperBlur, (wallpaperBlur) => patchAppearance({ wallpaperBlur }),
              ],
              [
                "背景显示浓度", `${Math.round(appearance.wallpaperOpacity * 100)}%`, 10, 95,
                Math.round(appearance.wallpaperOpacity * 100), (v) => patchAppearance({ wallpaperOpacity: v / 100 }),
              ],
              [
                "消息气泡不透明度", `${Math.round(appearance.bubbleOpacity * 100)}%`, 55, 100,
                Math.round(appearance.bubbleOpacity * 100), (v) => patchAppearance({ bubbleOpacity: v / 100 }),
              ],
            ]}
          />
        </section>

        <CustomCssSection
          title="聊天专属 CSS"
          description="仅作用于聊天页，自动覆盖全局自定义 CSS"
          value={appearance.chatCustomCss}
          onChange={(chatCustomCss) => patchAppearance({ chatCustomCss })}
          presets={CHAT_CSS_PRESETS}
          placeholder={"/* 仅影响聊天室，覆盖全局样式 */\n.veil-bubble-user {\n  /* border-radius: 24px; */\n}"}
        />

        <section className="rounded-[20px] p-4 flex items-center justify-between gap-3" style={VEIL_CARD_STYLE}>
          <div>
            <h3 className="text-[13.5px] font-semibold" style={{ color: blocked ? "var(--veil-danger)" : "var(--veil-ink)" }}>
              拉黑 {peterName}
            </h3>
            <p className="text-[11.5px] mt-0.5" style={VEIL_MUTED}>开启后将拒收对方消息，随时可以解除</p>
          </div>
          <HairlineSwitch
            checked={blocked}
            disabled={busy || !relationship}
            danger
            ariaLabel={`拉黑 ${peterName}`}
            onChange={() => updateRelation({ action: "block", blocked: !blocked }, !blocked ? "已拉黑对方" : "已解除拉黑")}
          />
        </section>
      </div>
    </DrawerShell>
  );
}
