import { useState } from "react";
import { api, copyText } from "../liveChat";

type Activity = { key?: string; rows: string[]; yesterday?: string[]; damaged?: boolean };
const endpoint = "/api/mobile/activity";

export function PhoneActivity() {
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

  return (
    <details onToggle={e => { if (e.currentTarget.open) void update(); else { setState(undefined); setNote(""); } }}>
      <summary className="cursor-pointer py-2 text-[14px] font-semibold">iPhone 活动感知 · 口袋脚印</summary>
      <div className="space-y-3 text-[13px] leading-relaxed">
        <p>只显示今天和昨天。聊天和自主思考时会带一行近况，角色可按天或按应用查详情。</p>
        <div className="flex flex-wrap gap-2">
          {state && <button type="button" className="preview-pill" disabled={busy} onClick={() => update("pair")}>{state.key ? "重新配对" : "配对快捷指令"}</button>}
          <button type="button" className="preview-pill" disabled={busy} onClick={() => update()}>{busy ? "读取中…" : "刷新记录"}</button>
        </div>
        {state?.damaged && <div role="alert">活动文件已损坏。可重新配对，或
          <button type="button" className="underline" disabled={busy} onClick={() => update("disable")}>停用并清空</button>。
        </div>}
        {state?.key && <>
          <div className="flex flex-wrap gap-2">
            <button type="button" className="preview-pill" onClick={() => copy(url, "地址")}>复制上报地址</button>
            <button type="button" className="preview-pill" onClick={() => copy(state.key!, "配对码")}>复制配对码</button>
          </div>
          <button type="button" className="preview-pill" disabled={busy} onClick={() => testConnection(state.key!)}>测试连接 · 上报当前页面</button>
          <p>多条指令共用同一个配对码，可随时复制。重新配对后需更新所有指令。</p>
        </>}
        <p role="status">{note}</p>
        {state?.key && <>
          <div>
            <strong>今天 · {state.rows.length} 条</strong>
            <ActivityRows rows={state.rows} />
            {!state.rows.length && <p>今天还没有记录。运行快捷指令后，点刷新记录。</p>}
          </div>
          {!!state.yesterday?.length && <details>
            <summary className="cursor-pointer font-medium">昨天 · {state.yesterday.length} 条</summary>
            <ActivityRows rows={state.yesterday} />
          </details>}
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
              <li>切到小红书，再回来刷新，检查新时间。需要离开记录时另建「已关闭」自动化，把内容改为「离开 小红书」。</li>
            </ol>
          </details>
          <details>
            <summary className="cursor-pointer font-medium">活动写法与离线补传</summary>
            <div className="space-y-2 pt-2">
              <p>App 打开和关闭分别用“打开 小红书”“离开 小红书”。名称换成所选 App。切走也算离开，间隔不等于使用时长。</p>
              <p>多个 App 共用一条打开自动化时，先添加“获取当前 App”，将它的名称变量放在“打开 ”后面，再选择多个 App。用两个应用验证名称。离开时前台可能已换成别的应用，请用原应用名。</p>
              <p>Actions 的 Is Device Locked 配合“如果”传“已锁定”或“未锁定”，只能在运行时采样。</p>
              <p>“开始充电”“停止充电”“电量 35”“低电量开启”“低电量关闭”。可用获取电池电量的结果替换数字。</p>
              <p>“专注开启 睡眠”“专注关闭 睡眠”“连上WiFi 家”“断开WiFi 家”“蓝牙连接 耳机”“蓝牙断开 耳机”。按系统提供的触发条件选择。</p>
              <p>“到达 家”“离开地点 家”。要分享坐标，用“获取当前位置”的纬度和经度拼成“位置 31.23,121.47”。</p>
              <p>仅家庭网络可达。外出时可用“追加到文本文件”在本机逐行记录“ISO 8601 日期|活动”，例如 2026-12-27T09:10:00+08:00|到达 家。回家后分批传入今天和昨天的记录，每批最多 128 行。核对成功后再清空文件。</p>
            </div>
          </details>
          <div className="flex justify-between">
            <button type="button" disabled={busy || !(state.rows.length || state.yesterday?.length)} onClick={() => update("clear")}>清空记录</button>
            <button type="button" disabled={busy} style={{color:"var(--veil-danger)"}} onClick={() => update("disable")}>停用并清空</button>
          </div>
        </>}
      </div>
    </details>
  );
}

function ActivityRows({ rows }: { rows: string[] }) {
  return (
    <div className="max-h-48 overflow-y-auto break-words text-[12px] tabular-nums">
      {rows.map((row, i) => <div className="py-1" key={i}>{row}</div>)}
    </div>
  );
}
