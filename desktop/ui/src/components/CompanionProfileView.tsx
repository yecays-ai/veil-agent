import type { Relationship } from "../types/veil";
import { useEffect, useRef, useState, type ComponentPropsWithoutRef } from "react";
import { Camera } from "lucide-react";
import { api } from "../liveChat";
import { CharacterAvatar, SparkFlameIcon } from "./icons/VeilIcons";
import { PROFILE_COVER } from "./VeilWallpaperLayer";
import { ImageFilePicker, useImageCrop } from "./ImagePicker";
import { VEIL_ACCENT_STYLE, VEIL_PANEL_STYLE, errorMessage, useAsyncTask, useStoredString } from "./uiPrimitives";

type PageSection = { text: string; versions?: { name: string; time: number }[] };
type PersonaPage = {
  persona: PageSection;
  background: PageSection;
  user_persona?: PageSection | null;
  identity_reference?: { description: string; has_image: boolean; data_uri?: string };
};
type EditKind = "persona" | "background" | "user_persona" | "identity_reference";

interface LiveProfileProps {
  roleId: string;
  userName: string;
  peterName: string;
  peterAvatarUrl?: string | null;
  daysTogether?: number;
  streakDays?: number;
  streakLitToday?: boolean;
  onAvatarChange?: (url: string | null) => void;
  relationship: Relationship | null;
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
const HISTORY_LABELS = { persona: "人设", background: "背景资料", user_persona: "关于我" } as const;

function ProfileAction({
  variant = "surface",
  ...props
}: ComponentPropsWithoutRef<"button"> & { variant?: keyof typeof ACTION_STYLES }) {
  return <button type="button" className={ACTION_CLASS} style={ACTION_STYLES[variant]} {...props} />;
}

export function LiveProfileView(props: LiveProfileProps & { member?: "user" | "character" }) {
  const { member = "character", daysTogether = 0, streakDays = 0, streakLitToday = false, relationship } = props;
  const [page, setPage] = useState<PersonaPage | null>(null);
  const [localAvatar, setLocalAvatar] = useState(props.peterAvatarUrl);
  useEffect(() => setLocalAvatar(props.peterAvatarUrl), [props.peterAvatarUrl]);
  const roleSuffix = props.roleId === "peter" ? "" : `:${props.roleId}`;
  const [userAvatar, setUserAvatar] = useStoredString(`veil.profile.user.avatar${roleSuffix}`);
  const [coverPhoto, setCoverPhoto] = useStoredString(`veil.profile.cover.${member}${roleSuffix}`);
  const avatarFileInputRef = useRef<HTMLInputElement>(null);
  const crop = useImageCrop();
  const [loadError, setLoadError] = useState("");
  const [edit, setEdit] = useState<EditKind | null>(null);
  const [draft, setDraft] = useState("");
  const [baseText, setBaseText] = useState("");
  const task = useAsyncTask(true);

  useEffect(() => {
    let alive = true;
    api<PersonaPage>("/api/character-page")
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
  const canChangeAvatar = member === "user" || !!window.veilDesktop.saveAvatar;
  const canResetAvatar = member === "user" ? !!userAvatar : !!localAvatar && !!window.veilDesktop.clearAvatar;
  const name = member === "user" ? props.userName : props.peterName;
  const displayName = member === "character" ? relationship?.user.remark || name : name;
  const otherName = member === "user" ? props.peterName : props.userName;

  const begin = (kind: EditKind, value: string) => {
    setDraft(value);
    setBaseText(value);
    task.setError("");
    setEdit(kind);
  };

  const changePage = async (body: Record<string, unknown>) => setPage(await api<PersonaPage>("/api/character-page", body));
  const updatePage = (body: Record<string, unknown>) => task.run(() => changePage(body));

  function save() {
    if (!edit) return;
    return task.run(async () => {
      try {
        await changePage(
          edit === "identity_reference"
            ? { action: "save_identity_reference", description: draft }
            : { action: `save_${edit}`, text: draft, previous_text: baseText },
        );
        setEdit(null);
      } catch (e) {
        if ((e as { status?: number }).status === 409 && edit !== "identity_reference") {
          const latest = await api<PersonaPage>("/api/character-page").catch(() => null);
          if (latest) {
            setPage(latest);
            setBaseText(latest[edit]?.text || "");
          }
        }
        throw e;
      }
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
    void crop.choose(file, {title:"调整头像", png:true, outputSize:256, maxMB:8, onSave: async data => {
      if (member === "user") { setUserAvatar(data); return; }
      if (!window.veilDesktop.saveAvatar) throw Error("当前窗口暂不支持修改头像");
      await window.veilDesktop.saveAvatar(data);
      setLocalAvatar(data);
      props.onAvatarChange?.(data);
    }});
  }

  function resetAvatar() {
    void task.run(async () => {
      if (member === "user") {
        setUserAvatar(null);
        return;
      }
      if (!(await window.veilDesktop.clearAvatar?.())) throw Error("头像没有恢复");
      setLocalAvatar(null);
      props.onAvatarChange?.(null);
    });
  }

  const editable = (label: string, kind: EditKind, value: string, multiline = true) => (
    <section className="space-y-3">
      <div className="flex items-center justify-between gap-3">
        <h2 className="text-[15.5px] font-semibold">{label}</h2>
        {edit !== kind && (
          <button type="button" className="text-[12px] cursor-pointer text-accent" onClick={() => begin(kind, value)}>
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
              onChange={(e) => setDraft(e.target.value)}
            />
          )}
          <div className="flex justify-end gap-2">
            <ProfileAction variant="plain" disabled={task.busy} onClick={() => setEdit(null)}>取消</ProfileAction>
            <ProfileAction variant="accent" disabled={task.busy} onClick={() => void save()}>保存</ProfileAction>
          </div>
        </div>
      ) : (
        <p className="whitespace-pre-wrap text-[13.5px] leading-[1.7] text-ink-secondary">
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
                    void updatePage({
                      action: "restore",
                      section,
                      version: version.name,
                      previous_text: page?.[section]?.text || "",
                    });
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
      {crop.dialog}
      <div
        className="max-w-[900px] mx-auto px-4 sm:px-8 pt-3 sm:pt-4"
        style={{ paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 48px)" }}
      >
        <div
          className="relative w-full h-[168px] sm:h-[176px] rounded-[24px] sm:rounded-[26px] overflow-hidden"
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
              onChoose={(file) => void crop.choose(file, {shape:"wide", title:"调整封面", maxMB:8, useOriginal:true, onSave:setCoverPhoto})}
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

        <div className="px-2 sm:px-5 -mt-10 relative">
          <input
            ref={avatarFileInputRef}
            disabled={!canChangeAvatar}
            aria-label="更换头像"
            type="file"
            accept="image/*"
            hidden
            onChange={(e) => {
              const file = e.target.files?.[0];
              e.target.value = "";
              if (file) chooseAvatar(file);
            }}
          />
          <div className="flex items-end justify-between gap-3">
            <button
              type="button"
              disabled={task.busy || !canChangeAvatar}
              onClick={() => avatarFileInputRef.current?.click()}
              aria-label={canChangeAvatar ? "点击更换头像" : "头像"}
              title={canChangeAvatar ? "点击更换头像" : undefined}
              className="relative group shrink-0 rounded-[24px] cursor-pointer active:scale-95 transition-transform focus-visible:outline-none"
            >
              <div
                className="w-20 h-20 rounded-[24px] overflow-hidden grid place-items-center text-[24px] font-semibold"
                style={{ ...(member === "user" && !userAvatar ? SURFACE_STYLE : {}), border: "4px solid var(--veil-shell-solid)" }}
              >
                {member === "character" ? (
                  <CharacterAvatar src={localAvatar} name={name} className="w-full h-full object-cover" />
                ) : userAvatar ? (
                  <img src={userAvatar} alt={name} className="w-full h-full object-cover" />
                ) : (
                  name.slice(0, 1)
                )}
              </div>
              {canChangeAvatar && <span
                className="absolute -bottom-1 -right-1 w-7 h-7 rounded-full flex items-center justify-center shadow-md"
                style={{
                  backgroundColor: "var(--veil-ink)",
                  color: "var(--veil-shell-solid)",
                  border: "2px solid var(--veil-shell-solid)",
                }}
              >
                <Camera className="w-3.5 h-3.5" />
              </span>}
            </button>

            <div className="flex flex-wrap justify-end gap-2">
              {canChangeAvatar && <ProfileAction disabled={task.busy} onClick={() => avatarFileInputRef.current?.click()}>更换头像</ProfileAction>}
              {canResetAvatar && (
                <ProfileAction disabled={task.busy} onClick={resetAvatar}>恢复默认</ProfileAction>
              )}
              {member === "character" && props.onOpenChat && <ProfileAction variant="accent" onClick={props.onOpenChat}>发消息</ProfileAction>}
              {member === "user" && props.onOpenFavorites && <ProfileAction onClick={props.onOpenFavorites}>收藏</ProfileAction>}
            </div>
          </div>

          <div className="mt-3.5 flex items-center gap-2 flex-wrap">
            <h1 className="font-editorial text-[26px] font-medium leading-tight">{displayName}</h1>
            {displayName !== name && <span className="text-[12px] text-ink-muted">({name})</span>}
            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] bg-accent-soft text-accent">
              <SparkFlameIcon className="w-3 h-3" active={streakLitToday} />
              {streakDays}
            </span>
          </div>
          {daysTogether > 0 && <p className="mt-1 text-[12px] text-ink-muted">在一起第 {daysTogether} 天</p>}
          <p className="mt-2.5 text-[13.5px] text-ink-secondary">
            {side ? side.signature || "还没有签名" : ""}
          </p>
        </div>

        {(loadError || task.error) && (
          <p role="alert" className="px-2 sm:px-5 mt-4 text-[12px] text-danger">
            {[loadError, task.error].filter(Boolean).join(" · ")}
          </p>
        )}

        <div className="px-2 sm:px-5 pt-6 space-y-8">
          {member === "character" && page && (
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
              {props.onOpenMemoryCognition && <ProfileAction onClick={props.onOpenMemoryCognition}>记忆与认知</ProfileAction>}
            </>
          )}

          {member === "user" && page && (
            <>
              {editable("关于我", "user_persona", page.user_persona?.text || "")}
              {history("user_persona")}
            </>
          )}

          {relationship && member === "user" && relationship.character.remark && (
            <p className="text-[12px] text-ink-muted">{otherName} 给我的备注：{relationship.character.remark}</p>
          )}

          {!page && !loadError && <p className="text-[13px] text-ink-muted">正在读取…</p>}
        </div>
      </div>
    </div>
  );
}
