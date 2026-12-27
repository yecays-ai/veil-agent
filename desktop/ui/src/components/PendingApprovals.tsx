import { useEffect, useRef, useState } from "react";
import { api } from "../liveChat";
import { VEIL_ACCENT_STYLE, VEIL_PANEL_STYLE, formatShortTime, useAsyncTask } from "./uiPrimitives";

export type Approval = {
  id: string;
  status: string;
  kind: string;
  prompt: string;
  created_at?: string;
  decided_at?: string;
  expires_at?: string;
  amount_cny?: string;
  target?: { screen_share?: boolean };
};

const when = (s?: string | null) => formatShortTime(s || undefined, true);

export function ApprovalButtons({ label, retry, disabled, onAnswer }: {
  label: string | null;
  retry?: boolean;
  disabled: boolean;
  onAnswer: (accept: boolean) => void;
}) {
  const style = "px-4 py-2 rounded-full text-xs cursor-pointer";
  return (
    <>
      <button type="button" disabled={disabled} className={style} onClick={() => onAnswer(false)}
        style={{ background: "var(--veil-surface-muted)", color: "var(--veil-ink)" }}>{retry ? "停止重试" : "拒绝"}</button>
      {label !== null && <button type="button" disabled={disabled} className={style} onClick={() => onAnswer(true)}
        style={VEIL_ACCENT_STYLE}>{retry ? "重试开启" : label}</button>}
    </>
  );
}

export function PendingApprovalCards({
  approvals,
  error,
  onDecide,
  target,
}: {
  approvals: Approval[];
  error?: string;
  onDecide: (id: string, decision: "approved" | "denied") => Promise<void>;
  target?: string | null;
}) {
  const decisionTask = useAsyncTask(true);

  useEffect(() => {
    if (target) {
      document.querySelector<HTMLElement>(`[data-approval-id="${CSS.escape(target)}"]`)?.scrollIntoView({ block: "nearest" });
    }
  }, [target, approvals.length]);

  if (!approvals.length && !error && !decisionTask.error) return null;

  return (
    <div className="shrink-0 max-h-[35vh] overflow-y-auto veil-scroll space-y-2 px-2">
      {(error || decisionTask.error) && (
        <p className="text-xs text-danger">{decisionTask.error || error}</p>
      )}
      {approvals.map((approval) => (
        <article key={approval.id} data-approval-id={approval.id} className="p-3 rounded-2xl" style={{ ...VEIL_PANEL_STYLE, backgroundColor: "var(--veil-approval-surface, var(--veil-surface-strong))" }}>
          <div className="text-xs text-ink-muted">
            {approval.target?.screen_share ? "手机截图申请" : approval.kind === "budget"
              ? `预算申请 ¥${approval.amount_cny || ""}`
              : approval.kind === "enable"
                ? (approval.decided_at ? "已同意，开启结果待确认" : "申请开启")
                : "待你决定"}{" "}
            · {when(approval.expires_at)} 到期
          </div>
          <p className="text-sm mt-1 whitespace-pre-wrap">{approval.prompt}</p>
          <div className="flex justify-end gap-2 mt-2">
            {approval.target?.screen_share && <p className="text-xs my-auto mr-auto text-ink-muted">在要展示的 App 中打开控制中心，点「同意查岗」并确认</p>}
            <ApprovalButtons
              retry={!!approval.decided_at}
              label={approval.target?.screen_share ? null : approval.kind === "enable" ? "同意开启" : "同意一次"}
              disabled={decisionTask.busy}
              onAnswer={(accept) => void decisionTask.run(() => onDecide(approval.id, accept ? "approved" : "denied"))}
            />
          </div>
        </article>
      ))}
    </div>
  );
}

export function usePendingApprovals(enabled: boolean, notify: boolean) {
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [approvalError, setApprovalError] = useState("");
  const primed = useRef(false);
  const seenApprovals = useRef(new Set<string>());
  const approvalSequence = useRef(0);

  async function refreshApprovals() {
    const seq = ++approvalSequence.current;
    try {
      const { items } = await api<{ items: Approval[] }>("/api/pending-approvals");
      if (seq !== approvalSequence.current) return;
      const pending = items.filter((item) => item.status === "pending");
      const fresh = pending.filter((item) => !seenApprovals.current.has(item.id));
      if (notify && primed.current && fresh.length && !document.hasFocus()) {
        void window.veilDesktop.notifyApproval?.(fresh[0]);
      }
      primed.current = true;
      seenApprovals.current = new Set(pending.map((item) => item.id));
      setApprovals(pending);
      setApprovalError("");
    } catch {
      if (seq === approvalSequence.current) setApprovalError("没能读取最新申请，请重试");
    }
  }

  useEffect(() => {
    if (!enabled) return;
    void refreshApprovals();
    const timer = setInterval(refreshApprovals, 10000);
    return () => {
      clearInterval(timer);
      approvalSequence.current++;
    };
  }, [enabled]);

  async function decideApproval(id: string, decision: "approved" | "denied") {
    try {
      await api("/api/pending-approvals", { id, decision });
      setApprovals((old) => old.filter((item) => item.id !== id));
    } finally {
      void refreshApprovals();
    }
  }

  return { approvals, approvalError, refreshApprovals, decideApproval };
}
