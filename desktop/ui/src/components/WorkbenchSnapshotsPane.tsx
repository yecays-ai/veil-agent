import { useEffect, useRef, useState } from "react";
import { ContextOverview, type LiveContext } from "./ContextOverview";
import { RequestStepDetails, type RequestDetail } from "./RequestStepDetails";
import { WorkbenchRow, workbenchSplitClass, type WorkbenchPaneStatus } from "./WorkbenchInstructionsPane";
import { api } from "../liveChat";
import { VEIL_ACCENT_STYLE, formatShortTime, useAsyncTask } from "./uiPrimitives";

type RequestSummary = {
  request_id: string;
  kind?: string;
  created_at?: string;
  model?: string;
  steps?: number;
  unsent?: number;
  estimated_tokens?: number;
  redacted?: number;
  truncated_blocks?: number;
};

export function WorkbenchSnapshotsPane(props: {
  active: boolean;
  isMobile: boolean;
  refreshTick: number;
  readContext?: () => Promise<LiveContext | undefined>;
  readOnlyContext: boolean;
  onStatus: (status: WorkbenchPaneStatus) => void;
}) {
  const { active, isMobile } = props;
  const [snapshots, setSnapshots] = useState<RequestSummary[]>([]);
  const [selectedRequest, setSelectedRequest] = useState("");
  const [request, setRequest] = useState<RequestDetail | null>(null);
  const [step, setStep] = useState(0);
  const task = useAsyncTask();
  const loadVersion = useRef(0);
  const requestVersion = useRef(0);
  const current = request?.steps?.[step];

  useEffect(() => {
    if (!active) return;
    void task.runLatest(
      loadVersion,
      () => api<{ items: RequestSummary[] }>("/api/request-snapshots?limit=12"),
      ({ items }) => setSnapshots(items || []),
    );
    return () => {
      ++loadVersion.current;
    };
  }, [active, props.refreshTick]);

  useEffect(() => {
    props.onStatus({ count: snapshots.length || undefined, updatedAt: snapshots[0]?.created_at, busy: task.busy });
  }, [props.onStatus, snapshots, task.busy]);

  const selectRequest = (id: string) => {
    setSelectedRequest(id);
    setRequest(null);
    return task.runLatest(
      requestVersion,
      () => api<RequestDetail>(`/api/request-snapshot?id=${encodeURIComponent(id)}`),
      (data) => {
        setRequest(data);
        setStep(Math.max(0, (data.steps || []).length - 1));
      },
    );
  };

  return (
    <div hidden={!active} className={active ? "flex-1 flex flex-col min-h-0 overflow-hidden veil-stage-enter" : "hidden"}>
      {task.error && <p role="alert" className="text-sm px-5 py-2 text-danger">{task.error}</p>}
      {task.busy && !snapshots.length && <p className="text-sm px-5 py-2">读取中…</p>}
      {props.readContext && <ContextOverview read={props.readContext} readOnly={props.readOnlyContext} />}
      <div className={workbenchSplitClass(isMobile)}>
        <section
          className={isMobile ? "flex gap-2 overflow-x-auto pb-1" : "w-[300px] lg:w-[324px] shrink-0 overflow-y-auto veil-scroll px-3 py-2 space-y-1"}
          style={isMobile ? undefined : { borderRight: "1px solid var(--veil-hairline)" }}
        >
          {!snapshots.length && !task.busy && <p className="text-sm p-3">暂无请求快照</p>}
          {snapshots.map((r) => (
            <WorkbenchRow
              key={r.request_id}
              active={selectedRequest === r.request_id}
              showRail={!isMobile}
              extraClass={isMobile ? "shrink-0 min-w-[160px] !w-auto" : ""}
              onClick={() => void selectRequest(r.request_id)}
            >
              <strong className="text-[13px]">{r.kind || "请求"} · {formatShortTime(r.created_at)}</strong>
              <div className="text-xs mt-1 text-ink-muted">
                {r.model} · 已发起 {r.steps ?? 1} 次 · 约 {r.estimated_tokens ?? "—"} tokens
              </div>
            </WorkbenchRow>
          ))}
        </section>
        <section className={isMobile ? "space-y-5" : "flex-1 overflow-y-auto veil-scroll px-9 py-7 min-w-0"}>
          <div className="max-w-[780px] space-y-6">
            {!request || !current ? (
              !!snapshots.length && <p className="text-sm text-ink-muted">选择一轮请求</p>
            ) : (
              <>
                <div className="flex items-center justify-between gap-3">
                  <h2 className="text-[19px] font-semibold">{current.model || "请求快照"}</h2>
                  {request.steps.length > 1 && (
                    <div aria-label="选择请求轮次" className="flex items-center gap-2 flex-wrap">
                      {request.steps.map((_, i) => (
                        <button
                          key={i}
                          type="button"
                          onClick={() => setStep(i)}
                          className="px-3 py-1 rounded-full text-[12px] font-medium cursor-pointer transition-colors"
                          style={
                            step === i
                              ? VEIL_ACCENT_STYLE
                              : { backgroundColor: "var(--veil-surface)", color: "var(--veil-ink-secondary)", border: "1px solid var(--veil-border)" }
                          }
                        >
                          第 {i + 1} 轮
                        </button>
                      ))}
                    </div>
                  )}
                </div>
                <p className="text-xs mt-1 text-ink-muted">
                  {formatShortTime(current.created_at)} · {current.sent === false ? "未发送" : current.sent === true ? "已发起" : current.sent === null ? "发送结果未定" : "发送状态未记录"} · 约 {current.estimated_tokens ?? "—"} tokens
                </p>
                <RequestStepDetails
                  bundle={request}
                  current={current}
                  onOpenInstruction={window.veilDesktop.openInstruction ? (id) => void window.veilDesktop.openInstruction!(id) : undefined}
                />
              </>
            )}
          </div>
        </section>
      </div>
    </div>
  );
}
