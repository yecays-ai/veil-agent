import { useEffect, useLayoutEffect, useRef } from "react";
import type { ThemeId } from "../types/veil";
import { errorMessage } from "./uiPrimitives";

const file = location.protocol === "file:";
const FRAME_URL = file
  ? new URL("../../bookkeeping/dist/index.html", location.href).href
  : "/mobile/bookkeeping/dist/index.html";
const FRAME_ORIGIN = file ? "null" : location.origin;
const TARGET_ORIGIN = file ? "*" : FRAME_ORIGIN;
const paletteKeys = [
  "shell-solid",
  "outer-bg",
  "surface-strong",
  "surface-muted",
  "surface-hover",
  "ink",
  "ink-secondary",
  "ink-muted",
  "ink-faint",
  "border",
  "hairline",
] as const;

function bookkeepingRequest(path: unknown, body: unknown) {
  const only = (v: unknown, keys: string[]): v is Record<string, unknown> =>
    !!v && typeof v === "object" && !Array.isArray(v) && Object.keys(v).every((k) => keys.includes(k));
  const budget =
    (path === "/api/models" && only(body, ["limits"]) && only(body.limits, ["daily_cny", "monthly_cny"])) ||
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
  view = "home",
  member = "lan",
  onExit,
  phoneShell = false,
}: {
  theme: ThemeId;
  view?: "home" | "wallet" | "api_budget";
  member?: "lan" | "peter";
  onExit?: () => void;
  phoneShell?: boolean;
}) {
  const frame = useRef<HTMLIFrameElement>(null);
  const themeRef = useRef(theme);
  themeRef.current = theme;
  const phoneShellRef = useRef(phoneShell);
  phoneShellRef.current = phoneShell;
  const exitRef = useRef(onExit);
  exitRef.current = onExit;
  const syncTheme = () => {
    const target = frame.current?.contentWindow;
    if (!target) return;
    const style = getComputedStyle(document.documentElement);
    const palette = Object.fromEntries(paletteKeys.map((key) => [key, style.getPropertyValue("--veil-" + key).trim()]));
    target.postMessage(
      {
        type: "bookkeepingTheme",
        theme: themeRef.current,
        palette,
      },
      TARGET_ORIGIN,
    );
    target.postMessage(
      {
        type: "bookkeepingRefresh",
        alpha: phoneShellRef.current ? 1 : 0.78,
        refresh: false,
      },
      TARGET_ORIGIN,
    );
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
    return () => cancelAnimationFrame(id);
  }, [theme, phoneShell]);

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
      style={{ backgroundColor: phoneShell ? "var(--veil-shell-solid)" : "transparent" }}
      sandbox="allow-scripts allow-same-origin allow-forms allow-downloads allow-modals"
      referrerPolicy="no-referrer"
    />
  );
}
