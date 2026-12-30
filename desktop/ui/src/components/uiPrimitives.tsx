import { useEffect, useRef, useState, type ComponentProps, type FormEvent, type ReactNode, type RefObject } from "react";
import { X } from "lucide-react";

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
      className="relative w-10 h-[22px] rounded-full transition-colors duration-200 cursor-pointer shrink-0 disabled:opacity-40 veil-focus-ring focus-visible:ring-2 focus-visible:outline-none"
      style={{
        backgroundColor: checked ? "var(--veil-accent)" : "var(--veil-border-strong)",
      }}
    >
      <span
        className="veil-switch-thumb absolute top-[2px] left-[2px] w-[18px] h-[18px] rounded-full bg-white"
        style={{
          transform: checked ? "translateX(18px)" : "translateX(0px)",
          boxShadow: "0 1px 3px rgba(0,0,0,0.18)",
        }}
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

export function Segments<T extends string>({items, value, onChange, className}: {
  items: readonly (readonly [T, string])[];
  value: T;
  onChange: (next: T) => void;
  className: string;
}) {
  return items.map(([id, label]) => (
    <button key={id} type="button" role="tab" aria-selected={value === id} onClick={() => onChange(id)}
      className={className + " font-medium cursor-pointer transition-all text-ink-muted aria-selected:text-ink aria-selected:bg-surface-strong aria-selected:shadow-[var(--veil-shadow-bubble)]"}>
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
            className={`relative whitespace-nowrap cursor-pointer transition-colors ${size}`}
            style={{
              color: selected ? "var(--veil-ink)" : "var(--veil-ink-muted)",
              fontWeight: selected ? 600 : 400,
            }}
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
