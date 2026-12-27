import { VEIL_ACCENT_STYLE, VEIL_MUTED, VEIL_PANEL_STYLE } from "./uiPrimitives";

type Entry = {
  key: string;
  timeText: string;
  tool: string;
  status: string;
  source?: string;
  snippet?: string;
  failed?: boolean;
  onClick?: () => void;
};
type Day = { dayKey: string; label: string; isToday: boolean; folded?: boolean; items: Entry[] };

export function MobileActivityTimeline({ groups }: { groups: Day[] }) {
  return (
    <div className="relative pl-5 space-y-5">
      <span
        aria-hidden="true"
        className="absolute left-[7px] top-2 bottom-4 w-px"
        style={{ backgroundColor: "var(--veil-border-strong)" }}
      />
      {groups.map((grp, gIdx) => (
        <details key={grp.dayKey} open={!grp.folded} className="space-y-3 group/day">
          <summary className="relative flex items-center gap-2.5 cursor-pointer list-none min-h-8 pr-1">
            <span
              aria-hidden="true"
              className="absolute -left-5 w-3.5 h-3.5 rounded-full flex items-center justify-center"
              style={{
                backgroundColor: grp.isToday ? "var(--veil-accent)" : "var(--veil-ink)",
                boxShadow: grp.isToday ? "0 0 0 3px var(--veil-accent-soft)" : "none",
              }}
            >
              {grp.isToday && <span className="w-1.5 h-1.5 rounded-full bg-white" />}
            </span>
            <span
              className={
                grp.isToday
                  ? "px-2.5 py-0.5 rounded-full text-[11.5px] font-medium"
                  : "font-editorial text-[16px] font-semibold"
              }
              style={grp.isToday ? VEIL_ACCENT_STYLE : { color: "var(--veil-ink)" }}
            >
              {grp.label}
            </span>
            <span className="flex-1 border-t border-dashed" style={{ borderColor: "var(--veil-hairline)" }} />
            <span className="font-mono-num text-[11px]" style={{ color: "var(--veil-ink-faint)" }}>{grp.items.length}</span>
            <span aria-hidden="true" className="grid size-5 place-items-center leading-none group-open/day:rotate-90" style={VEIL_MUTED}>›</span>
          </summary>

          <div className="space-y-2.5">
            {grp.items.map((row, rIdx) => {
              const { key, failed, status, timeText, snippet, onClick } = row;
              const Item = onClick ? "button" : "div";
              const isFeatured = gIdx === 0 && rIdx === 0;
              const press = onClick ? "cursor-pointer veil-press transition-all" : "";
              const badge = isFeatured ? "rgba(255, 255, 255, 0.18)" : "var(--veil-accent-soft)";
              return (
                <div key={key} className="relative">
                  <span
                    aria-hidden="true"
                    className="absolute -left-[16.5px] top-4 w-2 h-2 rounded-full"
                    style={{ backgroundColor: failed ? "var(--veil-danger)" : isFeatured ? "var(--veil-accent)" : "var(--veil-ink-muted)" }}
                  />
                  <Item
                    type={onClick ? "button" : undefined}
                    onClick={onClick}
                    className={`w-full text-left rounded-[20px] px-4 py-3 ${press} ${isFeatured ? "veil-accent-hero" : ""}`}
                    style={isFeatured ? undefined : {
                      ...VEIL_PANEL_STYLE, boxShadow: "var(--veil-shadow-bubble)", color: "var(--veil-ink)",
                    }}
                  >
                    <div className="flex items-center justify-between gap-2 text-[11px]">
                      <span className={`font-mono-num truncate ${isFeatured ? "opacity-80" : ""}`}
                        style={isFeatured ? undefined : VEIL_MUTED}>
                        {timeText}{row.source ? ` · ${row.source}` : ""}
                      </span>
                      <span
                        className="px-2 py-0.5 rounded-full text-[10.5px] font-medium shrink-0"
                        style={{
                          backgroundColor: failed ? "rgba(184, 75, 67, 0.16)" : badge,
                          color: failed ? "var(--veil-danger)" : isFeatured ? "inherit" : "var(--veil-accent)",
                        }}
                      >
                        {status}
                      </span>
                    </div>
                    <div className="mt-1 text-[14.5px] font-semibold truncate">{row.tool}</div>
                    {snippet && (
                      <p className={`mt-1 text-[12px] line-clamp-2 leading-relaxed ${isFeatured ? "opacity-85" : ""}`}
                        style={isFeatured ? undefined : { color: "var(--veil-ink-secondary)" }}>
                        {snippet}
                      </p>
                    )}
                  </Item>
                </div>
              );
            })}
          </div>
        </details>
      ))}
    </div>
  );
}
