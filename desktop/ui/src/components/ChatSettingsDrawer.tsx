import { useEffect, useState } from "react";
import { Check } from "lucide-react";
import type { Relationship } from "../types/veil";
import { api, type Snapshot } from "../liveChat";
import type { DesktopAppearance } from "./VeilWallpaperLayer";
import type { MobilePushState } from "../mobileTransport";
import { DrawerShell, ModalShell } from "./OverlayShells";
import { AppearanceControls } from "./AppearanceControls";
import { errorMessage, HairlineSwitch, useAsyncTask, VEIL_PANEL_STYLE } from "./uiPrimitives";

type Directive = { text: string; max_chars: number };
const loadDirective = () => api<Directive>("/api/peter-page", { action: "load_response_directive" });

interface ChatSettingsDrawerProps {
  open: boolean;
  mobile: boolean;
  onClose: () => void;
  showInteraction: boolean;
  onToggleInteraction: (enabled: boolean) => void;
  showPet?: boolean;
  onTogglePet: () => void;
  onNewConversation: () => void;
  newConversationDisabled: boolean;
  peterName: string;
  relationship: Relationship | null;
  onRelationshipChange: (next: Relationship) => void;
  appearance: DesktopAppearance;
  onChangeAppearance: (next: DesktopAppearance) => void;
  chatWallpaperUrl: string | null;
  onChangeChatWallpaper: (dataUrl: string | null) => void;
  showTranslation: boolean;
  onToggleTranslation: () => void;
  characterStyle: boolean;
  temporaryCss: Snapshot["chat_appearance"];
  onCharacterStyle: (enabled: boolean) => void;
  phonePush?: MobilePushState | null;
  onPhonePush?: (enabled: boolean) => void;
}

export function ChatSettingsDrawer({
  open,
  mobile,
  onClose,
  showInteraction,
  onToggleInteraction,
  showPet,
  onTogglePet,
  onNewConversation,
  newConversationDisabled,
  peterName,
  relationship,
  onRelationshipChange,
  appearance,
  onChangeAppearance,
  chatWallpaperUrl,
  onChangeChatWallpaper,
  showTranslation,
  onToggleTranslation,
  characterStyle,
  temporaryCss,
  onCharacterStyle,
  phonePush,
  onPhonePush,
}: ChatSettingsDrawerProps) {
  const [edits, setEdits] = useState<Partial<Record<"remark" | "signature" | "pat_text", string>>>({});
  const fieldValue = (field: keyof typeof edits) => edits[field] ?? relationship?.user[field] ?? "";
  const [directive, setDirective] = useState<(Directive & { draft?: string; conflict?: boolean }) | null>(null);
  const directiveDraft = directive?.draft ?? directive?.text ?? "";
  const [notice, setNotice] = useState("");
  const [confirmBlock, setConfirmBlock] = useState(false);
  const { busy, error, setError, run } = useAsyncTask();

  useEffect(() => {
    if (!open) return;
    setEdits({});
    setNotice("");
    setError("");
    setConfirmBlock(false);
    setDirective(null);
    let alive = true;
    loadDirective().then((saved) => {
      if (alive) setDirective(saved);
    }).catch((e) => { if (alive) setError(errorMessage(e)); });
    return () => { alive = false; };
  }, [open, setError]);

  const saveDirective = () => void run(async () => {
    if (!directive) return;
    setNotice("");
    try {
      const saved = await api<Directive>("/api/peter-page", {
        action: "save_response_directive", text: directiveDraft, previous_text: directive.text,
      });
      setDirective(saved);
      setNotice("Response Directive 已保存");
    } catch (e) {
      if ((e as { status?: number }).status !== 409) throw e;
      const latest = await loadDirective();
      setDirective({ ...latest, draft: directiveDraft, conflict: true });
    }
  });

  const blocked = !!relationship?.user.blocked;
  const updateRelation = (payload: { action: "block"; blocked: boolean } | { action: keyof typeof edits; value: string }, okText: string) =>
    void run(async () => {
      setNotice("");
      const res = await api<{ relationship?: Relationship }>("/api/message/action", payload);
      if (res.relationship) {
        onRelationshipChange(res.relationship);
        const field = payload.action;
        if (field !== "block") setEdits((old) => old[field]?.trim() === payload.value ? { ...old, [field]: undefined } : old);
      }
      setNotice(okText);
    });

  function relationField(field: keyof typeof edits, label: string, placeholder: string, saved: string) {
    const value = fieldValue(field);
    return (
      <div className="space-y-1.5">
        <label htmlFor={`chat-${field}`} className="text-[12px] text-ink-muted">{label}</label>
        <div className="flex gap-2">
          <input
            id={`chat-${field}`}
            aria-label={label}
            value={value}
            onChange={(e) => setEdits({ ...edits, [field]: e.target.value })}
            placeholder={placeholder}
            className="flex-1 min-w-0 rounded-[14px] px-3 py-2 text-[13px] outline-none"
            style={{ ...VEIL_PANEL_STYLE, color: "var(--veil-ink)" }}
          />
          <button
            type="button"
            disabled={busy}
            onClick={() => updateRelation({ action: field, value: value.trim() }, saved)}
            className="px-3.5 py-2 rounded-full text-[12px] font-medium cursor-pointer shrink-0 disabled:opacity-40 bg-accent text-accent-ink"
          >
            保存
          </button>
        </div>
      </div>
    );
  }

  return (
    <>
    <DrawerShell
      open={open}
      mobileFullPage={mobile}
      onClose={() => { if (!confirmBlock) onClose(); }}
      title="聊天设置"
    >
      <div className="space-y-4">
        {error && <p role="alert" className="text-[12.5px] px-1 text-danger">{error}</p>}
        {notice && (
          <p role="status" className="text-[12.5px] px-1 flex items-center gap-1" style={{ color: "var(--veil-positive)" }}>
            <Check className="w-3.5 h-3.5" />
            <span>{notice}</span>
          </p>
        )}

        <section className="rounded-[20px] p-4 space-y-3 veil-card">
          <div className="flex items-center justify-between gap-3">
            <span className="text-[13px] font-medium">双语译文</span>
            <HairlineSwitch checked={showTranslation} ariaLabel="双语译文" onChange={onToggleTranslation} />
          </div>
          {phonePush && (
            <div className="flex items-center justify-between gap-3 pt-3 border-t border-hairline">
              <div className="min-w-0">
                <div className="text-[13px] font-medium">手机消息通知</div>
                {phonePush.message && <p className="text-[11.5px] mt-0.5 text-ink-muted">{phonePush.message}</p>}
              </div>
              <HairlineSwitch
                checked={phonePush.enabled}
                disabled={phonePush.busy || !phonePush.available}
                ariaLabel="手机消息通知"
                onChange={() => onPhonePush?.(!phonePush.enabled)}
              />
            </div>
          )}
          <div className="flex items-center justify-between gap-3 pt-3 border-t border-hairline">
            <span className="text-[13px] font-medium">互动通知</span>
            <HairlineSwitch ariaLabel="互动通知" checked={showInteraction} onChange={() => onToggleInteraction(!showInteraction)} />
          </div>
          {showPet !== undefined && (
            <div className="flex items-center justify-between gap-3 pt-3 border-t border-hairline">
              <span className="text-[13px] font-medium">聊天桌宠</span>
              <HairlineSwitch ariaLabel="聊天桌宠" checked={showPet} onChange={onTogglePet} />
            </div>
          )}
        </section>

        <section className="rounded-[20px] p-4 space-y-3 veil-card">
          {relationField("remark", "备注名", peterName, "备注名已保存")}
          {relationField("signature", "个性签名", "未设置", "签名已保存")}
          {relationField("pat_text", "拍一拍", "拍了拍{name}", "拍一拍已保存")}
        </section>

        <section className="rounded-[20px] p-4 space-y-2.5 veil-card">
          <h3 className="text-[13.5px] font-semibold">Response Directive</h3>
          <textarea
            aria-label="Response Directive"
            value={directiveDraft}
            onChange={(e) => directive && setDirective({ ...directive, draft: e.target.value })}
            maxLength={directive?.max_chars}
            disabled={!directive || busy}
            rows={4}
            placeholder="留空关闭"
            className="w-full rounded-[14px] px-3 py-2 text-[13px] leading-relaxed resize-y"
            style={{ ...VEIL_PANEL_STYLE, color: "var(--veil-ink)" }}
          />
          {directive?.conflict && <div role="alert" className="text-[12px] text-ink-secondary space-y-1">
            <p>另一端已更新。上方保留了你的草稿，当前生效的内容如下。</p>
            <p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{directive.text || "已清空"}</p>
          </div>}
          <div className="flex justify-end gap-3">
            {directive?.conflict && <button type="button" disabled={busy} className="text-[12px] text-accent cursor-pointer"
              onClick={() => setDirective({ text: directive.text, max_chars: directive.max_chars })}>使用最新内容</button>}
            <button
              type="button"
              disabled={busy || !directive || directiveDraft.trim() === directive.text}
              onClick={saveDirective}
              className="px-3.5 py-2 rounded-full text-[12px] font-medium cursor-pointer disabled:opacity-40 bg-accent text-accent-ink"
            >{directive?.conflict ? "用草稿覆盖" : "保存"}</button>
          </div>
        </section>

        <section className="rounded-[20px] p-4 space-y-3 veil-card">
          <div className="flex items-center justify-between gap-3">
            <span className="text-[13px] font-medium">{peterName} 的临时 CSS</span>
            <HairlineSwitch ariaLabel="临时聊天装饰" checked={characterStyle} onChange={() => onCharacterStyle(!characterStyle)} />
          </div>
          {temporaryCss && <div className="pt-3 border-t border-hairline space-y-2">
            <div className="flex items-center justify-between gap-2">
              <span className="text-[12px] text-ink-muted">临时样式生效中</span>
              <button type="button" disabled={busy} className="shrink-0 px-3 py-1.5 rounded-full text-[12px] font-medium bg-accent text-accent-ink cursor-pointer disabled:opacity-40"
                onClick={() => void run(async () => {
                  setNotice("");
                  await api("/api/message/action", { action: "clear_chat_css", expires_at: temporaryCss.expires_at });
                  setNotice("已恢复你的聊天样式");
                })}>一键恢复</button>
            </div>
            <details className="text-[12px]">
              <summary className="cursor-pointer text-ink-secondary">查看 CSS</summary>
              <pre className="mt-2 max-h-48 overflow-auto whitespace-pre-wrap [overflow-wrap:anywhere] select-text">{temporaryCss.css}</pre>
            </details>
          </div>}
        </section>
        <AppearanceControls
          chat
          appearance={appearance}
          onChangeAppearance={onChangeAppearance}
          wallpaperUrl={chatWallpaperUrl}
          onChangeWallpaper={onChangeChatWallpaper}
        />

        <div className="space-y-2.5 pt-1">
          <button
            type="button"
            disabled={newConversationDisabled}
            onClick={onNewConversation}
            className="w-full py-3 rounded-[20px] veil-card text-[13.5px] font-medium text-center cursor-pointer transition-colors hover:brightness-[0.98] disabled:opacity-40 text-accent"
          >
            新对话
          </button>
          <button
            type="button"
            disabled={busy || !relationship}
            aria-label={blocked ? `解除拉黑 ${peterName}` : `拉黑 ${peterName}`}
            onClick={() => setConfirmBlock(true)}
            className="w-full py-3 rounded-[20px] veil-card text-[13.5px] font-medium text-center cursor-pointer transition-colors hover:brightness-[0.98] disabled:opacity-40"
            style={{ color: blocked ? "var(--veil-ink)" : "var(--veil-danger)" }}
          >
            {blocked ? `解除拉黑 ${peterName}` : `拉黑 ${peterName}`}
          </button>
        </div>
      </div>
    </DrawerShell>
    <ModalShell
      open={confirmBlock}
      onClose={() => !busy && setConfirmBlock(false)}
      ariaLabel={blocked ? `解除拉黑 ${peterName}` : `拉黑 ${peterName}`}
      maxWidth="max-w-[320px]"
      zIndex="z-[90]"
      role="alertdialog"
    >
      <h2 className="text-base font-medium">{blocked ? `解除拉黑 ${peterName}？` : `拉黑 ${peterName}？`}</h2>
      {!blocked && <p className="mt-2 text-sm text-ink-muted">拉黑后将不再接收对方消息。</p>}
      <div className="flex justify-end gap-2 mt-5">
        <button type="button" disabled={busy} onClick={() => setConfirmBlock(false)} className="px-4 py-2 rounded-full text-sm cursor-pointer">
          取消
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => {
            setConfirmBlock(false);
            updateRelation({ action: "block", blocked: !blocked }, !blocked ? "已拉黑对方" : "已解除拉黑");
          }}
          className={`px-4 py-2 rounded-full text-sm cursor-pointer disabled:opacity-40 ${blocked ? "bg-accent-soft text-accent" : "text-danger bg-surface-muted"}`}
        >
          {blocked ? "解除拉黑" : "确认拉黑"}
        </button>
      </div>
    </ModalShell>
    </>
  );
}
