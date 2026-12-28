import { useEffect, useRef, useState } from "react";
import { ChevronLeft, Footprints, RefreshCw } from "lucide-react";
import LifeMetrics, { MetricsGuide } from "./LifeMetrics";
import { MobileActivityTimeline } from "./MobileActivityTimeline";
import { HairlineSwitch, useAsyncTask, VEIL_ACCENT_STYLE, VEIL_PANEL_STYLE } from "./uiPrimitives";
import { api, copyText } from "../liveChat";

type Row = { title: string; time: string; detail: string; kind: string };
type Activity = { wifi?: boolean; wifi_status?: string; key?: string; rows: Row[]; yesterday?: Row[]; damaged?: boolean };
const endpoint = "/api/mobile/activity";

type Props = { userName: string; onBack: () => void; revision?: string };

export default function PhoneActivity({ userName, onBack, revision }: Props) {
  const [state, setState] = useState<Activity>();
  const [metrics, setMetrics] = useState(false);
  const [index, setIndex] = useState<{day:string;topic:string}[]>();
  const [snapshot, setSnapshot] = useState<{title:string;detail:string}>();
  const [settings, setSettings] = useState(false);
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
      const body = action === "list" || action === "test" ? undefined : { action };
      const next = await api<Activity>(endpoint, body);
      ++version.current;
      setState(next);
      if (action === "pair") setSettings(true);
      if (action === "disable") setSettings(false);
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
  const panel = "veil-card-strong rounded-[20px] p-4 space-y-3";
  const action = "rounded-full px-4 py-2.5 text-[13px] font-medium veil-press disabled:opacity-50";
  return (
    <div className="flex-1 flex flex-col min-h-0 px-4 pt-1.5 pb-2">
      <header className="flex items-center gap-1 shrink-0 pb-2.5">
        <button type="button" aria-label="返回桌面" onClick={onBack}
          className="w-9 h-10 -ml-2 inline-flex items-center justify-center veil-press text-accent">
          <ChevronLeft size={22} />
        </button>
        <h1 className="font-editorial text-[22px] font-semibold truncate flex-1">{metrics?"生活统计":settings?"连接设置":<><span className="hidden min-[450px]:inline">{userName}’s </span>Footprints</>}</h1>
        {paired && !settings && <button type="button" className="px-3 h-9 text-[13px] font-medium veil-press" onClick={()=>setMetrics(!metrics)}>{metrics?"时间线":"统计"}</button>}
        {paired && <button type="button" onClick={() => {setSettings(!settings);setMetrics(false);}}
          className="px-3 h-9 text-[13px] font-medium rounded-full veil-card-strong">
          {settings ? "时间线" : "连接"}
        </button>}
        {!metrics && <button type="button" aria-label="刷新记录" disabled={busy} onClick={() => update()}
          className="veil-card-strong rounded-full w-9 h-9 inline-flex items-center justify-center">
          <RefreshCw size={15} className={busy ? "animate-spin" : ""} />
        </button>}
      </header>
      <div className="flex-1 min-h-0 overflow-y-auto veil-scroll space-y-4 pt-1 text-[13px] leading-relaxed"
        style={{ paddingBottom: "calc(env(safe-area-inset-bottom, 0px) + 28px)" }}>
        {error && <p role="alert" className="px-1">{error}</p>}
        {!error && note && <p role="status" className="px-1">{note}</p>}
        {!state && !error && !note && <p className="text-center pt-10">正在读取足迹…</p>}
        {paired && metrics && !settings && <LifeMetrics revision={revision}/>}
        {state && !settings && !metrics && <>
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
          {paired && <section className={panel}>
            <div className="flex items-center justify-between gap-3">
              <h2 className="font-semibold text-[16px]">Wi-Fi 锁屏感知</h2>
              <HairlineSwitch ariaLabel="Wi-Fi 锁屏感知" checked={!!state.wifi} disabled={busy}
                onChange={() => update(state.wifi ? "wifi_off" : "wifi_on")} />
            </div>
            <p role="status">{state.wifi ? state.wifi_status : "用已信任的电脑读取这部 iPhone 的锁定状态。无需锁屏快捷指令。"}</p>
            <p>断开时暂停，恢复后从当前状态开始。</p>
          </section>}
          <section className={panel}>
            <h2 className="font-semibold text-[16px]">连接快捷指令</h2>
            {state.damaged ? <p role="alert">记录损坏，请重新配对或停用并清空。</p> :
              <p>打开 App、充电等动态保留在这里。角色主动使用 check_phone 时可查看，不自动推送、不唤醒。</p>}
            {!paired && <button type="button" className={action} style={VEIL_ACCENT_STYLE}
              disabled={busy} onClick={() => update("pair")}>配对快捷指令</button>}
            {key && <>
              <div className="flex flex-wrap gap-2">
                <button type="button" className={action} style={VEIL_PANEL_STYLE} onClick={() => copy(url, "地址")}>复制上报地址</button>
                <button type="button" className={action} style={VEIL_ACCENT_STYLE} onClick={() => copy(key, "配对码")}>复制配对码</button>
              </div>
              <button type="button" className="underline underline-offset-4"
                disabled={busy} onClick={() => update("test")}>测试连接 · 上报当前页面</button>
            </>}
          </section>
          <section className={panel}>
            <MetricsGuide />
            <details>
              <summary className="cursor-pointer font-medium">如何连接快捷指令</summary>
              <ol className="list-decimal pl-5 space-y-2 pt-2">
                <li>打开苹果「快捷指令」，点 ＋，新建「打开小红书」。已在空白自动化编辑页可从下一步开始。</li>
                <li>搜索并添加「获取 URL 内容」。点蓝色 URL，粘贴从这里复制的上报地址。</li>
                <li>展开操作右侧的小箭头，把「方法」从 GET 改为 POST。</li>
                <li>展开「头部」，添加一行。左边填 X-Token，右边粘贴配对码。</li>
                <li>「请求体」选 JSON，添加新字段，类型选「文本」。左边填 event，右边填「打开 小红书」，保留空格，去掉引号。</li>
                <li>点播放，允许连接。回这里刷新，检查是否收到记录。</li>
                <li>在指令编辑页点「自动化」→「App」，选小红书、已打开，保持已启用。「通知」可关闭。若从底部「自动化」进入，选立即运行并关联这条指令。</li>
                <li>切到小红书后返回这里，刷新查看打开记录。多应用和离开上报见下方说明。</li>
              </ol>
            </details>
            <details>
              <summary className="cursor-pointer font-medium">活动写法与离线补传</summary>
              <div className="space-y-2 pt-2">
                <p>把“获取 URL 内容”做成一个接收文本的通用上报快捷指令，其他自动化用“运行快捷指令”传入文本。App 名称变量放在“打开 ”后面；自定义数据写“记录 天气 晴 18°C”，角色可按名称查询。</p>
                <p>复制一份，改成“已关闭”时触发，event 固定填“离开 前台”。不插入变量。漏报或乱序可能影响估算。</p>
                <p>若改用 Actions 采样，关闭 Wi-Fi 感知，将 Is Device Locked 的结果作为 locked 字段随事件上报。</p>
                <p>“开始充电”“停止充电”“电量 35”“低电量开启”“低电量关闭”。在打开 App 的下一行写“电量 ”加电量变量，可再依次加入是否正在充电、是否接入充电器两个变量（用空格分开）。</p>
                <p>“专注开启 睡眠”“专注关闭 睡眠”“连上WiFi 家”“断开WiFi 家”“蓝牙连接 耳机”“蓝牙断开 耳机”。按系统提供的触发条件选择。</p>
                <p>“到达 家”“离开地点 家”。要分享坐标，用“获取当前位置”的纬度和经度拼成“位置 31.23,121.47”。</p>
                <p>仅家庭网络可达。外出时用“追加到文本文件”逐行保存，如 2026-12-27T09:10:00+08:00|到达 家。回家后分批补传今天和昨天的记录，每批最多 128 行，确认收到再清空。</p>
              </div>
            </details>
          </section>
          {(paired || state.damaged) && <section className={panel}>
            <p>配对码可随时复制。重新配对会让所有旧指令失效。</p>
            <div className="flex gap-3 justify-between flex-wrap">
              {paired && <button type="button" disabled={busy} onClick={() => update("pair")}>重新配对</button>}
              {paired && <button type="button" disabled={busy}
                onClick={() => update("clear")}>清空记录</button>}
              <button type="button" disabled={busy} style={{color:"var(--veil-danger)"}} onClick={() => update("disable")}>停用并清空</button>
            </div>
          </section>}
        </>}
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
