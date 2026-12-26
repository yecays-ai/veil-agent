import { useCallback, useEffect, useState } from "react";
import { ChevronLeft, FileCode2, Layers, RefreshCw, Terminal } from "lucide-react";
import type { LiveContext } from "./ContextOverview";
import { WorkbenchDiagnosticsPane } from "./WorkbenchDiagnosticsPane";
import { WorkbenchInstructionsPane, type WorkbenchPaneStatus } from "./WorkbenchInstructionsPane";
import { WorkbenchSnapshotsPane } from "./WorkbenchSnapshotsPane";
import { VEIL_MUTED, formatShortTime } from "./uiPrimitives";

type TabId = "instructions" | "snapshots" | "diagnostics";

interface Props {
  mode: "desktop" | "mobile";
  scope?: "context" | "instructions" | "diagnostics";
  targetInstructionId?: string;
  readContext?: () => Promise<LiveContext | undefined>;
  openReview?: boolean;
  onCloseReview?: () => void;
  onBackMobile?: () => void;
}

export function SystemWorkbenchView({
  mode,
  scope,
  targetInstructionId,
  readContext,
  openReview,
  onCloseReview,
  onBackMobile,
}: Props) {
  const initialTab: TabId = scope === "context" ? "snapshots" : scope || "instructions";
  const [selectedTab, setTab] = useState<TabId>(initialTab);
  const tab: TabId = scope === "context" ? "snapshots" : selectedTab;
  const [visited, setVisited] = useState<Partial<Record<TabId, true>>>(() => ({ [initialTab]: true }));
  const [refreshTick, setRefreshTick] = useState(0);
  const [paneStatus, setPaneStatus] = useState<Record<TabId, WorkbenchPaneStatus>>({
    instructions: { busy: false },
    snapshots: { busy: false },
    diagnostics: { busy: false },
  });

  useEffect(() => {
    setVisited((prev) => (prev[tab] ? prev : { ...prev, [tab]: true }));
  }, [tab]);

  useEffect(() => {
    if (openReview && scope !== "context") setTab("diagnostics");
  }, [openReview, scope]);

  useEffect(() => {
    if (targetInstructionId && scope !== "context") setTab("instructions");
  }, [scope, targetInstructionId]);

  const updateStatus = useCallback((id: TabId, next: WorkbenchPaneStatus) => {
    setPaneStatus((prev) => {
      const cur = prev[id];
      if (cur.count === next.count && cur.updatedAt === next.updatedAt && cur.busy === next.busy) return prev;
      return { ...prev, [id]: next };
    });
  }, []);

  const onInstructionsStatus = useCallback((s: WorkbenchPaneStatus) => updateStatus("instructions", s), [updateStatus]);
  const onSnapshotsStatus = useCallback((s: WorkbenchPaneStatus) => updateStatus("snapshots", s), [updateStatus]);
  const onDiagnosticsStatus = useCallback((s: WorkbenchPaneStatus) => updateStatus("diagnostics", s), [updateStatus]);

  const isMobile = mode === "mobile";
  const activeStatus = paneStatus[tab];
  const tabs = [
    ["instructions", "指令集", FileCode2, paneStatus.instructions.count],
    ["snapshots", "实时上下文", Layers, paneStatus.snapshots.count],
    ["diagnostics", "系统诊断", Terminal, paneStatus.diagnostics.count],
  ] as const;

  return (
    <div className="flex-1 flex flex-col min-h-0 overflow-hidden relative z-10">
      <div className={isMobile ? "px-4 pt-3 shrink-0" : "px-8 pt-5 shrink-0"} style={{ borderBottom: "1px solid var(--veil-hairline)" }}>
        {(!isMobile || onBackMobile) && (
          <div className="flex items-center justify-between gap-4 mb-4">
            <div className="flex items-baseline gap-3">
              {isMobile && <button type="button" onClick={onBackMobile} aria-label="返回"><ChevronLeft size={20} /></button>}
              <h1 className="font-editorial text-[26px] font-medium leading-none" style={{ color: "var(--veil-ink)" }}>指令与诊断</h1>
              {!isMobile && activeStatus.updatedAt && (
                <span className="font-mono-num text-[12px]" style={VEIL_MUTED}>
                  {tab === "snapshots" ? "最近请求于" : "更新于"} {formatShortTime(activeStatus.updatedAt)}
                </span>
              )}
            </div>
            <button
              type="button"
              onClick={() => setRefreshTick((n) => n + 1)}
              disabled={activeStatus.busy}
              aria-label="刷新"
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-full text-[12px] cursor-pointer hover:bg-black/[0.04]"
              style={{ border: "1px solid var(--veil-border)", color: "var(--veil-ink-secondary)" }}
            >
              <RefreshCw className={`w-3.5 h-3.5 ${activeStatus.busy ? "animate-spin" : ""}`} />
              <span>刷新</span>
            </button>
          </div>
        )}
        <div role="tablist" className="flex items-center gap-7 overflow-x-auto">
          {tabs.filter(([id]) => scope !== "context" || id === "snapshots").map(([id, label, Icon, count]) => (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={tab === id}
              onClick={() => setTab(id)}
              className="relative pb-3 inline-flex items-center gap-1.5 text-[13.5px] font-medium cursor-pointer transition-colors shrink-0"
              style={{ color: tab === id ? "var(--veil-ink)" : "var(--veil-ink-muted)" }}
            >
              <Icon className="w-3.5 h-3.5" />
              {label}
              {id === "snapshots" && <span className="sr-only">请求快照</span>}
              {count != null && (
                <span className="font-mono-num text-[11px]" style={{ color: tab === id ? "var(--veil-accent)" : "var(--veil-ink-faint)" }}>
                  {count}
                </span>
              )}
              {tab === id && (
                <span className="absolute left-0 right-0 bottom-0 h-[2px] rounded-full" style={{ backgroundColor: "var(--veil-accent)" }} />
              )}
            </button>
          ))}
          {isMobile && !onBackMobile && (
            <button type="button" onClick={() => setRefreshTick((n) => n + 1)} disabled={activeStatus.busy} aria-label="刷新" className="ml-auto pb-3">
              <RefreshCw size={14} />
            </button>
          )}
        </div>
      </div>

      {(visited.instructions || tab === "instructions") && (
        <WorkbenchInstructionsPane
          active={tab === "instructions"}
          isMobile={isMobile}
          refreshTick={refreshTick}
          targetInstructionId={scope !== "context" ? targetInstructionId : undefined}
          onStatus={onInstructionsStatus}
        />
      )}
      {(visited.snapshots || tab === "snapshots") && (
        <WorkbenchSnapshotsPane
          active={tab === "snapshots"}
          isMobile={isMobile}
          refreshTick={refreshTick}
          readContext={readContext}
          readOnlyContext={!!scope}
          onStatus={onSnapshotsStatus}
        />
      )}
      {(visited.diagnostics || tab === "diagnostics") && (
        <WorkbenchDiagnosticsPane
          active={tab === "diagnostics"}
          isMobile={isMobile}
          refreshTick={refreshTick}
          showReviewDialog={!scope || scope === "diagnostics"}
          openReview={openReview}
          onCloseReview={onCloseReview}
          onStatus={onDiagnosticsStatus}
        />
      )}
    </div>
  );
}
