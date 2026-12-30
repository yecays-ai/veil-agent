type MobilePushRoute = "chat" | "approval" | `approval=${string}`;
export type MobilePushState = { enabled: boolean; busy: boolean; available: boolean; message: string };
type PushListener = (state: MobilePushState) => void;
type MobileTransport = {
  bridge: Window["veilDesktop"];
  setMobileView: (chat: boolean, scroll?: HTMLElement | null) => void;
  isEditingDraft: () => boolean;
  setPushRouteHandler: (handler: (route: MobilePushRoute) => void) => () => void;
  configurePush: (listener: PushListener) => () => void;
  setPushEnabled: (enabled: boolean) => Promise<void>;
};
let installed: MobileTransport | null = null;
export function chatCovered() {
  return Array.from(document.querySelectorAll('dialog[open], [aria-modal="true"]')).some((node) => {
    const style = getComputedStyle(node);
    return node.getClientRects().length && style.visibility === "visible" && style.opacity !== "0";
  });
}

export function installMobileTransport(): MobileTransport | null {
  if (installed || window.veilDesktop) return installed;
  const root = document.documentElement;
  const token = new URLSearchParams(location.search).get("t") || "";
  const roleId = root.dataset?.veilRole || "";
  const standalone =
    (navigator as Navigator & { standalone?: boolean }).standalone === true ||
    matchMedia("(display-mode: standalone)").matches;
  root.classList.add("mobile");
  root.style.setProperty("--phone-safe-top", "env(safe-area-inset-top, 0px)");
  root.style.setProperty("--phone-safe-bottom", "env(safe-area-inset-bottom, 0px)");
  root.classList.toggle("phone-standalone", standalone);
  root.classList.toggle(
    "mobile-voice",
    isSecureContext &&
      typeof navigator.mediaDevices?.getUserMedia === "function" &&
      typeof MediaRecorder !== "undefined",
  );

  let isChat = false,
    scroll: HTMLElement | null = null,
    startedAt = 0,
    binding: string | null = null;
  function phoneView() {
    if (!isChat || document.visibilityState !== "visible") return ":other";
    if (!scroll || !scroll.clientHeight || chatCovered()) return ":chat:";
    const bounds = scroll.getBoundingClientRect();
    const seen = Array.from(scroll.querySelectorAll<HTMLElement>("[data-push-event]"))
      .slice(-32)
      .filter((node) => {
        const rect = node.getBoundingClientRect();
        return rect.height && rect.bottom > bounds.top && rect.top < bounds.bottom;
      })
      .map((node) => node.dataset.pushEvent)
      .filter((id) => /^\d+$/.test(id || ""));
    const following = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 80;
    // Until the real timeline has event IDs, never suppress notifications as if they had been seen.
    return (following && seen.length ? ":live:" : ":chat:") + seen.join(",");
  }
  const request = async (path: string, body?: unknown, timeoutMs = 30000, keepalive = false) => {
    const target = new URL(path, location.origin);
    if (!path.startsWith("/api/") || target.origin !== location.origin || !target.pathname.startsWith("/api/")) {
      return { ok: false, status: 0, data: { error: "无效的请求路径。" } };
    }
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), Math.max(1000, Math.min(120000, timeoutMs)));
    const polling = target.pathname === "/api/events";
    const post = body !== undefined;
    try {
      const response = await fetch(target.pathname + target.search, {
        method: post ? "POST" : "GET",
        headers: {
          "X-Token": token,
          ...(roleId ? { "X-Veil-Role": roleId } : {}),
          ...(polling && binding && startedAt > 0
            ? { "X-Veil-Phone-View": binding + ":" + startedAt + phoneView() }
            : {}),
          ...(post ? { "Content-Type": "application/json" } : {}),
        },
        body: post ? JSON.stringify(body) : undefined,
        keepalive,
        signal: controller.signal,
        cache: "no-store",
        credentials: "omit",
        redirect: "error",
      });
      const data = await response.json().catch(() => ({}));
      if (response.ok && polling && Number.isFinite(data.started_at)) startedAt = data.started_at;
      if (response.ok && target.pathname === "/api/mobile/activity") {
        const action = (body as { action?: string } | undefined)?.action;
        if (action === "pair" || action === "clear") {
          if (action === "clear") activitySession = crypto.randomUUID();
          reportedView = "";
          reportActivityView();
        }
      }
      return { ok: response.ok, status: response.status, data };
    } catch (error) {
      return { ok: false, status: 0, data: { error: error instanceof Error ? error.message : "连接中断。" } };
    } finally {
      clearTimeout(timer);
    }
  };
  let activitySession = crypto.randomUUID();
  let reportedView = "";
  const reportActivityView = (hidden = document.visibilityState !== "visible") => {
    const view = hidden ? "hidden" : isChat ? "chat" : "app";
    if (view === reportedView) return;
    if (reportedView === "hidden") activitySession = crypto.randomUUID();
    reportedView = view;
    void request("/api/mobile/activity", { action: "pwa_view", session: activitySession, view, at: Date.now() / 1000 }, 5000, true);
  };
  document.addEventListener("visibilitychange", () => reportActivityView());
  window.addEventListener("pagehide", () => reportActivityView(true));
  window.addEventListener("pageshow", () => reportActivityView());
  const fileUrl = async (kind: string, name: string, pattern: RegExp) => {
    if (typeof name !== "string" || name.includes("..") || !pattern.test(name)) throw new Error("无效的文件名。");
    return "/" + kind + "/" + encodeURIComponent(name) + "?t=" + encodeURIComponent(token) + (roleId ? "&role=" + encodeURIComponent(roleId) : "");
  };
  const AVATAR_KEY = roleId === "peter" ? "veil.mobile.character.avatar.v1" : `veil.mobile.character.avatar.v1:${roleId}`;
  const avatarListeners = new Set<(url: string | null) => void>();
  const readStoredAvatar = (): string | null => {
    try {
      return roleId ? localStorage.getItem(AVATAR_KEY) || null : null;
    } catch {
      return null;
    }
  };
  const emitAvatar = (url: string | null) => {
    avatarListeners.forEach((fn) => fn(url));
  };

  window.veilDesktop = {
    request,
    mediaUrl: (name) => fileUrl("media", name, /^[A-Za-z0-9_.-]{1,180}$/),
    stickerUrl: (name) => fileUrl("sticker", name, /^[0-9a-f]{32}\.(png|jpg|gif|webp|svg)$/),
    openAttachment: async (id, filename) => {
      if (!/^[0-9a-f]{32}$/.test(id) || filename !== id + ".html") throw Error("无效的网页附件");
      const panel = document.createElement("dialog");
      panel.setAttribute("aria-label", "网页附件预览");
      panel.className = "veil-attachment-dialog";
      const close = document.createElement("button");
      close.type = "button";
      close.textContent = "关闭";
      close.onclick = () => panel.close();
      const frame = document.createElement("iframe");
      frame.title = "网页附件";
      frame.sandbox.add("allow-scripts");
      frame.referrerPolicy = "no-referrer";
      frame.src = await fileUrl("mobile-preview", filename, /^[0-9a-f]{32}\.html$/);
      panel.append(close, frame);
      panel.addEventListener("close", () => panel.remove(), { once: true });
      document.body.append(panel);
      panel.showModal();
    },
    attachmentText: async (id) => {
      if (!/^[0-9a-f]{32}$/.test(id)) throw new Error("无效的附件。");
      const result = await request("/api/attachment-text?id=" + id);
      if (!result.ok) throw new Error(result.data.error || "附件无法读取。");
      return result.data.text;
    },
    copyText: async (text) => {
      if (navigator.clipboard?.writeText) {
        try {
          await navigator.clipboard.writeText(text);
          return;
        } catch {
          /* iOS selection fallback */
        }
      }
      const input = document.createElement("textarea");
      input.value = text;
      input.style.cssText = "position:fixed;left:-9999px";
      document.body.append(input);
      input.focus();
      input.select();
      const copied = document.execCommand("copy");
      input.remove();
      if (!copied) throw new Error("复制失败");
    },
    getVisualTheme: async () => ({ visualTheme: localStorage.getItem("veil-mobile-visual-theme") }),
    saveTheme: async (theme) => {
      localStorage.setItem("veil-mobile-visual-theme", theme);
    },
    getAvatar: async () => readStoredAvatar(),
    saveAvatar: async (dataUrl: string) => {
      if (!roleId) throw Error("手机角色身份暂不可用，请重新连接。");
      localStorage.setItem(AVATAR_KEY, dataUrl);
      emitAvatar(dataUrl);
      return true;
    },
    clearAvatar: async () => {
      if (!roleId) return false;
      localStorage.removeItem(AVATAR_KEY);
      emitAvatar(null);
      return true;
    },
    onAvatarChanged: (listener) => {
      avatarListeners.add(listener);
      return () => avatarListeners.delete(listener);
    },
    getBackground: async () => {
      const response = await request("/api/mobile/background");
      return response.ok ? response.data.dataUrl || null : null;
    },
    windowControl: async () => false,
    onWindowMaximized: () => () => {},
  };

  let dismissedKeyboard = false;
  const activeDraft = () => isChat && !!document.activeElement?.matches("[data-chat-draft]");
  const composerVisibilityChanged = () => window.dispatchEvent(new Event("veil:composer-visibility"));
  const resumeDraft = (event: Event) => {
    if (!(event.target instanceof Element) || !event.target.matches("[data-chat-draft]")) return;
    dismissedKeyboard = false;
    composerVisibilityChanged();
  };
  for (const event of ["focusin", "pointerdown", "input"]) document.addEventListener(event, resumeDraft);
  document.addEventListener("focusout", (event) => {
    if (event.target instanceof Element && event.target.matches("[data-chat-draft]")) composerVisibilityChanged();
  });

  // The recent measured height is for a replacement panel; the viewport height exists only while the keyboard is open.
  const viewport = window.visualViewport;
  if (viewport) {
    let frame = 0,
      layoutWidth = innerWidth,
      restingHeight = innerHeight;
    const syncViewport = () => {
      if (frame) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        if (Math.abs(innerWidth - layoutWidth) > 60) {
          layoutWidth = innerWidth;
          restingHeight = innerHeight;
          root.style.removeProperty("--phone-keyboard-height");
        }
        restingHeight = Math.max(restingHeight, innerHeight);
        const editing = document.activeElement?.matches(
          "textarea,select,input:not([type=checkbox],[type=radio],[type=range],[type=file],[type=button],[type=submit],[type=reset],[type=color],[type=hidden],[type=image]),[contenteditable]:not([contenteditable=false])",
        );
        const wasOpen = root.classList.contains("phone-keyboard-open");
        const wasDismissed = dismissedKeyboard;
        const keyboard =
          (!!editing || wasOpen) && Math.abs(viewport.scale - 1) < 0.01 && restingHeight - viewport.height > 100;
        const following =
          scroll && scroll.clientHeight > 0 && scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 80;
        if (keyboard) {
          if (activeDraft())
            root.style.setProperty("--phone-keyboard-height", Math.round(restingHeight - viewport.height) + "px");
          root.style.setProperty("--phone-viewport-height", Math.round(viewport.height) + "px");
          root.style.setProperty("--phone-viewport-top", Math.round(Math.max(0, viewport.offsetTop)) + "px");
        } else {
          root.style.removeProperty("--phone-viewport-height");
          root.style.removeProperty("--phone-viewport-top");
          if (standalone && Math.abs(viewport.scale - 1) < 0.01) {
            // WebKit #313800: the system may already reserve the home-indicator strip.
            const style = getComputedStyle(root);
            const safeTop = parseFloat(style.getPropertyValue("--phone-safe-top"));
            const safeBottom = parseFloat(style.getPropertyValue("--phone-safe-bottom"));
            const reserved = screen.height - innerHeight;
            const shellAlreadyCovers = document.body.getBoundingClientRect().height >= screen.height - 2;
            const alreadyInset =
              !shellAlreadyCovers &&
              Math.abs(screen.width - innerWidth) <= 2 &&
              Math.abs(viewport.height - innerHeight) <= 2 &&
              viewport.offsetTop <= 1 &&
              safeBottom > 0 &&
              safeTop > safeBottom &&
              Math.abs(reserved - safeTop) <= 2;
            root.style.setProperty("--phone-system-bottom", alreadyInset ? safeBottom + "px" : "0px");
          }
        }
        if (keyboard && activeDraft()) dismissedKeyboard = false;
        else if (wasOpen && !keyboard && activeDraft() && Math.abs(viewport.scale - 1) < 0.01) dismissedKeyboard = true;
        root.classList.toggle("phone-keyboard-open", keyboard);
        root.classList.toggle("phone-draft-keyboard-open", keyboard && activeDraft());
        if (wasOpen !== keyboard || wasDismissed !== dismissedKeyboard) composerVisibilityChanged();
        if (wasOpen && !keyboard && scrollY) window.scrollTo(0, 0);
        if (following && scroll && (wasOpen || keyboard)) scroll.scrollTop = scroll.scrollHeight;
      });
    };
    const onOrientationChange = () => {
      layoutWidth = innerWidth;
      restingHeight = innerHeight;
      root.style.removeProperty("--phone-keyboard-height");
      syncViewport();
    };
    const onForeground = () => {
      if (document.visibilityState === "visible") syncViewport();
    };
    viewport.addEventListener("resize", syncViewport);
    viewport.addEventListener("scroll", syncViewport, { passive: true });
    window.addEventListener("resize", syncViewport);
    window.addEventListener("orientationchange", onOrientationChange);
    window.addEventListener("pageshow", syncViewport);
    document.addEventListener("visibilitychange", onForeground);
    document.addEventListener("focusin", syncViewport);
    document.addEventListener("focusout", syncViewport);
    syncViewport();
  }

  let routeHandler: ((route: MobilePushRoute) => void) | null = null;
  let pendingRoute: MobilePushRoute | null = null;
  const openRoute = (route: unknown) => {
    if (typeof route !== "string" || !/^(?:chat|approval(?:=(?:[a-f0-9]{12}|live-\d+))?)$/.test(route)) return;
    if (routeHandler) routeHandler(route as MobilePushRoute);
    else pendingRoute = route as MobilePushRoute;
  };
  const openFromNotification = () => {
    const url = new URL(location.href);
    const route = url.searchParams.get("from_push") || (url.hash.startsWith("#push-") ? url.hash.slice(6) : "");
    if (!route) return;
    openRoute(route);
    url.searchParams.delete("from_push");
    if (url.hash.startsWith("#push-")) url.hash = "";
    history.replaceState(null, "", url.pathname + url.search + url.hash);
  };
  openFromNotification();
  window.addEventListener("hashchange", openFromNotification);
  navigator.serviceWorker?.addEventListener("message", (event) => {
    if (event.data?.type === "veil-push-open") openRoute(event.data.route);
  });

  const listeners = new Set<PushListener>();
  let state: MobilePushState = { enabled: false, busy: true, available: false, message: "" };
  let registration: ServiceWorkerRegistration,
    key: Uint8Array<ArrayBuffer>,
    subscription: PushSubscription | null = null;
  let configuring = false;
  const update = (next: Partial<MobilePushState>) => {
    state = { ...state, ...next };
    listeners.forEach((listener) => listener(state));
  };
  const rememberLaunch = async () => {
    const launch = new URL("/mobile/", location.origin);
    launch.searchParams.set("t", token);
    await (await caches.open("veil-phone-push")).put("/mobile/push-launch", new Response(launch.href));
  };
  const setupPush = async () => {
    if (!isSecureContext || !navigator.serviceWorker || !("PushManager" in window)) {
      update({ busy: false, message: "需要受信任的 HTTPS 手机入口。" });
      return;
    }
    if (!standalone && !matchMedia("(display-mode: standalone)").matches) {
      update({ busy: false, message: "请从 iPhone 主屏幕上的网页图标进入，再开启通知。" });
      return;
    }
    try {
      const setup = await request("/api/mobile/push");
      if (!setup.ok) throw new Error(setup.data.error || "无法读取通知设置。");
      await navigator.serviceWorker.register("/mobile/mobile-push-sw.js");
      registration = await navigator.serviceWorker.ready;
      const encoded = setup.data.public_key.replace(/-/g, "+").replace(/_/g, "/");
      key = Uint8Array.from(atob(encoded.padEnd(Math.ceil(encoded.length / 4) * 4, "=")), (c) => c.charCodeAt(0));
      subscription = await registration.pushManager.getSubscription();
      const applicationKey = subscription?.options.applicationServerKey;
      const storedKey = applicationKey && new Uint8Array(applicationKey);
      if (
        subscription &&
        (!setup.data.subscribed ||
          !storedKey ||
          storedKey.length !== key.length ||
          !storedKey.every((value, index) => value === key[index]))
      ) {
        await subscription.unsubscribe();
        subscription = null;
      }
      const localBinding = subscription
        ? Array.from(
            new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(subscription.endpoint))),
            (value) => value.toString(16).padStart(2, "0"),
          ).join("")
        : null;
      const enabled = Boolean(
        localBinding && localBinding === setup.data.binding && Notification.permission === "granted",
      );
      if (enabled) await rememberLaunch();
      binding = enabled ? localBinding : null;
      update({
        enabled,
        busy: false,
        available: true,
        message: setup.data.subscribed && !enabled ? "这台手机未连接通知，可在这里开启。" : "",
      });
    } catch (error) {
      update({ busy: false, available: false, message: error instanceof Error ? error.message : "无法读取通知设置。" });
    }
  };
  installed = {
    bridge: window.veilDesktop,
    isEditingDraft: () => activeDraft() && !dismissedKeyboard,
    setMobileView(chat, element) {
      isChat = chat;
      scroll = element || null;
      reportActivityView();
    },
    setPushRouteHandler(handler) {
      routeHandler = handler;
      if (pendingRoute) {
        handler(pendingRoute);
        pendingRoute = null;
      }
      return () => {
        if (routeHandler === handler) routeHandler = null;
      };
    },
    configurePush(listener) {
      listeners.add(listener);
      listener(state);
      if (!configuring) {
        configuring = true;
        void setupPush();
      }
      return () => {
        listeners.delete(listener);
      };
    },
    async setPushEnabled(enabled) {
      if (!state.available || state.busy || enabled === state.enabled) return;
      update({ busy: true });
      try {
        if (enabled) {
          if (Notification.permission !== "granted" && (await Notification.requestPermission()) !== "granted")
            throw new Error("没有授予通知权限。");
          subscription ||= await registration.pushManager.subscribe({
            userVisibleOnly: true,
            applicationServerKey: key,
          });
          await rememberLaunch();
        }
        const next = await request("/api/mobile/push", { subscription: enabled ? subscription!.toJSON() : null });
        if (!next.ok) throw new Error(next.data.error || "通知设置没有保存。");
        binding = enabled ? next.data.binding : null;
        update({ enabled, message: "" });
        if (!enabled) {
          await caches.delete("veil-phone-push");
          await subscription?.unsubscribe();
          subscription = null;
        }
      } catch (error) {
        update({
          message:
            Notification.permission === "denied"
              ? "iPhone 未允许通知，请到系统设置打开。"
              : error instanceof Error
                ? error.message
                : "通知设置没有保存。",
        });
      } finally {
        update({ busy: false });
      }
    },
  };
  return installed;
}
