import { useState } from "react";
import { ChartNoAxesColumn, Table2 } from "lucide-react";

const cells = (line: string) => line.trim().replace(/^\||\|$/g, "").split("|").map(cell => cell.trim());
const separator = /^:?-{2,}:?$/;
const measure = /^((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(%|条|次|件|个|天|字|轮|秒|毫秒|ms|s|tokens?)?$/i;

function Statistics({ rows }: { rows: string[][] }) {
  const [head, , ...data] = rows;
  const [exact, setExact] = useState(false);
  const values = data.flatMap(row => row.slice(1).map(v => v.match(measure)));
  const unit = values[0]?.[2];
  const numbers = values.map(m => Number(m?.[1].replaceAll(",", "")));
  const units = head.slice(1).map(h => h.match(/[%％]|(?:^|[（( /])(?:条|次|件|个|天|字|轮|秒|毫秒|ms|s|tokens?)(?=[）)]|$)/i)?.[0].replace(/^[（( /]/, ""));
  const comparable = new Set(units).size === 1 && head.length <= 3 && values.every(m => m && m[2] === unit)
    && numbers.every(Number.isFinite) && !head.slice(1).some(h => /编号|年份|日期|ID\b/i.test(h));
  const max = numbers.reduce((a,b) => Math.max(a,b), unit === "%" || units[0] === "%" ? 100 : 0) || 1;
  return <figure className="my-3 min-w-0 text-[13px] tabular-nums">
    {comparable && <div className="mb-4 flex items-center justify-between gap-2">
      <div className="flex flex-wrap gap-x-5 gap-y-1">
        {head.slice(1).map((label, i) => <span key={i} className="inline-flex items-center gap-2">
          <i className="h-2.5 w-2.5 rounded-sm" style={{background: i ? "var(--exam-blue)" : "var(--exam-ochre)"}}/>{label}
        </span>)}
      </div>
      <button type="button" onClick={() => setExact(!exact)} className="flex shrink-0 items-center gap-1.5 py-1.5 hover:underline">
        {exact ? <><ChartNoAxesColumn size={15}/>看图</> : <><Table2 size={15}/>看表</>}
      </button>
    </div>}
    {comparable && !exact ? <div role="group" aria-label={head[0]} className="space-y-4">
      {data.map(([label, ...series], r) => <div key={r} className="grid grid-cols-[minmax(4em,24%)_1fr] items-center gap-3">
        <span>{label}</span>
        <div className="grid grid-cols-[1fr_auto] items-center gap-x-3 gap-y-1">
          {series.map((value, i) => <div key={i} className="contents">
            <div aria-hidden className="h-2.5 bg-[var(--veil-hairline)] rounded-r-sm">
              <div className="h-full rounded-r-sm" style={{width: numbers[r * series.length + i] / max * 100 + "%", background: i ? "var(--exam-blue)" : "var(--exam-ochre)"}}/>
            </div>
            <span className="text-right leading-4"><span className="sr-only">{head[i+1]} </span>{value}</span>
          </div>)}
        </div>
      </div>)}
    </div> : <div className="overflow-x-auto">
      <table className="w-full text-left leading-5">
        <thead className="bg-[var(--veil-surface-muted)]"><tr>{head.map((s,i) => <th key={i} scope="col" className="px-3 py-2 font-medium whitespace-nowrap">{s}</th>)}</tr></thead>
        <tbody>{data.map((row,r) => <tr key={r} className="border-b border-hairline">{row.map((s,i) =>
          <td key={i} className={"px-3 py-2 " + (i === 0 || measure.test(s) ? "whitespace-nowrap" : "min-w-20")}>{s}</td>)}</tr>)}</tbody>
      </table>
    </div>}
  </figure>;
}

export function ReportBody({ text }: { text: string }) {
  const lines = text.trim().split(/\r?\n/);
  const blocks: React.ReactNode[] = [];
  let start = 0;
  function prose(end: number) {
    const body = lines.slice(start, end).join("\n").trim();
    if (body) blocks.push(<p key={start} className="whitespace-pre-wrap text-sm leading-7">{body}</p>);
  }
  for (let i = 0; i + 2 < lines.length; i++) {
    if (!lines[i].includes("|") || !lines[i+1].includes("|")) continue;
    const head = cells(lines[i]), rule = cells(lines[i+1]);
    if (head.length < 2 || rule.length !== head.length || !rule.every(v => separator.test(v))) continue;
    const rows = [head, rule];
    let end = i + 2;
    while (end < lines.length && lines[end].includes("|")) {
      const row = cells(lines[end]);
      if (row.length !== head.length) break;
      rows.push(row);
      end++;
    }
    if (rows.length < 3) continue;
    prose(i);
    blocks.push(<Statistics rows={rows} key={i}/>);
    start = end;
    i = end - 1;
  }
  prose(lines.length);
  return <>{blocks}</>;
}
