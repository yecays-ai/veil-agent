import { useEffect, useRef, useState, type ReactNode } from "react";
import { ShieldCheck } from "lucide-react";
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
  label: string;
  retry?: boolean;
  disabled: boolean;
  onAnswer: (accept: boolean) => void;
}) {
  const style = "px-4 py-2 rounded-full text-xs cursor-pointer";
  return (
    <>
      <button type="button" disabled={disabled} className={style} onClick={() => onAnswer(false)}
        style={{ background: "var(--veil-surface-muted)", color: "var(--veil-ink)" }}>{retry ? "停止重试" : "拒绝"}</button>
      <button type="button" disabled={disabled} className={style} onClick={() => onAnswer(true)}
        style={VEIL_ACCENT_STYLE}>{retry ? "重试开启" : label}</button>
    </>
  );
}

export function ApprovalChatCard({ prompt, caption, children, approvalId, title = "授权申请" }: {
  prompt: string;
  caption: string;
  children?: ReactNode;
  approvalId?: string;
  title?: string;
}) {
  return (
    <article data-approval-id={approvalId} className="max-w-full w-[252px] sm:w-[268px] rounded-[20px] overflow-hidden border border-hairline shadow-xs"
      style={{ backgroundColor: "color-mix(in srgb, var(--veil-approval-surface, var(--veil-surface-strong)) 82%, transparent)" }}>
      <div className="px-4 pt-3.5 pb-3 flex items-start gap-3">
        <div className="w-10 h-10 rounded-[15px] flex items-center justify-center shrink-0 bg-accent-soft text-accent border border-hairline"><ShieldCheck size={19} /></div>
        <div className="min-w-0 flex-1">
          <div className="text-sm font-semibold">{title}</div>
          <p className="text-xs mt-1 leading-relaxed text-ink-secondary whitespace-pre-wrap [overflow-wrap:anywhere]">{prompt}</p>
        </div>
      </div>
      <div className="flex flex-wrap items-center justify-between gap-1.5 px-3 py-1.5 border-t border-hairline bg-surface-muted text-[11px] text-ink-muted">
        <span className="min-w-0 [overflow-wrap:anywhere]">{caption}</span>
        {children && <div className="flex gap-1.5 ml-auto">{children}</div>}
      </div>
    </article>
  );
}

export function PendingApprovalCards({
  approvals,
  error,
  onDecide,
  target,
  inline = false,
}: {
  approvals: Approval[];
  error?: string;
  onDecide: (id: string, decision: "approved" | "denied") => Promise<void>;
  target?: string | null;
  inline?: boolean;
}) {
  const decisionTask = useAsyncTask(true);

  useEffect(() => {
    if (target) {
      document.querySelector<HTMLElement>(`[data-approval-id="${CSS.escape(target)}"]`)?.scrollIntoView({ block: "nearest" });
    }
  }, [target, approvals.length]);

  useEffect(() => {
    if (!approvals.length) decisionTask.setError("");
  }, [approvals.length, decisionTask.setError]);

  if (!approvals.length && !error) return null;

  return (
    <div className={inline ? "my-3 pl-11 min-w-0 space-y-2" : "shrink-0 max-h-[35vh] overflow-y-auto veil-scroll space-y-2 px-2"}>
      {(error || (approvals.length > 0 && decisionTask.error)) && (
        <p className="text-xs text-danger">{(approvals.length > 0 && decisionTask.error) || error}</p>
      )}
      {approvals.map((approval) => {
        const label = approval.kind === "budget" ? `预算申请 ¥${approval.amount_cny || ""}`
          : approval.kind === "enable" ? (approval.decided_at ? "已同意，开启结果待确认" : "申请开启") : "待你决定";
        const expires = `${when(approval.expires_at)} 到期`;
        const buttons = <ApprovalButtons
          retry={!!approval.decided_at}
          label={approval.kind === "enable" ? "同意开启" : approval.kind === "action" ? "我同意" : "同意一次"}
          disabled={decisionTask.busy}
          onAnswer={(accept) => void decisionTask.run(() => onDecide(approval.id, accept ? "approved" : "denied"))}
        />;
        if (inline) return <ApprovalChatCard key={approval.id} approvalId={approval.id}
          title={approval.kind === "budget" || approval.kind === "enable" ? label : undefined}
          prompt={approval.prompt} caption={approval.kind === "action" ? `执行前仍需确认 · ${expires}` : expires}>{buttons}</ApprovalChatCard>;
        return (
          <article key={approval.id} data-approval-id={approval.id} className="p-3 rounded-2xl" style={{ ...VEIL_PANEL_STYLE, backgroundColor: "var(--veil-approval-surface, var(--veil-surface-strong))" }}>
            <div className="text-xs text-ink-muted">{label} · {expires}</div>
            <p className="text-sm mt-1 whitespace-pre-wrap">{approval.prompt}</p>
            {approval.kind === "action" && <p className="mt-1 text-xs text-ink-muted">这里只记录你的决定。执行前还会请你确认。</p>}
            <div className="flex justify-end gap-2 mt-2">{buttons}</div>
          </article>
        );
      })}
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
      const pending = items.filter((item) => item.status === "pending" && !item.target?.screen_share);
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
