import React, { useEffect, useRef, useState } from "react";
import { ExternalLink, Pin, PinOff } from "lucide-react";
import { NavId, ThemeId } from "../types/veil";
import { THEME_OPTIONS } from "../constants/settingsData";
import { formatCurrency } from "./uiPrimitives";
import {
  ActivityPulseSoftIcon,
  BrainSoftIcon,
  ChatBubbleSoftIcon,
  JournalSoftIcon,
  LedgerSoftIcon,
  McpPlugSoftIcon,
  PeterAvatar,
  ProfileSoftIcon,
  SettingsSoftIcon,
  SparkFlameIcon,
  SystemTerminalSoftIcon,
  VaultSoftIcon,
  VeilLogoMark,
} from "./icons/VeilIcons";

interface LeftNavigationRailProps {
  activeNav: NavId;
  onSelectNav: (id: NavId) => void;
  onDetachNav?: (id: NavId, point: { x: number; y: number }) => void;
  canDetachNav?: (id: NavId) => boolean;
  expanded: boolean;
  onToggleExpand: () => void;
  theme: ThemeId;
  onSelectTheme: (theme: ThemeId) => void;
  allowanceBalance: number | null;
  daysTogether: number;
  streakDays: number;
  streakLitToday: boolean;
  peterName?: string;
  peterAvatarUrl?: string | null;
}

type RailItem = readonly [id: NavId, label: string, hint: string, Icon: typeof ChatBubbleSoftIcon];
const NAV_GROUPS: readonly (readonly [title: string, items: readonly RailItem[]])[] = [
  [
    "日常",
    [
      ["chat", "聊天", "Chat", ChatBubbleSoftIcon],
      ["journal", "生活记录", "Journal", JournalSoftIcon],
      ["activity", "自主活动", "Pulse", ActivityPulseSoftIcon],
      ["my-profile", "我的主页", "Me", ProfileSoftIcon],
    ],
  ],
  [
    "Veil Brain",
    [
      ["memory-vault", "记忆库", "Memory", BrainSoftIcon],
      ["recall", "记忆引擎", "Engine", VaultSoftIcon],
    ],
  ],
  [
    "管理",
    [
      ["ledger", "账本预算", "Ledger", LedgerSoftIcon],
      ["mcp", "工具与 MCP", "MCP", McpPlugSoftIcon],
      ["diagnostics", "指令与诊断", "System", SystemTerminalSoftIcon],
      ["settings", "统一配置", "Config", SettingsSoftIcon],
    ],
  ],
];

const revealStyle = (open: boolean, offset = -8, interactive = false): React.CSSProperties => ({
  opacity: open ? 1 : 0,
  transform: open ? "translateX(0)" : `translateX(${offset}px)`,
  ...(interactive ? { pointerEvents: open ? "auto" : "none" } : {}),
});

export function LeftNavigationRail({
  activeNav,
  onSelectNav,
  onDetachNav,
  canDetachNav,
  expanded: pinned,
  onToggleExpand: onTogglePin,
  theme,
  onSelectTheme,
  allowanceBalance,
  daysTogether,
  streakDays,
  streakLitToday,
  peterName = "Peter",
  peterAvatarUrl = null,
}: LeftNavigationRailProps) {
  const [hovered, setHovered] = useState(false);
  const [menu, setMenu] = useState<{ id: NavId; x: number; y: number } | null>(null);
  const popover = useRef<HTMLDivElement>(null);
  const hoverTimer = useRef<number | undefined>(undefined);
  const clearTimer = () => window.clearTimeout(hoverTimer.current);
  const scheduleHover = (open: boolean) => {
    clearTimer();
    hoverTimer.current = window.setTimeout(() => setHovered(open), open ? 30 : 180);
  };
  useEffect(() => clearTimer, []);

  const contextMenu = (id: NavId, event: React.MouseEvent<HTMLButtonElement>) => {
    if (!onDetachNav || !canDetachNav?.(id) || !popover.current) return;
    event.preventDefault();
    const x = event.clientX || event.currentTarget.getBoundingClientRect().right;
    const y = event.clientY || event.currentTarget.getBoundingClientRect().top;
    Object.assign(popover.current.style, {
      left: Math.max(8, Math.min(x, window.innerWidth - 160)) + "px",
      top: Math.max(8, Math.min(y, window.innerHeight - 54)) + "px",
    });
    setMenu({ id, x: event.screenX || window.screenX + x, y: event.screenY || window.screenY + y });
    popover.current.showPopover();
    popover.current.querySelector("button")?.focus();
  };

  const isExpanded = pinned || hovered || !!menu;
  const isFloatingHover = !pinned && (hovered || !!menu);

  return (
    <div
      className="relative h-full shrink-0 z-[35] transition-[width] duration-300 veil-rail-ease"
      data-desktop-rail
      style={{ width: pinned ? "236px" : "76px" }}
      onMouseEnter={() => scheduleHover(true)}
      onMouseLeave={() => scheduleHover(false)}
      onFocus={() => setHovered(true)}
      onBlur={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
          clearTimer();
          setHovered(false);
        }
      }}
    >
      <div
        className="absolute inset-y-0 left-0 h-full overflow-hidden transition-[width,background-color,box-shadow,border-radius] duration-300 veil-rail-ease"
        style={{
          width: isExpanded ? "236px" : "76px",
          backgroundColor: isFloatingHover ? "var(--veil-shell-bg)" : "transparent",
          backdropFilter: isFloatingHover ? "blur(22px)" : "none",
          borderTopRightRadius: isFloatingHover ? "26px" : "0px",
          borderBottomRightRadius: isFloatingHover ? "26px" : "0px",
          boxShadow: isFloatingHover ? "inset -1px 0 0 var(--veil-border), var(--veil-shadow-float)" : "none",
        }}
      >
        <aside className="h-full w-full flex flex-col justify-between py-4 px-[11px] select-none overflow-hidden" aria-label="主导航">
          <div className="w-full flex flex-col gap-2.5 shrink-0">
            <div className="w-full h-10 flex items-center justify-between px-[7px]">
              <button
                type="button"
                onClick={() => onSelectNav("chat")}
                className="flex items-center cursor-pointer group focus-visible:outline-none min-w-0"
                title="VEIL"
              >
                <span className="w-10 h-10 shrink-0 flex items-center justify-center transition-transform duration-300 group-hover:rotate-12" style={{ color: "var(--veil-accent)" }}>
                  <VeilLogoMark className="w-6 h-6" />
                </span>
                <span
                  className="font-editorial text-[23px] tracking-[0.22em] font-medium leading-none whitespace-nowrap pl-1 transition-all duration-300 veil-rail-ease"
                  style={{ color: "var(--veil-ink)", ...revealStyle(isExpanded) }}
                >
                  VEIL
                </span>
              </button>
              <button
                type="button"
                onClick={() => {
                  clearTimer();
                  onTogglePin();
                }}
                className="w-8 h-8 rounded-full flex items-center justify-center shrink-0 transition-all duration-250 cursor-pointer focus-visible:outline-none focus-visible:ring-2 veil-focus-ring veil-rail-ease"
                style={{
                  opacity: isExpanded ? 1 : 0,
                  transform: isExpanded ? "scale(1)" : "scale(0.8)",
                  pointerEvents: isExpanded ? "auto" : "none",
                  color: pinned ? "var(--veil-accent)" : "var(--veil-ink-muted)",
                  backgroundColor: pinned ? "var(--veil-accent-soft)" : "var(--veil-surface)",
                  border: "1px solid var(--veil-border)",
                }}
                aria-pressed={pinned}
                aria-label={pinned ? "取消固定侧栏" : "固定展开侧栏"}
                title={pinned ? "取消固定（恢复移入自动展开）" : "固定展开侧栏"}
              >
                {pinned ? <PinOff className="w-3.5 h-3.5" /> : <Pin className="w-3.5 h-3.5" />}
              </button>
            </div>

            <button
              type="button"
              onClick={() => {
                onSelectNav("profile");
                if (!pinned) setHovered(false);
              }}
              className="veil-rail-pod veil-focus-ring w-full h-[54px] p-[6px] flex items-center overflow-hidden text-left transition-[border-radius,background-color,transform] duration-300 active:scale-[0.97] cursor-pointer focus-visible:outline-none focus-visible:ring-2"
              style={{
                borderRadius: isExpanded ? "20px" : "27px",
                ...(activeNav === "profile"
                  ? { backgroundColor: "var(--veil-accent-soft)", border: "1px solid var(--veil-accent)" }
                  : {}),
              }}
              onContextMenu={(event) => contextMenu("profile", event)}
              aria-current={activeNav === "profile" ? "page" : undefined}
              aria-label={`查看 ${peterName} 主页`}
            >
              <span className="relative w-10 h-10 shrink-0 flex items-center justify-center">
                <PeterAvatar src={peterAvatarUrl} name={peterName} className="w-8 h-8 rounded-full" />
                {!isExpanded && (
                  <span
                    className="absolute right-0.5 bottom-0.5 w-3.5 h-3.5 rounded-full flex items-center justify-center"
                    style={{ backgroundColor: "var(--veil-surface-strong)", color: "var(--veil-accent)", boxShadow: "0 1px 3px rgba(0,0,0,0.12)" }}
                    title={`火花 · 连续 ${streakDays} 天`}
                  >
                    <SparkFlameIcon className="w-2.5 h-2.5" active={streakLitToday} />
                  </span>
                )}
              </span>
              <div className="min-w-0 pl-1.5 pr-2 whitespace-nowrap transition-all duration-300 veil-rail-ease" style={revealStyle(isExpanded)}>
                <div className="flex items-center gap-1.5 leading-tight">
                  <span className="text-[13.5px] font-semibold truncate" style={{ color: "var(--veil-ink)" }}>
                    {peterName}
                  </span>
                  <span
                    className="inline-flex items-center gap-0.5 font-mono-num text-[11px] font-medium shrink-0"
                    style={{ color: "var(--veil-accent)" }}
                    title={streakLitToday ? `今天的火花亮着 · 连续 ${streakDays} 天` : `火花 · ${streakDays} 天`}
                  >
                    <SparkFlameIcon className="w-3 h-3" active={streakLitToday} />
                    <span>{streakDays}</span>
                  </span>
                </div>
                <div className="text-[11px] mt-0.5 truncate" style={{ color: "var(--veil-ink-muted)" }}>
                  在一起第 {daysTogether} 天
                </div>
              </div>
            </button>
          </div>

          <div className="flex-1 w-full flex flex-col justify-center gap-2 my-2 overflow-y-auto overflow-x-hidden veil-scroll py-1">
            {NAV_GROUPS.map(([groupTitle, items]) => (
              <div key={groupTitle} className="w-full">
                <div className="h-[18px] px-[14px] mb-1 flex items-center overflow-hidden">
                  <span
                    className="text-[10.5px] font-medium tracking-wider whitespace-nowrap transition-all duration-300 veil-rail-ease"
                    style={{ color: "var(--veil-ink-faint)", ...revealStyle(isExpanded, -6) }}
                  >
                    {groupTitle}
                  </span>
                </div>
                <div
                  className="veil-rail-pod flex flex-col gap-1 p-[6px] transition-[border-radius,background-color] duration-300"
                  style={{ borderRadius: isExpanded ? "22px" : "27px" }}
                >
                  {items.map(([id, label, hint, Icon]) => {
                    const isActive = activeNav === id;
                    return (
                      <button
                        key={id}
                        type="button"
                        onClick={() => {
                          onSelectNav(id);
                          if (!pinned && id !== "chat") setHovered(false);
                        }}
                        className="group relative w-full h-10 flex items-center overflow-hidden rounded-full transition-[background-color,color,border-radius,transform,box-shadow] duration-250 active:scale-[0.95] cursor-pointer focus-visible:outline-none focus-visible:ring-2 veil-focus-ring veil-rail-ease"
                        style={{
                          borderRadius: isExpanded ? "15px" : "999px",
                          backgroundColor: isActive ? "var(--veil-accent)" : "transparent",
                          color: isActive ? "var(--veil-accent-ink)" : "var(--veil-ink-secondary)",
                          boxShadow: isActive ? "0 4px 12px -4px var(--veil-accent-ring)" : "none",
                        }}
                        onContextMenu={(event) => contextMenu(id, event)}
                        aria-current={isActive ? "page" : undefined}
                        aria-label={label}
                      >
                        {!isActive && (
                          <span
                            className="pointer-events-none absolute inset-0 opacity-0 group-hover:opacity-100 transition-opacity duration-150"
                            style={{ backgroundColor: "var(--veil-surface-hover)" }}
                            aria-hidden="true"
                          />
                        )}
                        <span className="relative z-10 w-10 h-10 shrink-0 flex items-center justify-center transition-transform duration-200 group-hover:scale-105">
                          <Icon active={isActive} />
                        </span>
                        <span
                          className="relative z-10 flex-1 flex items-center justify-between pr-3 min-w-0 whitespace-nowrap transition-all duration-300 veil-rail-ease"
                          style={revealStyle(isExpanded, -8, true)}
                        >
                          <span className="text-[13.5px] font-medium truncate">{label}</span>
                          {id === "ledger" ? (
                            <span
                              className="font-mono-num text-[11.5px] ml-2 shrink-0"
                              style={{ color: isActive ? "var(--veil-accent-ink)" : "var(--veil-ink-muted)", opacity: isActive ? 0.92 : 1 }}
                            >
                              {formatCurrency(allowanceBalance)}
                            </span>
                          ) : (
                            <span
                              className="text-[11px] ml-2 shrink-0"
                              style={{ color: isActive ? "var(--veil-accent-ink)" : "var(--veil-ink-faint)", opacity: isActive ? 0.82 : 0.72 }}
                            >
                              {hint}
                            </span>
                          )}
                        </span>
                      </button>
                    );
                  })}
                </div>
              </div>
            ))}
          </div>

          <div
            className="veil-rail-pod w-full h-[54px] p-[6px] flex items-center overflow-hidden shrink-0 transition-[border-radius] duration-300"
            style={{ borderRadius: isExpanded ? "20px" : "27px" }}
            role="radiogroup"
            aria-label="界面配色主题"
          >
            <div className="relative w-full h-10 flex items-center">
              <div
                className="w-10 h-10 shrink-0 grid grid-cols-2 gap-[5px] place-content-center place-items-center transition-all duration-250 veil-rail-ease"
                style={{ opacity: isExpanded ? 0 : 1, transform: isExpanded ? "scale(0.7)" : "scale(1)" }}
                aria-hidden={isExpanded}
              >
                {THEME_OPTIONS.map((swatch) => (
                  <span
                    key={swatch.id}
                    className="w-[9px] h-[9px] rounded-full"
                    style={{
                      backgroundColor: swatch.swatch,
                      boxShadow: theme === swatch.id ? `0 0 0 1.5px ${swatch.accent}` : "inset 0 0 0 1px rgba(0,0,0,0.12)",
                    }}
                  />
                ))}
              </div>
              <div
                className="absolute inset-0 flex items-center justify-between px-2.5 whitespace-nowrap transition-all duration-300 veil-rail-ease"
                style={revealStyle(isExpanded, -8, true)}
              >
                <span className="text-[11.5px]" style={{ color: "var(--veil-ink-muted)" }}>
                  主题色
                </span>
                <div className="flex items-center gap-2">
                  {THEME_OPTIONS.map((swatch) => {
                    const active = theme === swatch.id;
                    return (
                      <button
                        key={swatch.id}
                        type="button"
                        role="radio"
                        aria-checked={active}
                        aria-label={swatch.name}
                        title={swatch.name}
                        onClick={() => onSelectTheme(swatch.id)}
                        className="w-5 h-5 rounded-full transition-transform duration-150 hover:scale-115 cursor-pointer focus-visible:outline-none"
                        style={{
                          backgroundColor: swatch.swatch,
                          boxShadow: active
                            ? `0 0 0 2px var(--veil-surface-strong), 0 0 0 3.5px ${swatch.accent}`
                            : "inset 0 0 0 1px rgba(0,0,0,0.14)",
                        }}
                      />
                    );
                  })}
                </div>
              </div>
            </div>
          </div>
        </aside>
      </div>
      {onDetachNav && (
        <div
          ref={popover}
          popover="auto"
          role="menu"
          aria-label="窗口操作"
          onToggle={(event) => {
            if (!event.currentTarget.matches(":popover-open")) setMenu(null);
          }}
          className="veil-card-strong fixed m-0 p-1 w-[148px] rounded-xl shadow-lg"
          style={{ color: "var(--veil-ink)", inset: "auto" }}
        >
          <button
            type="button"
            role="menuitem"
            className="w-full flex items-center gap-2.5 px-3 py-2 rounded-lg hover:bg-[var(--veil-surface-hover)] cursor-pointer text-[13px]"
            onClick={() => {
              if (menu) onDetachNav(menu.id, { x: menu.x, y: menu.y });
              popover.current?.hidePopover();
            }}
          >
            <ExternalLink size={15} strokeWidth={1.7} /> 独立窗口
          </button>
        </div>
      )}
    </div>
  );
}
