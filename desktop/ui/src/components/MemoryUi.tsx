import { useEffect, useRef, useState, type ComponentProps, type ReactNode } from "react";
import { ArrowLeft, Check, ChevronDown, ChevronLeft, ChevronRight } from "lucide-react";
import { api, copyText } from "../liveChat";
import { errorMessage, useDismiss, VEIL_ACCENT_STYLE, VEIL_MUTED, VEIL_PANEL_STYLE } from "./uiPrimitives";

export const pill = "rounded-full px-3 py-1.5 text-[12px] cursor-pointer";
export const surface = { ...VEIL_PANEL_STYLE, color: "var(--veil-ink)" };
export const muted = VEIL_MUTED;
export const field = "rounded-2xl px-3 py-2 text-sm outline-none";
export const fieldFull = "w-full rounded-2xl px-3 py-2.5 text-sm outline-none";
export const hairlineBottom = { borderBottom: "1px solid var(--veil-hairline)" };
export const normalizeLF = (s?: string) => (s || "").replace(/\r\n?/g, "\n");
export const tonePill = (tone: string) => ({ backgroundColor: `color-mix(in srgb, ${tone} 14%, transparent)`, color: tone });

export const format = (s?: string) =>
  s ? new Date(s).toLocaleString("zh-CN", { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "";
export const errorText = (e: unknown) => errorMessage(e, "读取失败，请重试");

export function MemoryButton({ active, className = "", style, ...props }: ComponentProps<"button"> & { active?: boolean }) {
  return <button className={pill + (className ? " " + className : "")} style={style ?? (active ? VEIL_ACCENT_STYLE : surface)} {...props} />;
}

export function VeilSelect({
  ariaLabel,
  value,
  options,
  onChange,
}: {
  ariaLabel: string;
  value: string;
  options: readonly (readonly [string, string])[];
  onChange: (next: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  const activeLabel = options.find(([v]) => v === value)?.[1] ?? options[0]?.[1] ?? "";
  useDismiss(open, () => setOpen(false), ref);

  return (
    <div ref={ref} className="relative inline-block">
      <button
        type="button"
        aria-label={ariaLabel}
        aria-expanded={open}
        aria-haspopup="listbox"
        onClick={() => setOpen((v) => !v)}
        className="inline-flex items-center gap-2 pl-3.5 pr-3 py-1.5 rounded-full text-[12px] font-medium cursor-pointer transition-colors hover:brightness-[0.97] whitespace-nowrap"
        style={{ ...surface, borderColor: open ? "var(--veil-accent)" : "var(--veil-border)" }}
      >
        <span>{activeLabel}</span>
        <ChevronDown className={`w-3.5 h-3.5 shrink-0 transition-transform duration-200 ${open ? "rotate-180" : ""}`} style={muted} />
      </button>
      {open && (
        <div role="listbox" aria-label={ariaLabel} className="veil-pop-enter veil-glass-strong absolute left-0 top-[calc(100%+6px)] min-w-[132px] max-h-[240px] overflow-y-auto veil-scroll rounded-[16px] p-1 z-40">
          {options.map(([optValue, optLabel]) => {
            const selected = optValue === value;
            return (
              <button
                key={optValue}
                type="button"
                role="option"
                aria-selected={selected}
                onClick={() => { onChange(optValue); setOpen(false); }}
                className="w-full flex items-center justify-between gap-2.5 px-3 py-1.5 rounded-xl text-[12.5px] whitespace-nowrap cursor-pointer transition-colors hover:bg-black/[0.04]"
                style={{
                  backgroundColor: selected ? "var(--veil-accent-soft)" : "transparent",
                  color: selected ? "var(--veil-accent)" : "var(--veil-ink)",
                  fontWeight: selected ? 600 : 400,
                }}
              >
                <span>{optLabel}</span>
                {selected && <Check className="w-3.5 h-3.5 shrink-0" />}
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}

export function useMemoryDraftGuard(busy: boolean, dirty: boolean, prompt: string) {
  useEffect(() => {
    if (!dirty && !busy) return;
    const guard = (e: Event) => {
      if (busy || (dirty && !window.confirm(prompt))) e.preventDefault();
    };
    window.addEventListener("veil:before-navigate", guard);
    return () => window.removeEventListener("veil:before-navigate", guard);
  }, [busy, dirty, prompt]);
}

export function useLatestSeq() {
  const ref = useRef(0);
  useEffect(() => () => { ref.current++; }, []);
  return {
    next: () => ++ref.current,
    current: () => ref.current,
    isCurrent: (seq: number) => seq === ref.current,
    invalidate: () => { ref.current++; },
  };
}

export function useMemoryRequest<T>(receive: (data: T) => void, setError: (message: string) => void) {
  const sequence = useRef(0);
  const [loading, setLoading] = useState(false);
  const cancel = () => { sequence.current++; setLoading(false); };
  useEffect(() => () => { sequence.current++; }, []);

  async function load(url: string) {
    const id = ++sequence.current;
    setLoading(true);
    setError("");
    try {
      const data = await api<T>(url);
      if (id === sequence.current) receive(data);
    } catch (e) {
      if (id === sequence.current) setError(errorText(e));
    } finally {
      if (id === sequence.current) setLoading(false);
    }
  }
  return { sequence, loading, load, cancel };
}

export function useMemoryRead<T>(url: string | null, receive: (data: T) => void, setError: (message: string) => void, extraDep?: unknown) {
  const request = useMemoryRequest(receive, setError);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    if (url) void request.load(url);
    else request.cancel();
  }, [url, revision, extraDep]);
  return { ...request, revision, reload: () => setRevision((value) => value + 1) };
}

export function MemoryViewHeader<T extends string>({
  title,
  titleClassName = "text-[28px] leading-none font-semibold tracking-tight",
  tabs,
  activeTab,
  onSelectTab,
  tabDisabled,
  rightAction,
  error,
  notice,
  mb = "mb-5",
}: {
  title: string;
  titleClassName?: string;
  tabs: readonly (readonly [T, string])[];
  activeTab: T;
  onSelectTab: (tab: T) => void;
  tabDisabled?: boolean;
  rightAction?: ReactNode;
  error?: string;
  notice?: string;
  mb?: string;
}) {
  return (
    <>
      <header className={`flex flex-wrap items-end justify-between gap-4 pb-4 ${mb} shrink-0`} style={hairlineBottom}>
        <div className="flex flex-wrap items-baseline gap-4 sm:gap-8">
          <h1 className={titleClassName}>{title}</h1>
          <nav className="flex items-center gap-4 sm:gap-6" role="tablist">
            {tabs.map(([key, label]) => {
              const active = activeTab === key;
              return (
                <button
                  key={key}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  disabled={tabDisabled}
                  className="relative pb-1 text-[14px] transition-colors cursor-pointer whitespace-nowrap"
                  style={{ color: active ? "var(--veil-ink)" : "var(--veil-ink-muted)", fontWeight: active ? 600 : 400 }}
                  onClick={() => onSelectTab(key)}
                >
                  {label}
                  {active && <span className="absolute left-0 right-0 -bottom-[17px] h-[2px] rounded-full" style={{ backgroundColor: "var(--veil-accent)" }} />}
                </button>
              );
            })}
          </nav>
        </div>
        {rightAction}
      </header>
      {(error || notice) && (
        <div role={error ? "alert" : "status"} className="mb-2 text-[12px]" style={{ color: error ? "var(--veil-danger)" : "var(--veil-ink-muted)" }}>
          {error || notice}
        </div>
      )}
    </>
  );
}

export function MemoryPagination({
  canPrev,
  canNext,
  onPrev,
  onNext,
  label,
}: {
  canPrev: boolean;
  canNext: boolean;
  onPrev: () => void;
  onNext: () => void;
  label: ReactNode;
}) {
  return (
    <div className="flex justify-between items-center text-xs py-2" style={muted}>
      <button disabled={!canPrev} onClick={onPrev}><ChevronLeft size={18} /></button>
      <span>{label}</span>
      <button disabled={!canNext} onClick={onNext}><ChevronRight size={18} /></button>
    </div>
  );
}

export function MemoryMarkdownReport({
  title,
  markdown,
  defaultOpen,
  downloadName,
  onNotice,
  onError,
  surfaceWrap = true,
}: {
  title: string;
  markdown: string;
  defaultOpen?: boolean;
  downloadName?: string;
  onNotice: (msg: string) => void;
  onError: (msg: string) => void;
  surfaceWrap?: boolean;
}) {
  return (
    <details open={defaultOpen} className={surfaceWrap ? "rounded-[18px] p-4 text-[13px]" : undefined} style={surfaceWrap ? surface : undefined}>
      <summary className={surfaceWrap ? "cursor-pointer select-none font-medium" : "text-xs cursor-pointer"}>{title}</summary>
      <div className="flex gap-2 my-3">
        <MemoryButton onClick={() => void copyText(markdown).then(() => onNotice("已复制")).catch((e) => onError(errorText(e)))}>
          复制报告
        </MemoryButton>
        {downloadName && (
          <MemoryButton
            onClick={() => {
              const url = URL.createObjectURL(new Blob([markdown], { type: "text/markdown" }));
              const a = document.createElement("a");
              a.href = url;
              a.download = downloadName;
              a.click();
              setTimeout(() => URL.revokeObjectURL(url), 1000);
            }}
          >
            下载 Markdown
          </MemoryButton>
        )}
      </div>
      <pre className="whitespace-pre-wrap break-words text-xs mt-2 leading-6" style={surfaceWrap ? muted : undefined}>
        {markdown}
      </pre>
    </details>
  );
}

export function MemorySplitPane({
  mobile,
  selected,
  list,
  children,
  scroll,
  className = "flex-1 min-h-0 flex gap-4",
  onBack,
  emptyText,
}: {
  mobile: boolean;
  selected: boolean;
  list: ReactNode;
  children: ReactNode;
  scroll?: boolean;
  className?: string;
  onBack?: () => void;
  emptyText?: string;
}) {
  const overflow = scroll ? " overflow-y-auto veil-scroll" : "";
  return (
    <div className={className}>
      <div className={(mobile && selected ? "hidden " : "") + "w-full sm:w-[38%] space-y-2 pr-1" + overflow}>{list}</div>
      <article className={(mobile && !selected ? "hidden " : "") + "flex-1 min-w-0 rounded-[22px] p-5 sm:p-6" + overflow} style={surface}>
        {selected ? (
          <>
            {mobile && onBack && (
              <button onClick={onBack} aria-label="返回"><ArrowLeft size={18} /></button>
            )}
            {children}
          </>
        ) : emptyText ? (
          <div className="h-full grid place-items-center text-sm" style={muted}>{emptyText}</div>
        ) : (
          children
        )}
      </article>
    </div>
  );
}
