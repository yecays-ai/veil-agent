import { useState } from "react";
import { Archive, ArrowLeft, ChevronRight } from "lucide-react";
import { api } from "../liveChat";
import { errorText, fieldFull, MemoryButton, surface, useMemoryDraftGuard, useMemoryRead } from "./MemoryUi";

import { ReportBody } from "./ReportBody";

const reference = /\[\[([A-Za-z0-9_-]{1,100})\]\]/g;
const url = "/api/brain/health/archive";
type Issue = { archive_id: string; report: string; notes: string; revision: number };
type Mode = "list" | "create" | "read" | "notes";
const labels = { create: "收录报告", notes: "角色批注" };

export function HealthArchive({ open }: { open: (id: string) => void }) {
  const [issues, setIssues] = useState<string[]>([]);
  const [key, setKey] = useState("");
  const [item, setItem] = useState<Issue>();
  const [mode, setMode] = useState<Mode>("list");
  const [day, setDay] = useState(() => new Date().toLocaleDateString("sv-SE"));
  const [number, setNumber] = useState("");
  const [text, setText] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const list = useMemoryRead<{ issues: string[] }>(mode === "list" ? url : null, data => setIssues(data.issues), setError);
  const dirty = mode === "create" ? !!text : mode === "notes" && text !== item?.notes;
  const prompt = "放弃未保存的文字？";
  useMemoryDraftGuard(busy, dirty, prompt);

  function show(next: Mode, value = "") {
    setError("");
    setText(value);
    setMode(next);
  }
  async function request(action: "read" | "create" | "delete" | "notes", id = key) {
    setBusy(true);
    setError("");
    try {
      const result = await api<Issue>(url, { action, key: id,
        ...(action === "create" ? { report: text } : action === "read" ? {} :
          { archive_id: item?.archive_id, revision: item?.revision, text }) });
      setKey(id);
      setItem(action === "delete" ? undefined : result);
      show(action === "delete" ? "list" : "read");
    } catch (e) { setError(errorText(e)); }
    finally { setBusy(false); }
  }
  function section(value: string, index: number, kind: "report" | "attached" | "general" = "report") {
    const note = kind !== "report";
    const ids = [...new Set(Array.from(value.matchAll(reference), m => m[1]))];
    const heading = value.match(/^#{1,2} +(.+)(?:\r?\n|$)/);
    const body = (heading ? value.slice(heading[0].length) : value).replace(reference, "");
    const title = heading?.[1] ?? (note ? "角色批注" : "体检记录");
    return <article key={index} className={note ? "exam-note" : "exam-entry"}>
      <header className="flex items-start gap-3 mb-2">
        {!note && index >= 0 && <span className="font-mono text-xs tracking-widest mt-1 text-[var(--veil-accent)]">{String(index+1).padStart(2,"0")}</span>}
        <h3 className="flex-1 text-base font-semibold">{index < 0 ? "摘要" : kind === "attached" ? "角色批注" : title.replace(reference, "")}</h3>
      </header>
      <ReportBody text={body}/>
      {ids.map(id => <button key={id} className="mt-2 mr-4 text-xs underline underline-offset-4" onClick={() => open(id)}>查看 {id}</button>)}
    </article>;
  }
  const current = mode === "read" ? item : undefined;
  const parts = current?.report.split(/\n(?=##\s)/) ?? [];
  const intro = parts[0]?.match(/^# +(.+)(?:\r?\n|$)/);
  const sections = (intro ? parts.slice(1) : parts).map(value => ({ value, notes: [] as string[] }));
  const general: string[] = [];
  const byTitle = new Map<string, string[]>();
  const headingOf = (value: string) => value.match(/^## +(.+)/)?.[1].trim() ?? "";
  for (const part of sections) {
    const title = headingOf(part.value);
    if (title) byTitle.set(title, byTitle.has(title) ? general : part.notes);
  }
  for (const note of current?.notes.split(/\n(?=##\s)/) ?? []) {
    if (note.trim()) (byTitle.get(headingOf(note)) ?? general).push(note);
  }
  return <div key={mode} className="flex-1 min-h-0 overflow-y-auto">
    <fieldset disabled={busy} className="mx-auto max-w-4xl min-w-0 space-y-4 py-3 pb-12">
      {list.loading && <p className="text-sm opacity-70">正在读取档案…</p>}
      {mode === "list" ? <>
        <div className="flex items-center justify-between">
          <h2 className="text-lg font-semibold">体检档案</h2>
          <MemoryButton active disabled={list.loading} onClick={() => {
            setNumber(String(Math.max(-1, ...issues.map(id => Number(id.slice(11)))) + 1).padStart(3, "0"));
            show("create");
          }}>＋ 放入报告</MemoryButton>
        </div>
        {!list.loading && !issues.length && !error && <div style={surface} className="rounded-3xl px-5 py-14 text-center">
          <Archive className="mx-auto mb-4 opacity-60" size={32}/>
          <p className="font-medium">等待第一份体检报告</p>
          <p className="text-sm mt-2 opacity-70">收录后，按年月翻阅检查结果和角色批注。</p>
        </div>}
        {issues.map((id, i) => <div key={id}>
          {id.slice(0,7) !== issues[i-1]?.slice(0,7) && <h3 className="text-xs tracking-widest opacity-70 mb-2">{id.slice(0,4)} 年 {id.slice(5,7)} 月</h3>}
          <button style={surface} className="rounded-2xl flex items-center gap-4 p-4 w-full" onClick={() => request("read", id)}>
            <span className="font-mono">No.{id.slice(11)}</span><span className="text-sm">{id.slice(0,10)}</span><ChevronRight className="ml-auto" size={16}/>
          </button>
        </div>)}
      </> : <div className="flex items-center gap-3">
        <MemoryButton className="inline-flex items-center gap-1" onClick={() => {
          if (!dirty || window.confirm(prompt)) show(mode === "read" || mode === "create" ? "list" : "read");
        }}><ArrowLeft size={14}/> 返回</MemoryButton>
        <h2 className="font-medium">{mode === "read" ? "No." + key.slice(11) : labels[mode]}</h2>
      </div>}
      {error && <p role="alert" className="text-sm text-red-500">{error}</p>}
      {current && <div className="exam-paper">
          <header className="border-b border-current pb-5">
            <div className="flex flex-wrap justify-between items-center gap-2 text-xs mb-5">
              <span className="font-mono tracking-[.16em]">VEIL / {key.slice(0,10)}</span>
              <button onClick={() => show("notes", current.notes)}>录入批注</button>
            </div>
            <h2 className="text-2xl sm:text-3xl font-semibold mb-2">{intro?.[1] ?? "记忆体检报告"}</h2>
            {intro && parts[0].slice(intro[0].length).trim() && section(parts[0], -1)}
          </header>
          {sections.map(({value, notes}, i) => <div className={notes.length ? "exam-row annotated" : "exam-row"} key={i}>
            {section(value, i)}
            {notes.length > 0 && <aside>{notes.map((n,j) => section(n,j,"attached"))}</aside>}
          </div>)}
          {general.map((n,j) => section(n,j,"general"))}
          {!current.notes.trim() && <p className="mt-6 text-sm opacity-60">尚无批注</p>}
          <footer className="mt-8 flex justify-between text-xs text-[var(--veil-ink-secondary)]">
            <span>体检档案　/　No.{key.slice(11)}</span>
            <button onClick={() => { if (window.confirm("删除该期报告和批注？无法恢复。")) void request("delete"); }}>删除本期</button>
          </footer>
      </div>}
      {mode !== "list" && mode !== "read" && <>
        {mode === "create" && <div className="footprints flex gap-3 text-sm">
          <label className="min-w-0 flex-1">体检日期<input className={fieldFull} style={surface} type="date" value={day} onChange={e => setDay(e.target.value)}/></label>
          <label className="w-24 shrink-0">期号<input className={fieldFull} style={surface} inputMode="numeric" maxLength={6} value={number} onChange={e => setNumber(e.target.value.replace(/\D/g,""))}/></label>
        </div>}
        <p className="text-sm leading-6 opacity-75">{mode === "notes" ? "用与报告相同的 ## 小标题把批注贴在对应段落，也可以直接写总评。"
          : "导入 Markdown，用 # 写标题、## 分条、[[记忆编号]] 关联原文。表格首列写项目，其余列按指标填写数字，可切换图表。"}</p>
        <input type="file" accept=".md,.txt" className="w-full text-sm" onChange={async e => {
          const file = e.target.files?.[0];
          if (!file) return;
          e.target.value = "";
          setBusy(true);
          try { const raw = await file.text(); setText(old => [old,raw].filter(Boolean).join("\n\n")); }
          catch (e) { setError(errorText(e)); }
          finally { setBusy(false); }
        }}/>
        <textarea style={surface} className={fieldFull} rows={13} aria-label={labels[mode]} value={text} onChange={e => setText(e.target.value)}/>
        <MemoryButton active disabled={mode === "create" && (!day || !number || !text.trim())}
          onClick={() => request(mode, mode === "create" ? day + "-" + number.padStart(3,"0") : key)}>保存</MemoryButton>
      </>}
    </fieldset>
  </div>;
}
