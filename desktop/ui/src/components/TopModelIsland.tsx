import { useRef, useState } from "react";
import { ChevronDown, Check } from "lucide-react";
import type { VeilModel } from "../types/veil";
import { ModelBrandIcon } from "./icons/VeilIcons";
import { useDismiss, VEIL_MUTED } from "./uiPrimitives";

interface TopModelIslandProps {
  models: VeilModel[];
  providers: { id: string; name: string }[];
  activeModelId: string;
  onSelectModel: (id: string) => void;
  mobile?: boolean;
  selectedProvider: string | null;
  onSelectProvider: (id: string) => void;
}

export function TopModelIsland({
  models,
  providers,
  activeModelId,
  onSelectModel,
  mobile,
  selectedProvider,
  onSelectProvider,
}: TopModelIslandProps) {
  const [open, setOpen] = useState(false);
  const container = useRef<HTMLDivElement>(null);
  const activeModel = models.find((m) => m.id === activeModelId);
  const providerId = providers.some((p) => p.id === selectedProvider)
    ? selectedProvider
    : activeModel?.providerId || providers[0]?.id;
  const provider = providers.find((p) => p.id === providerId);
  const barModels = models.filter((m) => m.providerId === providerId);

  useDismiss(open, () => setOpen(false), container);

  if (mobile) {
    return (
      <div className="flex gap-2 px-3 pt-1" style={VEIL_MUTED}>
        <select
          aria-label="选择中转站"
          className="min-w-0 max-w-[40%] text-[12px] rounded-lg bg-transparent"
          value={providerId ?? ""}
          onChange={(e) => onSelectProvider(e.target.value)}
        >
          {providers.map((p) => (
            <option key={p.id} value={p.id}>{p.name}</option>
          ))}
        </select>
        <select
          aria-label="选择模型"
          className="min-w-0 flex-1 text-[12px] rounded-lg bg-transparent"
          value={activeModelId}
          onChange={(e) => onSelectModel(e.target.value)}
        >
          <option value="" disabled>选择模型</option>
          {barModels.map((m) => (
            <option key={m.id} value={m.id}>{m.shortName}</option>
          ))}
        </select>
      </div>
    );
  }

  return (
    <div className="relative z-30 flex justify-center min-w-0 pointer-events-none">
      <div className="veil-top-island pointer-events-auto relative flex min-w-0 max-w-[min(calc(100%-240px),1020px)] items-center gap-1 sm:gap-1.5 px-3 sm:px-5 pt-2 pb-2.5 rounded-b-[26px] transition-all duration-200">
        {([
          ["-left-5", "M20 0H0C11.0457 0 20 8.9543 20 20V0Z", "M0 0.5C10.7696 0.5 19.5 9.23045 19.5 20"],
          ["-right-5", "M0 0H20C8.9543 0 0 8.9543 0 20V0Z", "M20 0.5C9.23045 0.5 0.5 9.23045 0.5 20"],
        ] as const).map(([pos, fillD, strokeD]) => (
          <svg key={pos} className={`hidden md:block absolute ${pos} top-0 w-5 h-5 pointer-events-none`} viewBox="0 0 20 20" fill="none" aria-hidden="true">
            <path d={fillD} fill="var(--veil-glass-strong)" />
            <path d={strokeD} stroke="var(--veil-border)" strokeWidth="1" />
          </svg>
        ))}

        <div data-provider-models className="flex flex-nowrap items-center gap-1 min-w-0 overflow-x-auto veil-no-scrollbar">
          {barModels.map((model) => {
            const active = model.id === activeModelId;
            return (
              <button
                key={model.id}
                type="button"
                onClick={() => onSelectModel(model.id)}
                data-model-id={model.id}
                className="group relative flex flex-col items-center justify-center px-3 py-1.5 rounded-2xl transition-all duration-200 cursor-pointer shrink-0 max-w-[172px] focus-visible:outline-none focus-visible:ring-2 veil-focus-ring"
                style={{
                  backgroundColor: active ? "var(--veil-accent-soft)" : "transparent",
                  color: active ? "var(--veil-ink)" : "var(--veil-ink-muted)",
                }}
                aria-pressed={active}
                title={model.shortName === model.variant ? model.shortName : `${model.shortName} · ${model.variant}`}
              >
                <span className="flex items-center justify-center gap-1.5 max-w-full min-w-0 text-[12.5px] font-semibold tracking-tight whitespace-nowrap">
                  <span className="shrink-0" style={{ color: active ? "var(--veil-accent)" : "var(--veil-ink-muted)" }}>
                    <ModelBrandIcon iconKey={model.iconKey} className="w-3.5 h-3.5" />
                  </span>
                  <span className="truncate">{model.shortName}</span>
                </span>
                <span
                  className="max-w-full truncate text-[11px] mt-0.5 leading-none whitespace-nowrap"
                  style={{ color: active ? "var(--veil-ink-secondary)" : "var(--veil-ink-faint)" }}
                >
                  {model.variant === model.shortName ? model.provider : model.variant}
                </span>
              </button>
            );
          })}
          {!barModels.length && (
            <span className="px-3 text-xs whitespace-nowrap" style={VEIL_MUTED}>
              尚未接入模型
            </span>
          )}
        </div>

        <div className="h-6 w-px mx-1 shrink-0" style={{ backgroundColor: "var(--veil-hairline)" }} aria-hidden="true" />

        <div className="relative shrink-0" ref={container}>
          <button
            type="button"
            onClick={() => setOpen((v) => !v)}
            aria-label="选择中转站"
            aria-expanded={open}
            className="flex items-center gap-1 px-2 py-1.5 rounded-xl text-[11.5px] transition-colors cursor-pointer whitespace-nowrap focus-visible:outline-none focus-visible:ring-2 veil-focus-ring"
            style={{
              color: open ? "var(--veil-accent)" : "var(--veil-ink-muted)",
              backgroundColor: open ? "var(--veil-accent-soft)" : "transparent",
            }}
          >
            <span>{provider?.name || "中转站"}</span>
            <ChevronDown className={`w-3.5 h-3.5 transition-transform duration-200 ${open ? "rotate-180" : ""}`} />
          </button>

          {open && (
            <div
              role="menu"
              aria-label="中转站列表"
              className="veil-pop-enter veil-glass-strong absolute right-0 top-[calc(100%+10px)] min-w-[156px] max-w-[260px] max-h-[50vh] overflow-y-auto veil-scroll rounded-[18px] p-1.5"
            >
              {providers.map((p) => {
                const selected = p.id === providerId;
                return (
                  <button
                    key={p.id}
                    role="menuitemradio"
                    aria-checked={selected}
                    type="button"
                    onClick={() => {
                      onSelectProvider(p.id);
                      setOpen(false);
                    }}
                    className="w-full flex items-center justify-between gap-3 px-3 py-2 rounded-xl text-[12.5px] whitespace-nowrap cursor-pointer transition-colors hover:bg-black/[0.04]"
                    style={{
                      color: selected ? "var(--veil-accent)" : "var(--veil-ink-secondary)",
                      backgroundColor: selected ? "var(--veil-accent-soft)" : "transparent",
                      fontWeight: selected ? 500 : 400,
                    }}
                  >
                    <span className="truncate">{p.name}</span>
                    {selected && <Check size={13} strokeWidth={1.8} className="shrink-0" />}
                  </button>
                );
              })}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
