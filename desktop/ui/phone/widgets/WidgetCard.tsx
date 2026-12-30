import { useEffect, useState } from "react";
import { Heart, Pause, Play } from "lucide-react";
import type { LivePhoneSummary, WidgetKind } from "../model/types";
import { PolaroidWidget } from "./PolaroidWidget";
import { TodoWidget } from "./TodoWidget";
import { DuoStatsWidget } from "./DuoStatsWidget";

function ClockWidget() {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const id = window.setInterval(() => setNow(new Date()), 15000);
    return () => window.clearInterval(id);
  }, []);
  const hh = String(now.getHours()).padStart(2, "0");
  const mm = String(now.getMinutes()).padStart(2, "0");
  const week = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"][now.getDay()];
  const dateStr = `${now.getMonth() + 1}月${now.getDate()}日 · ${week}`;

  return (
    <div className="widget-card-inner w-clock-minimal">
      <div className="font-editorial text-[62px] font-medium tracking-[-0.03em]">{hh}</div>
      <div className="font-editorial text-[62px] font-medium tracking-[-0.03em]">{mm}</div>
      <div className="w-clock-date mt-2 text-[11px] tracking-[0.08em] text-ink-secondary font-medium">{dateStr}</div>
    </div>
  );
}

function Equalizer({ playing }: { playing: boolean }) {
  return (
    <div className={`wf-eq inline-flex items-end h-3 ${playing ? "playing" : ""}`} aria-hidden="true">
      <span /><span /><span /><span />
    </div>
  );
}

function RecordWidget({ vinyl }: { vinyl: boolean }) {
  const [playing, setPlaying] = useState(true);
  const toggle = (e: React.MouseEvent) => {
    e.stopPropagation();
    setPlaying(value => !value);
  };
  if (vinyl) {
    return (
      <button type="button" aria-label="黑胶动画" aria-pressed={playing} className="widget-card-inner widget-surface wf-vinyl" onClick={toggle}>
        <div className={`wf-vinyl-arm ${playing ? "playing" : ""}`} />
        <div className={`wf-vinyl-disc ${playing ? "playing" : ""}`}><div className="wf-vinyl-hole" /></div>
        <div className="text-[10.5px] font-semibold" style={{ color: "var(--veil-ink-secondary)" }}>
          {playing ? "正在旋转 · 轻触暂停" : "已暂停 · 轻触旋转"}
        </div>
      </button>
    );
  }
  return (
    <button type="button" aria-label="磁带动画" aria-pressed={playing} className="widget-card-inner widget-surface wf-cassette py-[13px] px-3.5 flex items-center gap-[13px] text-left" onClick={toggle}>
      <div className="wf-tape-body relative w-28 h-18.5 flex flex-col justify-between shrink-0">
        <div className="flex justify-between py-0 px-[1px]"><span className="wf-tape-screw" /><span className="wf-tape-screw" /></div>
        <div className="wf-tape-label bg-surface-strong py-1 px-1.5 flex flex-col gap-[3px]">
          <div className="wf-tape-stripe h-0.5" />
          <div className="wf-tape-window h-5.5 flex items-center justify-between py-0 px-[9px] relative overflow-hidden">
            <div className={`wf-tape-spool ${playing ? "playing" : ""}`} />
            <div className="wf-tape-bridge w-5.5 h-2" />
            <div className={`wf-tape-spool ${playing ? "playing" : ""}`} />
          </div>
        </div>
        <div className="wf-tape-trapezoid h-[7px]" />
      </div>
      <div className="min-w-0 flex-1 flex flex-col gap-[5px]">
        <div className="flex justify-between items-center">
          <span className="text-[9.5px] tracking-[0.09em]" style={{ color: "var(--veil-ink-muted)" }}>SIDE A · TOGETHER</span>
          <span className="w-6 h-6 rounded-full grid place-items-center" style={{ background: "var(--veil-surface-muted)", color: "var(--veil-ink)" }}>
            {playing ? <Pause size={11} /> : <Play size={11} />}
          </span>
        </div>
        <div className="text-[14px] font-semibold truncate">装饰磁带</div>
        <div className="flex items-center justify-between gap-2">
          <span className="text-[11px]" style={{ color: "var(--veil-ink-secondary)" }}>仅动画 · 不播放音乐</span>
          <Equalizer playing={playing} />
        </div>
      </div>
    </button>
  );
}

function QuoteWidget({ summary }: { summary: LivePhoneSummary }) {
  const [quoteIdx, setQuoteIdx] = useState(0);
  const quotes = summary.quotes;
  const index = quoteIdx % Math.max(1, quotes.length);
  return (
    <button type="button" aria-label="下一条夜话摘录" className="widget-card-inner wf-quote-dark py-[13px] px-3.5 flex flex-col justify-between text-left" onClick={(e) => {
        e.stopPropagation();
        setQuoteIdx(index + 1);
      }}>
      <div className="text-[10px] opacity-60 tracking-[0.08em]">夜话摘录 ›</div>
      <div className="font-editorial text-[12.5px] leading-[1.55] line-clamp-4">{quotes[index] || "暂无收藏摘录"}</div>
      <div className="flex justify-between text-[9.5px] opacity-55">
        <span>{summary.characterName}</span>
        <span>{quotes.length ? index + 1 : 0}/{quotes.length}</span>
      </div>
    </button>
  );
}

export function WidgetCard({ kind, summary }: { kind: WidgetKind; summary: LivePhoneSummary }) {
  const charInitial = Array.from(summary.characterName)[0]?.toUpperCase() || "V";
  const userInitial = Array.from(summary.userName)[0]?.toUpperCase() || "U";

  switch (kind) {
    case "clock-minimal":
      return <ClockWidget />;
    case "polaroid":
      return <PolaroidWidget name={summary.characterName} />;
    case "duo-stats":
      return <DuoStatsWidget summary={summary} />;
    case "todo":
      return <TodoWidget revision={summary.lifeRevision} />;
    case "cassette":
    case "vinyl":
      return <RecordWidget vinyl={kind === "vinyl"} />;
    case "quote":
      return <QuoteWidget summary={summary} />;
    case "couple-days":
      return (
        <div className="widget-card-inner widget-surface w-couple">
          <div className="flex items-center">
            <div className="w-avatar-dot">{charInitial}</div>
            <div className="w-avatar-dot">{userInitial}</div>
          </div>
          <div className="flex items-center gap-1 text-[12px] font-semibold">
            <span>{summary.characterName}</span>
            <Heart size={11} fill="currentColor" className="wf-heart-pulse" style={{ color: "var(--veil-accent)" }} />
            <span>{summary.userName}</span>
          </div>
          <div className="text-center">
            <div className="font-editorial text-[22px] leading-[1.05] font-semibold">
              {summary.daysTogether ?? "—"}
              <span className="text-[10.5px] font-normal ml-[3px]" style={{ color: "var(--veil-ink-muted)" }}>days</span>
            </div>
            <div className="text-[10px] mt-0.5" style={{ color: "var(--veil-ink-muted)" }}>
              {summary.sinceDate ? `since ${summary.sinceDate}` : "相伴记录"}
            </div>
          </div>
        </div>
      );
    case "message-strip":
      return (
        <div className="widget-card-inner widget-surface w-message-strip py-3 px-3.5 flex flex-col justify-between gap-2">
          <div className="flex justify-between items-center text-[10.5px]" style={{ color: "var(--veil-ink-muted)" }}>
            <span className="inline-flex items-center gap-[5px]">
              <span className="w-1.5 h-1.5 rounded-full" style={{ background: summary.connected ? "#43a047" : "var(--veil-ink-faint)" }} />
              {summary.characterName} · iMessage
            </span>
            <span>{summary.lastMessageTime || "此刻"}</span>
          </div>
          <div className="flex items-center gap-2">
            <span className="w-avatar-dot !w-7 !h-7 !text-[11px]" aria-label={summary.lastMessageAuthor}>
              {Array.from(summary.lastMessageAuthor)[0]?.toUpperCase()}
            </span>
            <div className="w-msg-bubble py-1.5 px-2.5 text-[11.5px] bg-surface-muted text-ink line-clamp-2">{summary.lastMessageText || "暂无消息"}</div>
          </div>
          <div className="flex justify-between items-center">
            <Equalizer playing />
            <div className="w-msg-bubble py-1.5 px-2.5 text-[11.5px] bg-surface-muted text-ink !text-[11px]" style={{ background: "var(--veil-accent-soft)", color: "var(--veil-ink-secondary)" }}>
              轻点回一句 ↗
            </div>
          </div>
        </div>
      );
    case "receipt": {
      const formattedBalance = summary.balanceYuan !== null
        ? `¥${summary.balanceYuan.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
        : "¥ —";
      return (
        <div className="widget-card-inner wf-receipt-shell flex">
          <div className="wf-receipt-paper relative size-full flex flex-col justify-between">
            <div>
              <div className="flex justify-between text-[9px] opacity-65"><span>VEIL LEDGER</span><span>LIVE</span></div>
              <hr className="wf-receipt-dash border-0" />
              <div className="text-[18px] font-bold tracking-[-0.03em] my-0.5">{formattedBalance}</div>
            </div>
            <div className="flex flex-col gap-[2.5px] text-[10px]">
              <div className="flex justify-between"><span>零花余额</span><span>{summary.balanceYuan !== null ? "已同步" : "待连接"}</span></div>
              <div className="flex justify-between opacity-65"><span>轻点查看账本</span><span>↗</span></div>
              <hr className="wf-receipt-dash border-0" />
              <div className="wf-barcode h-4 w-full mt-1" aria-hidden="true" />
            </div>
          </div>
        </div>
      );
    }
  }
}
