import {useEffect,useState} from "react";
import {localTime} from "../../lib/participant-config";
import type {WidgetInstance} from "../../lib/widget-types";
import {useDeviceClock} from "./use-device-clock";
export function HereThereWidget({widget}:{widget:WidgetInstance}) {
  const now=useDeviceClock();
  const [names,setNames]=useState<[string,string]>(["我","角色"]);
  useEffect(()=>{
    const ac=new AbortController();
    fetch("/api/events?after=9007199254740991&context=none",{headers:{"X-Token":new URLSearchParams(location.search).get("t") || ""},referrerPolicy:"no-referrer",redirect:"error",signal:ac.signal}).then(r=>r.ok?r.json():null).then(s=>{if(s)setNames([s.user_name || "我",s.character_name || s.name || "角色"]);}).catch(()=>{});
    return ()=>ac.abort();
  },[]);
  const zone=Intl.DateTimeFormat().resolvedOptions().timeZone;
  return <div className={`here-there-widget size-${widget.size}`}><div className="here-there-sides">{names.map((name,i)=><div key={i} className="here-there-side"><strong>{name}</strong><time dateTime={now?.toISOString()}>{now ? localTime(now,zone,widget.config.hour12,widget.config.showSeconds):"--:--"}</time></div>)}</div></div>;
}
