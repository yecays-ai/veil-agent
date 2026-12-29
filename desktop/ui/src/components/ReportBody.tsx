import { useState } from "react";
import { ChartNoAxesColumn, Table2 } from "lucide-react";

const cells = (line: string) => line.trim().replace(/^\||\|$/g, "").split("|").map(cell => cell.trim());
const separator = /^:?-{2,}:?$/;
const measure = /^(((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(%|％|条|次|件|个|天|字节|字|轮|秒|毫秒|ms|s|tokens?)?)(?:[，,]\s*(.+))?$/i;

function inline(text: string) {
  return text.split(/(\*\*[^*\n]+\*\*|\x60[^\x60\n]+\x60|<br\s*\/?>)/gi).map((part, i) => {
    if (i % 2 === 0) return part;
    if (part.startsWith("**")) return <strong key={i}>{part.slice(2, -2)}</strong>;
    if (part.startsWith("<")) return <br key={i}/>;
    return <code key={i}>{part.slice(1, -1)}</code>;
  });
}

function reading(value: string) {
  const match = value.match(measure);
  if (!match || (match[4] && !match[3])) return null;
  const number = Number(match[2].replaceAll(",", ""));
  if (!Number.isFinite(number)) return null;
  return { number, label: match[1], unit: match[3], note: match[4] };
}

function Statistics({ rows }: { rows: string[][] }) {
  const [head, , ...data] = rows;
  const [exact, setExact] = useState(false);
  const metrics = head.slice(1).map((name, i) => {
    const values = data.map(row => reading(row[i+1])).filter(v => v !== null);
    if (/编号|年份|日期|ID\b/i.test(name) || values.length !== data.length || values.some(v => v.unit !== values[0].unit)) return null;
    const unit = values[0].unit || name.match(/[%％]|(?:^|[（( /])(条|次|件|个|天|字节|字|轮|秒|毫秒|ms|s|tokens?)(?=[）)]|$)/i)?.[0].trim().replace(/^[（(/]/, "");
    return { name, unit, values };
  });
  const chart = metrics.every(m => m !== null) && (data.length > 1 || metrics.every(m => m.unit === metrics[0].unit));
  const grouped = metrics.length === 2 && metrics[0]?.unit === metrics[1]?.unit
    && !metrics.some(m => m?.values.some(v => v.note));
  return <figure className="my-4 min-w-0 text-[13px] tabular-nums">
    {chart && <figcaption className="flex justify-between gap-2 items-center mb-3">
      <span className="font-medium">{inline(head[0])}</span>
      <button type="button" onClick={() => setExact(!exact)} className="flex shrink-0 items-center gap-1.5 py-1.5 hover:underline">
        {exact ? <><ChartNoAxesColumn size={15}/>看图</> : <><Table2 size={15}/>看表</>}
      </button>
    </figcaption>}
    {chart && !exact ? <div className="exam-graphs">
      {(grouped ? [metrics] : metrics.map(m => [m])).map((series, i) => {
        const max = series.flatMap(m => m.values).reduce((a,v) => Math.max(a,v.number), /[%％]/.test(series[0].unit ?? "") ? 100 : 0) || 1;
        const color = (j: number) => j === series.length-1 ? "var(--exam-blue)" : "var(--exam-ochre)";
        return <div key={i} role="group" aria-label={series.map(m => m.name).join(" / ")} className="space-y-3">
          <div className="flex gap-4 font-semibold">{series.map((m,j) => <span key={j} className="inline-flex items-center gap-2">
            {grouped && <i className="h-2.5 w-2.5 rounded-sm" style={{background: color(j)}}/>}{inline(m.name)}
          </span>)}</div>
          {data.map(([name],r) => <div key={r}>
            <div className="mb-1">{inline(name)}</div>
            {series.map((m,j) => {
              const v = m.values[r];
              return <div key={j}>
                <div className="flex items-center gap-3">
                  <div aria-hidden className="flex-1 h-2.5 bg-[var(--veil-hairline)] rounded-r-sm">
                    <div className="h-full rounded-r-sm" style={{width: v.number / max * 100 + "%", background: !grouped && r === 0 ? "var(--exam-ochre)" : color(j)}}/>
                  </div>
                  <span className="min-w-20 text-right font-medium"><span className="sr-only">{m.name} </span>{v.label}</span>
                </div>
                {v.note && <p className="text-[var(--veil-ink-secondary)]">{inline(v.note)}</p>}
              </div>;
            })}
          </div>)}
        </div>;
      })}
    </div> : <div className="overflow-x-auto">
      <table className="exam-table w-full text-left leading-6">
        <thead className="bg-[var(--veil-surface-muted)]"><tr>{head.map((s,i) => <th key={i} scope="col">{inline(s)}</th>)}</tr></thead>
        <tbody>{data.map((row,r) => <tr key={r}>{row.map((s,i) =>
          <td key={i} data-label={head[i]}><span>{inline(s)}</span></td>)}</tr>)}</tbody>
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
    body.split(/\n{2,}/).forEach((paragraph,i) => {
      if (!paragraph) return;
      const key = start + "-" + i;
      if (/^>/.test(paragraph)) {
        blocks.push(<blockquote key={key} className="my-4 border-l-2 border-[var(--exam-blue)] pl-4 text-[15px] leading-7 whitespace-pre-wrap">
          {inline(paragraph.replace(/^> ?/gm, ""))}
        </blockquote>);
      } else blocks.push(<p key={key} className="my-2 whitespace-pre-wrap text-sm leading-7">{inline(paragraph)}</p>);
    });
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
