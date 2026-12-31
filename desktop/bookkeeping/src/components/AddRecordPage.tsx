import { useMemberNames } from '../ledger/memberNames';
import {BottomSheet} from './BottomSheet';
import React, { useEffect, useState, useRef } from 'react';
import {
  Calendar,
  ChevronDown,
  ChevronRight,
  Delete,
  FileText,
  LayoutGrid,
  Plus,
  Search,
  Settings2,
  Wallet,
  X,
} from 'lucide-react';
import {newId, localDate, formatCurrency, toCents } from '../ledger/ledger';
import {
  CategoryMeta,
  MemberId,
  RealAccount,
  TransactionCategory,
  TransactionDraft,
  TransactionType,
} from '../types/ledger';
import { WarmCategoryIcon } from './HandDrawnIcons';

interface AddRecordPageProps {
  defaultMember: MemberId;
  categories: CategoryMeta[];
  accounts:RealAccount[];
  onSaveRecord: (item: TransactionDraft) => Promise<boolean>;
  onOpenCategoryManager: (type: 'expense' | 'income') => void;
}

const dateOptions=()=>Array.from({length:3},(_,i)=>{
  const d=new Date();d.setDate(d.getDate()-i);
  const dateLabel=d.toLocaleDateString('zh-CN',{month:'long',day:'numeric'});
  const shortLabel=i===0?'今天':i===1?'昨天':dateLabel;
  return {dateKey:localDate(d),shortLabel,fullLabel:dateLabel};
});

function expressionCents(expr: string) {
  const terms = expr.match(/[+-]?[^+-]+/g) ?? [];
  return terms.reduce((cents, term) => cents + toCents(Number(term)), 0);
}

export const AddRecordPage: React.FC<AddRecordPageProps> = (props) => {
  const DATE_OPTIONS=dateOptions();
  const names = useMemberNames();
  const [type, setType] = useState<TransactionType>('expense');
  const [memberId, setMemberId] = useState<MemberId>(props.defaultMember);
  const [category, setCategory] = useState<TransactionCategory>('api_ai');
  const [accountId,setAccountId]=useState("alipay");
  const [saving,setSaving]=useState(false);
  const pending=useRef<{key:string,item:TransactionDraft}|null>(null);
  const [exprStr, setExprStr] = useState<string>('');
  const [dateIdx, setDateIdx] = useState<number>(0);
  const [customDate,setCustomDate]=useState("");
  const [isShared, setIsShared] = useState<boolean>(true);
  const [note, setNote] = useState<string>('');

  const [categoryPickerOpen, setCategoryPickerOpen] = useState(false);
  const typeCategories = props.categories.filter(c => c.type === type);
  const activeCatMeta = typeCategories.find(c => c.id === category) ?? typeCategories[0];
  const handleTypeSwitch = (nextType: TransactionType) => {
    setType(nextType);
    setCategory(props.categories.find(c => c.type === nextType)?.id ?? '');
    setIsShared(nextType === 'expense');
  };

  const hasOperator = /[+-]/.test(exprStr.slice(1));

  const appendKey = (key: string) => {
    setExprStr((prev) => {
      if (key === 'del') return prev.slice(0, -1);
      if (key === '+' || key === '-') return prev && prev.replace(/[+-]$/, '') + key;
      const lastSeg = prev.split(/[+-]/).pop() ?? '';
      if (key === '.') return lastSeg.includes('.') ? prev : prev + (lastSeg ? '.' : '0.');
      if (lastSeg === '0') return prev.slice(0, -1) + key;
      const dotIdx = lastSeg.indexOf('.');
      if (dotIdx !== -1 && lastSeg.length - dotIdx > 2) return prev;
      if (dotIdx === -1 && lastSeg.length >= 6) return prev;
      return prev + key;
    });
  };

  const amountCents = expressionCents(exprStr);
  const computedAmount = amountCents / 100;
  const positive = Number.isFinite(computedAmount) && computedAmount > 0;
  const canSave = !saving && positive && !!activeCatMeta && props.accounts.some(a => a.id === accountId);

  const handleConfirmPress = async () => {
    if (saving) return;
    if (hasOperator) {
      setExprStr(positive ? String(computedAmount) : '');
      return;
    }
    if (!canSave) return;

    const dateKey = customDate || DATE_OPTIONS[dateIdx].dateKey;
    const trimmedNote = note.trim();
    const data = {
      title: trimmedNote || activeCatMeta.label, category: activeCatMeta.id,
      memberId, type, amount_cents: amountCents, dateKey, isShared, note: trimmedNote, accountId,
    };
    const key = JSON.stringify(data);
    if (pending.current?.key !== key) {
      const timeLabel = new Date().toTimeString().slice(0, 5);
      pending.current = {key, item: {...data, id: newId(), timeLabel}};
    }
    setSaving(true);
    try {
      if (await props.onSaveRecord(pending.current.item)) {
        pending.current = null;
        setExprStr('');
        setNote('');
      }
    } finally {
      setSaving(false);
    }
  };

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (categoryPickerOpen || e.defaultPrevented || (e.target as HTMLElement)?.closest("dialog")) return;
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (e.target as HTMLElement)?.isContentEditable) return;
      if (/^[0-9.+-]$/.test(e.key)) {
        appendKey(e.key);
      } else if (e.key === 'Backspace') {
        appendKey('del');
      } else if (e.key === 'Enter' && tag !== 'BUTTON') {
        e.preventDefault();
        handleConfirmPress();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  });

  const displayAmount = exprStr === '' ? '0.00' : exprStr;
  const accentBorderColor = type === 'income' ? '#4E8A74' : '#C8645E';

  return (
    <div className="flex flex-col h-full min-h-[400px]">
      <div className="flex-1 min-h-0 overflow-y-auto px-4 pt-2 pb-3 space-y-3.5 [@media(max-height:740px)]:space-y-1.5">
        <div className="flex items-center justify-between border-b border-ledger-surface-muted pb-2">
          <div className="flex items-center gap-6" role="tablist" aria-label="记账类型">
            {(['expense', 'income'] as const).map(id => (
              <button key={id} type="button" role="tab" aria-selected={type === id} onClick={() => handleTypeSwitch(id)}
                className="relative pb-1.5 text-[14.5px] transition-colors whitespace-nowrap text-ledger-ink-muted
                  hover:text-ledger-ink-secondary aria-selected:font-semibold aria-selected:text-ledger-ink">
                {id === 'expense' ? '支出' : '收入'}
                {type === id && <span className="absolute left-1/2 -translate-x-1/2 bottom-0 w-5 h-[3px] rounded-full"
                  style={{backgroundColor: accentBorderColor}} />}
              </button>
            ))}
          </div>

          <button
            type="button"
            onClick={() => props.onOpenCategoryManager(type)}
            className="h-7 px-2.5 rounded-full bg-ledger-surface-muted text-[11px] font-medium text-ledger-ink-secondary inline-flex items-center gap-1 hover:bg-ledger-border hover:text-ledger-ink transition-colors whitespace-nowrap"
          >
            <Settings2 className="w-3 h-3 stroke-[1.9]" />
            <span>自定义</span>
          </button>
        </div>

        <div
          className="py-2 [@media(max-height:740px)]:py-0.5 border-b-[1.5px] transition-colors"
          style={{ borderBottomColor: accentBorderColor }}
        >
          <div className="flex items-baseline justify-between gap-2">
            <div className="flex items-baseline gap-1 min-w-0">
              <span className="text-[20px] font-medium text-ledger-ink-muted">¥</span>
              <span
                className={`font-serif-num text-[38px] leading-none font-semibold tracking-[-0.02em] truncate ${
                  exprStr === ''
                    ? 'text-[#CFC5B9]'
                    : type === 'income'
                    ? 'text-[#4E8A74]'
                    : 'text-ledger-ink'
                }`}
              >
                {displayAmount}
              </span>
            </div>

            {hasOperator && positive && (
              <span className="text-[12px] text-ledger-ink-muted tabular-nums shrink-0">
                = ¥{formatCurrency(computedAmount)}
              </span>
            )}
          </div>
        </div>

        <div className="warm-card rounded-[20px] overflow-hidden divide-y divide-ledger-surface-muted">
          <button
            type="button"
            onClick={() => setCategoryPickerOpen(true)}
            className="w-full min-h-[52px] px-4 py-2.5 flex items-center justify-between gap-3 text-left hover:bg-ledger-shell-solid active:bg-ledger-surface-muted transition-colors"
          >
            <div className="flex items-center gap-3 min-w-0">
              <LayoutGrid className="w-4 h-4 text-ledger-ink-muted stroke-[1.75] shrink-0" />
              <span className="text-[13px] text-ledger-ink-muted shrink-0 w-9">分类</span>
              {activeCatMeta ? (
                <div className="flex items-center gap-2 min-w-0">
                  <span className={'size-7 rounded-[9px] grid place-items-center shrink-0 ' + activeCatMeta.tintBg}>
                    <WarmCategoryIcon iconId={activeCatMeta.iconId} className="size-[18px]" />
                  </span>
                  <span className="text-[13.5px] font-medium truncate">{activeCatMeta.label}</span>
                </div>
              ) : '请选择分类'}
            </div>
            <ChevronRight className="w-4 h-4 text-ledger-ink-faint shrink-0" />
          </button>

          <div className="min-h-[50px] px-4 py-2.5 flex items-center gap-3 text-[13px]">
            <Wallet className="size-4 text-ledger-ink-muted" />
            <span className="text-ledger-ink-muted shrink-0 w-9">账户</span>
            <select aria-label="支付账户" className="flex-1 bg-transparent" value={accountId} onChange={e => setAccountId(e.target.value)}>
              {props.accounts.map(a => <option value={a.id} key={a.id}>{a.name}</option>)}
            </select>
          </div>
          <div className="min-h-[50px] px-4 py-2.5 flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-3 min-w-0">
              <Calendar className="w-4 h-4 text-ledger-ink-muted stroke-[1.75] shrink-0" />
              <span className="text-[13px] text-ledger-ink-muted shrink-0 w-9">时间</span>
              <span className="text-[13.5px] text-ledger-ink tabular-nums whitespace-nowrap">
                {customDate||DATE_OPTIONS[dateIdx].fullLabel}
              </span>
              <input aria-label="选择日期" type="date" value={customDate||DATE_OPTIONS[dateIdx].dateKey} onChange={e=>setCustomDate(e.target.value)} className="w-7 text-transparent"/>
            </div>

            <div className="ml-auto inline-flex items-center gap-1 shrink-0">
              {DATE_OPTIONS.map((d, idx) => (
                <button key={d.dateKey} type="button" aria-pressed={!customDate && dateIdx === idx}
                  onClick={() => {setCustomDate(''); setDateIdx(idx);}}
                  className="px-2 min-h-7 rounded-[7px] text-[11px] font-medium transition-colors bg-ledger-surface-muted
                    text-ledger-ink-muted hover:text-ledger-ink aria-pressed:bg-ledger-ink aria-pressed:text-ledger-surface-strong">
                  {d.shortLabel}
                </button>
              ))}
            </div>
          </div>

          <div className="min-h-[50px] px-4 py-2.5 flex items-center gap-3">
            <FileText className="w-4 h-4 text-ledger-ink-muted stroke-[1.75] shrink-0" />
            <span className="text-[13px] text-ledger-ink-muted shrink-0 w-9">备注</span>
            <input
              type="text"
              maxLength={40}
              value={note}
              onChange={(e) => setNote(e.target.value)}
              placeholder="写一句备注或名称..."
              className="flex-1 min-w-0 bg-transparent text-[13.5px] text-ledger-ink placeholder:text-[#BDB3A8] focus:outline-none"
            />
          </div>
        </div>

        <div className="flex items-center justify-between gap-2 px-0.5">
          <div className="flex items-center gap-1.5">
            {(['lan', 'peter'] as const).map(id => (
              <button key={id} type="button" onClick={() => setMemberId(id)} aria-pressed={memberId === id}
                className="h-8 px-3 rounded-full text-xs font-medium inline-flex items-center gap-1.5 transition-all
                  bg-ledger-surface-muted text-ledger-ink-secondary aria-pressed:bg-ledger-ink aria-pressed:text-ledger-surface-strong">
                <span className={'size-1.5 rounded-full ' + (id === 'lan' ? 'bg-[#C8645E]' : 'bg-[#537391]')} />
                {names[id]}
              </button>
            ))}
          </div>

          <div className="flex items-center gap-1.5">
            {[
              {shared: true, label: '共同', active: 'bg-[#FAEEEE] text-[#C8645E] ring-1 ring-[#C8645E]/35'},
              {shared: false, label: '个人', active: 'bg-[#EEF3F7] text-[#537391] ring-1 ring-[#537391]/35'},
            ].map(({shared, label, active}) => (
              <button key={label} type="button" onClick={() => setIsShared(shared)} aria-pressed={isShared === shared}
                className={'h-8 px-3 rounded-full text-xs font-medium transition-all whitespace-nowrap ' +
                  (isShared === shared ? active : 'bg-ledger-surface-muted/85 text-ledger-ink-secondary')}>{label}</button>
            ))}
          </div>
        </div>
      </div>

      <div className="shrink-0 px-3 pb-3 pt-2 bookkeeping-linen border-t border-ledger-border">
        <div className="grid grid-cols-4 gap-1.5">
          {['7','8','9','-','4','5','6','+','1','2','3'].map(key=>(
            <KeyButton key={key} label={key==='-'?'−':key} variant={key==='-'||key==='+'?'op':undefined} onClick={()=>appendKey(key)}/>
          ))}
          <button
            type="button"
            disabled={!hasOperator && !canSave}
            onClick={handleConfirmPress}
            className={`row-span-2 rounded-[14px] text-[15px] font-semibold transition-all active:scale-[0.97] flex items-center justify-center select-none ${
              hasOperator
                ? 'bg-[#537391] text-[#FFFDF9] hover:bg-[#46637E]'
                : canSave
                ? type === 'income'
                  ? 'bg-[#4E8A74] text-[#FFFDF9] hover:bg-[#427864]'
                  : 'bg-[#C8645E] text-[#FFFDF9] hover:bg-[#B45650]'
                : 'bg-ledger-surface-muted text-ledger-ink-faint cursor-not-allowed'
            }`}
          >
            {hasOperator ? '=' : '确定'}
          </button>

          <KeyButton label="." onClick={() => appendKey('.')} />
          <KeyButton label="0" onClick={() => appendKey('0')} />
          <button
            type="button"
            onClick={() => appendKey('del')}
            aria-label="退格删除"
            className="h-[clamp(38px,6dvh,48px)] rounded-[13px] bg-ledger-surface-strong border border-ledger-border shadow-[0_1px_2px_rgba(61,51,42,0.04)] flex items-center justify-center text-ledger-ink-secondary hover:bg-ledger-shell-solid active:scale-[0.96] active:bg-ledger-surface-muted transition-all select-none"
          >
            <Delete className="w-[19px] h-[19px] stroke-[1.8]" />
          </button>
        </div>
      </div>

      {categoryPickerOpen && (
        <CategoryPicker type={type} categories={typeCategories} category={activeCatMeta?.id}
          onClose={() => setCategoryPickerOpen(false)}
          onManage={() => {
            setCategoryPickerOpen(false);
            props.onOpenCategoryManager(type);
          }}
          onSelect={id => {
            setCategory(id);
            setCategoryPickerOpen(false);
          }} />
      )}
    </div>
  );
};

function CategoryPicker({type, categories, category, onSelect, onManage, onClose}: {
  type: TransactionType;
  categories: CategoryMeta[];
  category: TransactionCategory;
  onSelect: (id: TransactionCategory) => void;
  onManage: () => void;
  onClose: () => void;
}) {
  const [query, setQuery] = useState<string | null>(null);
  const search = query?.trim().toLowerCase();
  const matches = search ? categories.filter(c => c.label.toLowerCase().includes(search)) : categories;
  return (
    <BottomSheet label="选择分类" onClose={onClose}>
      <div className="relative z-10 w-full max-w-[460px] max-h-[76%] flex flex-col bg-ledger-surface-strong rounded-t-[28px] px-5 pt-2.5 pb-6 shadow-2xl border-t border-[#EAE1D5] animate-sheet-up">
        <div className="w-9 h-1 rounded-full bg-ledger-border mx-auto mb-3 shrink-0" />

        <div className="flex items-center justify-between pb-3 border-b border-ledger-surface-muted shrink-0">
          <div className="flex items-center gap-2">
            <button type="button" aria-label="新增或管理分类" onClick={onManage}
              className="h-8 px-2.5 rounded-[10px] bg-ledger-surface-muted text-ledger-ink-secondary inline-flex items-center gap-1">
              <Plus className="size-3.5" />管理分类
            </button>
            <button type="button" aria-label="搜索分类" aria-pressed={query !== null}
              onClick={() => setQuery(query === null ? '' : null)}
              className="size-8 rounded-[10px] grid place-items-center bg-ledger-surface-muted text-ledger-ink-secondary
                aria-pressed:bg-ledger-ink aria-pressed:text-ledger-surface-strong">
              <Search className="size-3.5" />
            </button>
          </div>
          <button type="button" onClick={onClose} aria-label="收起分类选择"
            className="size-8 rounded-full grid place-items-center text-ledger-ink-muted hover:bg-ledger-surface-muted">
            <ChevronDown className="size-5" />
          </button>
        </div>

        {query !== null && (
          <div className="mt-3 flex items-center gap-2 rounded-[11px] bg-ledger-shell-solid border border-ledger-border px-3 h-9">
            <Search className="size-3.5 text-ledger-ink-muted shrink-0" />
            <input value={query} onChange={e => setQuery(e.target.value)} placeholder="搜索分类名称..." autoFocus
              className="w-full bg-transparent text-[12.5px] text-ledger-ink placeholder:text-[#B0A69B] focus:outline-none" />
            {query && <button type="button" onClick={() => setQuery('')} aria-label="清空" className="text-ledger-ink-muted">
              <X className="size-3.5" />
            </button>}
          </div>
        )}
        <div className="mt-3.5 overflow-y-auto overscroll-contain no-scrollbar">
          <div className="text-[11.5px] text-ledger-ink-muted mb-2.5 px-0.5">
            {type === 'expense' ? '支出分类' : '收入分类'}（{matches.length}）
          </div>
          {!matches.length && <div className="py-8 text-center text-xs text-ledger-ink-muted">没有找到匹配的分类</div>}
          <div className="grid grid-cols-4 gap-2">
            {matches.map(meta => (
              <button key={meta.id} type="button" onClick={() => onSelect(meta.id)} aria-pressed={category === meta.id}
                className="py-2.5 px-1.5 rounded-[15px] flex flex-col items-center justify-center gap-1.5 transition-colors
                  text-ledger-ink-secondary hover:bg-ledger-shell-solid aria-pressed:bg-[#FAF3EB] aria-pressed:ring-1
                  aria-pressed:ring-[#C8645E] aria-pressed:text-ledger-ink aria-pressed:font-semibold">
                <div className={'size-10 rounded-[13px] grid place-items-center ' + meta.tintBg}>
                  <WarmCategoryIcon iconId={meta.iconId} className="size-[23px]" />
                </div>
                <span className="text-[11.5px] truncate max-w-full">{meta.label}</span>
              </button>
            ))}
          </div>
        </div>
      </div>
    </BottomSheet>
  );
}

const KeyButton: React.FC<{
  label: string;
  variant?: 'num' | 'op';
  onClick: () => void;
}> = ({ label, variant = 'num', onClick }) => (
  <button
    type="button"
    onClick={onClick}
    className={`h-[clamp(38px,6dvh,48px)] rounded-[13px] border shadow-[0_1px_2px_rgba(61,51,42,0.04)] flex items-center justify-center font-medium tabular-nums active:scale-[0.96] transition-all select-none ${
      variant === 'op'
        ? 'bg-ledger-shell-solid border-[#E8DED0] text-[20px] text-ledger-ink-secondary hover:bg-ledger-surface-muted'
        : 'bg-ledger-surface-strong border-[#E8DED0] text-[19px] text-ledger-ink hover:bg-ledger-shell-solid active:bg-ledger-surface-muted'
    }`}
  >
    {label}
  </button>
);
