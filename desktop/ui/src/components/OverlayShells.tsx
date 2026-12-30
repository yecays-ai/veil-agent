import type { ReactNode } from "react";
import { createPortal } from "react-dom";
import { ChevronLeft, X } from "lucide-react";
import { useDismiss } from "./uiPrimitives";

function portal(node: ReactNode) {
  return typeof document !== "undefined" ? createPortal(node, document.body) : node;
}

export function ModalShell(props: {
  open: boolean;
  onClose: () => void;
  ariaLabel: string;
  maxWidth?: string;
  zIndex?: string;
  role?: "dialog" | "alertdialog";
  panelClassName?: string;
  children: ReactNode;
}) {
  const { maxWidth = "max-w-[420px]", zIndex = "z-50", role = "dialog", panelClassName = "rounded-[26px] p-5" } = props;
  useDismiss(props.open, props.onClose);
  if (!props.open) return null;
  return portal(
    <div
      className={`fixed inset-0 ${zIndex} flex items-center justify-center p-4`}
      style={{ overscrollBehavior: "none" }}
      role={role}
      aria-modal="true"
      aria-label={props.ariaLabel}
    >
      <div className="veil-backdrop-enter absolute inset-0 bg-black/26 backdrop-blur-[5px]" style={{ touchAction: "none" }} onClick={props.onClose} aria-hidden="true" />
      <div
        className={`veil-pop-enter relative z-10 w-full max-h-[90dvh] overflow-y-auto veil-scroll ${maxWidth} ${panelClassName}`}
        style={{
          backgroundColor: "var(--veil-shell-solid)",
          border: "1px solid var(--veil-border)",
          boxShadow: "var(--veil-shadow-shell)",
          color: "var(--veil-ink)",
        }}
      >
        {props.children}
      </div>
    </div>,
  );
}

export function ConfirmDialog(props: {
  open: boolean;
  label: string;
  title: string;
  confirm: string;
  busy?: boolean;
  disabled?: boolean;
  danger?: boolean;
  onClose: () => void;
  onConfirm: () => void;
  children?: ReactNode;
}) {
  const button = "px-4 py-2 rounded-full text-sm cursor-pointer disabled:opacity-40";
  const tone = props.danger ? "text-danger bg-surface-muted" : "bg-accent-soft text-accent";
  return (
    <ModalShell open={props.open} onClose={() => !props.busy && props.onClose()} ariaLabel={props.label}
      maxWidth="max-w-[320px]" zIndex="z-[90]" role="alertdialog">
      <h2 className="text-base font-medium">{props.title}</h2>
      {props.children && <p className="mt-2 text-sm text-ink-muted">{props.children}</p>}
      <div className="flex justify-end gap-2 mt-5">
        <button type="button" className={button} disabled={props.busy} onClick={props.onClose}>取消</button>
        <button type="button" className={button + " " + tone} disabled={props.busy || props.disabled}
          onClick={props.onConfirm}>{props.confirm}</button>
      </div>
    </ModalShell>
  );
}

export function DrawerShell({
  open,
  onClose,
  title,
  mobileFullPage = false,
  children,
}: {
  open: boolean;
  onClose: () => void;
  title: string;
  mobileFullPage?: boolean;
  children: ReactNode;
}) {
  useDismiss(open, onClose);
  if (!open) return null;

  const Panel = mobileFullPage ? "div" : "aside";
  const panel = (
    <Panel
      className={
        mobileFullPage
          ? "veil-drawer-enter fixed inset-0 z-50 flex flex-col overflow-hidden"
          : "veil-drawer-enter relative z-10 w-full max-w-[420px] h-full flex flex-col overflow-hidden"
      }
      role={mobileFullPage ? "dialog" : undefined}
      aria-modal={mobileFullPage ? "true" : undefined}
      aria-label={mobileFullPage ? title : undefined}
      style={{
        backgroundColor: "var(--veil-shell-solid)",
        color: "var(--veil-ink)",
        ...(mobileFullPage
          ? { overscrollBehavior: "none" }
          : { borderLeft: "1px solid var(--veil-border)", boxShadow: "var(--veil-shadow-shell)" }),
      }}
    >
      <header
        className={`shrink-0 flex items-center justify-between ${mobileFullPage ? "px-3 pb-2.5 gap-2" : "px-6 pb-4 gap-3"}`}
        style={{
          paddingTop: mobileFullPage ? "var(--phone-nav-top, env(safe-area-inset-top, 0px))" : "calc(env(safe-area-inset-top, 0px) + 16px)",
          borderBottom: "1px solid var(--veil-hairline)",
          ...(mobileFullPage
            ? { backgroundColor: "var(--veil-glass-strong)", backdropFilter: "blur(20px)", WebkitBackdropFilter: "blur(20px)" }
            : {}),
        }}
      >
        {mobileFullPage && (
          <button
            type="button"
            onClick={onClose}
            aria-label={`关闭${title}`}
            className="inline-flex items-center gap-0.5 px-2 h-9 rounded-full text-[14.5px] font-medium cursor-pointer shrink-0 text-accent"
          >
            <ChevronLeft className="w-5 h-5" />
            <span>返回</span>
          </button>
        )}
        <div className={mobileFullPage ? "min-w-0 text-center" : undefined}>
          <h2 className={mobileFullPage ? "text-[16px] leading-tight font-semibold truncate" : "font-editorial text-[22px] leading-tight font-medium"}>
            {title}
          </h2>
        </div>
        {mobileFullPage ? (
          <span className="w-[62px] shrink-0" aria-hidden="true" />
        ) : (
          <button
            type="button"
            onClick={onClose}
            aria-label={`关闭${title}`}
            className="w-8 h-8 rounded-full flex items-center justify-center cursor-pointer transition-colors hover:bg-black/[0.05]"
            style={{ backgroundColor: "var(--veil-surface-muted)", color: "var(--veil-ink-secondary)" }}
          >
            <X className="w-4 h-4" />
          </button>
        )}
      </header>
      <div
        className={`flex-1 overflow-y-auto veil-scroll ${mobileFullPage ? "px-4 py-4" : "px-5 py-5"}`}
        style={{ paddingBottom: `calc(env(safe-area-inset-bottom, 0px) + ${mobileFullPage ? 28 : 24}px)` }}
      >
        {children}
      </div>
    </Panel>
  );

  return portal(
    mobileFullPage ? panel : (
      <div className="fixed inset-0 z-50 flex justify-end" role="dialog" aria-modal="true" aria-label={title}>
        <div className="veil-backdrop-enter absolute inset-0 bg-black/22 backdrop-blur-[4px]" onClick={onClose} aria-hidden="true" />
        {panel}
      </div>
    ),
  );
}
