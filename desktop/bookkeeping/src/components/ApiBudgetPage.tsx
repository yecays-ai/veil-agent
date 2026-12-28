import { useMemberNames } from '../ledger/memberNames';
import { useState, type FormEvent } from 'react';
import {ChevronDown, Minus, Plus, SlidersHorizontal} from 'lucide-react';
import { WarmCategoryIcon } from './HandDrawnIcons';
import {BottomSheet, SheetClose, sheetPanelClass} from './BottomSheet';
import { request } from '../ledger/backend';

type Money = string | number;
type Cap = { spent_cny: Money; limit_cny: Money; base_limit_cny?: Money; remaining_cny: Money };
type Category = { id: string; spent_cny: Money; pending_cny: Money; limit_cny?: Money | null };
type Usage = {
  date: string;
  category: string;
  model: string;
  cache_route?: string;
  spent_cny: Money;
  calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  cache_reported_input_tokens: number;
  cache_unknown_calls?: number;
  estimated_calls?: number;
  estimated_tokens?: number;
  pending_calls?: number;
  pending_cny?: Money;
};
export type BudgetSummary = {
  schema_version: number;
  day: string;
  daily: Cap;
  monthly: Cap;
  pending_cny: Money;
  ledger_unverified: boolean;
  categories: Category[];
  breakdown?: Usage[];
  stale?: boolean;
  cognitive_consolidation?: {
    enabled: boolean;
    daily_cap_cny: Money;
    interval_hours: number;
    max_runs_per_day: number;
    settings_revision?: number;
    spent_cny: Money | null;
    pending_cny: Money | null;
    remaining_cny: Money | null;
    budget_unavailable?: boolean;
    status_text?: string;
    runs_today?: number;
    cognition_written?: number;
    cognition_revised?: number;
  };
  autonomy_limits?: {
    daily_max_runs: number;
    remaining_runs: number;
    next_run_budget_cny: Money;
    wake_active: boolean;
    max_tool_steps: number;
    glance_max_steps: number;
  };
  experience_memory?: { daily_budget_cny: Money };
};
type Draft = Record<string, string | boolean>;
const categoryNames: Record<string, string> = {
  chat: '日常聊天',
  image_gen: '生图',
  translation: '翻译',
  autonomy: '自主活动',
  glance: '瞄一眼',
  delegate: '委派任务',
  experience_memory: '经历整理',
  recall_judge: '想起判官',
  calendar_agreements: '日历约定',
  cognitive_consolidation: '认知巩固',
};
const categoryName = (id: string) => categoryNames[id] || id;
const formatCost = (v: Money | null | undefined) => {
  if (v == null || v === '') return '—';
  const n = Number(v);
  return Number.isFinite(n) ? n.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 8 }) : '—';
};
export function UsageBar({cap, color, height}: {cap?: Cap; color: string; height: number}) {
  const limit = Number(cap?.limit_cny);
  const spent = Number(cap?.spent_cny);
  const ratio = limit > 0 && Number.isFinite(spent) ? spent / limit : 0;
  return (
    <div className="rounded-full bg-ledger-surface-muted overflow-hidden" style={{height}}>
      <div className="h-full rounded-full transition-all duration-300"
        style={{width: Math.min(100, Math.max(0, ratio * 100)) + '%', backgroundColor: color}} />
    </div>
  );
}

const cacheText = (hit: number, input: number, unknown = 0) =>
  (input > 0
    ? '缓存命中 ' + Math.round((hit / input) * 100) + '%（' + hit.toLocaleString() + '/' + input.toLocaleString() + '）'
    : '缓存命中率暂无') + (unknown ? ' · ' + unknown + ' 次未知' : '');
const fieldClass = 'rounded-[12px] bg-ledger-shell-solid border border-ledger-surface-muted px-2 py-2 text-center';
const submitClass =
  'h-9 rounded-[12px] px-3 bg-ledger-ink text-ledger-surface-strong text-[12px] font-medium active:scale-[.99] transition-all disabled:opacity-50';
const optionClass = 'h-7 px-2.5 rounded-[9px] text-[11px] font-medium whitespace-nowrap shrink-0 transition-colors';
type Field = { key: string; label: string; min: number; max: number; step: number; unit?: string };
function ModuleEditor({name, base, fields, help, endpoint, body, onRefresh}: {
  name: string;
  base: Draft;
  fields: Field[];
  help?: string;
  endpoint: string;
  body: (changes: Draft, previous: Draft) => unknown;
  onRefresh: () => Promise<unknown>;
}) {
  const [draft, setDraft] = useState<Record<string, {value: string | boolean; previous: string | boolean}>>({});
  const [saving, setSaving] = useState(false);
  const [note, setNote] = useState('');
  const edits = Object.entries(draft).filter(([key, edit]) => edit.value !== base[key]);
  const conflict = edits.find(([key, edit]) => edit.previous !== base[key])?.[0];
  const value = (key: string) => draft[key]?.value ?? base[key];
  const set = (key: string, value: string | boolean) => {
    const next = {...draft};
    if (value === base[key]) delete next[key];
    else next[key] = {value, previous: draft[key]?.previous ?? base[key]};
    setDraft(next);
    setNote('');
  };
  const adjust = (f: Field, dir: number) =>
    set(f.key, String(Math.min(f.max, Math.max(f.min, Math.round((Number(value(f.key)) + dir * f.step) * 100) / 100))));
  const stepButton = (field: Field, direction: number) => {
    const Icon = direction > 0 ? Plus : Minus;
    return (
      <button type="button" disabled={saving} onClick={() => adjust(field, direction)}
        aria-label={(direction > 0 ? '增加' : '减少') + field.label}
        className="size-6 shrink-0 rounded-[7px] bg-ledger-surface-strong border border-ledger-border grid place-items-center">
        <Icon className="size-3" />
      </button>
    );
  };
  const save = async (e: FormEvent) => {
    e.preventDefault();
    if (!edits.length || conflict || saving) return;
    const changes = Object.fromEntries(edits.map(([key, edit]) => [key, edit.value]));
    setSaving(true);
    try {
      await request(endpoint, body(changes, base));
      try {
        await onRefresh();
        setDraft({});
        setNote('已保存');
      } catch {
        setNote('已保存，暂未刷新');
      }
    } catch (e) {
      setNote(String(e));
      void onRefresh().catch(() => {});
    } finally {
      setSaving(false);
    }
  };
  return (
    <form onSubmit={save} className="py-3 space-y-2">
      <div className="flex items-center justify-between gap-2">
        <h4 className="text-[12.5px] font-medium">{name}</h4>
        {'enabled' in base && (
          <label className="text-[11px] flex items-center gap-1">
            <input type="checkbox" checked={Boolean(value('enabled'))} disabled={saving}
              onChange={e => set('enabled', e.target.checked)} />
            启用
          </label>
        )}
      </div>
      <div className="grid grid-flow-col auto-cols-fr gap-2">
        {fields.map((f) => (
          <div key={f.key} className={fieldClass}>
            <label htmlFor={endpoint + '-' + f.key} className="text-[10px] text-ledger-ink-muted">{f.label}</label>
            <div className="mt-1 flex items-center justify-between gap-1">
              {stepButton(f, -1)}
              <input id={endpoint + '-' + f.key} type="number" required disabled={saving}
                min={f.min} max={f.max} step={f.step === 1 ? 1 : 'any'}
                value={String(value(f.key) ?? '')} onChange={e => set(f.key, e.target.value)}
                className="min-w-0 w-full bg-transparent text-center text-[11.5px] font-semibold tabular-nums" />
              {stepButton(f, 1)}
            </div>
            {f.unit && <span className="text-[9px] text-ledger-ink-muted">{f.unit}</span>}
          </div>
        ))}
      </div>
      {help && <p className="text-[10.5px] text-ledger-ink-muted leading-relaxed">{help}</p>}
      <div className="flex items-center gap-2">
        <button type="submit" className={submitClass} disabled={saving || !edits.length || !!conflict}>
          保存{name}
        </button>
        {conflict ? (
          <button type="button" className="text-[11px] text-ledger-ink underline" onClick={() => set(conflict, base[conflict])}>
            {fields.find(f => f.key === conflict)?.label || '启用状态'}已在另一端修改，载入最新值
          </button>
        ) : <small role="status" className="text-[11px] text-ledger-ink-muted">{note}</small>}
      </div>
    </form>
  );
}
const quota = (key: string, label: string, max = 1000): Field => ({ key, label, min: 0, max, step: 0.5, unit: '¥ / 日' });
const count = (key: string, label: string, max: number, unit = '次'): Field => ({ key, label, min: 1, max, step: 1, unit });

type BudgetProps = { data: BudgetSummary; onRefresh: () => Promise<unknown> };
const categoryLimits = (limits: Draft, previous_limits: Draft) => ({limits, previous_limits});

function ModuleBudgets({ data, onRefresh }: BudgetProps) {
  const [modulesOpen, setModulesOpen] = useState(false);
  const {cognitive_consolidation: cons, autonomy_limits: activity, experience_memory: exp} = data;
  const cap = (id: string) => data.categories.find((c) => c.id === id)?.limit_cny;
  const autonomy = cap('autonomy');
  const glance = cap('glance');
  const usage = !cons || cons.budget_unavailable || cons.spent_cny == null || cons.pending_cny == null || cons.remaining_cny == null
    ? '今日账本暂不可读（未计为 0）'
    : `已用 ¥${formatCost(cons.spent_cny)} · 预留 ¥${formatCost(cons.pending_cny)} · 余额 ¥${formatCost(cons.remaining_cny)}`;
  return (
    <section aria-label="模块额度与频率设置" className="warm-card rounded-[20px] overflow-hidden">
      <button
        type="button"
        onClick={() => setModulesOpen((v) => !v)}
        aria-expanded={modulesOpen}
        className="w-full px-4 py-3.5 flex items-center justify-between gap-2 text-left hover:bg-ledger-shell-solid transition-colors"
      >
        <div>
          <div className="text-[13.5px] font-semibold">后台模块预算与频率</div>
          <div className="mt-0.5 text-[11px] text-ledger-ink-muted">
            认知巩固 ¥{formatCost(cons?.daily_cap_cny)} · 自主活动 ¥{formatCost(autonomy)} · 瞄一眼 ¥{formatCost(glance)}
          </div>
        </div>
        <ChevronDown className={'size-4 text-ledger-ink-muted ' + (modulesOpen ? 'rotate-180' : '')} />
      </button>
      <div
        hidden={!modulesOpen}
        className="px-4 pb-4 pt-1 border-t border-ledger-surface-muted divide-y divide-ledger-surface-muted"
      >
        {cons && (
          <ModuleEditor
            name="后台认知巩固"
            base={{
              enabled: cons.enabled,
              daily_budget_cny: String(cons.daily_cap_cny),
              interval_hours: String(cons.interval_hours),
              max_runs_per_day: String(cons.max_runs_per_day),
            }}
            fields={[
              quota('daily_budget_cny', '日额度', 5),
              count('interval_hours', '间隔', 168, '小时'),
              count('max_runs_per_day', '日次数', 12),
            ]}
            help={`${usage} · 运行 ${cons.runs_today ?? 0}/${cons.max_runs_per_day} 次` +
              ` · 新增 ${cons.cognition_written ?? 0} / 修订 ${cons.cognition_revised ?? 0} · ${cons.status_text || ''}`}
            endpoint="/api/brain/consolidation/settings"
            body={(changes) => ({
              values: Object.fromEntries(Object.entries(changes).map(([k, v]) => [k, k === 'enabled' ? v : Number(v)])),
              expected_revision: cons.settings_revision,
            })}
            onRefresh={onRefresh}
          />
        )}
        {autonomy != null && activity && (
          <ModuleEditor
            name="自主活动"
            base={{ autonomy: String(autonomy), daily_max_runs: String(activity.daily_max_runs) }}
            fields={[quota('autonomy', '日额度'), count('daily_max_runs', '每日唤醒', 1000)]}
            help={activity.wake_active ? '本次结束后更新剩余次数与额度。' :
              `今日还可醒来 ${activity.remaining_runs} 次，下一轮工具预算约 ¥${formatCost(activity.next_run_budget_cny)}。` +
              (activity.max_tool_steps === 0 ? '按预算运行' : `最多 ${activity.max_tool_steps} 步`)}
            endpoint="/api/budget/category"
            body={categoryLimits}
            onRefresh={onRefresh}
          />
        )}
        {glance != null && (
          <ModuleEditor
            name="瞄一眼"
            base={{ glance: String(glance) }}
            fields={[quota('glance', '日额度')]}
            help={activity ? '最多 ' + activity.glance_max_steps + ' 步' : ''}
            endpoint="/api/budget/category"
            body={categoryLimits}
            onRefresh={onRefresh}
          />
        )}
        {exp && (
          <ModuleEditor
            name="经历整理"
            base={{ daily_budget_cny: String(exp.daily_budget_cny) }}
            fields={[quota('daily_budget_cny', '日额度')]}
            endpoint="/api/experience-memory"
            body={(changes, previous) => ({...changes, previous_daily_budget_cny: previous.daily_budget_cny})}
            onRefresh={onRefresh}
          />
        )}
        <p className="text-[10.5px] text-ledger-ink-muted pt-3">
          所有调用共用总预算。自主活动、瞄一眼、经历整理和认知巩固另有日上限。自主活动按剩余次数分配额度，停止开工具后仍可能有收尾费用。
        </p>
      </div>
    </section>
  );
}
type Dimension = 'date' | 'model' | 'cache_route' | 'category';
const dimensions: [Dimension, string, string][] = [
  ['date', '全部日期（近30天）', 'bg-ledger-ink text-ledger-surface-strong'],
  ['model', '全部模型', 'bg-ledger-ink text-ledger-surface-strong'],
  ['cache_route', '全部线路', 'bg-[#537391] text-[#FFFDF9]'],
  ['category', '全部模块', 'bg-[#95779E] text-[#FFFDF9]'],
];

function UsageBreakdown({ data, refresh }: { data: BudgetSummary; refresh: () => void }) {
  const [filters, setFilters] = useState<Partial<Record<Dimension, string>>>({});
  const logs = data.breakdown || [];
  const filtered = logs.filter(row => dimensions.every(([key]) => !filters[key] || filters[key] === row[key]));
  function display(key: Dimension, value: string) {
    if (key === 'category') return categoryName(value);
    return key === 'date' && value === data.day ? value + '（今天）' : value;
  }
  const totals = filtered.reduce(
    (s, r) => ({
      cost: s.cost + Number(r.spent_cny),
      hit: s.hit + Number(r.cached_tokens || 0),
      input: s.input + Number(r.cache_reported_input_tokens || 0),
      unknown: s.unknown + Number(r.cache_unknown_calls || 0),
    }),
    { cost: 0, hit: 0, input: 0, unknown: 0 },
  );
  return (
    <section aria-label="API 用量明细" className="space-y-2.5">
      <div className="px-1 flex items-baseline justify-between gap-2">
        <h3 className="text-[13.5px] font-semibold">用量明细</h3>
        <button type="button" className="text-[11px] text-ledger-ink-muted" onClick={refresh}>
          刷新数据
        </button>
      </div>
      <p className="text-[11px] text-ledger-ink-muted">
        {filtered.length} 组 · 共 ¥{formatCost(totals.cost)} · {cacheText(totals.hit, totals.input, totals.unknown)}
      </p>
      <div className="space-y-1.5">
        {dimensions.map(([key, label, active]) => (
          <div key={key} className="flex items-center gap-1.5 overflow-x-auto no-scrollbar" aria-label={label}>
            {[...new Set(['', ...logs.map(row => row[key] || '')])].map(value => {
              const selected = (filters[key] ?? '') === value;
              const color = selected ? active : 'bg-ledger-surface-strong border border-ledger-border text-ledger-ink-secondary';
              return (
                <button key={value} type="button" aria-pressed={selected} className={optionClass + ' ' + color}
                  onClick={() => setFilters({...filters, [key]: value})}>
                  {value ? display(key, value) : label}
                </button>
              );
            })}
          </div>
        ))}
      </div>
      <div className="warm-card rounded-[20px] overflow-hidden divide-y divide-ledger-surface-muted">
        {filtered.length === 0 ? (
          <div className="py-8 text-center text-[12px] text-ledger-ink-muted">当前筛选条件下没有调用记录</div>
        ) : (
          filtered.map((r, i) => (
            <div key={[r.date, r.category, r.model, r.cache_route, i].join(':')} className="px-4 py-3 space-y-1.5">
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="flex items-center gap-1.5 flex-wrap">
                    <span className="px-1.5 py-0.5 rounded-[6px] bg-ledger-surface-muted text-[10px] font-medium text-ledger-ink-secondary">
                      {categoryName(r.category)}
                    </span>
                    <span className="text-[12.5px] font-medium truncate">{r.calls || 0} 次调用</span>
                  </div>
                  <div className="mt-1 text-[10.5px] text-ledger-ink-muted">
                    {r.model} · {r.cache_route || '线路未记录'} · {r.date}
                  </div>
                </div>
                <span className="font-serif-num text-[14.5px] font-semibold shrink-0">¥{formatCost(r.spent_cny)}</span>
              </div>
              <div className="flex flex-wrap justify-between gap-1 text-[10.5px] text-ledger-ink-muted bg-ledger-shell-solid rounded-[9px] px-2.5 py-1">
                <span>
                  输入 {Number(r.prompt_tokens || 0).toLocaleString()} · 输出 {Number(r.completion_tokens || 0).toLocaleString()}
                </span>
                <span className="text-[#4E8A74]">
                  {cacheText(Number(r.cached_tokens || 0), Number(r.cache_reported_input_tokens || 0), r.cache_unknown_calls)}
                </span>
              </div>
              {Boolean(r.estimated_calls || r.pending_calls) && (
                <p className="text-[10px] text-ledger-ink-muted">
                  {!!r.estimated_calls && `估算/恢复 ${r.estimated_calls} 次（约 ${Number(r.estimated_tokens || 0).toLocaleString()} tokens）`}
                  {!!r.pending_calls && ` · 预留 ${r.pending_calls} 笔 ¥${formatCost(r.pending_cny)}`}
                </p>
              )}
            </div>
          ))
        )}
      </div>
    </section>
  );
}
function LimitSheet({ data, onRefresh, onClose }: BudgetProps & { onClose: () => void }) {
  const [previous_limits] = useState(() => ({
    daily_cny: String(data.daily.base_limit_cny ?? data.daily.limit_cny),
    monthly_cny: String(data.monthly.base_limit_cny ?? data.monthly.limit_cny),
  }));
  const [limits, setLimits] = useState(previous_limits);
  const [note, setNote] = useState('');
  const [saving, setSaving] = useState(false);
  async function handleSaveLimits(e: FormEvent) {
    e.preventDefault();
    setSaving(true);
    setNote('');
    try {
      await request('/api/models', {limits, previous_limits});
      onClose();
    } catch (error) {
      setNote(String(error));
    } finally {
      setSaving(false);
      void onRefresh().catch(() => {});
    }
  }
  const close = () => { if (!saving) onClose(); };
  return (
    <BottomSheet label="调整 API 每日与每月上限" onClose={close}>
      <form onSubmit={handleSaveLimits} className={sheetPanelClass}>
        <div className="w-9 h-1 rounded-full bg-ledger-border mx-auto mb-3.5" />
        <div className="flex items-start justify-between gap-3 mb-4">
          <div>
            <h3 className="text-[16px] font-semibold">调整 API 消费上限</h3>
            <p className="mt-0.5 text-[11.5px] text-ledger-ink-muted">基础上限，不包含临时提额</p>
          </div>
          <SheetClose onClose={close} />
        </div>
        <div className="space-y-3">
          {(['daily_cny', 'monthly_cny'] as const).map(key => (
            <label key={key} className="block rounded-[16px] bg-ledger-shell-solid border border-ledger-border px-4 py-2.5">
              <span className="block text-[11px] text-ledger-ink-muted mb-1">
                {key === 'daily_cny' ? '每日 API 上限' : '每月 API 上限'}
              </span>
              <div className="flex items-baseline gap-1.5">
                <span className="text-[16px] text-ledger-ink-muted">¥</span>
                <input type="number" min="0.01" max={key === 'daily_cny' ? 1000 : 30000} step="any"
                  required disabled={saving} value={limits[key]} onChange={e => setLimits({...limits, [key]: e.target.value})}
                  className="w-full bg-transparent font-serif-num text-[24px] font-semibold focus:outline-none" />
              </div>
            </label>
          ))}
        </div>
        {note && <p role="status" className="mt-2 text-[11px] text-[#C8645E]">{note}</p>}
        <button type="submit" className={submitClass + ' mt-4 w-full h-11'} disabled={saving}>
          {saving ? '正在保存…' : '保存上限'}
        </button>
      </form>
    </BottomSheet>
  );
}
export function ApiBudgetPage({ data, onRefresh }: { data: BudgetSummary | null; onRefresh: () => Promise<unknown> }) {
  const names = useMemberNames();

  const [limitSheetOpen, setLimitSheetOpen] = useState(false);
  const [note, setNote] = useState('');
  const refresh = () => {
    setNote('正在刷新…');
    void onRefresh()
      .then(() => setNote(''))
      .catch((e) => setNote(String(e)));
  };
  const unavailable = (
    <div className="px-4 pt-2">
      <section className="warm-card rounded-[22px] p-4">
        <p className="text-sm">暂时无法读取预算账本</p>
        <button className={submitClass + ' mt-3'} onClick={refresh}>
          刷新数据
        </button>
        <p role="status">{note}</p>
      </section>
    </div>
  );
  if (!data) return unavailable;
  const {daily, monthly} = data;
  const over = Number(daily.spent_cny) - Number(daily.limit_cny);
  // Keep unsaved module drafts mounted while the last snapshot is unavailable.
  return (
    <>
      {data.stale && unavailable}
      <div hidden={data.stale} className="px-4 pt-2 pb-6 space-y-4">
        <section aria-label="今日与本月 API 消耗" className="warm-card rounded-[22px] p-4 space-y-3.5">
          <div className="flex items-start justify-between gap-2">
            <div className="flex items-center gap-2.5">
              <div className="w-9 h-9 rounded-[11px] bg-[#F6EEF2] flex items-center justify-center shrink-0">
                <WarmCategoryIcon iconId="gem" className="w-5 h-5" />
              </div>
              <div>
                <div className="text-[11.5px] text-ledger-ink-muted">今日实时 API 消耗</div>
                <div className="flex items-baseline gap-1.5">
                  <span className={'font-serif-num text-[28px] leading-tight font-semibold ' +
                    (over > 0 ? 'text-[#C8645E]' : 'text-ledger-ink')}>¥{formatCost(daily.spent_cny)}</span>
                  <span className="text-[11.5px] text-ledger-ink-muted tabular-nums">/ ¥{formatCost(daily.limit_cny)}</span>
                </div>
              </div>
            </div>

            <button
              type="button"
              onClick={() => setLimitSheetOpen(true)}
              className="h-8 px-2.5 rounded-[10px] bg-ledger-surface-muted text-[11.5px] font-medium text-ledger-ink-secondary inline-flex items-center gap-1 hover:bg-ledger-border active:scale-95 transition-all shrink-0"
            >
              <SlidersHorizontal className="w-3 h-3 stroke-[1.9]" />
              <span>调上限</span>
            </button>
          </div>

          <div>
            <div className="flex items-center justify-between text-[11px] text-ledger-ink-muted tabular-nums mb-1.5">
              <span>{over > 0 ? `今日已超 ¥${formatCost(over)}` : `今日剩余 ¥${formatCost(daily.remaining_cny)}`}</span>
              <span>待结算预留 ¥{formatCost(data.pending_cny)}</span>
            </div>
            <UsageBar cap={daily} color={over > 0 ? '#C8645E' : '#95779E'} height={6} />
          </div>

          <div className="pt-3 border-t border-ledger-surface-muted space-y-1.5">
            <div className="flex items-baseline justify-between text-[12px] tabular-nums">
              <span className="text-ledger-ink-secondary">本月累计消耗</span>
              <div>
                <span className="font-serif-num text-[15px] font-semibold text-ledger-ink">¥{formatCost(monthly.spent_cny)}</span>
                <span className="text-[11px] text-ledger-ink-muted">
                  {' '}/ ¥{formatCost(monthly.limit_cny)}（剩 ¥{formatCost(monthly.remaining_cny)}）
                </span>
              </div>
            </div>
            <UsageBar cap={monthly} color="#537391" height={4} />
          </div>

          <p className="text-[10.5px] leading-relaxed text-ledger-ink-muted pt-0.5">
            仅作实际用量统计，不重复计入账本流水或扣除 {names.peter} 零花钱。{' '}
            {data.ledger_unverified && <strong className="text-[#C8645E]">账本有待核实记录，付费请求已暂停。</strong>}
          </p>
        </section>

        <ModuleBudgets data={data} onRefresh={onRefresh} />
        <section className="warm-card rounded-[20px] p-3 space-y-2" aria-label="今日分类结算">
          <h3 className="text-[13.5px] font-semibold">今日分类结算</h3>
          {data.categories.length ? (
            data.categories.map((c) => (
              <div
                key={c.id}
                className="flex items-center justify-between gap-2 border-t border-ledger-surface-muted pt-2 text-[12px]"
              >
                <div>
                  {categoryName(c.id)}
                  <p className="text-[10px] text-ledger-ink-muted">
                    预留 ¥{formatCost(c.pending_cny)} ·{' '}
                    {c.limit_cny == null ? '共用总预算' : '日上限 ¥' + formatCost(c.limit_cny)}
                  </p>
                </div>
                <b className="font-serif-num">¥{formatCost(c.spent_cny)}</b>
              </div>
            ))
          ) : (
            <p className="text-[11px] text-ledger-ink-muted">今日暂无分类结算明细</p>
          )}
        </section>

        {note && <p role="status" className="text-[11px] text-[#C8645E]">{note}</p>}
        <UsageBreakdown data={data} refresh={refresh} />
        {limitSheetOpen && !data.stale && (
          <LimitSheet data={data} onRefresh={onRefresh} onClose={() => setLimitSheetOpen(false)} />
        )}
      </div>
    </>
  );
}
