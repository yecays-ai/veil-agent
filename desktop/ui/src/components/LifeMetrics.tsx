import { useEffect, useRef, useState } from "react";
import { api } from "../liveChat";
import { HairlineSwitch, useAsyncTask, VEIL_ACCENT_STYLE, VEIL_INPUT, VEIL_INPUT_STYLE, VEIL_MUTED, VEIL_PANEL_STYLE } from "./uiPrimitives";

const labels = { sleep: "睡眠", steps: "步数", heart: "心率", usage: "使用情况" };
type Metric = keyof typeof labels;
const periods = { "7d": "近 7 天", "30d": "近 30 天", this_week: "本周", last_week: "上周", this_month: "本月", last_month: "上月", custom: "自选日期" };
const endpoint = "/api/mobile/activity";
type Info = {
  settings: { enabled: Metric[]; paused: boolean; apps: boolean; care: boolean; from?: Partial<Record<Metric,string>> };
  rule: { cancelled?: boolean; paused?: boolean; enabled: boolean; nights?: number; goal_minutes?: number; time?: string; streak?: number;
    pending?: {waiting?:boolean}; review?: string; notified?:boolean; last?: {at:string; revised?:boolean}; acknowledged?: string };
};
type Values = { mean_seconds?:number; mean?:number; seconds?:number; count?:number; min?:number; max?:number; latest?:number|string; recorded_seconds?:number };
type Summary = Values & { last_sample?:{bpm:number;day:string;measured_at?:string|null}; awakening_nights?:number; mean_awakenings?:number; mean_awake_seconds?:number; start:string; end:string; valid:number; days:number; missing:string[]; missing_count:number; mean_bedtime?:string; goal_nights?:number; below?:number };
type Day = Values & { unverified?:boolean; awakenings?:number; night_awake?:number; longest_awake?:number; day:string; choices?:{start:string;end:string;seconds:number}[]; available_sources?:string[]; sources:string[]; complete:boolean; incomplete?:string; observed_at?:string; measured_at?:string; start?:string; end?:string;
  segments?:[string,string,string][]; stages?:Record<string,number>; nap_seconds?:number; sleep_hr?:Values; veil_seconds?:number; chat_seconds?:number;
  apps?:{name:string; opens:number; seconds?:number}[] };
type Report = {sync:{attempted_at?:number;accepted_at?:number;last_complete?:string;error?:string}; current:Summary; previous:Summary; rows:Day[]; next_offset?:number};
const panel = "veil-card-strong rounded-[20px] p-4 space-y-3";
const button = "rounded-full px-3 py-2.5 text-[13px] font-medium veil-press disabled:opacity-50";
const field = { className: VEIL_INPUT + " min-w-0", style: VEIL_INPUT_STYLE };
const short = (stamp:string) => new Date(stamp).toLocaleString("zh-CN", {month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit"});
const units: Record<string,string> = {"In Bed":"在床",Core:"核心",Deep:"深睡",REM:"快速眼动",Asleep:"其他睡眠",Awake:"清醒"};
function duration(seconds?:number) {
  if (seconds == null) return "无记录";
  const mins = Math.round(seconds / 60);
  return (mins >= 60 ? Math.floor(mins / 60) + " 小时 " : "") + mins % 60 + " 分";
}
function value(key: Metric, v:Values) {
  if ("valid" in v && !v.valid) return "暂无完整记录";
  if (key === "sleep") return duration(v.mean_seconds ?? v.seconds);
  if (key === "usage") return duration(v.recorded_seconds);
  if (key === "steps") return (v.mean ?? v.count)?.toLocaleString() + " 步";
  return (v.min == null ? v.latest : v.min + "–" + v.max) + " 次/分";
}

export default function LifeMetrics({ revision }: { revision?: string }) {
  const [info, setInfo] = useState<Info>();
  const [result, setResult] = useState<Report>();
  const [metric, setMetric] = useState<Metric>("sleep");
  const [period, setPeriod] = useState("7d");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [offset, setOffset] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [segments,setSegments]=useState<{day:string;list?:Day["segments"]}>();
  const [notice, setNotice] = useState("");
  const {runLatest, run, busy, error} = useAsyncTask();
  const version = useRef(0);
  const custom = period === "custom";
  useEffect(() => { setResult(undefined); }, [metric,period,from,to,offset]);
  useEffect(() => { setSegments(undefined); }, [metric,period,from,to,offset,revision,refresh]);
  useEffect(() => {
    const load = () => {
      if (document.hidden) return;
      void runLatest(version, async () => {
        const data = await api<Info>(endpoint, {action:"metrics_info"});
        const report = custom && !(from && to) ? undefined : await api<Report>(endpoint, {
          action:"metrics_query", topic:metric, offset, limit:7,
          ...(custom ? {date_from:from, date_to:to} : {period}),
        });
        return {data,report};
      }, ({data,report}) => { setInfo(data); setResult(report); });
    };
    load();
    document.addEventListener("visibilitychange",load);
    return () => { ++version.current; document.removeEventListener("visibilitychange",load); };
  },[revision,refresh,metric,period,from,to,offset]);

  function change(action:string, fields:Record<string,unknown>, text="已保存") {
    if (busy) return;
    ++version.current;
    setNotice("");
    void run(async () => {
      await api(endpoint,{action,...fields});
      setNotice(text);
      setOffset(0);
      setRefresh(n=>n+1);
    });
  }
  const settings = info?.settings;
  const rule = info?.rule;
  const on = settings?.enabled.includes(metric);
  const current = result?.current;
  const sync = result?.sync;
  const toggle = (key:string, title:string, checked:boolean, fields:Record<string,unknown>) =>
    <HairlineSwitch key={key} ariaLabel={title} checked={checked} disabled={busy} onChange={()=>change("metrics_settings",fields)} />;
  function remove(day?:string) {
    if (window.confirm("删除"+(day || "全部")+labels[metric]+"记录？相关快照将清除，待办会按剩余数据复核，已有聊天和备份不变。自动补传不会恢复。"))
      change("metrics_delete",{metric,day},"已删除");
  }

  return <div className="space-y-4 pb-5 text-[13px] leading-relaxed">
    <div className="grid grid-cols-4 gap-1" role="group" aria-label="生活指标">
      {(Object.keys(labels) as Metric[]).map(k=><button type="button" key={k} aria-pressed={k===metric}
        className="rounded-full py-2.5 font-medium" style={k===metric ? VEIL_ACCENT_STYLE : VEIL_PANEL_STYLE}
        onClick={()=>{ setMetric(k); setOffset(0); setNotice(""); }}>{labels[k]}</button>)}
    </div>
    <div className="flex items-center gap-2">
      <select {...field} aria-label="统计区间" value={period} onChange={e=>{setOffset(0);setPeriod(e.target.value);}}>
        {Object.entries(periods).map(([k,label])=><option key={k} value={k}>{label}</option>)}
      </select>
      <button type="button" className={button+" shrink-0"} style={VEIL_PANEL_STYLE} disabled={busy} onClick={()=>setRefresh(n=>n+1)}>刷新统计</button>
    </div>
    {custom && <div className="grid grid-cols-2 gap-2">
      <label>开始日期<input {...field} type="date" value={from} onChange={e=>{setFrom(e.target.value);setOffset(0);}}/></label>
      <label>结束日期<input {...field} type="date" value={to} onChange={e=>{setTo(e.target.value);setOffset(0);}}/></label>
    </div>}
    {error && <p role="alert">{error}</p>}
    {notice && !error && <p role="status">{notice}</p>}
    {current && result && <section className={panel}>
      <p style={VEIL_MUTED}>{current.start} 至 {current.end} · {metric==="heart"?"心率范围":metric==="usage"?"已记录区间合计":"日均"+labels[metric]}</p>
      <p className="font-editorial text-[28px] leading-tight tabular-nums">{value(metric,current)}</p>
      <p>有效 {current.valid} / {current.days} {metric==="sleep"?"晚":"天"} · 缺测与未结算均不计入</p>
      {current.last_sample && <p>最近测量 {current.last_sample.measured_at ? short(current.last_sample.measured_at) : current.last_sample.day+"（具体时间未知）"} · {current.last_sample.bpm} 次/分</p>}
      {!!current.goal_nights && <p>有目标的 {current.goal_nights} 晚中，{current.below} 晚低于目标</p>}
      {metric==="sleep" && current.valid>0 && <p>{current.mean_awakenings==null?"暂无可核对的夜醒记录":
        "平均每晚清醒 "+current.mean_awakenings+" 次，平均每晚清醒时长 "+duration(current.mean_awake_seconds)+" · "+current.awakening_nights+" 晚有分期"}</p>}
      {current.mean_bedtime && <p>平均入睡 {current.mean_bedtime}</p>}
      <div className="border-t border-hairline pt-2" style={VEIL_MUTED}>对照 {result.previous.start} 至 {result.previous.end}
        {result.previous.mean_awakenings!=null && <div>平均每晚清醒 {result.previous.mean_awakenings} 次 · {result.previous.awakening_nights} 晚有分期</div>}
        <div>{value(metric,result.previous)} · 有效 {result.previous.valid}/{result.previous.days}</div>
      </div>
      {metric==="usage" && <p>仅统计已记录的完整区间</p>}
      {!!current.missing_count && <details><summary>缺失或未结算 {current.missing_count} 天</summary>
        <p className="break-words">{current.missing.join("、")}{current.missing_count>31?"…请缩小日期范围查看":""}</p>
      </details>}
    </section>}
    {settings && <section className={panel}>
      <div className="flex items-center justify-between gap-2">
        <span className="font-semibold">长期保存{labels[metric]}</span>
        {toggle(metric,"长期保存"+labels[metric],!!on,{enabled:on?settings.enabled.filter(k=>k!==metric):[...settings.enabled,metric]})}
      </div>
      <p>记录保存在电脑上，关闭后保留历史。查询结果会发给当前模型。</p>
      {metric==="usage" && <div className="flex items-center justify-between">保存各 App 明细{toggle("apps","保存各 App 明细",settings.apps,{apps:!settings.apps})}</div>}
      <div className="flex items-center justify-between">暂停手机采集{toggle("paused","暂停手机采集",settings.paused,{paused:!settings.paused})}</div>
      {sync && <div style={VEIL_MUTED}>
        {sync.attempted_at && sync.attempted_at!==sync.accepted_at && <p>上次尝试 {short(new Date(sync.attempted_at*1000).toISOString())}</p>}
        {sync.accepted_at && <p>上次同步 {short(new Date(sync.accepted_at*1000).toISOString())}</p>}
        {sync.last_complete && <p>最近完整日期 {sync.last_complete}</p>}
        {sync.error && <p role="alert">{sync.error}</p>}
      </div>}
      {!!settings.from?.[metric] && <p>从 {settings.from[metric]} 起接收。<button className="underline" disabled={busy} onClick={()=>change("metrics_restore",{metric})}>允许补录更早日期</button></p>}
    </section>}
    {metric==="sleep" && settings && rule && <section className={panel}>
      <div className="flex items-center justify-between gap-2">
        <h2 className="font-semibold">主动关心睡眠</h2>
        {toggle("care","主动关心睡眠",settings.care,{care:!settings.care})}
      </div>
      {!rule.enabled && <p>{settings.paused ? "采集已暂停" : !on ? "需先开启长期保存睡眠" : "主动关心已关闭"}</p>}
      <form key={[rule.goal_minutes,rule.nights,rule.time].join("-")} className="space-y-3" onSubmit={e=>{
        e.preventDefault();
        const f=new FormData(e.currentTarget);
        change("care",{op:rule.nights?"update":"create",goal_minutes:Number(f.get("goal")),nights:Number(f.get("nights")),time:f.get("time")},"睡眠约定已保存");
      }}>
        <div className="grid grid-cols-2 gap-2">
          <label>每晚目标（分钟）<input required type="number" {...field} min="1" max="1440" name="goal" defaultValue={rule.goal_minutes}/></label>
          <label>连续不足（晚）<input required type="number" {...field} min="1" max="31" name="nights" defaultValue={rule.nights}/></label>
        </div>
        <label className="block">最早提醒时间<input required type="time" {...field} name="time" defaultValue={rule.time||"09:00"}/></label>
        <button disabled={busy || !rule.enabled} style={VEIL_ACCENT_STYLE} className={button}>保存睡眠约定</button>
      </form>
      {rule.nights && <p>连续未达标 {rule.streak} 晚 · 满 {rule.nights} 晚提醒 · {!rule.enabled || rule.paused?"约定已暂停":rule.pending?"待提醒":rule.acknowledged?"本次已确认":"约定生效中"}</p>}
      {rule.last && <p>{short(rule.last.at)} · 已提醒{rule.last.revised && " · 提醒后的数据已有修订"}</p>}
      {rule.review && <p>{rule.notified
        ? rule.pending ? "新数据已到，待复查" : "已提醒，等待新睡眠数据后复查"
        : "约好在 "+short(rule.review)+" 复查"}</p>}
      {rule.cancelled && <p>已停止提醒</p>}
      {(rule.nights || rule.review) && <div className="flex flex-wrap gap-2">
        {([["completed","知道了"],[rule.paused?"active":"paused",rule.paused?"恢复约定":"暂停约定"],["cancelled","停止提醒"]]).map(([status,title])=>
          <button key={status} className={button} style={VEIL_PANEL_STYLE} disabled={busy}
            onClick={()=>change("care",{op:"followup",followup_status:status})}>{title}</button>)}
      </div>}
      <form className="flex items-end gap-2" onSubmit={e=>{
        e.preventDefault();
        change("care",{op:"followup",followup_status:"snoozed",snoozed_until:new Date(String(new FormData(e.currentTarget).get("at"))).toISOString()});
      }}>
        <label className="min-w-0">下次复查<input {...field} required name="at" type="datetime-local"/></label>
        <button disabled={busy || !rule.enabled} className={button+" shrink-0"} style={VEIL_PANEL_STYLE}>约时间</button>
      </form>
    </section>}
    {!!result?.rows.length && <section className={panel}>
      <h2 className="font-semibold">每天的记录</h2>
      {result.rows.map(r=><details key={r.day} className="border-t border-hairline py-2">
        <summary>{r.day}　{r.incomplete || value(metric,r)}{r.unverified ? " · 待核对，不计入统计" : !r.complete && " · 未结算"}</summary>
        <div className="space-y-2 pt-2 break-words">
          <p>{r.sources.join("、")}{r.observed_at && " · 采集于 "+short(r.observed_at)}</p>
          {r.measured_at && <p>最近测量 {short(r.measured_at)}，不代表全天平均。</p>}
          {r.choices?.map(c=><button type="button" key={c.start+c.end} className={button+" block text-left"} style={VEIL_PANEL_STYLE}
            disabled={busy} onClick={()=>change("metrics_main",{day:r.day,source:r.sources[0],observed_at:r.observed_at,start:c.start,end:c.end},"已确认主睡眠，统计已更新")}>
            {short(c.start)} – {short(c.end)} · {duration(c.seconds)}　设为主睡眠
          </button>)}
          {r.start && r.end && <p>{short(r.start)} 至 {short(r.end)} · 按醒来日</p>}
          {r.awakenings!=null && <p>睡着后清醒 {r.awakenings} 次 · 共 {duration(r.night_awake)}{!!r.awakenings && " · 最长 "+duration(r.longest_awake)}</p>}
          {r.stages && <p>{Object.entries(r.stages).map(([k,v])=>(units[k]||k)+" "+duration(v)).join(" · ")}</p>}
          {r.stages && <button type="button" disabled={busy} className="underline" onClick={()=>void run(async()=>{
            const data=await api<Report>(endpoint,{action:"metrics_query",topic:"sleep",date_from:r.day,date_to:r.day});
            setSegments({day:r.day,list:data.rows[0]?.segments});
          })}>查看阶段时间</button>}
          {segments?.day===r.day && (segments.list?.map(([a,b,k],i)=><p key={i}>{short(a)} – {short(b)} · {units[k] || k}</p>) ||
            <p>暂无分段明细。仅保留近七天的阶段时间，日汇总仍可查看。</p>)}
          {r.nap_seconds!=null && <p>小睡 {duration(r.nap_seconds)}</p>}
          {r.sleep_hr && <p>睡眠心率 {value("heart",r.sleep_hr)} · {r.sleep_hr.count} 次采样</p>}
          {metric==="usage" && <p>VEIL {duration(r.veil_seconds)} · 聊天 {duration(r.chat_seconds)}</p>}
          {r.apps?.map(a=><p key={a.name}>{a.name} · {a.opens} 次 · {duration(a.seconds)}</p>)}
          {r.available_sources?.map(source=><button className={button} key={source} disabled={busy}
            style={VEIL_PANEL_STYLE} onClick={()=>change("metrics_settings",{metric,source,day:r.day})}>从这天起采用 {source}</button>)}
          <button type="button" className="underline" disabled={busy} onClick={()=>remove(r.day)}>删除这一天</button>
        </div>
      </details>)}
      <div className="flex justify-between">
        <button className={button} disabled={!offset} onClick={()=>setOffset(offset-7)}>上一页</button>
        <button className={button} disabled={!result.next_offset} onClick={()=>setOffset(result.next_offset!)}>下一页</button>
      </div>
    </section>}
    <details className={panel}>
      <summary>补录与数据管理</summary>
      <form className="space-y-2" onSubmit={e=>{
        e.preventDefault();
        change("metrics_restore",{metric,day:new FormData(e.currentTarget).get("day")},"已允许补录这一天");
      }}>
        <label>恢复自动导入的日期<input {...field} required type="date" name="day"/></label>
        <button disabled={busy} className={button} style={VEIL_PANEL_STYLE}>允许重新导入这天</button>
      </form>
      <button className={button} style={{color:"var(--veil-danger)"}} disabled={busy} onClick={()=>remove()}>删除全部{labels[metric]}数据</button>
    </details>
  </div>;
}
