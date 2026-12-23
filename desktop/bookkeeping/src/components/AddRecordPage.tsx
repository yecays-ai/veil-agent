import {BottomSheet} from './BottomSheet';
import React, { useEffect, useMemo, useState, useRef } from 'react';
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
import { localDate, formatCurrency, getCategoryMeta } from '../ledger/ledger';
import {
  CategoryMeta,
  MemberId,
  RealAccount,
  TransactionCategory,
  TransactionItem,
  TransactionType,
} from '../types/ledger';
import { WarmCategoryIcon } from './HandDrawnIcons';

interface AddRecordPageProps {
  defaultMember: MemberId;
  categories: CategoryMeta[];
  accounts:RealAccount[];
  onSaveRecord: (item: TransactionItem) => Promise<boolean>;
  onOpenCategoryManager: (type: 'expense' | 'income') => void;
}

const DATE_OPTIONS = Array.from({length:3},(_,i)=>{
  const d=new Date();d.setDate(d.getDate()-i);
  const dateLabel=d.toLocaleDateString('zh-CN',{month:'long',day:'numeric'});
  const shortLabel=i===0?'今天':i===1?'昨天':dateLabel;
  return {dateKey:localDate(d),shortLabel,fullLabel:dateLabel,dateLabel,dateGroupLabel:dateLabel+' · '+d.toLocaleDateString('zh-CN',{weekday:'short'})};
});
function evaluateExpression(expr: string): number {
  const cleaned = expr.replace(/[+-]+$/, '');
  if (!cleaned) return 0;
  const tokens = cleaned.match(/[+-]?[^+-]+/g);
  if (!tokens) return 0;
  let sum = 0;
  for (const t of tokens) {
    const num = Number(t);
    if (!Number.isFinite(num)) return NaN;
    sum += num;
  }
  return Math.round(sum * 100) / 100;
}

export const AddRecordPage: React.FC<AddRecordPageProps> = ({
  defaultMember,
  categories,
  accounts,
  onSaveRecord,
  onOpenCategoryManager,
}) => {
  const [type, setType] = useState<TransactionType>('expense');
  const [memberId, setMemberId] = useState<MemberId>(defaultMember);
  const [category, setCategory] = useState<TransactionCategory>('api_ai');
  const [accountId,setAccountId]=useState("");
  const [saving,setSaving]=useState(false);
  const pending=useRef<{key:string,item:TransactionItem}|null>(null);
  const [exprStr, setExprStr] = useState<string>('');
  const [dateIdx, setDateIdx] = useState<number>(0);
  const [customDate,setCustomDate]=useState("");
  const [isShared, setIsShared] = useState<boolean>(true);
  const [note, setNote] = useState<string>('');

  const [categoryPickerOpen, setCategoryPickerOpen] = useState(false);
  const [categorySearchOpen, setCategorySearchOpen] = useState(false);
  const [categoryQuery, setCategoryQuery] = useState('');

  const typeCategories = useMemo(
    () => categories.filter((c) => c.type === type),
    [categories, type]
  );

  useEffect(() => {
    if (typeCategories.length > 0 && !typeCategories.some((c) => c.id === category)) {
      setCategory(typeCategories[0].id);
    }
  }, [typeCategories, category]);

  const filteredPickerCategories = useMemo(() => {
    const q = categoryQuery.trim().toLowerCase();
    if (!q) return typeCategories;
    return typeCategories.filter((c) => c.label.toLowerCase().includes(q));
  }, [typeCategories, categoryQuery]);

  const handleTypeSwitch = (nextType: TransactionType) => {
    setType(nextType);
    const nextList = categories.filter((c) => c.type === nextType);
    if (nextList.length > 0) {
      setCategory(nextList[0].id);
    }
    setIsShared(nextType === 'expense');
  };

  const hasOperator = /[+-]/.test(exprStr.slice(1));

  const appendKey = (key: string) => {
    setExprStr((prev) => {
      if (key === 'del') {
        return prev.slice(0, -1);
      }
      if (key === '+' || key === '-') {
        if (!prev) return prev;
        if (prev.endsWith('+') || prev.endsWith('-')) {
          return prev.slice(0, -1) + key;
        }
        return prev + key;
      }
      const lastSeg = prev.split(/[+-]/).pop() ?? '';
      if (key === '.') {
        if (lastSeg.includes('.')) return prev;
        return lastSeg === '' ? `${prev}0.` : `${prev}.`;
      }
      if (lastSeg === '0') {
        return prev.slice(0, -1) + key;
      }
      const dotIdx = lastSeg.indexOf('.');
      if (dotIdx !== -1 && lastSeg.length - dotIdx > 2) return prev;
      if (dotIdx === -1 && lastSeg.length >= 6) return prev;
      return prev + key;
    });
  };

  const computedAmount = evaluateExpression(exprStr);
  const canSave = !saving && Number.isFinite(computedAmount) && computedAmount > 0;
  const activeCatMeta = getCategoryMeta(categories, category);

  const handleConfirmPress = async () => {
    if(saving)return;
    if (hasOperator) {
      const res = evaluateExpression(exprStr);
      if (Number.isFinite(res) && res > 0) {
        setExprStr(String(res));
      } else {
        setExprStr('');
      }
      return;
    }
    if (!canSave) return;

    const pickedDate = customDate ? {dateKey:customDate,dateLabel:customDate,dateGroupLabel:customDate} : DATE_OPTIONS[dateIdx];
    const now = new Date();
    const hh = String(now.getHours()).padStart(2, '0');
    const mm = String(now.getMinutes()).padStart(2, '0');
    const trimmedNote = note.trim();

    const newItem: TransactionItem = {
      id: crypto.randomUUID(),
      title: trimmedNote || activeCatMeta.label,
      category: activeCatMeta.id,
      categoryLabel: activeCatMeta.label,
      memberId,
      memberName: memberId === 'lan' ? 'Lan' : 'Peter',
      type,
      amount: Math.round(computedAmount * 100) / 100,
      monthKey: pickedDate.dateKey.slice(0,7),
      dateKey: pickedDate.dateKey,
      dateGroupLabel: pickedDate.dateGroupLabel,
      dateLabel: pickedDate.dateLabel,
      timeLabel: `${hh}:${mm}`,
      isShared,
      note: trimmedNote,
      accountId:accountId||undefined,
      accountName:accounts.find(a=>a.id===accountId)?.name,
    };

    const key=JSON.stringify({...newItem,id:undefined,timeLabel:undefined});
    if(pending.current?.key===key)Object.assign(newItem,pending.current.item);else pending.current={key,item:{...newItem}};
    setSaving(true);try{if(await onSaveRecord(newItem)){pending.current=null;setExprStr("");setNote("");}}finally{setSaving(false)}
  };

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (categoryPickerOpen) return;
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA') return;
      if (/^[0-9]$/.test(e.key)) {
        appendKey(e.key);
      } else if (e.key === '.' || e.key === '+' || e.key === '-') {
        appendKey(e.key);
      } else if (e.key === 'Backspace') {
        appendKey('del');
      } else if (e.key === 'Enter') {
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
    <div className="flex flex-col justify-between min-h-full">
      {/* Top Form Area */}
      <div className="px-4 pt-2 pb-3 space-y-3.5">
        {/* 1. Clean Top Mode Tabs (支出 · 收入) + Manage Category Pill */}
        <div className="flex items-center justify-between border-b border-[#EFE7DC] pb-2">
          <div className="flex items-center gap-6" role="tablist" aria-label="记账类型">
            {(
              [
                { id: 'expense', label: '支出' },
                { id: 'income', label: '收入' },
              ] as const
            ).map((opt) => {
              const isActive = type === opt.id;
              return (
                <button
                  key={opt.id}
                  type="button"
                  role="tab"
                  aria-selected={isActive}
                  onClick={() => handleTypeSwitch(opt.id)}
                  className={`relative pb-1.5 text-[14.5px] transition-colors whitespace-nowrap ${
                    isActive
                      ? 'font-semibold text-[#332B25]'
                      : 'font-normal text-[#968B81] hover:text-[#5C5249]'
                  }`}
                >
                  {opt.label}
                  {isActive && (
                    <span
                      className="absolute left-1/2 -translate-x-1/2 bottom-0 w-5 h-[3px] rounded-full transition-all"
                      style={{ backgroundColor: accentBorderColor }}
                    />
                  )}
                </button>
              );
            })}
          </div>

          <button
            type="button"
            onClick={() => onOpenCategoryManager(type)}
            className="h-7 px-2.5 rounded-full bg-[#F5EFE6] text-[11px] font-medium text-[#7D7268] inline-flex items-center gap-1 hover:bg-[#ECE3D6] hover:text-[#332B25] transition-colors whitespace-nowrap"
          >
            <Settings2 className="w-3 h-3 stroke-[1.9]" />
            <span>自定义</span>
          </button>
        </div>

        {/* 2. Large Clean Left-Aligned Amount Display with Crisp Hairline */}
        <div
          className="pt-2 pb-2.5 border-b-[1.5px] transition-colors"
          style={{ borderBottomColor: accentBorderColor }}
        >
          <div className="flex items-baseline justify-between gap-2">
            <div className="flex items-baseline gap-1 min-w-0">
              <span className="text-[20px] font-medium text-[#9E9388]">¥</span>
              <span
                className={`font-serif-num text-[38px] leading-none font-semibold tracking-[-0.02em] truncate ${
                  exprStr === ''
                    ? 'text-[#CFC5B9]'
                    : type === 'income'
                    ? 'text-[#4E8A74]'
                    : 'text-[#332B25]'
                }`}
              >
                {displayAmount}
              </span>
            </div>

            {hasOperator && Number.isFinite(computedAmount) && computedAmount > 0 && (
              <span className="text-[12px] text-[#968B81] tabular-nums shrink-0">
                = ¥{formatCurrency(computedAmount)}
              </span>
            )}
          </div>
        </div>

        {/* 3. Clean Breathable Form Rows */}
        <div className="warm-card rounded-[20px] overflow-hidden divide-y divide-[#F2ECE2]">
          {/* Row A: Category Picker Trigger */}
          <button
            type="button"
            onClick={() => {
              setCategoryQuery('');
              setCategorySearchOpen(false);
              setCategoryPickerOpen(true);
            }}
            className="w-full min-h-[52px] px-4 py-2.5 flex items-center justify-between gap-3 text-left hover:bg-[#FAF6F0] active:bg-[#F3ECE2] transition-colors"
          >
            <div className="flex items-center gap-3 min-w-0">
              <LayoutGrid className="w-4 h-4 text-[#9E9388] stroke-[1.75] shrink-0" />
              <span className="text-[13px] text-[#8E8379] shrink-0 w-9">分类</span>
              <div className="flex items-center gap-2 min-w-0">
                <span
                  className={`w-7 h-7 rounded-[9px] ${activeCatMeta.tintBg} flex items-center justify-center shrink-0`}
                >
                  <WarmCategoryIcon iconId={activeCatMeta.iconId} className="w-[18px] h-[18px]" />
                </span>
                <span className="text-[13.5px] font-medium text-[#332B25] truncate">
                  {activeCatMeta.label}
                </span>
              </div>
            </div>
            <ChevronRight className="w-4 h-4 text-[#B4A99E] shrink-0" />
          </button>

          <div className="min-h-[50px] px-4 py-2.5 flex items-center gap-3 text-[13px]"><Wallet className="w-4 h-4 text-[#9E9388]"/><span className="text-[#8E8379] shrink-0 w-9">账户</span><select aria-label="支付账户（选填，联动余额）" className="flex-1 bg-transparent" value={accountId} onChange={e=>setAccountId(e.target.value)}><option value="">不指定</option>{accounts.map(a=><option value={a.id} key={a.id}>{a.name}</option>)}</select></div>
          {/* Row C: Time / Date Selector */}
          <div className="min-h-[50px] px-4 py-2.5 flex items-center justify-between gap-2">
            <div className="flex items-center gap-3 min-w-0">
              <Calendar className="w-4 h-4 text-[#9E9388] stroke-[1.75] shrink-0" />
              <span className="text-[13px] text-[#8E8379] shrink-0 w-9">时间</span>
              <span className="text-[13.5px] text-[#332B25] tabular-nums truncate">
                {customDate||DATE_OPTIONS[dateIdx].fullLabel}
              </span>
            </div>

            <div className="inline-flex items-center gap-1 shrink-0">
              <input aria-label="选择日期" type="date" value={customDate||DATE_OPTIONS[dateIdx].dateKey} onChange={e=>setCustomDate(e.target.value)} className="max-w-[28px] text-transparent"/>
              {DATE_OPTIONS.map((d, idx) => (
                <button
                  key={d.dateKey}
                  type="button"
                  onClick={() => {setCustomDate("");setDateIdx(idx)}}
                  className={`px-2 py-0.5 rounded-[7px] text-[11px] font-medium transition-colors whitespace-nowrap ${
                    dateIdx === idx
                      ? 'bg-[#3A312B] text-[#FFFDF9]'
                      : 'bg-[#F5EFE6] text-[#8C8279] hover:text-[#332B25]'
                  }`}
                >
                  {d.shortLabel}
                </button>
              ))}
            </div>
          </div>

          {/* Row D: Note / Title Inline Input */}
          <div className="min-h-[50px] px-4 py-2.5 flex items-center gap-3">
            <FileText className="w-4 h-4 text-[#9E9388] stroke-[1.75] shrink-0" />
            <span className="text-[13px] text-[#8E8379] shrink-0 w-9">备注</span>
            <input
              type="text"
              maxLength={40}
              value={note}
              onChange={(e) => setNote(e.target.value)}
              placeholder="写一句备注或名称..."
              className="flex-1 min-w-0 bg-transparent text-[13.5px] text-[#332B25] placeholder:text-[#BDB3A8] focus:outline-none"
            />
          </div>
        </div>

        {/* 4. Soft Tag Pills Row (Member & Shared/Personal) */}
        <div className="flex items-center justify-between gap-2 px-0.5">
          <div className="flex items-center gap-1.5">
            {(
              [
                { id: 'lan', label: 'Lan', dot: '#C8645E' },
                { id: 'peter', label: 'Peter', dot: '#537391' },
              ] as const
            ).map((m) => (
              <button
                key={m.id}
                type="button"
                onClick={() => setMemberId(m.id)}
                className={`h-8 px-3 rounded-full text-[12px] font-medium inline-flex items-center gap-1.5 transition-all whitespace-nowrap ${
                  memberId === m.id
                    ? 'bg-[#3A312B] text-[#FFFDF9] shadow-xs'
                    : 'bg-[#EFE8DD]/85 text-[#756A60] hover:bg-[#E7DED0]'
                }`}
              >
                <span
                  className="w-1.5 h-1.5 rounded-full"
                  style={{ backgroundColor: m.dot }}
                />
                <span>{m.label}</span>
              </button>
            ))}
          </div>

          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => setIsShared(true)}
              className={`h-8 px-3 rounded-full text-[12px] font-medium transition-all whitespace-nowrap ${
                isShared
                  ? 'bg-[#FAEEEE] text-[#C8645E] ring-1 ring-[#C8645E]/35'
                  : 'bg-[#EFE8DD]/85 text-[#756A60]'
              }`}
            >
              共同
            </button>
            <button
              type="button"
              onClick={() => setIsShared(false)}
              className={`h-8 px-3 rounded-full text-[12px] font-medium transition-all whitespace-nowrap ${
                !isShared
                  ? 'bg-[#EEF3F7] text-[#537391] ring-1 ring-[#537391]/35'
                  : 'bg-[#EFE8DD]/85 text-[#756A60]'
              }`}
            >
              个人
            </button>
          </div>
        </div>
      </div>

      {/* 5. Tactile iOS Calculator Numeric Keypad */}
      <div className="px-3 pb-3 pt-2 bg-[#F4EEE4]/80 border-t border-[#EAE0D2]">
        <div className="grid grid-cols-4 gap-2">
          {['7', '8', '9'].map((k) => (
            <KeyButton key={k} label={k} onClick={() => appendKey(k)} />
          ))}
          <KeyButton label="−" variant="op" onClick={() => appendKey('-')} />

          {['4', '5', '6'].map((k) => (
            <KeyButton key={k} label={k} onClick={() => appendKey(k)} />
          ))}
          <KeyButton label="+" variant="op" onClick={() => appendKey('+')} />

          {['1', '2', '3'].map((k) => (
            <KeyButton key={k} label={k} onClick={() => appendKey(k)} />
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
                : 'bg-[#E3D9CB] text-[#A49A90] cursor-not-allowed'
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
            className="h-[48px] rounded-[13px] bg-[#FFFDF9] border border-[#E8DED0] shadow-[0_1px_2px_rgba(61,51,42,0.04)] flex items-center justify-center text-[#6E645C] hover:bg-[#FAF5EE] active:scale-[0.96] active:bg-[#EFE7DC] transition-all select-none"
          >
            <Delete className="w-[19px] h-[19px] stroke-[1.8]" />
          </button>
        </div>
      </div>

      {/* === SLIDE-UP CATEGORY PICKER SHEET === */}
      {categoryPickerOpen && (
        <BottomSheet label="选择分类" onClose={() => setCategoryPickerOpen(false)}>

          <div className="relative z-10 w-full max-w-[460px] max-h-[76%] flex flex-col bg-[#FFFDF9] rounded-t-[28px] px-5 pt-2.5 pb-[max(1.5rem,env(safe-area-inset-bottom))] shadow-2xl border-t border-[#EAE1D5] animate-sheet-up">
            <div className="w-9 h-1 rounded-full bg-[#DFD7CB] mx-auto mb-3 shrink-0" />

            <div className="flex items-center justify-between pb-3 border-b border-[#F2ECE2] shrink-0">
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => {
                    setCategoryPickerOpen(false);
                    onOpenCategoryManager(type);
                  }}
                  aria-label="新增或管理分类"
                  className="h-8 px-2.5 rounded-[10px] bg-[#F5EFE6] text-[#5C5249] text-[11.5px] font-medium inline-flex items-center gap-1 hover:bg-[#ECE3D6] transition-colors"
                >
                  <Plus className="w-3.5 h-3.5 stroke-[2]" />
                  <span>管理分类</span>
                </button>

                <button
                  type="button"
                  onClick={() => {
                    setCategorySearchOpen((v) => !v);
                    if (categorySearchOpen) setCategoryQuery('');
                  }}
                  aria-label="搜索分类"
                  className={`w-8 h-8 rounded-[10px] flex items-center justify-center transition-colors ${
                    categorySearchOpen
                      ? 'bg-[#3A312B] text-[#FFFDF9]'
                      : 'bg-[#F5EFE6] text-[#6E645C] hover:text-[#332B25]'
                  }`}
                >
                  <Search className="w-3.5 h-3.5 stroke-[1.9]" />
                </button>
              </div>

              <button
                type="button"
                onClick={() => setCategoryPickerOpen(false)}
                aria-label="收起分类选择"
                className="w-8 h-8 rounded-full flex items-center justify-center text-[#8C8279] hover:bg-[#F3EEE6] transition-colors"
              >
                <ChevronDown className="w-5 h-5 stroke-[1.8]" />
              </button>
            </div>

            {categorySearchOpen && (
              <div className="mt-3 flex items-center gap-2 rounded-[11px] bg-[#FAF6F0] border border-[#EAE0D2] px-3 h-9 shrink-0">
                <Search className="w-3.5 h-3.5 text-[#968B81] shrink-0" />
                <input
                  type="text"
                  value={categoryQuery}
                  onChange={(e) => setCategoryQuery(e.target.value)}
                  placeholder="搜索分类名称..."
                  autoFocus
                  className="w-full bg-transparent text-[12.5px] text-[#332B25] placeholder:text-[#B0A69B] focus:outline-none"
                />
                {categoryQuery && (
                  <button
                    type="button"
                    onClick={() => setCategoryQuery('')}
                    aria-label="清空"
                    className="text-[#968B81]"
                  >
                    <X className="w-3.5 h-3.5" />
                  </button>
                )}
              </div>
            )}

            <div className="mt-3.5 overflow-y-auto overscroll-contain no-scrollbar space-y-4">
              <div>
                <div className="text-[11.5px] text-[#968B81] mb-2.5 px-0.5">
                  {type === 'expense' ? '支出分类' : '收入分类'}（{filteredPickerCategories.length}）
                </div>

                {filteredPickerCategories.length === 0 ? (
                  <div className="py-8 text-center text-[12px] text-[#9E9388]">
                    没有找到匹配的分类
                  </div>
                ) : (
                  <div className="grid grid-cols-4 gap-2">
                    {filteredPickerCategories.map((meta) => {
                      const isSelected = category === meta.id;
                      return (
                        <button
                          key={meta.id}
                          type="button"
                          onClick={() => {
                            setCategory(meta.id);
                            setCategoryPickerOpen(false);
                          }}
                          className={`py-2.5 px-1.5 rounded-[15px] flex flex-col items-center justify-center gap-1.5 transition-all ${
                            isSelected
                              ? 'bg-[#FAF3EB] ring-1.5 ring-[#C8645E]'
                              : 'hover:bg-[#FAF6F0]'
                          }`}
                        >
                          <div
                            className={`w-10 h-10 rounded-[13px] ${meta.tintBg} flex items-center justify-center`}
                          >
                            <WarmCategoryIcon iconId={meta.iconId} className="w-[23px] h-[23px]" />
                          </div>
                          <span
                            className={`text-[11.5px] truncate max-w-full ${
                              isSelected ? 'text-[#332B25] font-semibold' : 'text-[#6E645C]'
                            }`}
                          >
                            {meta.label}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            </div>
          </div>
        </BottomSheet>
      )}

      {/* === SLIDE-UP ACCOUNT PICKER SHEET === */}

    </div>
  );
};

const KeyButton: React.FC<{
  label: string;
  variant?: 'num' | 'op';
  onClick: () => void;
}> = ({ label, variant = 'num', onClick }) => (
  <button
    type="button"
    onClick={onClick}
    className={`h-[48px] rounded-[13px] border shadow-[0_1px_2px_rgba(61,51,42,0.04)] flex items-center justify-center font-medium tabular-nums active:scale-[0.96] transition-all select-none ${
      variant === 'op'
        ? 'bg-[#FAF5EE] border-[#E8DED0] text-[20px] text-[#6E645C] hover:bg-[#F3ECE2]'
        : 'bg-[#FFFDF9] border-[#E8DED0] text-[19px] text-[#332B25] hover:bg-[#FAF5EE] active:bg-[#EFE7DC]'
    }`}
  >
    {label}
  </button>
);
