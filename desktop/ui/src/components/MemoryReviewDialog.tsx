import { useEffect, useState } from "react";
import { api } from "../liveChat";
import { ModalShell } from "./OverlayShells";
import { useAsyncTask, VEIL_MUTED } from "./uiPrimitives";

type Draft = { ref: string; source_key: string; title: string; draft: string; status: string; reason: string; message_count: number; time: string };

export function MemoryReviewDialog({ autoOpen = false, onClose }: { autoOpen?: boolean; onClose?: () => void }) {
  const [open, setOpen] = useState(false);
  const [items, setItems] = useState<Draft[]>([]);
  const { busy, error, run } = useAsyncTask();

  const load = () =>
    run(async () => {
      setItems((await api<{ items: Draft[] }>("/api/diagnostics/memory-review")).items);
    });
  const openModal = () => {
    setOpen(true);
    void load();
  };
  const closeModal = () => {
    setOpen(false);
    onClose?.();
  };
  useEffect(() => {
    if (autoOpen) openModal();
  }, [autoOpen]);

  const dismiss = (item: Draft) => {
    if (!confirm(`关闭「${item.title || "经历草稿"}」？原聊天记录不会删除。`)) return;
    void run(async () => {
      await api("/api/diagnostics/memory-review", { action: "dismiss", ref: item.ref, source_key: item.source_key });
      setItems((await api<{ items: Draft[] }>("/api/diagnostics/memory-review")).items);
    });
  };

  return (
    <>
      <button type="button" className="px-3 py-1.5 rounded-full text-xs cursor-pointer" style={{ background: "var(--veil-surface-muted)" }} onClick={openModal}>
        待核查草稿
      </button>
      <ModalShell open={open} onClose={closeModal} ariaLabel="待核查的记忆草稿" maxWidth="max-w-[560px]" panelClassName="rounded-[22px] p-4 max-h-[80dvh] overflow-auto veil-scroll">
        <header className="flex justify-between gap-2 mb-3">
          <h2 className="text-base font-medium">待核查的记忆草稿</h2>
          <button type="button" aria-label="关闭" className="cursor-pointer" onClick={closeModal}>×</button>
        </header>
        {error && (
          <p role="alert" className="text-sm">
            {error} <button type="button" className="underline cursor-pointer" onClick={() => void load()}>重新读取</button>
          </p>
        )}
        {busy && !items.length ? (
          <p className="text-sm">读取中…</p>
        ) : !items.length && !error ? (
          <p className="text-sm">没有待核查的草稿</p>
        ) : (
          items.map((item) => (
            <article key={item.ref + item.source_key} className="mb-2 rounded-xl p-3" style={{ background: "var(--veil-surface-strong)" }}>
              <strong className="text-sm">{item.title || "整理草稿"}</strong>
              <p className="text-xs" style={VEIL_MUTED}>{item.reason} · {item.message_count} 条消息</p>
              {item.draft && (
                <details className="text-sm mt-2">
                  <summary>查看草稿</summary>
                  <p className="whitespace-pre-wrap break-words">{item.draft}</p>
                </details>
              )}
              <button type="button" disabled={busy} className="mt-2 text-xs cursor-pointer" style={{ color: "var(--veil-danger)" }} onClick={() => dismiss(item)}>
                关闭草稿
              </button>
            </article>
          ))
        )}
      </ModalShell>
    </>
  );
}
