import { useEffect, useRef, useState, type ComponentProps, type FormEvent, type ReactNode, type RefObject } from "react";
import { RotateCcw, X } from "lucide-react";
import { ImageFilePicker, useImageCrop } from "./ImagePicker";

export const errorMessage = (e: unknown, fallback = "") =>
  e instanceof Error ? e.message : fallback || String(e);

export const VEIL_PANEL = "rounded-[22px] p-4";
export const VEIL_PANEL_STYLE = { backgroundColor: "var(--veil-surface-strong)", border: "1px solid var(--veil-border)" };
export const VEIL_CARD_STYLE = { backgroundColor: "var(--veil-surface)", border: "1px solid var(--veil-border)" };
export const VEIL_INPUT = "w-full rounded-xl px-3 py-2 text-sm bg-transparent outline-none";
export const VEIL_INPUT_STYLE = { backgroundColor: "var(--veil-shell-solid)", border: "1px solid var(--veil-border)", color: "var(--veil-ink)" };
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
  danger = false,
  disabled = false,
  size = "sm",
  stopPropagation = false,
}: {
  checked: boolean;
  onChange: () => void;
  ariaLabel: string;
  danger?: boolean;
  disabled?: boolean;
  size?: "sm" | "md";
  stopPropagation?: boolean;
}) {
  const isMd = size === "md";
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
      className={`relative ${isMd ? "w-11 h-6" : "w-10 h-[22px]"} rounded-full transition-colors duration-200 cursor-pointer shrink-0 disabled:opacity-40 focus-visible:outline-none`}
      style={{
        backgroundColor: checked ? (danger ? "var(--veil-danger)" : "var(--veil-accent)") : "var(--veil-border-strong)",
      }}
    >
      <span
        className={`veil-switch-thumb absolute ${isMd ? "top-0.5 left-0.5 w-5 h-5" : "top-[2px] left-[2px] w-[18px] h-[18px]"} rounded-full bg-white`}
        style={{
          transform: checked ? `translateX(${isMd ? 20 : 18}px)` : "translateX(0px)",
          boxShadow: "0 1px 3px rgba(0,0,0,0.18)",
        }}
      />
    </button>
  );
}

export function Field({ label, children, plain = false }: { label: string; children: ReactNode; plain?: boolean }) {
  return (
    <label className="block text-xs space-y-1">
      {plain ? label : <span style={VEIL_MUTED}>{label}</span>}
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
        style={VEIL_INPUT_STYLE}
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
        style={VEIL_INPUT_STYLE}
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

export function CatalogForm({
  title,
  busy,
  onClose,
  onSubmit,
  extraActions,
  children,
}: {
  title: string;
  busy: boolean;
  onClose: () => void;
  onSubmit: (event: FormEvent) => void;
  extraActions?: ReactNode;
  children: ReactNode;
}) {
  return (
    <form onSubmit={onSubmit} className="space-y-3">
      <div className="flex justify-between">
        <h2 className="font-medium">{title}</h2>
        <button type="button" onClick={onClose} aria-label="关闭">
          <X size={17} />
        </button>
      </div>
      {children}
      <div className="flex justify-end gap-2">
        {extraActions}
        <button type="button" className={VEIL_BUTTON} onClick={onClose}>
          取消
        </button>
        <button className={VEIL_BUTTON} disabled={busy} style={VEIL_ACCENT_STYLE}>
          保存
        </button>
      </div>
    </form>
  );
}

export function UnderlineTabs<T extends string>({
  tabs,
  active,
  onSelect,
  disabled,
  className = "flex gap-5 overflow-x-auto veil-no-scrollbar",
}: {
  tabs: readonly (readonly [T, string])[];
  active: T;
  onSelect: (id: T) => void;
  disabled?: boolean;
  className?: string;
}) {
  return (
    <nav className={className} role="tablist">
      {tabs.map(([id, label]) => {
        const selected = active === id;
        return (
          <button
            key={id}
            type="button"
            role="tab"
            aria-selected={selected}
            disabled={disabled}
            onClick={() => onSelect(id)}
            className="relative pb-2.5 text-[13.5px] whitespace-nowrap cursor-pointer disabled:opacity-40 transition-colors"
            style={{
              color: selected ? "var(--veil-ink)" : "var(--veil-ink-muted)",
              fontWeight: selected ? 600 : 400,
            }}
          >
            {label}
            {selected && (
              <span
                className="absolute left-0 right-0 bottom-0 h-[2px] rounded-full"
                style={{ backgroundColor: "var(--veil-accent)" }}
              />
            )}
          </button>
        );
      })}
    </nav>
  );
}

export function WallpaperPickerCard({
  title,
  description,
  imageUrl,
  onChange,
  uploadLabel = "上传图片",
  replaceLabel = "更换图片",
  clearLabel = "移除",
  previewHeight = "h-[112px]",
  className = "rounded-[20px] p-4 space-y-3",
  strong = false,
  children,
  blur,
  onBlur,
}: {
  title: string;
  description: string;
  imageUrl: string | null;
  onChange: (dataUrl: string | null) => void;
  uploadLabel?: string;
  replaceLabel?: string;
  clearLabel?: string;
  previewHeight?: string;
  className?: string;
  strong?: boolean;
  children?: ReactNode;
  blur?: number;
  onBlur?: (value: number) => void;
}) {
  const crop = useImageCrop();
  return (
    <section className={className} style={strong ? VEIL_PANEL_STYLE : VEIL_CARD_STYLE}>
      {crop.dialog}
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <div>
          <h3 className={strong ? "text-[14.5px] font-semibold" : "text-[13.5px] font-semibold"}>{title}</h3>
          <p className="text-[11.5px] mt-0.5" style={VEIL_MUTED}>
            {description}
          </p>
        </div>
        <div className="flex items-center gap-1.5 shrink-0">
          <ImageFilePicker
            className="px-3 py-1.5 rounded-full text-[12px] font-medium cursor-pointer"
            style={VEIL_ACCENT_STYLE}
            label={imageUrl ? replaceLabel : uploadLabel}
            accept="image/*"
            onChoose={(file) => void crop.choose(file, {
              shape: window.innerWidth < 600 ? "portrait" : "wide",
              title: "调整背景图片",
              maxMB: 10,
              blur,
              onBlur,
              useOriginal: true,
              onSave: onChange,
            })}
          />
          {imageUrl && (
            <button
              type="button"
              onClick={() => onChange(null)}
              className="px-2.5 py-1.5 rounded-full text-[12px] cursor-pointer"
              style={VEIL_PANEL_STYLE}
            >
              {clearLabel}
            </button>
          )}
        </div>
      </div>
      {imageUrl && (
        <div className="space-y-4">
          <div
            className={`${previewHeight} w-full rounded-[14px] bg-cover bg-center overflow-hidden`}
            style={{ backgroundImage: `url("${imageUrl}")`, border: "1px solid var(--veil-border)" }}
          />
          {children}
        </div>
      )}
    </section>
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

export function CustomCssSection({
  title,
  description,
  value,
  onChange,
  presets,
  placeholder,
  className = "rounded-[20px] p-4 space-y-3",
}: {
  title: string;
  description: string;
  value: string;
  onChange: (next: string) => void;
  presets: readonly (readonly [string, string])[];
  placeholder: string;
  className?: string;
}) {
  return (
    <section className={className} style={VEIL_CARD_STYLE}>
      <div className="flex items-start justify-between gap-2 flex-wrap">
        <div>
          <h3 className="text-[14px] font-semibold">{title}</h3>
          <p className="text-[11.5px] mt-0.5" style={VEIL_MUTED}>
            {description}
          </p>
        </div>
        {value && (
          <button
            type="button"
            onClick={() => onChange("")}
            className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full text-[11.5px] cursor-pointer shrink-0"
            style={{ ...VEIL_PANEL_STYLE, color: "var(--veil-ink-secondary)" }}
          >
            <RotateCcw className="w-3 h-3" />
            <span>清空</span>
          </button>
        )}
      </div>
      <div className="flex flex-wrap gap-1.5">
        {presets.map(([label, snippet]) => (
          <button
            key={label}
            type="button"
            onClick={() => onChange(value ? `${value.trimEnd()}\n\n${snippet}` : snippet)}
            className="px-2.5 py-1 rounded-full text-[11.5px] cursor-pointer transition-colors hover:brightness-95"
            style={{ backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-secondary)" }}
          >
            + {label}
          </button>
        ))}
      </div>
      <textarea
        rows={5}
        spellCheck={false}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        className="w-full rounded-[14px] px-3 py-2.5 font-mono-num text-[12px] leading-relaxed focus:outline-none resize-y"
        style={{ ...VEIL_PANEL_STYLE, color: "var(--veil-ink)" }}
      />
    </section>
  );
}
