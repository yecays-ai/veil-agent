import { useEffect, useLayoutEffect, useRef } from "react";
import type { ThemeId } from "../types/veil";
import { errorMessage } from "./uiPrimitives";

const file = location.protocol === "file:";
const FRAME_URL = file
  ? new URL("../../bookkeeping/dist/index.html", location.href).href
  : "/mobile/bookkeeping/dist/index.html";
const FRAME_ORIGIN = file ? "null" : location.origin;
const TARGET_ORIGIN = file ? "*" : FRAME_ORIGIN;
const paletteKeys = ["shell-solid", "surface-strong", "surface-muted", "ink", "ink-secondary", "ink-muted", "ink-faint", "border"] as const;

function bookkeepingRequest(path: unknown, body: unknown) {
  const only = (v: unknown, keys: string[]): v is Record<string, unknown> =>
    !!v && typeof v === "object" && !Array.isArray(v) && Object.keys(v).every((k) => keys.includes(k));
  const limitKeys = ["daily_cny", "monthly_cny"];
  const budget =
    (path === "/api/models" && only(body, ["limits", "previous_limits"]) &&
      only(body.limits, limitKeys) && only(body.previous_limits, limitKeys)) ||
    (path === "/api/budget/category" &&
      only(body, ["limits"]) &&
      only(body.limits, ["autonomy", "daily_max_runs", "glance"])) ||
    (path === "/api/experience-memory" && only(body, ["daily_budget_cny"])) ||
    (path === "/api/brain/consolidation/settings" &&
      only(body, ["values", "expected_revision"]) &&
      only(body.values, ["enabled", "daily_budget_cny", "interval_hours", "max_runs_per_day"]));
  if (
    typeof path !== "string" ||
    (!budget &&
      !(["/api/bookkeeping", "/api/wallet"].includes(path) || (path === "/api/budget/summary" && body === undefined)))
  )
    throw Error("不支持的账本请求");
  return window.veilDesktop.request(path, body);
}

export function BookkeepingView({
  theme,
  userName,
  characterName,
  revision,
  view = "home",
  member = "lan",
  onExit,
  phoneShell = false,
}: {
  theme: ThemeId;
  userName: string;
  characterName: string;
  revision: number;
  view?: "home" | "wallet" | "api_budget";
  member?: "lan" | "peter";
  onExit?: () => void;
  phoneShell?: boolean;
}) {
  const frame = useRef<HTMLIFrameElement>(null);
  const themeRef = useRef(theme);
  themeRef.current = theme;
  const namesRef = useRef({ lan: userName, peter: characterName });
  namesRef.current = { lan: userName, peter: characterName };
  const phoneShellRef = useRef(phoneShell);
  phoneShellRef.current = phoneShell;
  const exitRef = useRef(onExit);
  exitRef.current = onExit;
  const readSafeInsets = () => {
    if (!phoneShellRef.current) return { safeTop: 0, safeBottom: 0 };
    const probe = document.createElement("div");
    probe.style.cssText =
      "position:fixed;visibility:hidden;pointer-events:none;padding-top:var(--phone-safe-top,env(safe-area-inset-top,0px));padding-bottom:max(0px,calc(env(safe-area-inset-bottom,0px) - var(--phone-system-bottom,0px)))";
    document.body.append(probe);
    const cs = getComputedStyle(probe);
    const rawTop = Math.round(parseFloat(cs.paddingTop) || 0);
    const safeTop = rawTop >= 44 ? Math.max(0, rawTop - 5) : rawTop;
    const safeBottom = Math.round(parseFloat(cs.paddingBottom) || 0);
    probe.remove();
    return { safeTop, safeBottom };
  };

  const syncTheme = () => {
    const target = frame.current?.contentWindow;
    if (!target) return;
    const style = getComputedStyle(document.documentElement);
    const palette = Object.fromEntries(paletteKeys.map((key) => [key, style.getPropertyValue("--veil-" + key).trim()]));
    const { safeTop, safeBottom } = readSafeInsets();
    target.postMessage({ type: "bookkeepingTheme", theme: themeRef.current, memberNames: namesRef.current, palette, safeTop, safeBottom }, TARGET_ORIGIN);
    target.postMessage({ type: "bookkeepingRefresh", alpha: 0.78, refresh: false }, TARGET_ORIGIN);
  };

  useLayoutEffect(() => {
    let alive = true;
    const receive = async (event: MessageEvent) => {
      if (event.source !== frame.current?.contentWindow || event.origin !== FRAME_ORIGIN) return;
      const { type, id, path, body } = event.data ?? {};
      if (type === "bookkeepingExit") {
        exitRef.current?.();
        return;
      }
      if (type !== "bookkeepingRequest" || typeof id !== "string") return;
      let result;
      try {
        result = await bookkeepingRequest(path, body);
      } catch (e) {
        result = { ok: false, status: 400, data: { error: errorMessage(e) } };
      }
      if (alive && event.source === frame.current?.contentWindow) {
        (event.source as Window).postMessage({ type: "bookkeepingResponse", id, result }, TARGET_ORIGIN);
        if (path === "/api/bookkeeping") syncTheme();
      }
    };
    window.addEventListener("message", receive);
    return () => {
      alive = false;
      window.removeEventListener("message", receive);
    };
  }, []);

  useEffect(() => {
    const id = requestAnimationFrame(syncTheme);
    const sub = new AbortController();
    window.addEventListener("resize", syncTheme, { signal: sub.signal });
    window.addEventListener("orientationchange", syncTheme, { signal: sub.signal });
    return () => {
      cancelAnimationFrame(id);
      sub.abort();
    };
  }, [theme, phoneShell, userName, characterName]);

  useEffect(() => {
    if (revision) frame.current?.contentWindow?.postMessage({ type: "bookkeepingRefresh" }, TARGET_ORIGIN);
  }, [revision]);

  const params = new URLSearchParams({ view, member, ...(phoneShell ? { phone: "1" } : {}) });
  return (
    <iframe
      ref={frame}
      title="我们的账本"
      src={FRAME_URL + "?" + params}
      onLoad={syncTheme}
      className={
        "block w-full h-full flex-1 min-h-0 min-w-0 border-0 " + (phoneShell ? "rounded-none" : "rounded-[20px]")
      }
      style={{ backgroundColor: "transparent" }}
      sandbox="allow-scripts allow-same-origin allow-forms allow-downloads allow-modals"
      referrerPolicy="no-referrer"
    />
  );
}
