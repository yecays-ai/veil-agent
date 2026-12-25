import { VEIL_MUTED } from "./uiPrimitives";

type Block = {
  title?: string;
  role?: string;
  text?: string;
  source?: string;
  label?: string;
  chars?: number;
  original_chars?: number;
  bytes?: number;
  truncated?: boolean;
  instruction_id?: string;
};
type RequestStep = {
  complete?: boolean;
  redacted?: number;
  truncated_blocks?: number;
  tools_bytes?: number;
  tools_complete?: boolean;
  trim_note?: string;
  memory_ids?: string[];
  comparison?: { request_id?: string; removed?: string[]; tools_changed?: boolean };
  kind?: string;
  created_at?: string;
  model?: string;
  estimated_tokens?: number;
  sent?: boolean;
  cache_prefix?: number;
  blocks?: Block[];
  tools?: { name?: string; source?: string; description?: string; parameters?: unknown; instruction_id?: string }[];
};
export type RequestDetail = { request_id?: string; failure?: string; steps: RequestStep[] };

const PRE_CLASS = "whitespace-pre-wrap break-words text-[12px] leading-relaxed select-text";

export function RequestStepDetails({ bundle, current, onOpenInstruction }: { bundle: RequestDetail; current: RequestStep; onOpenInstruction?: (id: string) => void }) {
  const edit = (id?: string) => id && onOpenInstruction && (
    <button type="button" className="mt-2 text-xs underline cursor-pointer" onClick={() => onOpenInstruction(id)}>编辑指令</button>
  );
  const comparison = current.comparison;
  return (
    <>
      <div className="mt-2 space-y-1 text-xs" style={VEIL_MUTED}>
        {bundle.request_id && <p>请求 {bundle.request_id}</p>}
        <p>{current.sent === false ? "未发送：仅组装预检，不能当作模型已收到" : current.sent === true ? "已发起模型请求（不代表模型成功回复）" : "旧快照：发送状态未记录"}</p>
        {bundle.failure && <p role="alert" style={{ color: "var(--veil-danger)" }}>本轮模型失败记录：{bundle.failure}</p>}
        {current.trim_note && <p>{current.trim_note}</p>}
        {current.complete !== undefined && <p>记录范围：{current.complete ? "正文与工具定义都记录了" : "有内容被截断或省略"}{current.truncated_blocks ? `（${current.truncated_blocks} 段）` : ""}</p>}
        {current.redacted !== undefined && <p>{current.redacted ? `敏感串打码 ${current.redacted} 处（打码处不可还原）` : "没有发现需要打码的敏感串"}</p>}
        {current.tools_complete === false && <p>工具参数过大，已省略</p>}
        {!!current.memory_ids?.length && <p>自动想起的记忆：{current.memory_ids.length} 条（{current.memory_ids.slice(0, 6).join("、")}）</p>}
        {comparison?.request_id && <p>对比上一轮 {comparison.request_id}{!!comparison.removed?.length && ` · 上轮有、本轮未发送：${comparison.removed.join("、")}`}</p>}
      </div>
      {!!current.tools?.length && (
        <details className="mt-4">
          <summary className="cursor-pointer text-sm">工具定义 · {current.tools.length} 个{current.tools_bytes !== undefined && ` · ${current.tools_bytes} 字节`}{comparison?.tools_changed != null && (comparison.tools_changed ? " · 已变化" : " · 未变化")}</summary>
          {current.tools.map((t, i) => (
            <details key={i} className="mt-2 text-xs">
              <summary>{t.name}</summary>
              <pre className={PRE_CLASS}>{[t.source, t.description, JSON.stringify(t.parameters || {}, null, 2)].filter(Boolean).join("\n")}</pre>
              {edit(t.instruction_id)}
            </details>
          ))}
        </details>
      )}
      {(current.blocks || []).map((block, i) => (
        <details key={i} className="py-3" style={{ borderBottom: "1px solid var(--veil-hairline)" }}>
          <summary className="cursor-pointer text-sm">
            {block.title || block.label || block.role || "内容"}{" "}
            <span className="text-xs" style={VEIL_MUTED}>
              · {block.original_chars ?? block.chars ?? 0} 字符{block.truncated ? " · 已截断" : ""}
            </span>
          </summary>
          <p className="text-xs mt-2" style={VEIL_MUTED}>{block.source}</p>
          {edit(block.instruction_id)}
          <pre className={`${PRE_CLASS} mt-2`}>{block.text || "（空）"}</pre>
        </details>
      ))}
    </>
  );
}
