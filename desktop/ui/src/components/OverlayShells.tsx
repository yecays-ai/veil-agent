import type { ReactNode } from "react";
import { createPortal } from "react-dom";
import { X } from "lucide-react";
import { useDismiss, VEIL_MUTED } from "./uiPrimitives";

function portal(node: ReactNode) {
  return typeof document !== "undefined" ? createPortal(node, document.body) : node;
}

export function ModalShell({
  open,
  onClose,
  ariaLabel,
  maxWidth = "max-w-[420px]",
  zIndex = "z-50",
  role = "dialog",
  panelClassName = "rounded-[26px] p-5",
  children,
}: {
  open: boolean;
  onClose: () => void;
  ariaLabel: string;
  maxWidth?: string;
  zIndex?: string;
  role?: "dialog" | "alertdialog";
  panelClassName?: string;
  children: ReactNode;
}) {
  useDismiss(open, onClose);
  if (!open) return null;
  return portal(
    <div className={`fixed inset-0 ${zIndex} flex items-center justify-center p-4`} role={role} aria-modal="true" aria-label={ariaLabel}>
      <div className="veil-backdrop-enter absolute inset-0 bg-black/26 backdrop-blur-[5px]" onClick={onClose} aria-hidden="true" />
      <div
        className={`veil-pop-enter relative z-10 w-full ${maxWidth} ${panelClassName} overflow-hidden`}
        style={{
          backgroundColor: "var(--veil-shell-solid)",
          border: "1px solid var(--veil-border)",
          boxShadow: "var(--veil-shadow-shell)",
          color: "var(--veil-ink)",
        }}
      >
        {children}
      </div>
    </div>,
  );
}

export function DrawerShell({
  open,
  onClose,
  title,
  subtitle,
  ariaLabel,
  children,
}: {
  open: boolean;
  onClose: () => void;
  title: string;
  subtitle?: string;
  ariaLabel: string;
  children: ReactNode;
}) {
  useDismiss(open, onClose);
  if (!open) return null;
  return portal(
    <div className="fixed inset-0 z-50 flex justify-end" role="dialog" aria-modal="true" aria-label={ariaLabel}>
      <div className="veil-backdrop-enter absolute inset-0 bg-black/22 backdrop-blur-[4px]" onClick={onClose} aria-hidden="true" />
      <aside
        className="veil-drawer-enter relative z-10 w-full max-w-[420px] h-full flex flex-col overflow-hidden"
        style={{
          backgroundColor: "var(--veil-shell-solid)",
          borderLeft: "1px solid var(--veil-border)",
          boxShadow: "var(--veil-shadow-shell)",
          color: "var(--veil-ink)",
        }}
      >
        <header className="shrink-0 px-6 py-4 flex items-center justify-between gap-3" style={{ borderBottom: "1px solid var(--veil-hairline)" }}>
          <div>
            <h2 className="font-editorial text-[22px] leading-tight font-medium">{title}</h2>
            {subtitle && (
              <p className="text-[11.5px] mt-0.5" style={VEIL_MUTED}>
                {subtitle}
              </p>
            )}
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label={`关闭${title}`}
            className="w-8 h-8 rounded-full flex items-center justify-center cursor-pointer transition-colors hover:bg-black/[0.05]"
            style={{ backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-secondary)" }}
          >
            <X className="w-4 h-4" />
          </button>
        </header>
        <div className="flex-1 overflow-y-auto veil-scroll px-5 py-5">{children}</div>
      </aside>
    </div>,
  );
}
