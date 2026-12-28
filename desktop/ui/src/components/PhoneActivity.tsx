import { useEffect, useRef, useState } from "react";
import { ChevronLeft, Footprints, RefreshCw } from "lucide-react";
import LifeMetrics from "./LifeMetrics";
import { MobileActivityTimeline } from "./MobileActivityTimeline";
import { HairlineSwitch, useAsyncTask, VEIL_ACCENT_STYLE, VEIL_PANEL_STYLE } from "./uiPrimitives";
import { api, copyText } from "../liveChat";

type Row = { title: string; time: string; detail: string; kind: string };
type Activity = { pulse?: boolean; wifi?: boolean; wifi_status?: string; key?: string; rows: Row[]; yesterday?: Row[]; damaged?: boolean };
const endpoint = "/api/mobile/activity";

const views = { timeline: "时间线", stats: "统计", care: "关心", connect: "连接" } as const;
type View = keyof typeof views;
type Props = { userName: string; characterName: string; onBack: () => void; revision?: string };

export default function PhoneActivity({ userName, characterName, onBack, revision }: Props) {
  const [state, setState] = useState<Activity>();
  const [view, setView] = useState<View>("timeline");
  const [refresh, setRefresh] = useState(0);
  const settings = view === "connect";
  const [index, setIndex] = useState<{day:string;topic:string}[]>();
  const [snapshot, setSnapshot] = useState<{title:string;detail:string}>();
  const [note, setNote] = useState("");
  const { busy, error, run, runLatest } = useAsyncTask();
  const version = useRef(0);
  const url = location.origin + "/api/mobile/report";

  function update(action = "list") {
    const questions: Record<string, string> = {
      disable: "停用并清空足迹、长期统计与睡眠约定？旧快捷指令会失效。聊天、备份和已发送的模型请求不受影响。",
      clear: "清空足迹、长期统计与睡眠约定？聊天、备份和已发送的模型请求不受影响。",
      pair: state?.damaged ? "原记录损坏。清除损坏的记录并生成新配对码？"
        : state?.key ? "重新配对会让旧快捷指令失效，继续吗？" : "",
    };
    if (busy || (questions[action] && !window.confirm(questions[action]))) return;
    setNote("");
    setSnapshot(undefined);
    void run(async () => {
      ++version.current;
      if (action === "test") {
        if (!state?.key) throw Error("请先配对快捷指令");
        const response = await fetch(url, {
          method: "POST", credentials: "omit", redirect: "error", signal: AbortSignal.timeout(15000),
          headers: { "Content-Type": "application/json", "X-Token": state.key },
          body: JSON.stringify({ event: "前台 VEIL" }),
        });
        if (!response.ok) throw Error((await response.json()).error || "上报失败，请检查配对");
        setNote("连接成功，已收到这台手机的前台记录");
      }
      let body: Record<string, unknown> | undefined = action === "list" || action === "test" ? undefined : { action };
      if (action === "pulse_on") {
        const { name, target, revision } = await api<{ name: string; target: string; revision: string }>(
          endpoint, { action: "pulse_scan" }
        );
        if (!window.confirm(`确认「${name}」是你的手环，并允许${characterName}按需读取实时心率？`)) return;
        body = { action, target, revision };
      }
      const next = await api<Activity>(endpoint, body);
      ++version.current;
      setState(next);
      if (action === "pair") setView("connect");
      if (action === "disable") setView("timeline");
    });
  }

  function copy(value: string, name: string) {
    void run(async () => {
      await copyText(value);
      setNote(name + "已复制");
    });
  }

  useEffect(() => {
    const read = () => {
      if (document.hidden) return;
      void runLatest(version, () => api<Activity>(endpoint), setState);
    };
    read();
    document.addEventListener("visibilitychange", read);
    return () => {
      ++version.current;
      document.removeEventListener("visibilitychange", read);
    };
  }, [revision]);

  useEffect(() => {
    if (!settings || !state?.wifi || busy) return;
    let live = true;
    async function poll() {
      if (!live) return;
      if (!document.hidden) {
        const status = await api<string>(endpoint, { action: "wifi_status" }).catch(() => "无法连接到电脑");
        if (live) setState(old => old?.wifi ? { ...old, wifi_status: status } : old);
      }
      if (live) timer = window.setTimeout(poll, 5000);
    }
    let timer = window.setTimeout(poll, 5000);
    return () => {
      live = false;
      window.clearTimeout(timer);
    };
  }, [busy, settings, state?.wifi]);

  const key = state?.key;
  const paired = !!key;
  function openSnapshot(title:string, day:number|string) {
    void runLatest(version, () => api<{detail:string}>(endpoint, {action:"snapshot", topic:title, day:typeof day==="string"?day:day?"yesterday":"today"}),
      data=>setSnapshot({title,detail:data.detail}));
  }
  useEffect(()=>{ setSnapshot(undefined); setIndex(undefined); },[revision]);
  const groups = [state?.rows, state?.yesterday].flatMap((rows, day) => !rows?.length ? [] : [{
    dayKey: day ? "yesterday" : "today", label: day ? "昨天" : "今天", isToday: !day, folded: !!day,
    items: rows.map((row, index) => ({
      key: row.time + row.kind + index, tool: row.title, timeText: row.time,
      status: row.title === row.kind ? "设备" : row.kind, snippet: row.detail,
      onClick: row.kind==="快照" ? ()=>openSnapshot(row.title,day) : undefined,
    })),
  }]);
  const today = state?.rows || [];
  const latest = today[0]?.time.split("–").at(-1);
  const emptyText = paired ? "今天还没有新足迹" : "从第一次打开 App 开始";
  const panel = "veil-card-strong rounded-2xl p-4 space-y-3";
  const action = "rounded-xl px-4 min-h-11 text-[14px] font-medium veil-press disabled:opacity-50";
  function navigate(next: View) {
    setNote("");
    setSnapshot(undefined);
    setView(next);
  }
  return (
    <div className="footprints flex-1 flex flex-col w-full min-w-0 min-h-0 px-4 pt-1.5 pb-2">
      <header className="flex items-center justify-between shrink-0">
        <button type="button" aria-label="返回桌面" onClick={onBack}
          className="size-11 -ml-2 inline-flex items-center justify-center veil-press text-accent">
          <ChevronLeft size={22} />
        </button>
        <h1 className="text-[18px] font-semibold truncate">
          <span className="hidden min-[450px]:inline">{userName} 的</span>足迹
        </h1>
        <button type="button" aria-label="刷新记录" disabled={busy} onClick={() => { update(); setRefresh(n=>n+1); }}
          className="size-11 -mr-2 inline-flex items-center justify-center veil-press text-accent">
          <RefreshCw size={18} className={busy ? "animate-spin" : ""} />
        </button>
      </header>
      {paired && <nav aria-label="足迹" className="grid grid-cols-4 border-b border-hairline mb-3 shrink-0">
        {(Object.keys(views) as View[]).map(id => <button key={id} type="button"
          aria-current={view === id ? "page" : undefined} className="relative min-h-11 text-[15px] veil-press"
          onClick={()=>navigate(id)}>
          <span className={view === id ? "font-semibold" : "text-ink-secondary"}>{views[id]}</span>
          {view === id && <span className="absolute inset-x-1/4 bottom-0 h-[3px] rounded-full bg-accent"/>}
        </button>)}
      </nav>}
      <div key={view} className="flex-1 min-h-0 min-w-0 overflow-y-auto veil-scroll space-y-4 pt-1 text-[14px] leading-relaxed"
        style={{ paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 28px)" }}>
        {error && <p role="alert" className="px-1">{error}</p>}
        {!error && note && <p role="status" className="px-1">{note}</p>}
        {!state && !error && !note && <p className="text-center pt-10">正在读取足迹…</p>}
        {state && view === "timeline" && <>
          <section className="veil-accent-hero relative overflow-hidden rounded-[24px] px-5 py-5">
            <div className="flex items-center gap-2 text-[12px] opacity-90">
              <Footprints size={16} />{new Date().toLocaleDateString("zh-CN", {month:"long", day:"numeric", weekday:"long"})}
            </div>
            <svg aria-hidden="true" className="absolute right-0 top-0 h-full w-[44%]" viewBox="0 0 150 120" fill="none">
              <path d="M154 8C96 4 135 60 76 52S8 95 44 125" stroke="currentColor" strokeWidth="1.4"
                strokeDasharray="2 6" strokeLinecap="round" opacity=".48" />
              <g transform="translate(77 49) rotate(53) translate(-17 -17)"><Footprints size={34} strokeWidth={1.4}/></g>
            </svg>
            <div className="mt-3 flex gap-2 items-baseline">
              <span className="font-editorial text-[38px] font-semibold leading-none tabular-nums">{today.length}</span>条足迹
            </div>
            <p className="mt-2 text-[12px] opacity-90">{latest ? "最近更新于 " + latest : emptyText}</p>
          </section>
          {paired && <button type="button" className={action} style={VEIL_PANEL_STYLE} disabled={busy}
            onClick={()=>index ? setIndex(undefined) : void run(async()=>{
              setIndex((await api<{rows:{day:string;topic:string}[]}>(endpoint,{action:"snapshots"})).rows);
            })}>{index?"收起快照":"最近 7 天快照"}</button>}
          {paired && index && <section className={panel}>
            {!index.length && <p>最近七天没有快照</p>}
            {index.map(row=><button className="block w-full py-2 text-left" type="button" key={row.day+row.topic}
              onClick={()=>openSnapshot(row.topic,row.day)}>{row.day}　{row.topic}</button>)}
          </section>}
          {paired && <MobileActivityTimeline groups={groups} />}
        </>}
        {state && (settings || !paired) && <>
          <section className={panel}>
            <h2 className="font-semibold text-[16px]">快捷指令</h2>
            {state.damaged && <p role="alert">记录损坏，请重新配对或停用并清空。</p>}
            {!paired && <button type="button" className={action} style={VEIL_ACCENT_STYLE}
              disabled={busy} onClick={() => update("pair")}>配对快捷指令</button>}
            {key && <>
              <div className="grid grid-cols-2 gap-2">
                <button type="button" className={action} style={VEIL_PANEL_STYLE} onClick={() => copy(url, "地址")}>复制上报地址</button>
                <button type="button" className={action} style={VEIL_ACCENT_STYLE} onClick={() => copy(key, "配对码")}>复制配对码</button>
              </div>
              <button type="button" className="min-h-11 text-accent"
                disabled={busy} onClick={() => update("test")}>测试连接 · 上报当前页面</button>
            </>}
          </section>
          {paired && <section className={panel}>
            <div className="flex items-center justify-between gap-3">
              <h2 className="font-semibold text-[16px]">Wi-Fi 锁屏感知</h2>
              <HairlineSwitch ariaLabel="Wi-Fi 锁屏感知" checked={!!state.wifi} disabled={busy}
                onChange={() => update(state.wifi ? "wifi_off" : "wifi_on")} />
            </div>
            {state.wifi && <p role="status">{state.wifi_status}</p>}
          </section>}
          {paired && <section className={panel}>
            <div className="flex items-center justify-between gap-3">
              <h2 className="font-semibold text-[16px]">手环实时心率</h2>
              <HairlineSwitch ariaLabel="手环实时心率" checked={!!state.pulse} disabled={busy}
                onChange={()=>update(state.pulse ? "pulse_off" : "pulse_on")}/>
            </div>
            <p className="text-[13px] text-ink-secondary">{state.pulse
              ? "已绑定，查询时才连接，读完断开。关闭此项即可解除绑定。"
              : "开启华为手环的心率广播，靠近电脑后打开此项。"}</p>
            <p className="text-[13px] text-ink-secondary">读数会发给当前模型，不计入日统计。暂停手机采集时停用。</p>
          </section>}
        </>}
        {paired && view !== "timeline" && <LifeMetrics section={view} characterName={characterName}
          revision={String(revision) + "/" + refresh} onConnect={()=>navigate("connect")}/>}
        {((settings && paired) || state?.damaged) && <details className={panel}>
          <summary className="font-medium cursor-pointer">配对与清除记录</summary>
          <div className="grid divide-y divide-hairline">
            {paired && <button type="button" className="min-h-11 text-left" disabled={busy} onClick={() => update("pair")}>重新配对</button>}
            {paired && <button type="button" className="min-h-11 text-left" disabled={busy} onClick={() => update("clear")}>清空记录</button>}
            <button type="button" className="min-h-11 text-left" disabled={busy} style={{color:"var(--veil-danger)"}} onClick={() => update("disable")}>停用并清空</button>
          </div>
        </details>}
      </div>
      {snapshot && <div className="absolute inset-0 z-50 flex flex-col justify-end bg-black/25" role="dialog" aria-label={snapshot.title} aria-modal="true">
        <section className="max-h-[75%] overflow-y-auto rounded-t-3xl p-5 space-y-4" style={VEIL_PANEL_STYLE}>
          <h2 className="font-semibold">{snapshot.title}</h2>
          <div className="whitespace-pre-wrap break-words text-sm leading-relaxed">{snapshot.detail.replaceAll("；","\n")}</div>
          <button type="button" autoFocus className={action} style={VEIL_ACCENT_STYLE} onClick={()=>setSnapshot(undefined)}>关闭详情</button>
        </section>
      </div>}
    </div>
  );
}
