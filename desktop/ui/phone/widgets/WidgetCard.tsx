import { useEffect, useState } from "react";
import { Check, Heart, Pause, Play, Sparkles } from "lucide-react";
import type { WidgetInstance } from "../model/types";
import type { LivePhoneSummary } from "../lib/veil-api";

function useClockParts() {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const id = window.setInterval(() => setNow(new Date()), 15000);
    return () => window.clearInterval(id);
  }, []);
  const hh = String(now.getHours()).padStart(2, "0");
  const mm = String(now.getMinutes()).padStart(2, "0");
  const week = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"][now.getDay()];
  const dateStr = `${now.getMonth() + 1}月${now.getDate()}日 · ${week}`;
  return { hh, mm, dateStr };
}

const POLAROID_CAPTIONS = ["quiet afternoon", "warm coffee & rain", "sunset by the window"];
const DEFAULT_QUOTES = [
  "你站在路灯下，手里拿着你的围巾，什么也没说，就那样等你。",
  "外头风有点大，回来的时候记得把门带好，汤还热着。",
  "今天也很安静，但我一直都在。",
];

interface WidgetCardProps {
  widget: WidgetInstance;
  summary: LivePhoneSummary;
}

export function WidgetCard({ widget, summary }: WidgetCardProps) {
  const { hh, mm, dateStr } = useClockParts();
  const [playing, setPlaying] = useState(true);
  const [sceneIdx, setSceneIdx] = useState(0);
  const [quoteIdx, setQuoteIdx] = useState(0);
  const [todos, setTodos] = useState([
    { text: "一起吃晚饭", done: true },
    { text: "整理记忆库", done: false },
    { text: "早点休息", done: false },
  ]);

  const charInitial = Array.from(summary.characterName)[0]?.toUpperCase() || "V";
  const userInitial = Array.from(summary.userName)[0]?.toUpperCase() || "U";

  switch (widget.kind) {
    case "clock-minimal":
      return (
        <div className="widget-card-inner w-clock-minimal">
          <div className="font-editorial w-clock-digits">{hh}</div>
          <div className="font-editorial w-clock-digits">{mm}</div>
          <div className="w-clock-date">{dateStr}</div>
        </div>
      );

    case "polaroid":
      return (
        <div
          className="widget-card-inner w-polaroid-wrap"
          onClick={(e) => {
            e.stopPropagation();
            setSceneIdx((n) => (n + 1) % 3);
          }}
        >
          <div className="wf-polaroid-frame">
            <div className="wf-washi-tape" />
            <div className={`wf-polaroid-film scene-${sceneIdx}`}>
              <span
                style={{
                  fontSize: 9.5,
                  color: "rgba(255,255,255,0.92)",
                  letterSpacing: "0.08em",
                  textShadow: "0 1px 4px rgba(0,0,0,0.35)",
                  zIndex: 2,
                }}
              >
                VEIL FILM
              </span>
              <span
                style={{
                  fontSize: 9,
                  color: "rgba(255,255,255,0.8)",
                  fontFamily: "ui-monospace, monospace",
                  zIndex: 2,
                }}
              >
                0{sceneIdx + 1}/03
              </span>
            </div>
            <div className="w-polaroid-caption">{POLAROID_CAPTIONS[sceneIdx]}</div>
          </div>
        </div>
      );

    case "couple-days":
      return (
        <div className="widget-card-inner widget-surface w-couple">
          <div className="w-couple-avatars">
            <div className="w-avatar-dot">{charInitial}</div>
            <div className="w-avatar-dot">{userInitial}</div>
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 4, fontSize: 12, fontWeight: 600 }}>
            <span>{summary.characterName}</span>
            <Heart
              size={11}
              fill="currentColor"
              className="wf-heart-pulse"
              style={{ color: "var(--veil-accent)" }}
            />
            <span>{summary.userName}</span>
          </div>
          <div style={{ textAlign: "center" }}>
            <div className="font-editorial" style={{ fontSize: 22, lineHeight: 1.05, fontWeight: 600 }}>
              {summary.daysTogether ?? "—"}
              <span style={{ fontSize: 10.5, fontWeight: 400, color: "var(--veil-ink-muted)", marginLeft: 3 }}>
                days
              </span>
            </div>
            <div style={{ fontSize: 10, color: "var(--veil-ink-muted)", marginTop: 2 }}>
              {summary.sinceDate ? `since ${summary.sinceDate}` : "相伴记录"}
            </div>
          </div>
        </div>
      );

    case "message-strip": {
      const preview =
        summary.lastMessageText || "点这里打开对话，随时聊聊今天发生了什么。";
      return (
        <div className="widget-card-inner widget-surface w-message-strip">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", fontSize: 10.5, color: "var(--veil-ink-muted)" }}>
            <span style={{ display: "inline-flex", alignItems: "center", gap: 5 }}>
              <span
                style={{
                  width: 6,
                  height: 6,
                  borderRadius: 99,
                  background: summary.connected ? "#43a047" : "var(--veil-ink-faint)",
                }}
              />
              {summary.characterName} · iMessage
            </span>
            <span>{summary.lastMessageTime || "此刻"}</span>
          </div>
          <div className="w-msg-bubble-row">
            <div className="w-avatar-dot" style={{ width: 28, height: 28, fontSize: 11 }}>
              {charInitial}
            </div>
            <div
              className="w-msg-bubble"
              style={{
                overflow: "hidden",
                display: "-webkit-box",
                WebkitLineClamp: 2,
                WebkitBoxOrient: "vertical",
              }}
            >
              {preview}
            </div>
          </div>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
            <div className="wf-eq playing" aria-hidden="true">
              <span />
              <span />
              <span />
              <span />
            </div>
            <div
              className="w-msg-bubble"
              style={{
                background: "var(--veil-accent-soft)",
                color: "var(--veil-ink-secondary)",
                fontSize: 11,
              }}
            >
              轻点回一句 ↗
            </div>
          </div>
        </div>
      );
    }

    case "cassette":
      return (
        <div
          className="widget-card-inner widget-surface wf-cassette"
          onClick={(e) => {
            e.stopPropagation();
            setPlaying((p) => !p);
          }}
        >
          <div className="wf-tape-body">
            <div className="wf-tape-screws">
              <span className="wf-tape-screw" />
              <span className="wf-tape-screw" />
            </div>
            <div className="wf-tape-label">
              <div className="wf-tape-stripe" />
              <div className="wf-tape-window">
                <div className={`wf-tape-spool ${playing ? "playing" : ""}`} />
                <div className="wf-tape-bridge" />
                <div className={`wf-tape-spool ${playing ? "playing" : ""}`} />
              </div>
            </div>
            <div className="wf-tape-trapezoid" />
          </div>

          <div style={{ minWidth: 0, flex: 1, display: "flex", flexDirection: "column", gap: 5 }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <span style={{ fontSize: 9.5, letterSpacing: "0.09em", color: "var(--veil-ink-muted)" }}>
                SIDE A · TOGETHER
              </span>
              <span
                style={{
                  width: 24,
                  height: 24,
                  borderRadius: 999,
                  background: "var(--veil-surface-muted)",
                  display: "grid",
                  placeItems: "center",
                  color: "var(--veil-ink)",
                }}
              >
                {playing ? <Pause size={11} /> : <Play size={11} />}
              </span>
            </div>
            <div
              style={{
                fontSize: 14,
                fontWeight: 600,
                whiteSpace: "nowrap",
                overflow: "hidden",
                textOverflow: "ellipsis",
              }}
            >
              陪你度过漫长岁月
            </div>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
              <span style={{ fontSize: 11, color: "var(--veil-ink-secondary)" }}>雨声白噪音 · 02:18</span>
              <div className={`wf-eq ${playing ? "playing" : ""}`} aria-hidden="true">
                <span />
                <span />
                <span />
                <span />
              </div>
            </div>
          </div>
        </div>
      );

    case "receipt": {
      const formattedBalance =
        summary.balanceYuan !== null
          ? `¥${summary.balanceYuan.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
          : "¥ —";
      return (
        <div className="widget-card-inner wf-receipt-shell">
          <div className="wf-receipt-paper">
            <div>
              <div style={{ display: "flex", justifyContent: "space-between", fontSize: 9, opacity: 0.65 }}>
                <span>VEIL LEDGER</span>
                <span>LIVE</span>
              </div>
              <hr className="wf-receipt-dash" />
              <div style={{ fontSize: 18, fontWeight: 700, letterSpacing: "-0.03em", margin: "2px 0" }}>
                {formattedBalance}
              </div>
            </div>

            <div style={{ display: "flex", flexDirection: "column", gap: 2.5, fontSize: 10 }}>
              <div style={{ display: "flex", justifyContent: "space-between" }}>
                <span>零花余额</span>
                <span>{summary.balanceYuan !== null ? "已同步" : "待连接"}</span>
              </div>
              <div style={{ display: "flex", justifyContent: "space-between", opacity: 0.65 }}>
                <span>轻点查看账本</span>
                <span>↗</span>
              </div>
              <hr className="wf-receipt-dash" />
              <div className="wf-barcode" aria-hidden="true" />
            </div>
          </div>
        </div>
      );
    }

    case "todo": {
      const doneCount = todos.filter((t) => t.done).length;
      return (
        <div
          className="widget-card-inner widget-surface"
          style={{ padding: "12px 13px", display: "flex", flexDirection: "column", justifyContent: "space-between" }}
        >
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
            <span style={{ fontSize: 11, fontWeight: 600, color: "var(--veil-ink)" }}>今日清单</span>
            <span style={{ fontSize: 10, color: "var(--veil-ink-muted)", display: "inline-flex", alignItems: "center", gap: 3 }}>
              {doneCount}/{todos.length}
              <Sparkles size={11} />
            </span>
          </div>
          <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
            {todos.map((item, idx) => (
              <button
                key={item.text}
                type="button"
                className="wf-todo-row"
                onPointerDown={(e) => e.stopPropagation()}
                onClick={(e) => {
                  e.stopPropagation();
                  setTodos((prev) =>
                    prev.map((t, i) => (i === idx ? { ...t, done: !t.done } : t)),
                  );
                }}
              >
                <span
                  style={{
                    width: 15,
                    height: 15,
                    borderRadius: 999,
                    background: item.done ? "var(--veil-ink)" : "transparent",
                    border: "1.2px solid var(--veil-ink-muted)",
                    color: "var(--veil-canvas-bg)",
                    display: "grid",
                    placeItems: "center",
                    flexShrink: 0,
                  }}
                >
                  {item.done && <Check size={9} strokeWidth={3} />}
                </span>
                <span
                  style={{
                    color: item.done ? "var(--veil-ink-muted)" : "var(--veil-ink)",
                    textDecoration: item.done ? "line-through" : "none",
                  }}
                >
                  {item.text}
                </span>
              </button>
            ))}
          </div>
        </div>
      );
    }

    case "vinyl":
      return (
        <div
          className="widget-card-inner widget-surface wf-vinyl"
          onClick={(e) => {
            e.stopPropagation();
            setPlaying((p) => !p);
          }}
        >
          <div className={`wf-vinyl-arm ${playing ? "playing" : ""}`} />
          <div className={`wf-vinyl-disc ${playing ? "playing" : ""}`}>
            <div className="wf-vinyl-hole" />
          </div>
          <div style={{ fontSize: 10.5, fontWeight: 600, color: "var(--veil-ink-secondary)" }}>
            {playing ? "正在旋转 · 轻触暂停" : "已暂停 · 轻触播放"}
          </div>
        </div>
      );

    case "quote": {
      const quotes = summary.lastMessageText
        ? [summary.lastMessageText, ...DEFAULT_QUOTES.slice(0, 2)]
        : DEFAULT_QUOTES;
      return (
        <div
          className="widget-card-inner wf-quote-dark"
          onClick={(e) => {
            e.stopPropagation();
            setQuoteIdx((n) => (n + 1) % quotes.length);
          }}
        >
          <div style={{ fontSize: 10, opacity: 0.6, letterSpacing: "0.08em" }}>
            夜话摘录 ›
          </div>
          <div
            className="font-editorial"
            style={{
              fontSize: 12.5,
              lineHeight: 1.55,
              overflow: "hidden",
              display: "-webkit-box",
              WebkitLineClamp: 4,
              WebkitBoxOrient: "vertical",
            }}
          >
            {quotes[quoteIdx]}
          </div>
          <div style={{ display: "flex", justifyContent: "space-between", fontSize: 9.5, opacity: 0.55 }}>
            <span>{summary.characterName}</span>
            <span>0{quoteIdx + 1}/03</span>
          </div>
        </div>
      );
    }
  }
}
