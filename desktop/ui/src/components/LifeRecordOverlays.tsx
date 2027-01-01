import React from "react";
import { X } from "lucide-react";
import { dayDifference, input, labels, recordTarget, type Kind, type PeriodDraft, type RecordDraft, type Row } from "./lifeRecordsModel";
import type { LifeView } from "./LifeRecordsView";
import { formatChineseDate } from "./CalendarMonth";
import { ModalShell } from "./OverlayShells";

const MOOD_EMOJIS = ["🥰", "😊", "😂", "😢", "😡", "😴", "🥺", "💖", "✨", "😭", "😔", "😎"];

export type LifeOverlay =
  | { kind: "detail"; id: string }
  | { kind: "periodList" }
  | { kind: "mood" }
  | { kind: "since" }
  | { kind: "period"; draft: PeriodDraft }
  | { kind: "form"; draft: RecordDraft }
  | null;

export function LifeRecordOverlays({
  overlay, detailRow, setOverlay, data, selected, mood, setMood, userName, sinceDraft,
  setSinceDraft, saveSince, saveForm, renderDetail, busy, error, action, todayKey,
}: LifeView["overlayProps"] & {renderDetail: (row: Row) => React.ReactNode}) {
  if (!overlay) return null;
  const close = () => { if (!busy) setOverlay(null); };
  const latestPeriod = data?.periods.at(-1);
  const errorNode = error && <p role="alert" className="text-xs text-danger">{error}</p>;
  const cancelSave = (saveDisabled = busy, onSave?: () => void) => (
    <div className="flex justify-end gap-2 [&>button]:min-h-9 [&>button]:px-2">
      <button type="button" onClick={close}>取消</button>
      <button type={onSave ? "button" : "submit"} disabled={saveDisabled} onClick={onSave}>保存</button>
    </div>
  );

  if (overlay.kind === "detail")
    return (
      <ModalShell open onClose={() => setOverlay(null)} ariaLabel="记录详情" maxWidth="max-w-md" panelClassName="rounded-[26px] p-5">
        <div className="flex justify-end">
          <button type="button" aria-label="关闭记录" className="size-9 -m-2 grid place-items-center cursor-pointer" onClick={() => setOverlay(null)}><X size={18} /></button>
        </div>
        {detailRow ? renderDetail(detailRow) : <p className="text-sm">这条生活记录已不存在</p>}
        {errorNode}
      </ModalShell>
    );

  if (overlay.kind === "periodList")
    return (
      <ModalShell open onClose={close} ariaLabel="经期记录" maxWidth="max-w-sm">
        <div className="flex justify-between items-center">
          <h2>经期记录</h2>
          {latestPeriod && <span className="text-xs">周期第 {dayDifference(todayKey, latestPeriod.start) + 1} 天</span>}
          <button
            type="button"
            className="cursor-pointer"
            onClick={() => setOverlay({ kind: "period", draft: { previous: null, start: selected <= todayKey ? selected : todayKey, end: "" } })}
          >
            添加
          </button>
        </div>
        <div className="mt-3 space-y-2">
          {data?.periods.map((p) => (
            <button
              type="button"
              className="block text-sm cursor-pointer"
              key={p.start}
              onClick={() => setOverlay({ kind: "period", draft: { previous: p.start, expected_end: p.end ?? null, start: p.start, end: p.end || "" } })}
            >
              {p.start} — {p.end || "进行中"}
            </button>
          ))}
          {!data?.periods.length && <p className="text-sm">还没有记录</p>}
        </div>
      </ModalShell>
    );

  if (overlay.kind === "mood")
    return (
      <ModalShell open onClose={close} ariaLabel="心情贴纸" maxWidth="max-w-sm" panelClassName="rounded-[24px] p-5">
        <form
          className="space-y-3"
          onSubmit={(e) => {
            e.preventDefault();
            if (selected > todayKey) return;
            void action({ mood: { date: selected, emoji: mood } }).then((ok) => { if (ok) setOverlay(null); });
          }}
        >
          <h2 className="font-editorial text-lg">{formatChineseDate(selected)} · {userName} 的心情</h2>
          <div className="flex items-center gap-2">
            <input className={input + " veil-card-strong text-ink"} value={mood} placeholder="一个表情" onChange={(e) => setMood(e.target.value)} />
            <button
              type="button"
              aria-label="选择心情表情"
              onClick={(e) => {
                const anchor = e.currentTarget;
                void import("./legacyReactionPicker.js").then((m) => m.openReactionPicker(anchor, setMood));
              }}
            >
              ☺
            </button>
          </div>
          <div className="flex flex-wrap gap-2">
            {MOOD_EMOJIS.map((emoji) => (
              <button type="button" className="text-xl p-1 cursor-pointer" key={emoji} onClick={() => setMood(emoji)}>{emoji}</button>
            ))}
          </div>
          {errorNode}
          {cancelSave(busy || selected > todayKey)}
        </form>
      </ModalShell>
    );

  if (overlay.kind === "since")
    return (
      <ModalShell open onClose={close} ariaLabel="纪念日" maxWidth="max-w-sm" panelClassName="rounded-[24px] p-5 space-y-4">
        <h2 className="font-editorial text-lg">纪念日</h2>
        <input type="date" max={todayKey} value={sinceDraft} onChange={(e) => setSinceDraft(e.target.value)} className={input + " veil-card-strong text-ink"} />
        {errorNode}
        {cancelSave(busy, () => void saveSince())}
      </ModalShell>
    );

  if (overlay.kind === "period") {
    const period = overlay.draft;
    const setPeriod = (draft: PeriodDraft) => setOverlay({ kind: "period", draft });
    return (
      <ModalShell open onClose={close} ariaLabel="经期记录编辑" maxWidth="max-w-sm" panelClassName="rounded-[26px] p-6">
        <form
          className="space-y-4"
          onSubmit={(e) => {
            e.preventDefault();
            void action({ period: { previous: period.previous, expected_end: period.expected_end, start: period.start, end: period.end || null } }).then((ok) => { if (ok) setOverlay(null); });
          }}
        >
          <h2 className="text-lg">经期记录</h2>
          <label className="block text-sm">
            开始日期
            <input type="date" required max={todayKey} className={input + " veil-card-strong text-ink"} value={period.start} onChange={(e) => setPeriod({ ...period, start: e.target.value })} />
          </label>
          <label className="block text-sm">
            结束日期（可留空）
            <input type="date" max={todayKey} min={period.start} className={input + " veil-card-strong text-ink"} value={period.end} onChange={(e) => setPeriod({ ...period, end: e.target.value })} />
          </label>
          {errorNode}
          <div className="flex justify-between">
            <div>
              {period.previous && (
                <button
                  type="button"
                  className="text-danger"
                  onClick={() => {
                    if (window.confirm("删除这条经期记录？"))
                      void action({ period: { previous: period.previous, expected_end: period.expected_end, delete: true } }).then((ok) => { if (ok) setOverlay(null); });
                  }}
                >
                  删除
                </button>
              )}
            </div>
            {cancelSave()}
          </div>
        </form>
      </ModalShell>
    );
  }

  const form = overlay.draft;
  const setForm = (draft: RecordDraft) => setOverlay({ kind: "form", draft });
  const group = form.editing?.kind === "event" && form.editing.repeat !== "none";
  const single = group && form.editing?.occurrence_day;
  return (
    <ModalShell open onClose={close} ariaLabel={form.editing ? "编辑记录" : "添加记录"} maxWidth="max-w-lg" panelClassName="rounded-[26px] p-6">
      <form onSubmit={(e) => void saveForm(e, form)} className="space-y-4">
        <div className="flex justify-between items-center">
          <h2 className="text-lg">{single ? "编辑本次日程" : group ? "编辑整组日程" : form.editing ? "编辑记录" : "添加记录"}</h2>
          <button type="button" onClick={close} aria-label="关闭" className="size-9 -m-2 grid place-items-center"><X size={18} /></button>
        </div>
        <select className={input + " veil-card-strong text-ink"} disabled={!!form.editing} value={form.kind} onChange={(e) => setForm({ ...form, kind: e.target.value as Kind })}>
          {Object.entries(labels).map(([v, t]) => <option key={v} value={v}>{t}</option>)}
        </select>
        {form.kind !== "sticky" && (
          <input required className={input + " veil-card-strong text-ink"} placeholder="标题" value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })} />
        )}
        <textarea
          className={input + " veil-card-strong text-ink"}
          placeholder={form.kind === "sticky" ? "写下便签" : "内容"}
          required={form.kind === "sticky"}
          value={form.content}
          onChange={(e) => setForm({ ...form, content: e.target.value })}
          rows={3}
        />
        {form.kind !== "sticky" && form.editing?.source !== "long_task_update" && (
          <input className={input + " veil-card-strong text-ink"} type="date" disabled={!!single} required value={form.date} onChange={(e) => setForm({ ...form, date: e.target.value })} />
        )}
        {(form.kind === "event" || form.kind === "deadline") && (
          <>
            <input className={input + " veil-card-strong text-ink"} type="time" value={form.time} onChange={(e) => setForm({ ...form, time: e.target.value })} />
            {form.time && (
              <label className="text-sm flex items-center gap-2">
                <input type="checkbox" checked={form.remind} onChange={(e) => setForm({ ...form, remind: e.target.checked })} />
                提醒我
              </label>
            )}
            {form.time && form.remind && (
              <label>提前分钟数（0 为准时）
                <input className={input + " veil-card-strong text-ink"} type="number" min={0} required value={form.before} onChange={(e) => setForm({ ...form, before: Number(e.target.value) })} />
              </label>
            )}
          </>
        )}
        {(form.kind === "note" || (form.kind === "event" && !single)) && (
          <select className={input + " veil-card-strong text-ink"} value={form.repeat} onChange={(e) => setForm({ ...form, repeat: e.target.value })}>
            <option value="none">不重复</option>
            <option value="daily">每天</option>
            <option value="weekly">每周</option>
          </select>
        )}
        <div className="flex justify-between items-center">
          {form.editing && ["event", "note", "sticky"].includes(form.editing.kind) ? (
            <button
              type="button"
              disabled={busy}
              className="text-danger"
              onClick={() => {
                if (window.confirm(single ? "仅跳过这一次？" : group ? "删除整组日程？" : "删除这条记录？"))
                  void action({ ...recordTarget(form.editing!), ...(single ? { occurrence_day: single, state: "cancelled" } : { delete: true }) }).then((ok) => { if (ok) setOverlay(null); });
              }}
            >
              {single ? "跳过本次" : group ? "删除整组" : "删除"}
            </button>
          ) : (
            <span />
          )}
          <button type="submit" disabled={busy} className="rounded-full px-5 py-2 text-sm cursor-pointer bg-accent text-accent-ink">
            {busy ? "保存中…" : "保存"}
          </button>
        </div>
        {errorNode}
      </form>
    </ModalShell>
  );
}
