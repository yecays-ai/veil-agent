import { useState } from "react";
import { Archive, ArrowLeft } from "lucide-react";
import { type ArchivePage, api, fetchArchive } from "../liveChat";
import { errorText, fieldFull, MemoryButton, useMemoryDraftGuard, useMemoryRead } from "./MemoryUi";

import { useLatestRequest } from "./uiPrimitives";
import { ReportBody } from "./ReportBody";

const reference = /\[\[((?:chat:)?[\w-]{1,100})\]\]|\[(chat:[\w-]{1,100})\]/g;
const url = "/api/brain/health/archive";
type Issue = { archive_id: string; report: string; notes: string; revision: number; artwork?: string[]; resolved?: number[] };
type Catalog = { issues: string[]; covers: Record<string, { title: string; summary: string; annotated: boolean }> };
type Mode = "list" | "create" | "read" | "notes" | "artwork";
const labels = { create: "收录报告", notes: "角色批注", artwork: "管理作品" };

function ChatSource({ id }: { id: string }) {
  const [messages, setMessages] = useState<ArchivePage["items"]>([]);
  const [error, setError] = useState("");
  const { load, cancel } = useLatestRequest<ArchivePage>(({ items }) => {
    if (items.length) setMessages(items);
    else setError("这条聊天记录已不可用。");
  }, setError, errorText);
  return <details className="exam-chat" onToggle={e => {
    if (!e.currentTarget.open) return cancel();
    setMessages([]);
    void load(() => fetchArchive(new URLSearchParams({id})));
  }}>
    <summary>查看关联聊天 · {id}</summary>
    {error || !messages.length ? <p>{error || "正在读取…"}</p> : messages.map(m =>
      <p key={m.id} className={m.id === id ? "exam-target" : ""}>
        <small>{m.sender === "user" ? "我" : m.sender === "peter" ? "角色" : "系统"}　{m.timestamp}</small>
        {m.recalled ? "消息已撤回" : m.content || "〔附件〕"}
      </p>)}
  </details>;
}

function readImage(file: File) {
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

function Gallery({ images, remove }: { images: string[]; remove?: (i: number) => void }) {
  if (!images.length) return null;
  return <div className="exam-art">{images.map((src, i) =>
    <figure key={i}>
      <img src={src} alt={"作品 " + (i + 1)} loading="lazy"/>
      {remove && <button onClick={() => remove(i)}>移除作品 {i + 1}</button>}
    </figure>)}</div>;
}

function Report({ current, issue, open, resolve }: {
  current: Issue; issue: string; open: (id: string) => void; resolve?: (index: number) => void;
}) {
  function section(value: string, index: number, kind: "report" | "attached" | "general" = "report") {
    const note = kind !== "report";
    const ids = [...new Set(Array.from(value.matchAll(reference), m => m[1] ?? m[2]))];
    const heading = value.match(/^#{1,2} +(.+)(?:\r?\n|$)/);
    const body = (heading ? value.slice(heading[0].length) : value).replace(reference, "");
    const title = heading?.[1] ?? (note ? "角色批注" : "体检记录");
    return <article key={index} className={note ? "exam-note" : "exam-entry"}>
      <header className="flex items-start gap-3 mb-2">
        {!note && index >= 0 && <span className="font-mono text-xs tracking-widest mt-1 text-[var(--veil-accent)]">{String(index+1).padStart(2,"0")}</span>}
        <h3 className="flex-1 text-base font-semibold">{index < 0 ? "摘要" : kind === "attached" ? "角色批注" : title.replace(reference, "")}</h3>
        {!note && index >= 0 && <button className="exam-resolve" disabled={!resolve}
          title={current.resolved?.includes(index) && resolve ? "撤销已处理" : undefined}
          aria-pressed={!!current.resolved?.includes(index)} onClick={() => resolve?.(index)}>
          {current.resolved?.includes(index) ? "✓ 已处理" : resolve ? "标为已处理" : "未标记"}
        </button>}
      </header>
      <ReportBody text={body}/>
      {ids.map(id => id.startsWith("chat:") ? <ChatSource key={id} id={id.slice(5)}/> : <button key={id} className="mt-2 mr-4 text-xs underline underline-offset-4" onClick={() => open(id)}>查看 {id}</button>)}
    </article>;
  }
  const parts = current.report.split(/\n(?=## +)/);
  const intro = parts[0]?.match(/^# +(.+)(?:\r?\n|$)/);
  const sections = (intro ? parts.slice(1) : parts).map(value => ({ value, notes: [] as string[] }));
  const general: string[] = [];
  const byTitle = new Map<string, string[]>();
  const headingOf = (value: string) => value.match(/^## +(.+)/)?.[1].trim() ?? "";
  for (const part of sections) {
    const title = headingOf(part.value);
    if (title) byTitle.set(title, byTitle.has(title) ? general : part.notes);
  }
  for (const note of current.notes.split(/\n(?=## +)/)) {
    if (!note.trim()) continue;
    const title = headingOf(note);
    (title === "角色总评" ? general : byTitle.get(title) ?? general).push(note);
  }
  return <div className="exam-paper">
      <header className="border-b border-current pb-5">
        <div className="flex flex-wrap justify-between items-center gap-2 text-xs mb-5">
          <span className="font-mono tracking-[.16em]">VEIL / {issue.slice(0,10)}</span>
          <span>No.{issue.slice(11)}</span>
        </div>
        <h2 className="text-2xl sm:text-3xl font-semibold mb-2">{intro?.[1] ?? "记忆体检报告"}</h2>
        {intro && parts[0].slice(intro[0].length).trim() && section(parts[0], -1)}
      </header>
      {sections.map(({value, notes}, i) => <div className={notes.length ? "exam-row annotated" : "exam-row"} key={i}>
        {section(value, i)}
        {notes.length > 0 && <aside>{notes.map((n,j) => section(n,j,"attached"))}</aside>}
      </div>)}
      <Gallery images={current.artwork ?? []}/>
      {general.map((n,j) => section(n,j,"general"))}
      {!current.notes.trim() && <p className="mt-6 text-sm opacity-60">尚无批注</p>}
  </div>;
}

export function HealthArchive({ open }: { open: (id: string) => void }) {
  const [{ issues, covers }, setCatalog] = useState<Catalog>({ issues: [], covers: {} });
  const [other, setOther] = useState<{ id: string; item: Issue }>();
  const [images, setImages] = useState<string[]>([]);
  const [key, setKey] = useState("");
  const [item, setItem] = useState<Issue>();
  const [mode, setMode] = useState<Mode>("list");
  const [day, setDay] = useState(() => new Date().toLocaleDateString("sv-SE"));
  const [number, setNumber] = useState("");
  const [text, setText] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const list = useMemoryRead<Catalog>(mode === "list" ? url : null, setCatalog, setError);
  const alternatives = issues.filter(id => id !== key);
  const dirty = mode === "create" ? !!text || !!images.length : mode === "artwork"
    ? images !== item?.artwork && !!(images.length || item?.artwork?.length) : mode === "notes" && text !== item?.notes;
  const prompt = "放弃未保存的改动？";
  useMemoryDraftGuard(busy, dirty, prompt);

  function show(next: Mode, value = "") {
    setError("");
    setText(value);
    setImages(next === "artwork" ? item?.artwork ?? [] : []);
    setOther(undefined);
    setMode(next);
  }
  async function request(action: "read" | "create" | "delete" | "notes" | "resolve" | "artwork" | "compare", id = key, index?: number) {
    setBusy(true);
    setError("");
    try {
      const reading = action === "compare" || action === "read";
      const result = await api<Issue>(url, { action: reading ? "read" : action, key: id,
        ...(!reading && action !== "create" && { archive_id: item?.archive_id, revision: item?.revision }),
        ...(action === "create" && { report: text }), ...(action === "notes" && { text }),
        ...((action === "artwork" || action === "create") && { artwork: images }), index });
      if (action === "compare") return setOther({ id, item: result });
      setKey(id);
      setItem(action === "delete" ? undefined : result);
      show(action === "delete" ? "list" : "read");
    } catch (e) { setError(errorText(e)); }
    finally { setBusy(false); }
  }
  return <div key={mode} className="exam-vault flex-1 min-h-0 overflow-y-auto">
    <fieldset disabled={busy} className={"mx-auto min-w-0 space-y-4 py-3 pb-12 " + (other ? "max-w-7xl" : "max-w-4xl")}>
      {list.loading && <p className="text-sm opacity-70">正在读取档案…</p>}
      {mode === "list" ? <>
        <div className="flex items-center justify-between">
          <h2 className="text-lg font-semibold">体检档案</h2>
          <MemoryButton active disabled={list.loading} onClick={() => {
            setNumber(String(Math.max(-1, ...issues.map(id => Number(id.slice(11)))) + 1).padStart(3, "0"));
            show("create");
          }}>＋ 放入报告</MemoryButton>
        </div>
        {!list.loading && !issues.length && !error && <div className="rounded-3xl px-5 py-14 text-center veil-card-strong text-ink">
          <Archive className="mx-auto mb-4 opacity-60" size={32}/>
          <p className="font-medium">等待第一份体检报告</p>
        </div>}
        <div className="exam-shelf">
          {issues.map((id, i) => <div key={id} className="contents">
            {id.slice(0,7) !== issues[i-1]?.slice(0,7) && <h3 className="col-span-full text-xs tracking-widest opacity-70">{id.slice(0,4)} 年 {id.slice(5,7)} 月</h3>}
            <button className="exam-folder" onClick={() => request("read", id)}>
              <span className="exam-tab">No.{id.slice(11)}</span>
              <span className="exam-slip"><strong>{covers[id].title}</strong>
                <span>{covers[id].summary.replace(reference, "").replace(/\*\*|^> /g, "")}</span>
              </span>
              <span className="exam-flap">{id.slice(0,10)}<span>{covers[id].annotated ? "附批注" : "翻阅"}　↗</span></span>
            </button>
          </div>)}
        </div>
      </> : <div className="flex items-center gap-3">
        <MemoryButton className="inline-flex items-center gap-1" onClick={() => {
          if (other) return setOther(undefined);
          if (!dirty || window.confirm(prompt)) show(mode === "read" || mode === "create" ? "list" : "read");
        }}><ArrowLeft size={14}/> 返回</MemoryButton>
        <h2 className="font-medium">{mode === "read" ? "No." + key.slice(11) : labels[mode]}</h2>
      </div>}
      {error && <p role="alert" className="text-sm text-red-500">{error}</p>}
      {mode === "read" && item && <>
        <div className="flex flex-wrap items-center gap-3 text-sm">
          {!other && <>
            <MemoryButton onClick={() => show("notes", item.notes)}>录入批注</MemoryButton>
            <MemoryButton onClick={() => show("artwork")}>管理作品</MemoryButton>
          </>}
          {other && <span className="exam-swipe">左右滑动对照</span>}
          {alternatives.length > 0 && <select className="rounded-xl p-2 min-w-0 max-w-full veil-card-strong text-ink" aria-label="对照期号"
            value={other?.id ?? ""} onChange={e => e.target.value ? request("compare", e.target.value) : setOther(undefined)}>
            <option value="">{other ? "退出对照" : "选择另一期对照"}</option>
            {alternatives.map(id => <option key={id} value={id}>No.{id.slice(11)} · {id.slice(0,10)}</option>)}
          </select>}
        </div>
        <div className={other ? "exam-compare" : ""}>
          <Report current={item} issue={key} open={open} resolve={other ? undefined : i => request("resolve", key, i)}/>
          {other && <Report key={other.id} current={other.item} issue={other.id} open={open}/>}
        </div>
        {!other && <button className="text-xs opacity-70" onClick={() => {
          if (window.confirm("删除该期报告、作品和批注？无法恢复。")) void request("delete");
        }}>删除本期</button>}
      </>}
      {mode !== "list" && mode !== "read" && <>
        {mode === "create" && <div className="footprints flex gap-3 text-sm">
          <label className="min-w-0 flex-1">体检日期<input className={fieldFull + " veil-card-strong text-ink"} type="date" value={day} onChange={e => setDay(e.target.value)}/></label>
          <label className="w-24 shrink-0">期号<input className={fieldFull + " veil-card-strong text-ink"} inputMode="numeric" maxLength={6} value={number} onChange={e => setNumber(e.target.value.replace(/\D/g,""))}/></label>
        </div>}
        {mode !== "artwork" && <>
        <details className="text-sm leading-6 text-ink-secondary">
          <summary className="cursor-pointer">Markdown 格式</summary>
          <p>{mode === "notes" ? "用与报告相同的 ## 小标题对应段落，或直接写总评。"
            : "用 # 写标题、## 分条、[[记忆编号]] 关联原文、[chat:消息编号] 查看聊天。表格首列写项目，其余列填写数字，可切换图表。"}</p>
        </details>
        <input type="file" accept=".md,.txt" className="w-full text-sm" onChange={async e => {
          const file = e.target.files?.[0];
          if (!file) return;
          e.target.value = "";
          setBusy(true);
          try {
            const raw = await file.text();
            if (!raw.trim()) return;
            const content = mode === "notes" ? raw.trim() : raw;
            setText(old => {
              const general = mode === "notes" && /^## +/m.test(old) && !content.startsWith("## ");
              return [old, general ? "## 角色总评\n" + content : content].filter(Boolean).join("\n\n");
            });
          }
          catch (e) { setError(errorText(e)); }
          finally { setBusy(false); }
        }}/>
        <textarea className={fieldFull + " veil-card-strong text-ink"} rows={13} aria-label={labels[mode]} value={text} onChange={e => setText(e.target.value)}/>
        </>}
        {mode !== "notes" && <>
          <label className="block text-sm">附上作品 · SVG、PNG、JPEG、WebP、GIF
            <input className="block mt-2 w-full" type="file" multiple accept="image/svg+xml,image/png,image/jpeg,image/webp,image/gif" onChange={async e => {
              const files = Array.from(e.target.files ?? []);
              e.target.value = "";
              setBusy(true);
              try { setImages(images.concat(await Promise.all(files.map(readImage)))); }
              catch (e) { setError(errorText(e)); }
              finally { setBusy(false); }
            }}/>
          </label>
          <Gallery images={images} remove={i => setImages(images.filter((_, n) => n !== i))}/>
        </>}
        <MemoryButton active disabled={mode === "create" && (!day || !number || !text.trim())}
          onClick={() => request(mode, mode === "create" ? day + "-" + number.padStart(3,"0") : key)}>保存</MemoryButton>
      </>}
    </fieldset>
  </div>;
}
