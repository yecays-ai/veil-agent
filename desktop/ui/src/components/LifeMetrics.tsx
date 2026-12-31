import { Bell, CalendarClock, ChevronDown, MoonStar } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { api } from "../liveChat";
import { HairlineSwitch, useAsyncTask, VEIL_ACCENT_STYLE, VEIL_INPUT } from "./uiPrimitives";

const labels = { sleep: "睡眠", steps: "步数", heart: "心率", usage: "使用情况" };
type Metric = keyof typeof labels;
const periods = { "7d": "近 7 天", "30d": "近 30 天", this_week: "本周", last_week: "上周", this_month: "本月", last_month: "上月", custom: "自选日期" };
const endpoint = "/api/mobile/activity";
type Info = {
  settings: { enabled: Metric[]; paused: boolean; apps: boolean; care: boolean; from?: Partial<Record<Metric,string>> };
  rule?: { cancelled?: boolean; paused?: boolean; enabled: boolean; nights?: number; goal_minutes?: number; time?: string; streak?: number;
    due_items?: {reason:string; waiting?:boolean; version:string; day:string}[]; short_due?: string; review?: string; notified?:boolean; last?: {at:string;message_id:string; revised?:boolean; acknowledged?: string } };
};
type Values = { mean_seconds?:number; mean?:number; seconds?:number; count?:number; min?:number; max?:number; latest?:number|string; recorded_seconds?:number };
type Summary = Values & { last_sample?:{bpm:number;day:string;measured_at?:string|null}; awakening_nights?:number; mean_awakenings?:number; mean_awake_seconds?:number; start:string; end:string; valid:number; days:number; missing:string[]; missing_count:number; mean_bedtime?:string; goal_nights?:number; below?:number };
type Day = Values & { unverified?:boolean; awakenings?:number; night_awake?:number; longest_awake?:number; day:string; choices?:{start:string;end:string;seconds:number}[]; available_sources?:string[]; sources:string[]; complete:boolean; incomplete?:string; observed_at?:string; measured_at?:string; start?:string; end?:string;
  segments?:[string,string,string][]; stages?:Record<string,number>; nap_seconds?:number; sleep_hr?:Values; veil_seconds?:number|null; chat_seconds?:number|null;
  apps?:{name:string; opens:number; seconds?:number}[] };
type Report = Info & {sync:{attempted_at?:number;accepted_at?:number;last_complete?:string;error?:string}; current:Summary; previous:Summary; rows:Day[]; next_offset?:number};
const panel = "veil-card-strong rounded-2xl p-4 space-y-3";
const button = "rounded-xl min-h-11 px-3 py-2.5 text-[14px] font-medium veil-press disabled:opacity-50";
const field = { className: VEIL_INPUT + " block max-w-full min-w-0 min-h-11 mt-1.5" };
const switchRow = "flex items-center justify-between gap-3 min-h-12";
const range = (s:Summary) => s.start.slice(0,4)===s.end.slice(0,4) && s.end.startsWith(String(new Date().getFullYear()))
  ? s.start.slice(5).replace("-","/")+" – "+s.end.slice(5).replace("-","/")
  : s.start+" – "+s.end;
const short = (stamp:string) => new Date(stamp).toLocaleString("zh-CN", {month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit"});
const units: Record<string,string> = {"In Bed":"在床",Core:"核心",Deep:"深睡",REM:"快速眼动",Asleep:"其他睡眠",Awake:"清醒"};
function duration(seconds?:number|null) {
  if (seconds == null) return "无记录";
  const mins = Math.round(seconds / 60);
  if (mins < 60) return mins+" 分";
  return Math.floor(mins/60)+" 小时"+(mins%60 ? " "+mins%60+" 分" : "");
}
function value(key: Metric, v:Values) {
  if ("valid" in v && !v.valid) return "暂无完整记录";
  if (key === "sleep") return duration(v.mean_seconds ?? v.seconds);
  if (key === "usage") return duration(v.recorded_seconds);
  if (key === "steps") return (v.mean ?? v.count)?.toLocaleString() + " 步";
  return (v.min == null ? v.latest : v.min + "–" + v.max) + " 次/分";
}

type Change = (action:string, fields:Record<string,unknown>, text?:string)=>void;

function SleepCare({ rule, settings, change, busy, onConnect }: {
  rule: NonNullable<Info["rule"]>; settings: Info["settings"];
  change: Change; busy: boolean; onConnect: ()=>void;
}) {
  const blocked = settings.paused || !settings.enabled.includes("sleep");
  const status = rule.paused ? "已暂停" : rule.due_items?.length || rule.short_due ? "待提醒" : "";
  return <>
    <section className="veil-card-strong rounded-2xl px-4 py-5">
      <div className="flex items-center gap-3">
        <MoonStar size={25} strokeWidth={1.65} className="text-accent shrink-0"/>
        <h2 className="text-[17px] font-semibold flex-1">主动关心睡眠</h2>
        <HairlineSwitch ariaLabel="主动关心睡眠" checked={settings.care} disabled={busy}
          onChange={()=>change("metrics_settings",{care:!settings.care})}/>
      </div>
      {blocked ? <button className="text-accent mt-3 min-h-11" onClick={onConnect}>
        {settings.paused ? "去连接页恢复采集" : "去连接页开启长期保存睡眠"}
      </button> : !settings.care && <p className="text-ink-secondary mt-3">仍可在聊天中查询睡眠。</p>}
    </section>
    <section className="veil-card-strong rounded-2xl px-4 divide-y divide-hairline">
      <details key={[rule.goal_minutes,rule.nights,rule.time].join("-")}>
        <summary className="flex items-center min-h-16 gap-3 py-3">
          <Bell size={19} className="text-accent shrink-0"/>
          <span className="flex-1 min-w-0"><strong className="block text-[15px]">睡眠约定</strong>
            <span className="text-ink-secondary">{rule.nights
              ? "连续 "+rule.nights+" 晚不足 "+duration((rule.goal_minutes ?? 0)*60)+"，"+rule.time+" 后提醒"
              : "未设置"}</span>
          </span>
          <ChevronDown className="shrink-0 text-ink-secondary" size={18}/>
        </summary>
        <form className="space-y-4 py-4" onSubmit={e=>{
          e.preventDefault();
          const f=new FormData(e.currentTarget);
          change("care",{op:rule.nights?"update":"create",goal_minutes:Number(f.get("goal")),nights:Number(f.get("nights")),time:f.get("time")},"睡眠约定已保存");
        }}>
          <label>每晚目标（分钟）<input required type="number" inputMode="numeric" {...field} min="1" max="1440" name="goal" defaultValue={rule.goal_minutes}/></label>
          <label>连续不足（晚）<input required type="number" inputMode="numeric" {...field} min="1" max="31" name="nights" defaultValue={rule.nights}/></label>
          <label>最早提醒时间<input required type="time" {...field} name="time" defaultValue={rule.time || "09:00"}/></label>
          <button disabled={busy || !rule.enabled} className={button+" w-full" + " bg-accent text-accent-ink"}>保存睡眠约定</button>
        </form>
      </details>
      <details key={rule.review}>
        <summary className="flex items-center min-h-16 gap-3 py-3">
          <CalendarClock size={19} className="text-accent shrink-0"/>
          <span className="flex-1 min-w-0"><strong className="block text-[15px]">下次复查</strong>
            <span className="text-ink-secondary">{rule.review ? short(rule.review) : "未安排"}</span>
          </span>
          <ChevronDown size={18} className="shrink-0 text-ink-secondary"/>
        </summary>
        <form className="py-4 space-y-4" onSubmit={e=>{
          e.preventDefault();
          const when = new Date(String(new FormData(e.currentTarget).get("at")));
          const version = ((e.nativeEvent as SubmitEvent).submitter as HTMLButtonElement | null)?.value;
          change("care",{op:"followup",followup_status:version?"snoozed":"scheduled",version:version || undefined,
            snoozed_until:when.toISOString()},version?"本次提醒已延期":"复查时间已保存");
        }}>
          <label>复查日期和时间<input {...field} required name="at" type="datetime-local"/></label>
          <button disabled={busy || !rule.enabled} className={button+" w-full" + " bg-accent text-accent-ink"}>约时间</button>
          {rule.due_items?.map(item => <button key={item.version} value={item.version} disabled={busy}
            className={button+" w-full veil-card-strong"}>延期{item.reason==="review"?"本次复查":"本次睡眠不足提醒"}</button>)}
        </form>
      </details>
    </section>
    {!rule.enabled && !blocked && <p className="text-ink-secondary">开启主动关心后可保存约定。</p>}
    {rule.cancelled && <p>已停止提醒</p>}
    {rule.last && <p className="px-1">{short(rule.last.at)} 已提醒{rule.last.revised && "，之后数据有修订"}
      {rule.last.acknowledged ? "，已确认" : <button className={button + " veil-card-strong"} disabled={busy}
          onClick={()=>change("care",{op:"followup",followup_status:"completed",care_id:rule.last?.message_id},"已确认本次提醒")}>知道了</button>}
    </p>}
    {!!(rule.nights || rule.review) && <section className="space-y-2 px-1">
      <h3 className="font-semibold">{!rule.enabled ? "约定已暂停" : status || "已约好"}</h3>
      {!!rule.nights && !!rule.streak && <p>连续 {rule.streak} 晚未达标</p>}
      {rule.review && rule.notified && <p>{rule.due_items?.some(item=>item.reason==="review") ? "新数据已到，待复查" : "已提醒，等待新睡眠记录"}</p>}
      <div className="flex flex-wrap gap-2">
        {rule.due_items?.map(item => {
          const label = item.reason === "review" ? "本次复查" : "本次睡眠不足提醒";
          return <button key={item.version} className={button+" veil-card-strong"} disabled={busy}
            onClick={()=>{
              if (window.confirm("跳过"+item.day+" 的"+label+"？"+(item.waiting?"新数据到达后也不再复查。":"")))
                change("care",{op:"followup",followup_status:"dismiss",version:item.version},"已跳过"+label);
            }}>{item.waiting?"等待睡眠数据 · ":""}跳过{label}</button>;
        })}
        {([[rule.paused?"active":"paused",rule.paused?"恢复约定":"暂停约定"],["cancelled","停止提醒"]]).map(([state,title])=>
          <button key={state} className={button + " veil-card-strong"} disabled={busy}
            onClick={()=>change("care",{op:"followup",followup_status:state})}>{title}</button>)}
      </div>
    </section>}
  </>;
}

function Week({metric,report}:{metric:Metric;report:Report}) {
  const {current,rows}=report;
  if (current.days!==7 || !current.valid || metric==="heart") return null;
  const first=Date.parse(current.start);
  const values=Array.from({length:7},(_,i)=>{
    const day=new Date(first+i*86400000).toISOString().slice(0,10);
    const row=rows.find(r=>r.day===day && r.complete);
    return {day,row,n:row?.seconds ?? row?.count ?? row?.recorded_seconds ?? 0};
  });
  const max=Math.max(1, ...values.map(v=>v.n));
  return <div className="grid grid-cols-7 gap-1 pt-1" role="img" aria-label={values.map(({day,row})=>
    day+" "+(row ? value(metric,row) : "缺测")).join("，")}>
    {values.map(({day,row,n})=><div key={day} className="text-center text-[12px] text-ink-secondary">
      <div className="flex h-16 items-end justify-center border-b border-border pb-1">
        {row ? <div className="w-4 rounded-t-md bg-accent" style={{height:Math.max(2,n/max*100)+"%"}}/>
          : <span className="pb-1">–</span>}
      </div>
      <span className="block mt-1">{Number(day.slice(-2))}日</span>
    </div>)}
  </div>;
}

type Props = {
  revision?: string; section:"stats"|"care"|"connect"; onConnect:()=>void;
};

export default function LifeMetrics({ revision, section, onConnect }: Props) {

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
      const query = section!=="stats" || (custom && !(from && to)) ? {action:"metrics_info", settings_only:section!=="care"} : {
        action:"metrics_query", topic:metric, offset, limit:7,
        ...(custom ? {date_from:from, date_to:to} : {period}),
      };
      void runLatest(version, () => api<Report | Info>(endpoint,query), data => {
        setInfo(data);
        setResult("current" in data ? data : undefined);
      });
    };
    load();
    document.addEventListener("visibilitychange",load);
    return () => { ++version.current; document.removeEventListener("visibilitychange",load); };
  },[revision,refresh,metric,period,from,to,offset,section]);

  function change(action:string, fields:Record<string,unknown>, text="已保存") {
    if (busy) return;
    ++version.current;
    setNotice("");
    void run(async () => {
      const response = await api<Info | Info["rule"]>(endpoint,{action,...fields});
      setNotice(text);
      if (section==="stats") {
        setOffset(0);
        setRefresh(n=>n+1);
      } else if (response && "settings" in response) setInfo(response);
      else setInfo(old=>old && {...old,rule:response});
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
    const impact = day ? "待办会按剩余记录复核。" : "长期保存会关闭。"+(metric==="sleep" ? "主动关心也会关闭，睡眠目标、约定和复查都会删除。" : "");
    if (window.confirm("删除"+(day || "全部")+labels[metric]+"记录？"+impact+"相关快照将清除，已有聊天和备份不变。自动补传不会恢复。"))
      change("metrics_delete",{metric,day},"已删除");
  }

  const feedback = error ? <p role="alert">{error}</p> : notice && <p role="status">{notice}</p>;
  if (!info) return feedback || <p className="px-2">正在读取…</p>;
  if (section==="connect") return <section className="veil-card-strong rounded-2xl px-4 py-3">
    <h2 className="font-semibold text-[16px]">长期保存</h2>
    <div className="divide-y divide-hairline">
      {(Object.keys(labels) as Metric[]).map(k=>{
        const enabled = info.settings.enabled;
        const checked = enabled.includes(k);
        return <div key={k} className={switchRow}>
          {labels[k]}{toggle(k,"长期保存"+labels[k],checked,{enabled:checked?enabled.filter(m=>m!==k):[...enabled,k]})}
        </div>;
      })}
      {settings?.enabled.includes("usage") && <div className={switchRow}>保存各 App 明细{toggle("apps","保存各 App 明细",settings.apps,{apps:!settings.apps})}</div>}
      {settings && <div className={switchRow}>暂停手机采集{toggle("paused","暂停手机采集",settings.paused,{paused:!settings.paused})}</div>}
    </div>
    <p className="text-[13px] text-ink-secondary">本机保存，关闭保留历史；查询发给当前模型。</p>
    {feedback}
  </section>;
  if (section==="care") return <>
    {feedback}
    {rule && <SleepCare rule={rule} settings={info.settings} busy={busy} change={change} onConnect={onConnect}/>}
  </>;
  return <div className="space-y-4 pb-5">
    <div className="grid grid-cols-4 gap-1 p-1 rounded-2xl bg-surface" role="group" aria-label="生活指标">
      {(Object.keys(labels) as Metric[]).map(k=><button type="button" key={k} aria-pressed={k===metric}
        className="rounded-xl min-h-11 font-medium text-[14px] veil-press" style={k===metric ? VEIL_ACCENT_STYLE : undefined}
        onClick={()=>{ setMetric(k); setOffset(0); setNotice(""); }}>{labels[k]}</button>)}
    </div>
    {feedback}
    <section className={panel}>
      <div className="flex items-center justify-between gap-2">
        <h2 className="font-semibold text-[16px]">{metric==="heart"?"心率范围":metric==="usage"?"已记录时长":"日均"+labels[metric]}</h2>
        <div className="relative">
          <select aria-label="统计区间" className="appearance-none bg-transparent text-accent pr-6 min-h-11 pl-2" value={period}
            onChange={e=>{setPeriod(e.target.value);setOffset(0);setNotice("");}}>
            {Object.entries(periods).map(([k,label])=><option key={k} value={k}>{label}</option>)}
          </select>
          <ChevronDown aria-hidden size={16} className="pointer-events-none absolute right-1 top-1/2 -translate-y-1/2 text-accent"/>
        </div>
      </div>
      {custom && <div className="space-y-3">
        <label>开始日期<input {...field} type="date" value={from} onChange={e=>{setFrom(e.target.value);setOffset(0);}}/></label>
        <label>结束日期<input {...field} type="date" value={to} onChange={e=>{setTo(e.target.value);setOffset(0);}}/></label>
      </div>}
      {current && result && <>
        <p className="text-[28px] leading-tight font-semibold tabular-nums">{value(metric,current)}</p>
        <p className="text-[13px] text-ink-secondary">{range(current)} · {current.valid} / {current.days} {metric==="sleep"?"晚":"天"}已结算</p>
        <Week metric={metric} report={result}/>
        {current.last_sample && <p>最近测量 {current.last_sample.measured_at ? short(current.last_sample.measured_at) : current.last_sample.day+"（具体时间未知）"} · {current.last_sample.bpm} 次/分</p>}
        {!!current.goal_nights && <p>{current.goal_nights} 晚有目标，{current.below} 晚未达标</p>}
        {metric==="sleep" && current.valid>0 && <div className="space-y-1">
          {current.mean_bedtime && <p>平均入睡 {current.mean_bedtime}</p>}
          <p>{current.mean_awakenings==null ? "暂无可核对的夜醒记录":
            "平均每晚清醒 "+current.mean_awakenings+" 次，共 "+duration(current.mean_awake_seconds)+"（"+current.awakening_nights+" 晚有分期）"}</p>
        </div>}
        {metric==="usage" && <p>已结束的使用时段 · 次日结算</p>}
        <div className="border-t border-hairline pt-3 text-ink-secondary text-[13px]">
          {result.previous.valid ? <>
            <p>上期 {range(result.previous)} · {result.previous.valid}/{result.previous.days}</p>
            <p>{value(metric,result.previous)}{result.previous.mean_awakenings!=null &&
              " · 每晚清醒 "+result.previous.mean_awakenings+" 次（"+result.previous.awakening_nights+" 晚有分期）"}</p>
          </> : "上期暂无记录"}
        </div>
        {!!current.missing_count && <details><summary>缺失或未结算 {current.missing_count} 天</summary>
          <p>{current.missing.join("、")}{current.missing_count>31?"…请缩小日期范围查看":""}</p>
        </details>}
      </>}
      {!on && <button className="text-accent min-h-11" onClick={onConnect}>去连接页开启长期保存{labels[metric]}</button>}
    </section>
    {sync?.error && <p role="alert">{sync.error}</p>}
    {!!result?.rows?.length && <section className={panel}>
      <h2 className="font-semibold">每天的记录</h2>
      {result.rows.map(r=><details key={r.day} className="border-t border-hairline">
        <summary className="flex items-center min-h-12 gap-2 py-2">
          <span className="shrink-0 text-ink-secondary">{r.day.slice(5).replace("-","/")}</span>
          <span className="flex-1 text-right">{r.incomplete || value(metric,r)}{r.unverified ? " · 待核对，不计入统计" : !r.complete && " · 未结算"}</span>
          <ChevronDown size={15} className="shrink-0 text-ink-secondary"/>
        </summary>
        <div className="space-y-2 pt-2 break-words">
          <p>{r.day} · {r.sources.join("、")}{r.observed_at && " · 采集于 "+short(r.observed_at)}</p>
          {r.measured_at && <p>最近测量 {short(r.measured_at)}（非全天平均）</p>}
          {r.choices?.map(c=><button type="button" key={c.start+c.end} className={button+" block text-left" + " veil-card-strong"}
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
            <p>阶段明细仅保留近 7 天，日汇总仍可查看。</p>)}
          {r.nap_seconds!=null && <p>小睡 {duration(r.nap_seconds)}</p>}
          {r.sleep_hr && <p>睡眠心率 {value("heart",r.sleep_hr)} · {r.sleep_hr.count} 次采样</p>}
          {metric==="usage" && <p>{r.veil_seconds==null ? "缺少 VEIL 前台记录" : "VEIL "+duration(r.veil_seconds)+" · 聊天 "+duration(r.chat_seconds)}</p>}
          {r.apps?.map(a=><p key={a.name}>{a.name} · {a.opens} 次 · {duration(a.seconds)}</p>)}
          {r.available_sources?.map(source=><button className={button + " veil-card-strong"} key={source} disabled={busy} onClick={()=>change("metrics_settings",{metric,source,day:r.day})}>从这天起采用 {source}</button>)}
          <button type="button" className="underline" disabled={busy} onClick={()=>remove(r.day)}>删除这一天</button>
        </div>
      </details>)}
      {(!!offset || !!result.next_offset) && <div className="flex justify-between">
        <button className={button} disabled={!offset} onClick={()=>setOffset(offset-7)}>上一页</button>
        <button className={button} disabled={!result.next_offset} onClick={()=>setOffset(result.next_offset!)}>下一页</button>
      </div>}
    </section>}
    <details className={panel}>
      <summary>同步与数据管理</summary>
      {sync?.attempted_at && sync.attempted_at!==sync.accepted_at && <p>上次尝试 {short(new Date(sync.attempted_at*1000).toISOString())}</p>}
      {sync?.accepted_at && <p>上次同步 {short(new Date(sync.accepted_at*1000).toISOString())}</p>}
      {sync?.last_complete && <p>最近完整日期 {sync.last_complete}</p>}
      {!!settings?.from?.[metric] && <p>从 {settings.from[metric]} 起接收。<button className="underline" disabled={busy} onClick={()=>change("metrics_restore",{metric})}>允许补录更早日期</button></p>}
      <form className="space-y-2" onSubmit={e=>{
        e.preventDefault();
        change("metrics_restore",{metric,day:new FormData(e.currentTarget).get("day")},"已允许补录这一天");
      }}>
        <label>恢复自动导入的日期<input {...field} required type="date" name="day"/></label>
        <button disabled={busy} className={button + " veil-card-strong"}>允许重新导入这天</button>
      </form>
      <button className={button + " text-danger"} disabled={busy} onClick={()=>remove()}>删除全部{labels[metric]}数据</button>
    </details>
  </div>;
}
