import { useEffect, useState } from "react";
import { Minus, Square, Copy, X, Pin, PinOff, FoldHorizontal } from "lucide-react";

export function NativeWindowControls({ detachedView, mayNavigate }: {
  detachedView: string | null;
  mayNavigate: () => boolean;
}) {
  const [maximized, setMaximized] = useState(true), [pinned, setPinned] = useState(false);
  useEffect(() => {
    const bridge = window.veilDesktop;
    if (detachedView) void bridge.getPinned?.(detachedView).then(setPinned);
    else {
      void bridge.windowControl?.("state").then(setMaximized);
      return bridge.onWindowMaximized?.(setMaximized);
    }
  }, [detachedView]);
  const closeWindow = () => {
    if (mayNavigate()) void window.veilDesktop.windowControl("close");
  };
  return (detachedView ? [
    { id: "pin", label: pinned ? "取消置顶" : "置顶", icon: pinned ? <Pin size={14} /> : <PinOff size={14} />,
      run: () => void window.veilDesktop.setPinned?.(detachedView, !pinned).then(() => setPinned(!pinned)) },
    { id: "merge", label: "合回主窗口", icon: <FoldHorizontal size={15} strokeWidth={1.7} />,
      run: () => { if (mayNavigate()) void window.veilDesktop.mergeView?.(detachedView); } },
    { id: "close", label: "关闭窗口", icon: <X size={15} />, run: closeWindow },
  ] : [
    { id: "minimize", label: "最小化", icon: <Minus size={15} strokeWidth={1.7} />,
      run: () => void window.veilDesktop.windowControl("minimize") },
    { id: "maximize", label: maximized ? "还原窗口" : "最大化",
      icon: maximized ? <Copy size={13} strokeWidth={1.6} /> : <Square size={13} strokeWidth={1.6} />,
      run: () => void window.veilDesktop.windowControl("toggle-maximize").then(setMaximized) },
    { id: "close", label: "关闭窗口", icon: <X size={15} strokeWidth={1.7} />, run: closeWindow },
  ]).map(({ id, label, icon, run }) => (
    <button key={id} type="button" aria-label={label} title={label}
      className={"veil-window-button" + (!detachedView && id === "close" ? " veil-window-close" : "")}
      onClick={run}>
      {icon}
    </button>
  ));
 }
