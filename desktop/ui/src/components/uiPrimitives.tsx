import { useEffect, useRef, useState, type ComponentProps, type DependencyList, type FormEvent, type ReactNode, type RefObject } from "react";
import { Check, X } from "lucide-react";

export const errorMessage = (e: unknown, fallback = "") =>
  e instanceof Error ? e.message : fallback || String(e);

export const VEIL_PANEL = "rounded-[22px] p-4";
export const VEIL_PANEL_STYLE = { backgroundColor: "var(--veil-surface-strong)", border: "1px solid var(--veil-border)" };
export const VEIL_INPUT = "w-full rounded-xl px-3 py-2 text-sm bg-shell-solid border border-border text-ink outline-none";
export const VEIL_BUTTON = "rounded-full px-3 py-1.5 text-xs cursor-pointer disabled:opacity-40";
export const VEIL_ACCENT_STYLE = { backgroundColor: "var(--veil-accent)", color: "var(--veil-accent-ink)" };
export const VEIL_MUTED = { color: "var(--veil-ink-muted)" };

export function useDismiss(open: boolean, onClose: () => void, containerRef?: RefObject<HTMLElement | null>) {
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onClose();
      }
    };
    const onDown = (e: MouseEvent) => {
      if (containerRef && !containerRef.current?.contains(e.target as Node)) onClose();
    };
    window.addEventListener("keydown", onKey);
    if (containerRef) document.addEventListener("mousedown", onDown);
    return () => {
      window.removeEventListener("keydown", onKey);
      if (containerRef) document.removeEventListener("mousedown", onDown);
    };
  }, [open, onClose, containerRef]);
}

// Only the latest read owns the loading indicator. Paginated reads can
// check current() before requesting another page.
export function useLatestRequest<T>(
  receive: (data: T) => void, setError: (message: string) => void, describe = errorMessage,
) {
  const sequence = useRef(0);
  useEffect(() => () => { sequence.current++; }, []);
  const [loading, setLoading] = useState(false);
  const cancel = () => { sequence.current++; setLoading(false); };

  async function load(read: (current: () => boolean) => Promise<T>) {
    const id = ++sequence.current;
    const current = () => id === sequence.current;
    setLoading(true);
    setError("");
    try {
      const data = await read(current);
      if (current()) receive(data);
    } catch (e) {
      if (current()) setError(describe(e));
    } finally {
      if (current()) setLoading(false);
    }
  }
  return { sequence, loading, setLoading, load, cancel };
}

export function useAsyncTask(guardBusy = false) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const running = useRef(0);
  const run = async <T,>(work: () => Promise<T>): Promise<T | undefined> => {
    if (guardBusy && running.current) return undefined;
    running.current++;
    setBusy(true);
    setError("");
    try {
      return await work();
    } catch (e) {
      if (!(e instanceof DOMException && e.name === "AbortError")) setError(errorMessage(e));
      return undefined;
    } finally {
      running.current--;
      setBusy(running.current > 0);
    }
  };
  const runLatest = <T,>(ref: { current: number }, read: () => Promise<T>, apply: (data: T) => void) => {
    const version = ++ref.current;
    return run(async () => {
      try {
        const data = await read();
        if (version === ref.current) apply(data);
      } catch (e) {
        if (version === ref.current) throw e;
      }
    });
  };
  return { busy, error, setError, run, runLatest };
}

// Dashboard tabs load while active. Footprint views also refresh on return
// to the foreground, and must avoid reading while the document is hidden.
export function useLiveRead<T>(
  read: () => Promise<T>, apply: (data: T) => void, deps: DependencyList, active: boolean | "visible" = "visible",
) {
  const task = useAsyncTask();
  const version = useRef(0);
  useEffect(() => {
    if (!active) return;
    const refresh = () => {
      if (active === true || !document.hidden) void task.runLatest(version, read, apply);
    };
    refresh();
    if (active === "visible") document.addEventListener("visibilitychange", refresh);
    return () => {
      ++version.current;
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [active, ...deps]);
  return { ...task, version };
}

export function useStoredString(key: string) {
  const read = () => {
    try {
      return localStorage.getItem(key) || null;
    } catch {
      return null;
    }
  };
  const [value, setValue] = useState<string | null>(read);
  useEffect(() => {
    setValue(read());
    const changed = (event: StorageEvent) => { if (event.key === key) setValue(read()); };
    window.addEventListener("storage", changed);
    return () => window.removeEventListener("storage", changed);
  }, [key]);
  const save = (next: string | null) => {
    setValue(next);
    try {
      localStorage.setItem(key, next || "");
    } catch {}
  };
  return [value, save] as const;
}

export function formatShortTime(value?: string, withSeconds = false) {
  if (!value) return "";
  const d = new Date(value);
  return Number.isNaN(d.getTime())
    ? value
    : d.toLocaleString("zh-CN", {
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        ...(withSeconds ? { second: "2-digit" } : {}),
      });
}

export function formatCurrency(amount: number | null): string {
  if (amount === null || !Number.isFinite(amount)) return "—";
  return `${amount < 0 ? "-" : ""}¥${Math.abs(amount).toFixed(2)}`;
}

export function HairlineSwitch({
  checked,
  onChange,
  ariaLabel,
  disabled = false,
  stopPropagation = false,
}: {
  checked: boolean;
  onChange: () => void;
  ariaLabel: string;
  disabled?: boolean;
  stopPropagation?: boolean;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={ariaLabel}
      disabled={disabled}
      onClick={(e) => {
        if (stopPropagation) e.stopPropagation();
        onChange();
      }}
      className="bg-border-strong aria-checked:bg-accent relative w-10 h-[22px] rounded-full transition-colors duration-200 cursor-pointer shrink-0 disabled:opacity-40 veil-focus-ring focus-visible:ring-2 focus-visible:outline-none"
    >
      <span
        className="veil-switch-thumb shadow-[0_1px_3px_rgba(0,0,0,0.18)] absolute top-[2px] left-[2px] w-[18px] h-[18px] rounded-full bg-white"
      />
    </button>
  );
}

export function Field({ label, children, plain = false }: { label: string; children: ReactNode; plain?: boolean }) {
  return (
    <label className="block text-xs space-y-1">
      {plain ? label : <span className="text-ink-muted">{label}</span>}
      {children}
    </label>
  );
}

export function draftField<T>(
  label: string,
  draft: T,
  setDraft: (value: T) => void,
  key: keyof T,
  props: ComponentProps<"input"> = {},
  plain = false,
) {
  return (
    <Field key={String(key)} label={label} plain={plain}>
      <input
        className={VEIL_INPUT}
        value={String(draft[key] ?? "")}
        onChange={(event) => setDraft({ ...draft, [key]: event.target.value })}
        {...props}
      />
    </Field>
  );
}

export function selectField<T>(
  label: string,
  draft: T,
  setDraft: (value: T) => void,
  key: keyof T,
  options: [string, string][],
  plain = false,
) {
  return (
    <Field label={label} plain={plain}>
      <select
        className={VEIL_INPUT}
        value={String(draft[key] ?? "")}
        onChange={(event) => setDraft({ ...draft, [key]: event.target.value })}
      >
        {options.map(([value, title]) => (
          <option key={value} value={value}>
            {title}
          </option>
        ))}
      </select>
    </Field>
  );
}

export function CatalogForm(props: {
  title: string;
  busy: boolean;
  onClose: () => void;
  onSubmit: (event: FormEvent) => void;
  extraActions?: ReactNode;
  children: ReactNode;
}) {
  return (
    <form onSubmit={props.onSubmit} className="space-y-3">
      <div className="flex justify-between">
        <h2 className="font-medium">{props.title}</h2>
        <button type="button" onClick={props.onClose} aria-label="关闭">
          <X size={17} />
        </button>
      </div>
      {props.children}
      <div className="flex justify-end gap-2">
        {props.extraActions}
        <button type="button" className={VEIL_BUTTON} onClick={props.onClose}>
          取消
        </button>
        <button className={VEIL_BUTTON + " bg-accent text-accent-ink"} disabled={props.busy}>
          保存
        </button>
      </div>
    </form>
  );
}

export function CloseButton({ onClose, label = "关闭", className = "" }: {
  onClose: () => void; label?: string; className?: string;
}) {
  return (
    <button type="button" onClick={onClose} aria-label={label}
      className={className + " size-8 rounded-full grid place-items-center cursor-pointer bg-surface-muted text-ink-secondary transition-colors hover:bg-black/[0.05]"}>
      <X size={16} />
    </button>
  );
}

export function SelectionButton({ checked, label, className, ...button }: ComponentProps<"button"> & {
  checked: boolean; label: string;
}) {
  return (
    <button type="button" aria-label={label} aria-pressed={checked} {...button}
      className={className + " rounded-full grid place-items-center shrink-0 cursor-pointer disabled:cursor-default transition-colors border-[1.5px] border-border-strong aria-pressed:border-accent aria-pressed:bg-accent text-accent-ink"}>
      {checked && <Check className="w-3/5 h-3/5 stroke-[2.8]" />}
    </button>
  );
}

export function Segments<T extends string>({items, value, onChange, className, buttons = false, accent = false}: {
  items: readonly (readonly [T, ReactNode])[];
  value: T;
  onChange: (next: T) => void;
  className: string;
  buttons?: boolean;
  accent?: boolean;
}) {
  const active = accent ? " bg-accent text-accent-ink" : " text-ink bg-surface-strong shadow-[var(--veil-shadow-bubble)]";
  return items.map(([id, label]) => (
    <button key={id} type="button" onClick={() => onChange(id)}
      {...(buttons ? {"aria-pressed": value === id} : {role: "tab", "aria-selected": value === id})}
      className={className + " font-medium cursor-pointer transition-all" + (value === id ? active : " text-ink-muted")}>
      {label}
    </button>
  ));
}

export function UnderlineTabs<T extends string>(props: {
  tabs: readonly (readonly [T, string])[];
  active: T;
  onSelect: (id: T) => void;
  disabled?: boolean;
  className: string;
  ariaLabel?: string;
  paddedHeader?: boolean;
}) {
  const { paddedHeader = false } = props;
  const size = paddedHeader ? "pb-1 text-[14px]" : "pb-2.5 text-[13.5px] disabled:opacity-40";
  const underline = paddedHeader ? "-bottom-[17px]" : "bottom-0";
  return (
    <nav className={props.className} role="tablist" aria-label={props.ariaLabel}>
      {props.tabs.map(([id, label]) => {
        const selected = props.active === id;
        return (
          <button
            key={id}
            type="button"
            role="tab"
            aria-selected={selected}
            disabled={props.disabled}
            onClick={() => props.onSelect(id)}
            className={`relative whitespace-nowrap cursor-pointer transition-colors text-ink-muted aria-selected:text-ink aria-selected:font-semibold ${size}`}
          >
            {label}
            {selected && <span className={`absolute left-0 right-0 h-[2px] rounded-full bg-accent ${underline}`} />}
          </button>
        );
      })}
    </nav>
  );
}

type RangeSliderItem = readonly [
  label: string,
  display: string,
  min: number,
  max: number,
  value: number,
  onChange: (value: number) => void,
];

export function RangeSliders({
  items,
  className = "space-y-3",
  labelClassName = "block space-y-1 text-[12px]",
  mutedLabel = false,
}: {
  items: readonly RangeSliderItem[];
  className?: string;
  labelClassName?: string;
  mutedLabel?: boolean;
}) {
  return (
    <div className={className}>
      {items.map(([label, display, min, max, val, onChange]) => (
        <label key={label} className={labelClassName}>
          <div className="flex justify-between" style={mutedLabel ? VEIL_MUTED : undefined}>
            <span>{label}</span>
            <span className="font-mono-num" style={mutedLabel ? undefined : VEIL_MUTED}>{display}</span>
          </div>
          <input
            type="range"
            min={min}
            max={max}
            step={1}
            value={val}
            onChange={(e) => onChange(Number(e.target.value))}
            className="w-full accent-[var(--veil-accent)] cursor-pointer"
          />
        </label>
      ))}
    </div>
  );
}
