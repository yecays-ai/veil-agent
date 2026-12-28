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

function onlyKeys(value: unknown, keys: string[]): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value) && Object.keys(value).every(key => keys.includes(key));
}

function allowedRequest(path: unknown, body: unknown): path is string {
  switch (path) {
    case "/api/bookkeeping":
    case "/api/wallet":
      return true;
    case "/api/budget/summary":
      return body === undefined;
    case "/api/models":
    case "/api/budget/category": {
      const keys = path === "/api/models" ? ["daily_cny", "monthly_cny"] : ["autonomy", "daily_max_runs", "glance"];
      return onlyKeys(body, ["limits", "previous_limits"]) &&
        onlyKeys(body.limits, keys) && onlyKeys(body.previous_limits, keys);
    }
    case "/api/experience-memory":
      return onlyKeys(body, ["daily_budget_cny", "previous_daily_budget_cny"]);
    case "/api/brain/consolidation/settings":
      return onlyKeys(body, ["values", "expected_revision"]) &&
        onlyKeys(body.values, ["enabled", "daily_budget_cny", "interval_hours", "max_runs_per_day"]);
    default:
      return false;
  }
}

export function BookkeepingView(props: {
  theme: ThemeId;
  userName: string;
  characterName: string;
  revision?: number;
  epoch: number;
  view?: "home" | "wallet" | "api_budget";
  onExit?: () => void;
  phoneShell?: boolean;
}) {
  const { theme, phoneShell, userName, characterName, revision, view = "home" } = props;
  const frame = useRef<HTMLIFrameElement>(null);
  const lastEpoch = useRef(props.epoch);
  const latest = useRef(props);
  latest.current = props;

  const readSafeInsets = () => {
    if (!latest.current.phoneShell) return { safeTop: 0, safeBottom: 0 };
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
    const { theme, userName, characterName } = latest.current;
    const memberNames = { lan: userName, peter: characterName };
    target.postMessage({ type: "bookkeepingTheme", theme, memberNames, palette, safeTop, safeBottom }, TARGET_ORIGIN);
  };

  useLayoutEffect(() => {
    const sub = new AbortController();
    const receive = async (event: MessageEvent) => {
      const source = frame.current?.contentWindow;
      if (!source || event.source !== source || event.origin !== FRAME_ORIGIN) return;
      const { type, id, path, body } = event.data ?? {};
      if (type === "bookkeepingExit") {
        latest.current.onExit?.();
        return;
      }
      if (type !== "bookkeepingRequest" || typeof id !== "string") return;
      let result;
      try {
        if (!allowedRequest(path, body)) throw Error("不支持的账本请求");
        result = await window.veilDesktop.request(path, body);
      } catch (e) {
        result = { ok: false, status: 400, data: { error: errorMessage(e) } };
      }
      if (sub.signal.aborted || source !== frame.current?.contentWindow) return;
      source.postMessage({ type: "bookkeepingResponse", id, result }, TARGET_ORIGIN);
      if (path === "/api/bookkeeping") syncTheme();
    };
    window.addEventListener("message", receive, { signal: sub.signal });
    return () => sub.abort();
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
    const force = lastEpoch.current !== props.epoch;
    frame.current?.contentWindow?.postMessage({ type: "bookkeepingRefresh", revision, force }, TARGET_ORIGIN);
    lastEpoch.current = props.epoch;
  }, [revision, props.epoch]);

  const params = new URLSearchParams({ view, member: "lan", ...(phoneShell ? { phone: "1" } : {}) });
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
