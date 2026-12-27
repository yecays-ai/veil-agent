import { installMobileTransport, type MobilePushState } from "./mobileTransport";
import { phoneUrl } from "../phone/lib/phone-url";
import { useEffect, useMemo, useRef, useState, lazy, Suspense, startTransition, type CSSProperties } from "react";
import { NativeWindowControls } from "./components/NativeWindowControls";
import type { ChatMessage, NavId, ReasoningEffort, ThemeId } from "./types/veil";
import { LeftNavigationRail } from "./components/LeftNavigationRail";
import { TopModelIsland } from "./components/TopModelIsland";
import { BookkeepingView } from "./components/BookkeepingView";
import { SecondaryDrawer, FavoritesPanelContent } from "./components/SecondaryDrawer";
import { AutonomousActivityView } from "./components/AutonomousActivityView";
import { usePendingApprovals } from "./components/PendingApprovals";
import { ChatWorkspace, type ChatIntent, type ChatIntentPayload } from "./components/ChatWorkspace";
import { useChatDraft } from "./useChatDelivery";
import { VeilWallpaperLayer, APPEARANCE_KEY, THEME_OPTIONS, loadAppearance, saveAppearance, type DesktopAppearance } from "./components/VeilWallpaperLayer";
import { errorMessage, useStoredString } from "./components/uiPrimitives";
import {
  api,
  decorateChatMessage,
  previewChatText,
  fetchArchive,
} from "./liveChat";
import { deriveModelCatalog } from "./modelCatalog";
import { fetchStickerCatalog, useStickerCatalog } from "./stickerCatalog";
import { useLiveTimeline, type TimelineSignals } from "./useLiveTimeline";

const MemoryVaultView = lazy(() => import("./components/MemoryVaultView").then((m) => ({ default: m.MemoryVaultView })));
const MemoryEngineView = lazy(() => import("./components/MemoryEngineView").then((m) => ({ default: m.MemoryEngineView })));
const SystemWorkbenchView = lazy(() => import("./components/SystemWorkbenchView").then((m) => ({ default: m.SystemWorkbenchView })));
const UnifiedSettingsView = lazy(() => import("./components/UnifiedSettingsView").then((m) => ({ default: m.UnifiedSettingsView })));
const McpToolsView = lazy(() => import("./components/McpToolsView").then((m) => ({ default: m.McpToolsView })));
const LiveProfileView = lazy(() => import("./components/CompanionProfileView").then((m) => ({ default: m.LiveProfileView })));
const LiveLifeRecordsView = lazy(() => import("./components/LifeRecordsView").then((m) => ({ default: m.LiveLifeRecordsView })));
const PhoneActivity = lazy(() => import("./components/PhoneActivity"));
const PhoneHomeShell = lazy(() => import("../phone/PhoneHomeShell").then((m) => ({ default: m.PhoneHomeShell })));

const phone = location.pathname.startsWith("/mobile") ? installMobileTransport() : null;
const params = new URLSearchParams(location.search);
const detachedView = params.get("detached") === "1" ? params.get("view") : null;
const detached = Boolean(detachedView);
const chatScope = !detached || detachedView === "chat";
const profileScope = chatScope || detachedView === "peter" || detachedView === "my-profile";

const MEMORY_VIEWS = { memories: "memory", cognition: "brain-cognition", events: "workspace-events" } as const;
type MemoryTab = keyof typeof MEMORY_VIEWS;

function memoryTab(view: string | null): MemoryTab {
  if (view === MEMORY_VIEWS.events) return "events";
  if (view === MEMORY_VIEWS.cognition) return "cognition";
  return "memories";
}

const NATIVE_VIEW: Partial<Record<NavId, string>> = {
  chat: "chat",
  journal: "life",
  activity: "activity",
  footprints: "footprints",
  profile: "peter",
  "my-profile": "my-profile",
  ledger: "bookkeeping",
  "memory-vault": MEMORY_VIEWS.memories,
  recall: "brain-home",
  diagnostics: "diagnostics",
  settings: "more",
  mcp: "mcp",
};

function mapView(view: string | null): NavId {
  if (phone && (!view || view === "appearance" || view === "home")) return "home";
  if (view === "favorites") return "favorites";
  if (view === "me") return detached ? "ledger" : "my-profile";
  if (memoryTab(view) !== "memories") return "memory-vault";
  if (view === "brain-health" || view === "brain-recall") return "recall";
  if (view === "context" || view === "instructions") return "diagnostics";
  return (Object.keys(NATIVE_VIEW) as NavId[]).find((id) => NATIVE_VIEW[id] === view) ?? "chat";
}

const THEME_COLORS: Record<ThemeId, string> = {
  mist: "#eaecef",
  parchment: "#f3ede2",
  rose: "#f7eef1",
  midnight: "#161310",
};

const MOBILE_NAV_TITLE: Partial<Record<NavId, string>> = {
  favorites: "收藏",
  profile: "角色档案",
  "my-profile": "我的主页",
};

function initialTheme(): ThemeId {
  try {
    const saved = localStorage.getItem("veil-mobile-visual-theme");
    const found = THEME_OPTIONS.find((t) => t.native === saved)?.id;
    if (found) return found;
  } catch {
  }
  return phone ? "mist" : "parchment";
}

const mayNavigate = () => window.dispatchEvent(new Event("veil:before-navigate", { cancelable: true }));

function useMediaQuery(query: string) {
  const [matches, setMatches] = useState(() => matchMedia(query).matches);
  useEffect(() => {
    const media = matchMedia(query);
    const update = () => setMatches(media.matches);
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, [query]);
  return matches;
}

export default function App() {
  const home = () => {
    if (!mayNavigate()) return;
    setActiveNav("home");
  };
  const [activeNav, setActiveNav] = useState<NavId>(() => mapView(params.get("view")));
  const [initialPhoneAppearance, setInitialPhoneAppearance] = useState(() => params.get("view") === "appearance");
  const [navTarget, setNavTarget] = useState<{
    review: boolean;
    instruction?: string;
    life?: string;
    ledger: "home" | "wallet" | "api_budget";
    cognition: MemoryTab;
  }>({ review: false, ledger: detachedView === "me" ? "wallet" : "home", cognition: memoryTab(params.get("view")) });
  useEffect(() => {
    if (!phone) return;
    let view = NATIVE_VIEW[activeNav];
    if (activeNav === "home" && initialPhoneAppearance) view = "appearance";
    if (activeNav === "favorites") view = "favorites";
    if (activeNav === "memory-vault") view = MEMORY_VIEWS[navTarget.cognition];
    const url = phoneUrl(view);
    if (url !== location.pathname + location.search) history.replaceState(history.state, "", url);
  }, [activeNav, initialPhoneAppearance, navTarget.cognition]);
  const [chatIntent, setChatIntent] = useState<ChatIntent>(null);
  const intentSeq = useRef(0);
  const pushIntent = (next: ChatIntentPayload) =>
    setChatIntent({ ...next, seq: ++intentSeq.current });

  const [theme, setTheme] = useState<ThemeId>(initialTheme);
  const [appearance, setAppearance] = useState<DesktopAppearance>(loadAppearance);
  const [wallpaperUrl, updateWallpaper] = useStoredString("veil.desktop.wallpaper");
  const [chatWallpaperUrl, updateChatWallpaper] = useStoredString("veil.desktop.chat-wallpaper");
  const narrow = useMediaQuery("(max-width:600px)");
  const compactActivity = useMediaQuery("(width < 1024px), (height < 560px)");
  const mobile = !!phone || narrow;
  const [selectedProvider, setSelectedProvider] = useState<string | null>(null);
  const [sidebarExpanded, setSidebarExpanded] = useState(false);
  const [pushState, setPushState] = useState<MobilePushState | null>(null);
  const [favorites, setFavorites] = useState<ChatMessage[]>([]);
  const stickerCatalog = useStickerCatalog();
  const [avatar, setAvatar] = useState<string | null>(null);
  const [error, setError] = useState("");
  const fail = (e: unknown) => setError(errorMessage(e));

  const updateAppearance = (next: DesktopAppearance) => {
    setAppearance(next);
    saveAppearance(next);
  };
  const selectTheme = (value: ThemeId) => {
    setTheme(value);
    void window.veilDesktop.saveTheme?.(THEME_OPTIONS.find((t) => t.id === value)!.native);
  };

  useEffect(() => {
    const root = document.documentElement;
    root.setAttribute("data-theme", theme);
    root.classList.toggle("dark", theme === "midnight");
    root.style.setProperty("--veil-bubble-opacity", String(appearance.bubbleOpacity));
    root.style.setProperty("--veil-chat-font-size", appearance.fontSize === "compact" ? "13.5px" : appearance.fontSize === "large" ? "16px" : "14.5px");
    const meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
    if (meta) meta.content = THEME_COLORS[theme];
  }, [theme, appearance.bubbleOpacity, appearance.fontSize]);

  useEffect(() => {
    const bridge = window.veilDesktop;
    const applyTheme = (v: { visualTheme?: string | null }) => {
      const found = THEME_OPTIONS.find((t) => t.native === v?.visualTheme)?.id;
      if (found) setTheme(found);
    };
    const open = (view: string, target?: string) => {
      if (!mayNavigate()) return false;
      startTransition(() => setActiveNav(mapView(view)));
      if (view === "chat" && target === "favorites") startTransition(() => setActiveNav("favorites"));
      if (view === "chat" && target?.startsWith("date:")) pushIntent({ type: "date", day: target.slice(5) });
      if (mapView(view) === "memory-vault") setNavTarget((t) => ({ ...t, cognition: memoryTab(view) }));
      if (view === "instructions") setNavTarget((t) => ({ ...t, instruction: target }));
      if (view === "bookkeeping") setNavTarget((t) => ({ ...t, ledger: target === "api_budget" ? "api_budget" : "home" }));
      return true;
    };
    const openNotification = (id?: string) => {
      if (open("chat")) pushIntent({ type: "notification", id });
    };

    void bridge.getVisualTheme?.().then(applyTheme);
    void bridge.getAvatar().then(setAvatar).catch(() => {});
    if (bridge.getBackground && localStorage.getItem("veil.desktop.wallpaper") === null)
      void bridge.getBackground().then((bg) => { if (localStorage.getItem("veil.desktop.wallpaper") === null) updateWallpaper(bg); }).catch(() => {});
    const appearanceChanged = (event: StorageEvent) => { if (event.key === APPEARANCE_KEY) setAppearance(loadAppearance()); };
    window.addEventListener("storage", appearanceChanged);
    if (chatScope) void fetchStickerCatalog().catch(() => {});

    const off = [
      bridge.onShowView?.(open),
      bridge.onShowActivity?.(() => open("activity")),
      bridge.onShowSettings?.(() => open("more")),
      bridge.onOpenApprovals?.(openNotification),
      bridge.onOpenLifeRecord?.((id) => { if (open("life")) setNavTarget((t) => ({ ...t, life: id })); }),
      bridge.onOpenInstruction?.((id) => open("instructions", id)),
      bridge.onThemeChanged?.(applyTheme),
      bridge.onAvatarChanged?.(setAvatar),
    ];
    const offPush = phone?.setPushRouteHandler((route) => openNotification(route.startsWith("approval=") ? route.slice(9) : undefined));
    return () => {
      window.removeEventListener("storage", appearanceChanged);
      off.forEach((unsubscribe) => { if (typeof unsubscribe === "function") unsubscribe(); });
      offPush?.();
    };
  }, []);

  useEffect(() => {
    phone?.setMobileView(activeNav === "chat", document.querySelector<HTMLElement>("[data-chat-scroll]"));
  }, [activeNav]);

  useEffect(() => {
    if (!phone) return;
    return phone.configurePush(setPushState);
  }, []);

  const draft = useChatDraft();
  const signals = useRef<TimelineSignals>({ error: fail });
  const timeline = useLiveTimeline(chatScope, signals, profileScope || detachedView === "life");
  const pendingApprovals = usePendingApprovals(chatScope || detachedView === "activity", !detached);
  const { approvals, approvalError, refreshApprovals, decideApproval } = pendingApprovals;

  useEffect(() => {
    if (!timeline.snapshot || !profileScope) return;
    let live = true;
    void api<{ relationship: NonNullable<typeof timeline.relationship> }>("/api/message/action", { action: "relationship_state" })
      .then((v) => { if (live) timeline.setRelationship(v.relationship); })
      .catch(() => { if (live) timeline.setRelationship(null); });
    return () => { live = false; };
  }, [timeline.snapshot?.started_at]);

  useEffect(() => {
    if (activeNav !== "favorites" && !(activeNav === "journal" && chatScope) && !(phone && activeNav === "home")) return;
    let alive = true;
    void fetchArchive(new URLSearchParams({ favorites: "1" }), 0, Infinity)
      .then(({ items }) => { if (alive) setFavorites(items); })
      .catch(fail);
    return () => { alive = false; };
  }, [activeNav, timeline.favoritesRevision]);

  const characterName = timeline.snapshot?.character_name || timeline.snapshot?.name || "角色";
  const displayName = timeline.relationship?.user.remark || characterName;
  const userName = timeline.snapshot?.user_name || "用户";
  const { models, providers, activeModelId, reasoningEffort, effortOptions } = useMemo(
    () => deriveModelCatalog(timeline.snapshot?.models),
    [timeline.snapshot?.models],
  );
  const favoriteMessages = useMemo(() => {
    const allStickers = stickerCatalog.packs.flatMap((p) => p.stickers);
    return favorites.map((m) => decorateChatMessage(m, allStickers, stickerCatalog.history));
  }, [favorites, stickerCatalog]);

  const nav = (id: NavId, cognition: MemoryTab = "memories") => {
    if (detached && id !== activeNav && !(detachedView === "chat" && ["chat", "favorites"].includes(id))) {
      void window.veilDesktop.focusView?.(id === "memory-vault" ? MEMORY_VIEWS[cognition] : NATIVE_VIEW[id] || "chat", id === "favorites" ? "favorites" : undefined);
      return false;
    }
    if ((id !== activeNav || (id === "memory-vault" && cognition !== navTarget.cognition)) && !mayNavigate()) return false;
    if (id === "memory-vault") setNavTarget((t) => ({ ...t, cognition }));
    if (id === "chat") pushIntent({ type: "clearArchive" });
    startTransition(() => setActiveNav(id));
    return true;
  };

  const changeModel = (id: string) => void api("/api/models/use", { role: "peter", model: id }).catch(fail);
  const changeEffort = (next: ReasoningEffort) => {
    if (!timeline.snapshot?.models) return setError("模型配置还未加载，请稍后再试。");
    const request_options = timeline.snapshot.models.request_options;
    const peterOpts = { ...(request_options?.peter || {}) };
    if (next) peterOpts.reasoning_effort = next;
    else delete peterOpts.reasoning_effort;
    void api("/api/models", {
      role_options: { role: "peter", model: activeModelId, previous: request_options?.peter || {}, values: peterOpts },
    }).catch(fail);
  };
  const toggleFavorite = async (id: string, favorite = false) => {
    try {
      await api("/api/message/action", { action: "favorite", message_id: id, favorite });
      return true;
    } catch (e) {
      fail(e);
      return false;
    }
  };
  const jumpToChatMessage = (id: string) => {
    if (nav("chat")) pushIntent({ type: "message", id });
  };

  const mode = mobile ? "mobile" : "desktop";
  const profileProps = {
    userName,
    peterName: characterName,
    peterAvatarUrl: avatar,
    daysTogether: timeline.together.days || 0,
    streakDays: timeline.together.streak,
    streakLitToday: timeline.together.lit_today,
    relationship: timeline.relationship,
    onAvatarChange: setAvatar,
    onOpenChat: () => nav("chat"),
    onOpenFavorites: () => nav("favorites"),
    onOpenMemoryCognition: () => nav("memory-vault", "cognition"),
  };
  const favoriteProps = {
    messages: favoriteMessages,
    userName,
    peterName: displayName,
    onToggleUserBookmark: toggleFavorite,
    onJumpToMessage: jumpToChatMessage,
  };

  const providerId = providers.some((p) => p.id === selectedProvider)
    ? selectedProvider : models.find((m) => m.id === activeModelId)?.providerId || providers[0]?.id;
  const modelIsland = { models, providers, activeModelId, selectedProvider: providerId,
    providerModels: models.filter((m) => m.providerId === providerId),
    onSelectProvider: setSelectedProvider, onSelectModel: changeModel };

  const chatPage = (
    <ChatWorkspace
      draft={draft}
      chatScope={chatScope}
      mobile={mobile}
      onBackMobile={phone ? home : undefined}
      isEditingMobileDraft={phone ? () => phone.isEditingDraft() : undefined}
      timeline={timeline}
      stickerCatalog={stickerCatalog}
      signals={signals}
      pendingApprovals={pendingApprovals}
      modelIsland={modelIsland}
      reasoningEffort={reasoningEffort}
      effortOptions={effortOptions}
      onChangeEffort={changeEffort}
      userName={userName}
      characterName={characterName}
      displayName={displayName}
      avatar={avatar}
      appearance={appearance}
      onChangeAppearance={updateAppearance}
      chatWallpaperUrl={chatWallpaperUrl}
      onChangeChatWallpaper={updateChatWallpaper}
      intent={chatIntent}
      onNavigate={nav}
      onOpenLifeRecord={(id) => {
        if (window.veilDesktop.openLifeRecord) {
          void window.veilDesktop.openLifeRecord(id).then((opened) => { if (!opened) setError("无法打开生活记录"); }).catch(fail);
        } else if (nav("journal")) setNavTarget((t) => ({ ...t, life: id }));
      }}
      onOpenMemoryReview={() => { setNavTarget((t) => ({ ...t, review: true })); nav("diagnostics"); }}
      onToggleFavorite={toggleFavorite}
      phonePush={phone ? pushState : undefined}
      onPhonePush={phone ? (enabled) => void phone.setPushEnabled(enabled) : undefined}
      fail={fail}
      setError={setError}
    />
  );

  const sections: Partial<Record<NavId, React.ReactNode>> = {
    journal: (
      <LiveLifeRecordsView
        mode={mode}
        userName={userName}
        peterName={displayName}
        onBackMobile={phone ? home : undefined}
        revision={timeline.lifeRevision}
        together={timeline.together.today ? timeline.together : null}
        onTogetherChange={timeline.setTogether}
        targetRecordId={navTarget.life}
        favoriteQuoteMessages={favoriteMessages}
        onJumpToChatMessage={chatScope ? jumpToChatMessage : undefined}
        onJumpToChatDate={(day) => {
          if (detached) void window.veilDesktop.focusView?.("chat", "date:" + day);
          else if (nav("chat")) pushIntent({ type: "date", day });
        }}
      />
    ),
    footprints: phone && <PhoneActivity userName={userName} onBack={home} revision={timeline.snapshot?.footprint_revision} />,
    activity: (
      <AutonomousActivityView
        mode={compactActivity ? "mobile" : mode}
        snapshot={timeline.snapshot}
        detached={detached}
        onBackMobile={phone ? home : undefined}
        approvals={approvals}
        approvalError={approvalError}
        onRefreshApprovals={() => void refreshApprovals()}
        onDecideApproval={decideApproval}
      />
    ),
    "memory-vault": (
      <MemoryVaultView
        mode={mode}
        scope={detachedView === "memory" || detachedView === "workspace-events" ? "memory" : detached ? "brain" : undefined}
        key={navTarget.cognition}
        initialTab={navTarget.cognition}
        onOpenEngine={() => nav("recall")}
      />
    ),
    recall: (
      <MemoryEngineView
        mode={mode}
        scope={detached ? "brain" : undefined}
        reviewAllowed={!detached || detachedView === "brain-health"}
        initialTab={detachedView === "brain-health" ? "health" : detachedView === "brain-recall" ? "recall" : detached ? "overview" : undefined}
        onOpenVault={() => nav("memory-vault")}
      />
    ),
    profile: <LiveProfileView key="character" member="character" {...profileProps} />,
    "my-profile": <LiveProfileView key="user" member="user" {...profileProps} />,
    ledger: (
      <BookkeepingView
        theme={theme}
        userName={userName}
        characterName={characterName}
        phoneShell={!!phone}
        view={navTarget.ledger}
        revision={timeline.ledgerRevision}
        onExit={() => (phone ? home() : detached ? void window.veilDesktop.windowControl?.("close") : nav("chat"))}
      />
    ),
    mcp: <McpToolsView mode={phone ? "mobile" : "desktop"} />,
    diagnostics: (
      <SystemWorkbenchView
        mode={mode}
        scope={detached && ["context", "instructions", "diagnostics"].includes(detachedView || "") ? (detachedView as "context" | "instructions" | "diagnostics") : undefined}
        targetInstructionId={navTarget.instruction}
        readContext={timeline.readContext}
        openReview={navTarget.review}
        onCloseReview={() => setNavTarget((t) => ({ ...t, review: false }))}
      />
    ),
    settings: (
      <UnifiedSettingsView
        phonePush={phone ? pushState : undefined}
        onPhonePush={(enabled) => void phone?.setPushEnabled(enabled)}
        theme={theme}
        onSelectTheme={selectTheme}
        appearance={appearance}
        onChangeAppearance={updateAppearance}
        wallpaperUrl={wallpaperUrl}
        onChangeWallpaper={updateWallpaper}
      />
    ),
  };

  const pageContent =
    activeNav === "favorites" ? (
      phone ? (
        <div
          className="p-4 overflow-y-auto veil-scroll flex-1"
          style={mobile ? { paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 28px)" } : undefined}
        >
          <FavoritesPanelContent {...favoriteProps} />
        </div>
      ) : (
        chatPage
      )
    ) : (
      sections[activeNav] || chatPage
    );
  const page = (
    <Suspense fallback={<div className="flex-1" />}>
      {pageContent}
      {!phone && <SecondaryDrawer activeSection={activeNav} onClose={() => nav("chat")} {...favoriteProps} />}
    </Suspense>
  );
  const errorBanner = error && (
    <button
      onClick={() => setError("")}
      className={detachedView ? "text-xs" : mobile ? "fixed z-[95] left-4 right-4 rounded-2xl p-2.5 text-xs veil-glass-strong" : "text-xs px-3 py-2"}
      style={detachedView ? undefined : mobile ? { top: "calc(env(safe-area-inset-top, 0px) + 54px)" } : { color: "var(--veil-ink-secondary)" }}
    >
      {error} ×
    </button>
  );

  const chatAppearance = activeNav === "chat" || (activeNav === "favorites" && !phone);
  const activeWallpaper = chatAppearance ? chatWallpaperUrl || wallpaperUrl : wallpaperUrl;
  const appearanceLayers = <>
    {appearance.globalCustomCss && <style id="veil-global-custom-css">{appearance.globalCustomCss}</style>}
    {chatAppearance && appearance.chatCustomCss && <style id="veil-chat-custom-css">{appearance.chatCustomCss}</style>}
    <VeilWallpaperLayer imageUrl={activeWallpaper} opacity={appearance.wallpaperOpacity} blur={appearance.wallpaperBlur} readingPage={!chatAppearance} />
  </>;

  if (phone) {
    if (activeNav === "home") {
      const lastChat = [...timeline.messages]
        .reverse()
        .find((m) => (m.sender === "peter" || m.sender === "user") && !m.recalled && m.content?.trim());
      const liveSummary = {
        characterName: displayName,
        userName,
        daysTogether: timeline.together.days,
        sinceDate: timeline.together.since || "",
        balanceYuan: timeline.balance,
        lastMessageText: previewChatText(lastChat?.content?.trim() || ""),
        quotes: favoriteMessages.filter(m => m.sender === "peter" && m.content && !m.media && (!m.kind || m.kind === "text")).map(m => m.content),
        lifeRevision: timeline.lifeRevision,
        footprintRevision: timeline.snapshot?.footprint_revision,
        activityStats: timeline.snapshot?.activity_stats,
        lastMessageTime: lastChat?.timestamp || "",
        lastMessageAuthor: lastChat?.sender === "user" ? userName : displayName,
        wallpaperUrl,
        connected: Boolean(timeline.snapshot),
      };
      return (
        <Suspense fallback={<div className="w-screen h-[100lvh]" style={{ background: "var(--veil-outer-bg)" }} />}>
          {appearance.globalCustomCss && <style id="veil-global-custom-css">{appearance.globalCustomCss}</style>}
          <PhoneHomeShell
            theme={theme}
            summary={liveSummary}
            avatarUrl={avatar}
            phonePush={pushState}
            onPhonePush={(enabled) => void phone.setPushEnabled(enabled)}
            onSelectTheme={selectTheme}
            initialAppearance={initialPhoneAppearance}
            onCloseAppearance={() => setInitialPhoneAppearance(false)}
            onOpenView={(view) => {
              setInitialPhoneAppearance(false);
              nav(mapView(view));
            }}
          />
        </Suspense>
      );
    }

    const isLedger = activeNav === "ledger";
    const hasSecondaryHeader = !["chat", "ledger", "journal", "activity", "footprints"].includes(activeNav);
    const headerOwnsSafeTop = hasSecondaryHeader || activeNav === "journal" || isLedger;
    return (
      <main
        data-phone-app={activeNav}
        data-has-wallpaper={activeWallpaper ? "true" : undefined}
        className="veil-backdrop veil-chat-atmosphere relative isolate w-full h-full flex flex-col overflow-hidden"
        style={{
          paddingTop: headerOwnsSafeTop ? undefined : "var(--phone-nav-top, env(safe-area-inset-top, 0px))",
        }}
      >
        {appearanceLayers}
        <div className="relative z-10 flex-1 flex flex-col min-h-0">
          {hasSecondaryHeader && (
            <header
              className="shrink-0 px-3"
              style={{
                paddingTop: "var(--phone-nav-top, env(safe-area-inset-top, 0px))",
                borderBottom: "1px solid var(--veil-hairline)",
                backgroundColor: "var(--veil-glass)",
                backdropFilter: "blur(20px) saturate(150%)",
                WebkitBackdropFilter: "blur(20px) saturate(150%)",
              }}
            >
              <div className="h-10 flex items-center justify-between gap-2">
                <button
                  type="button"
                  className="inline-flex items-center gap-0.5 px-1.5 h-9 rounded-full text-[14.5px] font-medium cursor-pointer veil-press"
                  style={{ color: "var(--veil-accent)" }}
                  onClick={home}
                  aria-label="返回主页"
                >
                  <span aria-hidden="true" className="text-[19px] leading-none -mt-0.5">‹</span>
                  <span>桌面</span>
                </button>
                {MOBILE_NAV_TITLE[activeNav] && (
                  <span className="text-[15px] font-semibold truncate">{MOBILE_NAV_TITLE[activeNav]}</span>
                )}
                <span className="w-[56px] shrink-0" aria-hidden="true" />
              </div>
            </header>
          )}
          {errorBanner}
          {page}
        </div>
      </main>
    );
  }

  if (detachedView)
    return (
      <div className="veil-backdrop w-screen h-[100dvh] overflow-hidden flex flex-col" style={{ background: "var(--veil-shell-solid)" }}>
        <header className="shrink-0 flex justify-end px-3 py-1 veil-window-drag" style={{ borderBottom: "1px solid var(--veil-hairline)" }}>
          <NativeWindowControls detachedView={detachedView} mayNavigate={mayNavigate} />
        </header>
        <main data-has-wallpaper={activeWallpaper ? "true" : undefined} className="veil-chat-atmosphere relative isolate flex-1 flex flex-col min-h-0 min-w-0 overflow-hidden">
          {appearanceLayers}
          <div className="relative z-10 flex flex-1 flex-col min-h-0">{errorBanner}{page}</div>
        </main>
      </div>
    );

  return (
    <div className="veil-backdrop w-screen h-[100dvh] overflow-hidden flex items-center justify-center">
      <div
        className="relative w-full h-full flex overflow-hidden isolate transition-all duration-300"
        style={{
          "--veil-approval-surface": `rgb(from var(--veil-surface-strong) r g b / ${appearance.surfaceOpacity})`,
          backgroundColor: `color-mix(in srgb, var(--veil-shell-solid) ${Math.round(appearance.surfaceOpacity * 100)}%, transparent)`,
          border: "1px solid var(--veil-border)",
          boxShadow: "var(--veil-glass-rim), var(--veil-shadow-shell)",
          backdropFilter: "blur(28px) saturate(150%)",
          WebkitBackdropFilter: "blur(28px) saturate(150%)",
        } as CSSProperties}
      >
        <div className="absolute top-2.5 right-3.5 z-40 flex items-center gap-1" aria-label="窗口控制">
          <NativeWindowControls detachedView={detachedView} mayNavigate={mayNavigate} />
        </div>
        <LeftNavigationRail
          activeNav={activeNav}
          onSelectNav={nav}
          canDetachNav={(id) => !!window.veilDesktop.detachView && !!NATIVE_VIEW[id]}
          onDetachNav={(id, point) => { const target = NATIVE_VIEW[id]; if (target) void window.veilDesktop.detachView?.(target, point); }}
          expanded={sidebarExpanded}
          onToggleExpand={() => setSidebarExpanded((v) => !v)}
          theme={theme}
          onSelectTheme={selectTheme}
          allowanceBalance={timeline.balance}
          daysTogether={timeline.together.days || 0}
          streakDays={timeline.together.streak}
          streakLitToday={timeline.together.lit_today}
          peterName={displayName}
          peterAvatarUrl={avatar}
        />
        <main
          data-has-wallpaper={activeWallpaper ? "true" : undefined}
          className="flex-1 flex flex-col min-w-0 min-h-0 relative veil-chat-atmosphere overflow-hidden isolate sm:my-[6px] sm:mr-[6px] sm:rounded-[24px]"
          style={{ border: "1px solid var(--veil-hairline)" }}
        >
          {appearanceLayers}
          <div className={"relative z-10 flex-1 flex flex-col min-w-0 min-h-0" + (!models.length ? " pt-9" : "")}>
            <div data-window-drag aria-hidden="true" className="veil-window-drag absolute top-0 left-0 right-[110px] h-9 z-20" />
            {models.length > 0 && (
              <TopModelIsland {...modelIsland} />
            )}
            {errorBanner}
            {page}
          </div>
        </main>
      </div>
    </div>
  );
}
