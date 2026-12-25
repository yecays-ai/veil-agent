import type { Relationship } from "../types/veil";
import { useEffect, useState, type ComponentPropsWithoutRef } from "react";
import { api, patWording } from "../liveChat";
import { SparkFlameIcon } from "./icons/VeilIcons";
import { PROFILE_COVER } from "./VeilWallpaperLayer";
import { ImageFilePicker, loadImage, resizeImageToDataUrl, squareImage } from "./ImagePicker";
import {
  UnderlineTabs,
  VEIL_ACCENT_STYLE,
  VEIL_MUTED,
  VEIL_PANEL_STYLE,
  errorMessage,
  useAsyncTask,
  useStoredString,
} from "./uiPrimitives";

/** Profiles backed by VEIL’s existing identity and interaction records. */
type PageSection = { text: string; versions?: { name: string; time: number }[] };
type PersonaPage = {
  persona: PageSection;
  background: PageSection;
  user_persona?: PageSection | null;
  identity_reference?: { description: string; has_image: boolean; data_uri?: string };
};
type EditKind = "persona" | "background" | "user_persona" | "remark" | "signature" | "pat_text" | "identity_reference";

export interface LiveProfileProps {
  userName: string;
  peterName: string;
  peterAvatarUrl?: string | null;
  daysTogether?: number;
  streakDays?: number;
  streakLitToday?: boolean;
  onAvatarChange?: (url: string | null) => void;
  relationship: Relationship | null;
  onRelationshipChange: (next: Relationship) => void;
  onOpenChat?: () => void;
  onOpenFavorites?: () => void;
  onOpenMemoryCognition?: () => void;
}

const ACTION_CLASS = "px-4 py-2 rounded-full text-[12.5px] font-medium cursor-pointer";
const SURFACE_STYLE = { ...VEIL_PANEL_STYLE, color: "var(--veil-ink)" };
const COVER_CHIP_STYLE = {
  backgroundColor: "color-mix(in srgb, var(--veil-shell-solid) 78%, transparent)",
  border: "1px solid var(--veil-border)",
};
const ACTION_STYLES = {
  surface: SURFACE_STYLE,
  accent: VEIL_ACCENT_STYLE,
  plain: undefined,
  danger: { ...SURFACE_STYLE, color: "var(--veil-danger)" },
};
const CHARACTER_TABS = [["persona", "角色设定"], ["chat-settings", "聊天设置"]] as const;
const HISTORY_LABELS = { persona: "人设", background: "背景资料", user_persona: "关于我" } as const;

function ProfileAction({
  variant = "surface",
  ...props
}: ComponentPropsWithoutRef<"button"> & { variant?: keyof typeof ACTION_STYLES }) {
  return <button type="button" className={ACTION_CLASS} style={ACTION_STYLES[variant]} {...props} />;
}

export function LiveProfileView({
  member = "character",
  userName,
  peterName,
  peterAvatarUrl,
  daysTogether = 0,
  streakDays = 0,
  streakLitToday = false,
  onAvatarChange,
  relationship,
  onRelationshipChange,
  onOpenChat,
  onOpenFavorites,
  onOpenMemoryCognition,
}: LiveProfileProps & { member?: "user" | "character" }) {
  const [page, setPage] = useState<PersonaPage | null>(null);
  const [localAvatar, setLocalAvatar] = useState(peterAvatarUrl);
  useEffect(() => setLocalAvatar(peterAvatarUrl), [peterAvatarUrl]);
  const [coverPhoto, setCoverPhoto] = useStoredString(`veil.profile.cover.${member}`);
  const [loadError, setLoadError] = useState("");
  const [edit, setEdit] = useState<EditKind | null>(null);
  const [draft, setDraft] = useState("");
  const [confirmBlock, setConfirmBlock] = useState(false);
  const [tab, setTab] = useState<"persona" | "chat-settings">("persona");
  const task = useAsyncTask(true);

  useEffect(() => {
    let alive = true;
    api<PersonaPage>("/api/peter-page")
      .then((v) => {
        if (alive) {
          setPage(v);
          setLoadError("");
        }
      })
      .catch((e) => {
        if (alive) setLoadError(errorMessage(e));
      });
    return () => {
      alive = false;
    };
  }, []);

  const side = relationship?.[member];
  const name = member === "user" ? userName : peterName;
  const displayName = member === "character" ? relationship?.user.remark || name : name;
  const otherName = member === "user" ? peterName : userName;

  const begin = (kind: EditKind, value: string) => {
    setDraft(value);
    task.setError("");
    setEdit(kind);
  };

  const changeRelationship = async (body: Record<string, unknown>) => {
    const result = await api<{ relationship: Relationship }>("/api/message/action", body);
    onRelationshipChange(result.relationship);
  };
  const changePage = async (body: Record<string, unknown>) => setPage(await api<PersonaPage>("/api/peter-page", body));
  const updatePage = (body: Record<string, unknown>) => task.run(() => changePage(body));
  const updateRelationship = (body: Record<string, unknown>) =>
    task.run(async () => {
      await changeRelationship(body);
      setConfirmBlock(false);
    });

  function save() {
    if (!edit) return;
    return task.run(async () => {
      if (edit === "remark" || edit === "signature" || edit === "pat_text") {
        await changeRelationship({ action: edit, value: draft });
      } else {
        await changePage(
          edit === "identity_reference"
            ? { action: "save_identity_reference", description: draft }
            : { action: `save_${edit}`, text: draft },
        );
      }
      setEdit(null);
    });
  }

  function chooseIdentity(file: File | undefined) {
    if (!file) return;
    if (file.size > 5 * 1024 * 1024 || !["image/jpeg", "image/png", "image/webp"].includes(file.type)) {
      task.setError("请选择不超过 5 MB 的 PNG、JPEG 或 WebP 图片");
      return;
    }
    const reader = new FileReader();
    reader.onload = () => void updatePage({ action: "save_identity_reference", image_data_uri: reader.result });
    reader.onerror = () => task.setError("图片读取失败");
    reader.readAsDataURL(file);
  }

  function chooseAvatar(file: File) {
    if (!window.veilDesktop.saveAvatar) return task.setError("当前窗口暂不支持修改头像");
    void task.run(async () => {
      let source: Awaited<ReturnType<typeof loadImage>> | undefined;
      try {
        source = await loadImage(file, 8);
        const { image } = source;
        const size = Math.min(image.naturalWidth, image.naturalHeight);
        const data = squareImage(image, image.naturalWidth / 2, image.naturalHeight / 2, size, "image/png", 256);
        await window.veilDesktop.saveAvatar!(data);
        setLocalAvatar(data);
        onAvatarChange?.(data);
      } finally {
        if (source) URL.revokeObjectURL(source.url);
      }
    });
  }

  function resetAvatar() {
    void task.run(async () => {
      if (!(await window.veilDesktop.clearAvatar?.())) throw Error("头像没有恢复");
      setLocalAvatar(null);
      onAvatarChange?.(null);
    });
  }

  const editable = (label: string, kind: EditKind, value: string, multiline = true) => (
    <section className="space-y-3">
      <div className="flex items-center justify-between gap-3">
        <h2 className="text-[15.5px] font-semibold">{label}</h2>
        {edit !== kind && (
          <button type="button" className="text-[12px] cursor-pointer" style={{ color: "var(--veil-accent)" }} onClick={() => begin(kind, value)}>
            编辑
          </button>
        )}
      </div>
      {edit === kind ? (
        <div className="space-y-3">
          {multiline ? (
            <textarea
              aria-label={label}
              rows={8}
              className="w-full rounded-[18px] p-3 text-[13.5px] leading-relaxed resize-y"
              style={SURFACE_STYLE}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
            />
          ) : (
            <input
              aria-label={label}
              className="w-full rounded-[14px] p-3 text-[13.5px]"
              style={SURFACE_STYLE}
              value={draft}
              maxLength={kind === "identity_reference" ? 500 : 200}
              onChange={(e) => setDraft(e.target.value)}
            />
          )}
          <div className="flex justify-end gap-2">
            <ProfileAction variant="plain" disabled={task.busy} onClick={() => setEdit(null)}>取消</ProfileAction>
            <ProfileAction variant="accent" disabled={task.busy} onClick={() => void save()}>保存</ProfileAction>
          </div>
        </div>
      ) : (
        <p className="whitespace-pre-wrap text-[13.5px] leading-[1.7]" style={{ color: "var(--veil-ink-secondary)" }}>
          {value || "还没有填写"}
        </p>
      )}
    </section>
  );

  const history = (section: keyof typeof HISTORY_LABELS) => {
    const versions = page?.[section]?.versions;
    if (!versions?.length) return null;
    const self = section === "user_persona";
    return (
      <details key={section} className="text-[13px]" style={self ? undefined : { color: "var(--veil-ink-secondary)" }}>
        <summary className="cursor-pointer">{HISTORY_LABELS[section]}的历史版本</summary>
        <div className="mt-3 space-y-2">
          {versions.map((version) => (
            <div key={version.name} className={self ? "flex justify-between" : "flex items-center justify-between"}>
              <span>{new Date(version.time * 1000).toLocaleString()}</span>
              <button
                type="button"
                disabled={task.busy}
                onClick={() => {
                  if (window.confirm("恢复这个版本？当前内容会先保存。")) {
                    void updatePage({ action: "restore", section, version: version.name });
                  }
                }}
              >
                恢复
              </button>
            </div>
          ))}
        </div>
      </details>
    );
  };

  return (
    <div className="flex-1 min-h-0 overflow-y-auto veil-scroll relative z-10">
      <div className="max-w-[900px] mx-auto px-8 pb-16 pt-4">
        <div
          className="relative w-full h-[176px] rounded-[26px] overflow-hidden"
          style={coverPhoto ? { backgroundImage: `url("${coverPhoto}")`, backgroundSize: "cover", backgroundPosition: "center" } : { background: PROFILE_COVER }}
        >
          <div
            className="absolute inset-0 pointer-events-none"
            style={{ background: "linear-gradient(180deg, rgba(0,0,0,.04), color-mix(in srgb,var(--veil-shell-solid) 36%,transparent))" }}
          />
          <div className="absolute top-3 right-3 z-10 flex items-center gap-1.5">
            <ImageFilePicker
              className="px-3 py-1.5 rounded-full text-[11.5px] font-medium cursor-pointer backdrop-blur-md transition-opacity hover:opacity-95"
              style={{ ...COVER_CHIP_STYLE, color: "var(--veil-ink)" }}
              label="上传封面"
              accept="image/*"
              onChoose={(file) => void resizeImageToDataUrl(file, 8, 1400, 0.86).then(setCoverPhoto).catch(() => {})}
            />
            {coverPhoto && (
              <button
                type="button"
                onClick={() => setCoverPhoto(null)}
                className="px-2.5 py-1.5 rounded-full text-[11.5px] cursor-pointer backdrop-blur-md transition-opacity hover:opacity-95"
                style={{ ...COVER_CHIP_STYLE, color: "var(--veil-ink-secondary)" }}
              >
                恢复默认
              </button>
            )}
          </div>
        </div>

        <div className="px-5 -mt-10 relative">
          <div className="flex items-end justify-between gap-4">
            {member === "character" && localAvatar ? (
              <img src={localAvatar} alt="" className="w-20 h-20 rounded-[24px] object-cover" style={{ border: "4px solid var(--veil-shell-solid)" }} />
            ) : (
              <div className="w-20 h-20 rounded-[24px] grid place-items-center text-[24px]" style={{ ...SURFACE_STYLE, border: "4px solid var(--veil-shell-solid)" }}>
                {name.slice(0, 1)}
              </div>
            )}
            <div className="flex gap-2">
              {member === "character" && window.veilDesktop.saveAvatar && (
                <ImageFilePicker className={ACTION_CLASS} style={SURFACE_STYLE} label="更换头像" disabled={task.busy} accept="image/*" onChoose={chooseAvatar} />
              )}
              {member === "character" && localAvatar && window.veilDesktop.clearAvatar && (
                <ProfileAction disabled={task.busy} onClick={resetAvatar}>恢复默认头像</ProfileAction>
              )}
              {member === "character" && onOpenChat && <ProfileAction variant="accent" onClick={onOpenChat}>发消息</ProfileAction>}
              {member === "user" && onOpenFavorites && <ProfileAction onClick={onOpenFavorites}>收藏</ProfileAction>}
            </div>
          </div>

          <div className="mt-3.5 flex items-center gap-2 flex-wrap">
            <h1 className="font-editorial text-[26px] font-medium leading-tight">{displayName}</h1>
            {displayName !== name && <span className="text-[12px]" style={VEIL_MUTED}>({name})</span>}
            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px]" style={{ background: "var(--veil-accent-soft)", color: "var(--veil-accent)" }}>
              <SparkFlameIcon className="w-3 h-3" active={streakLitToday} />
              {streakDays}
            </span>
          </div>
          {daysTogether > 0 && <p className="mt-1 text-[12px]" style={VEIL_MUTED}>在一起第 {daysTogether} 天</p>}
          <p className="mt-2.5 text-[13.5px]" style={{ color: "var(--veil-ink-secondary)" }}>
            {side ? side.signature || "还没有签名" : ""}
          </p>
        </div>

        {member === "character" && (
          <div className="px-5 mt-7" style={{ borderBottom: "1px solid var(--veil-hairline)" }}>
            <UnderlineTabs tabs={CHARACTER_TABS} active={tab} onSelect={setTab} className="flex gap-7" />
          </div>
        )}

        {(loadError || task.error) && (
          <p role="alert" className="px-5 mt-4 text-[12px]" style={{ color: "var(--veil-danger)" }}>
            {[loadError, task.error].filter(Boolean).join(" · ")}
          </p>
        )}

        <div className="px-5 pt-8 space-y-9">
          {member === "character" && tab === "persona" && page && (
            <>
              {editable("个性", "persona", page.persona?.text || "")}
              {editable("背景资料", "background", page.background?.text || "")}
              {(["persona", "background"] as const).map(history)}
              {page.identity_reference && (
                <section className="space-y-3">
                  <h2 className="text-[15.5px] font-semibold">形象参考</h2>
                  {page.identity_reference.data_uri && (
                    <img className="max-h-44 rounded-2xl object-contain" src={page.identity_reference.data_uri} alt="形象参考图" />
                  )}
                  {editable("形象描述", "identity_reference", page.identity_reference.description || "", false)}
                  <div className="flex gap-2">
                    <ImageFilePicker className={ACTION_CLASS} style={SURFACE_STYLE} label="选择参考图" accept="image/png,image/jpeg,image/webp" onChoose={chooseIdentity} />
                    {page.identity_reference.has_image && (
                      <ProfileAction
                        disabled={task.busy}
                        onClick={() => {
                          if (window.confirm("移除参考图？")) void updatePage({ action: "save_identity_reference", remove_image: true });
                        }}
                      >
                        移除
                      </ProfileAction>
                    )}
                  </div>
                </section>
              )}
              {onOpenMemoryCognition && <ProfileAction onClick={onOpenMemoryCognition}>记忆与认知</ProfileAction>}
            </>
          )}

          {member === "user" && page && (
            <>
              {editable("关于我", "user_persona", page.user_persona?.text || "")}
              {history("user_persona")}
            </>
          )}

          {relationship && member === "user" && (
            <>
              {editable("我的签名", "signature", relationship.user.signature, false)}
              {editable("我的拍一拍", "pat_text", relationship.user.pat_text, false)}
              <p className="text-[12px]" style={VEIL_MUTED}>收到：{peterName}{patWording(edit === "pat_text" ? draft : relationship.user.pat_text, peterName, userName)} · 不填写发起者，{"{name}"} 是我的名字。</p>
              {relationship.character.remark && (
                <p className="text-[12px]" style={VEIL_MUTED}>{otherName} 给我的备注：{relationship.character.remark}</p>
              )}
            </>
          )}

          {relationship && member === "character" && tab === "chat-settings" && (
            <>
              {editable("备注名", "remark", relationship.user.remark, false)}
              <section className="space-y-3">
                <h2 className="text-[15.5px] font-semibold">拍一拍</h2>
                <p className="text-[13px]" style={VEIL_MUTED}>预览：你{patWording(relationship.character.pat_text, userName, name)}</p>
                <ProfileAction disabled={task.busy} onClick={() => void updateRelationship({ action: "pat" })}>
                  拍一拍 {displayName}
                </ProfileAction>
              </section>
              <section className="space-y-3">
                <h2 className="text-[15.5px] font-semibold">拉黑</h2>
                {relationship.character.blocked && (
                  <p className="text-[13px]" style={VEIL_MUTED}>对方已将你拉黑，发送的消息会被拒收。</p>
                )}
                {confirmBlock ? (
                  <div className="flex gap-2">
                    <ProfileAction variant="plain" onClick={() => setConfirmBlock(false)}>取消</ProfileAction>
                    <ProfileAction variant="danger" disabled={task.busy} onClick={() => void updateRelationship({ action: "block", blocked: true })}>
                      确认拉黑
                    </ProfileAction>
                  </div>
                ) : (
                  <ProfileAction
                    disabled={task.busy}
                    onClick={() =>
                      relationship.user.blocked
                        ? void updateRelationship({ action: "block", blocked: false })
                        : setConfirmBlock(true)
                    }
                  >
                    {relationship.user.blocked ? "解除拉黑" : "拉黑"}
                  </ProfileAction>
                )}
              </section>
            </>
          )}

          {!page && !loadError && <p className="text-[13px]" style={VEIL_MUTED}>正在读取…</p>}
        </div>
      </div>
    </div>
  );
}
