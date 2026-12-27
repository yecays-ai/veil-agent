import { useEffect, useState } from "react";
import { ChevronLeft, Footprints, RefreshCw } from "lucide-react";
import { MobileActivityTimeline } from "./MobileActivityTimeline";
import { HairlineSwitch, VEIL_ACCENT_STYLE, VEIL_PANEL_STYLE } from "./uiPrimitives";
import { api, copyText } from "../liveChat";

type Row = { title: string; time: string; detail: string; kind: string };
type Activity = { wifi?: boolean; wifi_status?: string; key?: string; rows: Row[]; yesterday?: Row[]; damaged?: boolean };
const endpoint = "/api/mobile/activity";

export default function PhoneActivity({userName, onBack, revision}: {userName: string; onBack: () => void; revision: number}) {
  const [state, setState] = useState<Activity>();
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const url = location.origin + "/api/mobile/report";

  async function update(action = "list") {
    const question = state?.damaged && action === "pair" ? "原记录损坏。清除损坏的记录并生成新配对码？"
      : action === "disable" ? "停用并清空手机活动？现有快捷指令会失效。"
      : action === "clear" ? "清空手机活动？已发送的聊天和模型请求不会改变。"
      : action === "pair" && state?.key ? "重新配对会让旧快捷指令失效，继续吗？" : "";
    if (busy || (question && !window.confirm(question))) return;
    setBusy(true);
    setNote("");
    try {
      setState(await api<Activity>(endpoint, action === "list" ? undefined : { action }));
      if (action === "pair") setSettings(true);
      if (action === "disable") setSettings(false);
    } catch (error) {
      setNote(error instanceof Error ? error.message : "连接失败");
    } finally {
      setBusy(false);
    }
  }

  async function testConnection(key: string) {
    setBusy(true);
    try {
      const response = await fetch(url, {
        method: "POST", credentials: "omit", redirect: "error",
        headers: { "Content-Type": "application/json", "X-Token": key },
        body: JSON.stringify({ event: "前台 VEIL" }),
      });
      if (!response.ok) throw Error((await response.json()).error || "上报失败，请检查配对");
      setState(await api<Activity>(endpoint));
      setNote("连接成功，已收到这台手机的前台记录");
    } catch (error) {
      setNote(error instanceof Error ? error.message : "连接失败");
    } finally {
      setBusy(false);
    }
  }

  async function copy(value: string, name: string) {
    try {
      await copyText(value);
      setNote(name + "已复制");
    } catch {
      setNote("复制失败，请检查剪贴板权限");
    }
  }

  const [settings, setSettings] = useState(false);
  useEffect(() => {
    let live = true;
    const read = () => {
      if (document.hidden) return;
      void api<Activity>(endpoint).then(data => { if (live) setState(data); })
        .catch(error => { if (live) setNote(error.message); });
    };
    if (!busy) read();
    const timer = !busy && settings && state?.wifi ? window.setInterval(read, 5000) : undefined;
    document.addEventListener("visibilitychange", read);
    return () => { live = false; window.clearInterval(timer); document.removeEventListener("visibilitychange", read); };
  }, [revision, busy, settings, state?.wifi]);

  const paired = !!state?.key;
  const groups = [state?.rows, state?.yesterday].flatMap((rows, day) => !rows?.length ? [] : [{
    dayKey: day ? "yesterday" : "today", label: day ? "昨天" : "今天", isToday: !day, folded: !!day,
    items: rows.map((row, index) => ({
      key: row.time + row.kind + index, tool: row.title, timeText: row.time,
      status: row.title === row.kind ? "设备" : row.kind, snippet: row.detail,
    })),
  }]);
  const today = state?.rows || [];
  const panel = "veil-card-strong rounded-[20px] p-4 space-y-3";
  const action = "rounded-full px-4 py-2.5 text-[13px] font-medium veil-press disabled:opacity-50";
  return (
    <div className="flex-1 flex flex-col min-h-0 px-4 pt-1.5 pb-2">
      <header className="flex items-center gap-1 shrink-0 pb-2.5">
        <button type="button" aria-label="返回桌面" onClick={onBack} className="w-9 h-10 -ml-2 inline-flex items-center justify-center veil-press" style={{ color: "var(--veil-accent)" }}>
          <ChevronLeft size={22} />
        </button>
        <h1 className="font-editorial text-[22px] font-semibold truncate flex-1">{userName}’s Footprints</h1>
        {paired && <button type="button" onClick={() => setSettings(!settings)} className="px-3 h-9 text-[13px] font-medium rounded-full veil-card-strong">
          {settings ? "时间线" : "连接"}
        </button>}
        <button type="button" aria-label="刷新记录" disabled={busy} onClick={() => update()} className="veil-card-strong rounded-full w-9 h-9 inline-flex items-center justify-center">
          <RefreshCw size={15} className={busy ? "animate-spin" : ""} />
        </button>
      </header>
      <div className="flex-1 min-h-0 overflow-y-auto veil-scroll space-y-4 pt-1 text-[13px] leading-relaxed" style={{paddingBottom:"calc(env(safe-area-inset-bottom, 0px) + 28px)"}}>
        {note && <p role="status" className="px-1">{note}</p>}
        {!state && !note && <p className="text-center pt-10">正在读取足迹…</p>}
        {state && !settings && <>
          <section className="veil-accent-hero relative overflow-hidden rounded-[24px] px-5 py-5">
            <div className="flex items-center gap-2 text-[12px] opacity-90">
              <Footprints size={16} />{new Date().toLocaleDateString("zh-CN", {month:"long", day:"numeric", weekday:"long"})}
            </div>
            <svg aria-hidden="true" className="absolute right-0 top-0 h-full w-[44%]" viewBox="0 0 150 120" fill="none">
              <path d="M154 8C96 4 135 60 76 52S8 95 44 125" stroke="currentColor" strokeWidth="1.4" strokeDasharray="2 6" strokeLinecap="round" opacity=".48" />
              <g transform="translate(77 49) rotate(53) translate(-17 -17)"><Footprints size={34} strokeWidth={1.4}/></g>
            </svg>
            <div className="mt-3 flex gap-2 items-baseline">
              <span className="font-editorial text-[38px] font-semibold leading-none tabular-nums">{today.length}</span>条足迹
            </div>
            <p className="mt-2 text-[12px] opacity-90">{today.length ? "最近更新于 " + today[0].time.split("–").at(-1) : paired ? "今天还没有新足迹" : "从第一次打开 App 开始"}</p>
          </section>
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
            <p>状态变化会进入互动通知，不额外唤醒。断开时暂停，恢复后从当前状态开始。</p>
          </section>}
          <section className={panel}>
            <h2 className="font-semibold text-[16px]">连接快捷指令</h2>
            {state.damaged ? <p role="alert">记录损坏，请重新配对或停用并清空。</p> :
              <p>打开 App、充电等动态会出现在交互通知中，每 10 分钟折成一组。角色正常醒来或聊天时可见，不额外唤醒。</p>}
            {!paired && <button type="button" className={action} style={VEIL_ACCENT_STYLE} disabled={busy} onClick={() => update("pair")}>配对快捷指令</button>}
            {state.key && <>
              <div className="flex flex-wrap gap-2">
                <button type="button" className={action} style={VEIL_PANEL_STYLE} onClick={() => copy(url, "地址")}>复制上报地址</button>
                <button type="button" className={action} style={VEIL_ACCENT_STYLE} onClick={() => copy(state.key!, "配对码")}>复制配对码</button>
              </div>
              <button type="button" className="underline underline-offset-4" disabled={busy} onClick={() => testConnection(state.key!)}>测试连接 · 上报当前页面</button>
            </>}
          </section>
          <section className={panel}>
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
              <li>切到小红书，再回来刷新，检查新时间。要记录离开时间，复制这条指令，把触发条件改成「已关闭」。切到其他 App 也会触发，不用清后台。</li>
            </ol>
          </details>
          <details>
            <summary className="cursor-pointer font-medium">活动写法与离线补传</summary>
            <div className="space-y-2 pt-2">
              <p>App 打开和关闭分别用“打开 小红书”“离开 小红书”。名称换成所选 App。切走也算离开，间隔不等于使用时长。</p>
              <p>多个 App 共用一条打开自动化时，先添加“获取当前 App”，将它的名称变量放在“打开 ”后面，再选择多个 App。用两个应用验证名称。离开指令的 event 固定填“离开 前台”，不插入变量。系统按前台切换顺序估算间隔，漏报或乱序可能有误。</p>
              <p>锁屏采样需要免费 App「Actions」。保留离开上报，在它后面依次添加「等待 12 秒」、Is Device Locked 和原上报操作的副本。仅将副本的 event 改为「锁屏 」加检测结果变量。</p>
              <p>打开指令中，在上报前加入 Is Device Locked。原 event 保持不变，JSON 增加 locked 字段，值选检测结果。时间是检测时间，短暂锁屏或后台中断可能漏报。</p>
              <p>“开始充电”“停止充电”“电量 35”“低电量开启”“低电量关闭”。可用获取电池电量的结果替换数字。</p>
              <p>“专注开启 睡眠”“专注关闭 睡眠”“连上WiFi 家”“断开WiFi 家”“蓝牙连接 耳机”“蓝牙断开 耳机”。按系统提供的触发条件选择。</p>
              <p>“到达 家”“离开地点 家”。要分享坐标，用“获取当前位置”的纬度和经度拼成“位置 31.23,121.47”。</p>
              <p>仅家庭网络可达。外出时可用“追加到文本文件”在本机逐行记录“ISO 8601 日期|活动”，例如 2026-12-27T09:10:00+08:00|到达 家。回家后分批传入今天和昨天的记录，每批最多 128 行。核对成功后再清空文件。</p>
            </div>
          </details>

          </section>
          {(paired || state.damaged) && <section className={panel}>
            <p>配对码可随时复制。重新配对会让所有旧指令失效。</p>
            <div className="flex gap-3 justify-between flex-wrap">
              {paired && <button type="button" disabled={busy} onClick={() => update("pair")}>重新配对</button>}
              {paired && <button type="button" disabled={busy || !(today.length || state.yesterday?.length)} onClick={() => update("clear")}>清空记录</button>}
              <button type="button" disabled={busy} style={{color:"var(--veil-danger)"}} onClick={() => update("disable")}>停用并清空</button>
            </div>
          </section>}
        </>}
      </div>
    </div>
  );
}
