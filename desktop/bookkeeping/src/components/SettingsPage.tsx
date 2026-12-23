import React, { useRef, useState } from 'react';
import {
  Check,
  ChevronRight,
  Download,
  Image as ImageIcon,
  SlidersHorizontal,
  Tag,
  Upload,
  Wallet,
} from 'lucide-react';
import { formatCurrency } from '../ledger/ledger';
import { CategoryMeta, MemberId, WalletProfile } from '../types/ledger';
import { WarmCategoryIcon } from './HandDrawnIcons';
import { MinimalSpiderMark, SilkHeartMark } from './SpiderMotifs';

interface SettingsPageProps {
  bookName: string;
  homeHeadline: string;
  monthStartDay: number;
  categories: CategoryMeta[];
  lanWallet: WalletProfile;
  peterWallet: WalletProfile;
  todayApiCost: number;
  dailyApiLimit: number;
  accountCount: number;
  onChangeBookName: (name: string) => Promise<boolean>;
  onChangeHomeHeadline: (headline: string) => Promise<boolean>;
  onChangeMonthStartDay: (day: number) => void;
  onOpenCategoryManager: () => void;
  onOpenBgPicker: (side: MemberId) => void;
  onOpenBudgetEditor: (side: MemberId) => void;
  onOpenWallet: (side: MemberId) => void;
  onOpenApiBudget: () => void;
  onExportData: () => void;
  onImportData: () => void;
}

export const SettingsPage: React.FC<SettingsPageProps> = ({
  bookName,
  homeHeadline,
  monthStartDay,
  categories,
  lanWallet,
  peterWallet,
  todayApiCost,
  dailyApiLimit,
  accountCount,
  onChangeBookName,
  onChangeHomeHeadline,
  onChangeMonthStartDay,
  onOpenCategoryManager,
  onOpenBgPicker,
  onOpenBudgetEditor,
  onOpenWallet,
  onOpenApiBudget,
  onExportData,
  onImportData,
}) => {
  const [editingField, setEditingField] = useState<'book' | 'headline' | null>(null);
  const [draftValue, setDraftValue] = useState('');

  const expenseCount = categories.filter((c) => c.type === 'expense').length;
  const incomeCount = categories.filter((c) => c.type === 'income').length;

  const startEditing = (field: 'book' | 'headline') => {
    if(saving.current)return;
    setEditingField(field);
    setDraftValue(field === 'book' ? bookName : homeHeadline);
  };

  const saving=useRef(false),[pending,setPending]=useState(false);
  const commitEdit = async () => {
    if(saving.current||!editingField)return;
    const trimmed=draftValue.trim();
    if(!trimmed||trimmed===(editingField==='book'?bookName:homeHeadline)){setEditingField(null);return}
    saving.current=true;setPending(true);
    try{if(await (editingField==='book'?onChangeBookName(trimmed):onChangeHomeHeadline(trimmed)))setEditingField(null)}
    finally{saving.current=false;setPending(false)}
  };


  return (
    <div className="px-4 pt-2 pb-6 space-y-4">
      {/* Group 1: 生活预算与分类 */}
      <section aria-label="生活预算与分类">
        <div className="px-1.5 mb-1.5 text-[11px] font-medium text-[#988E84]">
          生活预算与分类
        </div>
        <div className="warm-card rounded-[20px] overflow-hidden divide-y divide-[#F2ECE2]">
          {[
            {icon:Tag,label:'分类管理',detail:'支出 '+expenseCount+' · 收入 '+incomeCount,theme:'bg-[#FAEEEE] text-[#C8645E]',action:onOpenCategoryManager},
            {icon:Wallet,label:'真实账户',detail:accountCount+' 个账户',theme:'bg-[#EEF3F7] text-[#537391]',action:()=>onOpenWallet('lan')}
          ].map(({icon:Icon,label,detail,theme,action})=>(
            <button key={label} type="button" onClick={action} className="w-full min-h-[54px] px-4 py-3 flex items-center justify-between gap-3 text-left hover:bg-[#FAF6F0] active:bg-[#F3ECE2] transition-colors">
              <div className="flex items-center gap-3">
                <div className={'w-8 h-8 rounded-[10px] flex items-center justify-center shrink-0 '+theme}><Icon className="w-4 h-4 stroke-[1.8]"/></div>
                <span className="text-[13.5px] font-medium text-[#332B25]">{label}</span>
              </div>
              <div className="flex items-center gap-1 text-[12px] text-[#968B81] tabular-nums">{detail}<ChevronRight className="w-4 h-4 stroke-[1.7] text-[#B4A99E]"/></div>
            </button>
          ))}
          {[
            {wallet:lanWallet,Icon:SilkHeartMark,theme:'bg-[#FAEEEE] text-[#C8645E]'},
            {wallet:peterWallet,Icon:MinimalSpiderMark,theme:'bg-[#EEF3F7] text-[#537391]'}
          ].map(({wallet,Icon,theme})=>(
            <div key={wallet.id} className="px-4 py-3 flex items-center justify-between gap-2">
              <div className="flex items-center gap-2.5 min-w-0">
                <div className={'w-8 h-8 rounded-[10px] flex items-center justify-center shrink-0 '+theme}><Icon className="w-4 h-4"/></div>
                <div className="min-w-0">
                  <div className="text-[13.5px] font-medium text-[#332B25]">{wallet.displayName}</div>
                  <div className="text-[11px] text-[#968B81] tabular-nums">月预算 ¥{formatCurrency(wallet.monthlyBudget)}</div>
                </div>
              </div>
              <div className="flex items-center gap-1.5 shrink-0">
                {[{Icon:ImageIcon,label:'卡面',action:onOpenBgPicker},{Icon:SlidersHorizontal,label:'预算',action:onOpenBudgetEditor}].map(({Icon,label,action})=>(
                  <button key={label} type="button" onClick={()=>action(wallet.id)} className="h-8 px-2.5 rounded-[9px] bg-[#F5EFE6] text-[#5C5249] text-[11.5px] font-medium inline-flex items-center gap-1 hover:bg-[#ECE3D6] transition-colors">
                    <Icon className="w-3 h-3 stroke-[1.8]"/><span>{label}</span>
                  </button>
                ))}
              </div>
            </div>
          ))}
          {/* 月度起始日 */}
          <div className="px-4 py-3 flex items-center justify-between gap-2">
            <span className="text-[13.5px] font-medium text-[#332B25]">月度起始日</span>
            <select aria-label="月度起始日" value={monthStartDay} onChange={e=>onChangeMonthStartDay(Number(e.target.value))} className="bg-[#F3EEE6] px-3 py-1 rounded-[9px] text-[12px] text-[#332B25]">
              {Array.from({length:28},(_,i)=>i+1).map(day=><option key={day} value={day}>每月{day}日</option>)}
            </select>
          </div>
        </div>
      </section>

      {/* Group 2: API 费用与预算 (Standalone Sub-Page Entry) */}
      <section aria-label="API 费用与预算">
        <div className="px-1.5 mb-1.5 text-[11px] font-medium text-[#988E84]">
          Agent 实时用量
        </div>
        <div className="warm-card rounded-[20px] overflow-hidden">
          <button
            type="button"
            onClick={onOpenApiBudget}
            className="w-full min-h-[58px] px-4 py-3 flex items-center justify-between gap-3 text-left hover:bg-[#FAF6F0] active:bg-[#F3ECE2] transition-colors"
          >
            <div className="flex items-center gap-3 min-w-0">
              <div className="w-8 h-8 rounded-[10px] bg-[#F6EEF2] flex items-center justify-center shrink-0">
                <WarmCategoryIcon iconId="gem" className="w-[19px] h-[19px]" />
              </div>
              <div className="min-w-0">
                <div className="text-[13.5px] font-medium text-[#332B25]">API 费用与预算</div>
                <div className="text-[11px] text-[#968B81] tabular-nums">
                  日上限 ¥{formatCurrency(dailyApiLimit)} · 模块额度与 Token 明细
                </div>
              </div>
            </div>
            <div className="flex items-center gap-1 shrink-0">
              <span className="font-serif-num text-[13.5px] font-semibold text-[#332B25] tabular-nums">
                ¥{formatCurrency(todayApiCost)}
              </span>
              <ChevronRight className="w-4 h-4 stroke-[1.7] text-[#B4A99E]" />
            </div>
          </button>
        </div>
      </section>

      {/* Group 3: 外观 */}
      <section aria-label="外观设置">
        <div className="px-1.5 mb-1.5 text-[11px] font-medium text-[#988E84]">外观</div>
        <div className="warm-card rounded-[20px] overflow-hidden divide-y divide-[#F2ECE2]">
          {([
            {id:'book',label:'账本名称',value:bookName,length:12,width:'w-36'},
            {id:'headline',label:'首页标语',value:homeHeadline,length:24,width:'w-44'}
          ] as const).map(({id,label,value,length,width})=>(
            <div key={id} className="min-h-[52px] px-4 py-3 flex items-center justify-between gap-3">
              <span className="text-[13.5px] font-medium text-[#332B25] shrink-0">{label}</span>
              {editingField===id?(
                <form onSubmit={e=>{e.preventDefault();commitEdit()}} className="flex items-center gap-1.5 flex-1 justify-end">
                  <input type="text" maxLength={length} value={draftValue} readOnly={pending} onChange={e=>setDraftValue(e.target.value)} onBlur={commitEdit} autoFocus
                    className={width+' text-right bg-[#F5EFE6] px-2.5 py-1 rounded-[8px] text-[13px] text-[#332B25] focus:outline-none'}/>
                  <button type="submit" disabled={pending} onMouseDown={e=>e.preventDefault()} aria-label={'保存'+label} className="w-7 h-7 rounded-full bg-[#3A312B] text-[#FFFDF9] flex items-center justify-center"><Check className="w-3.5 h-3.5"/></button>
                </form>
              ):(
                <button type="button" disabled={pending} onClick={()=>startEditing(id)} className="flex items-center gap-1 text-[12.5px] text-[#8E8379] hover:text-[#332B25] min-w-0">
                  <span className="truncate max-w-[175px]">{value}</span><ChevronRight className="w-4 h-4 stroke-[1.7] text-[#B4A99E] shrink-0"/>
                </button>
              )}
            </div>
          ))}
        </div>
      </section>

      {/* Group 4: 数据 */}
      <section aria-label="数据管理">
        <div className="px-1.5 mb-1.5 text-[11px] font-medium text-[#988E84]">数据</div>
        <div className="warm-card rounded-[20px] overflow-hidden divide-y divide-[#F2ECE2]">
          {[
            {icon:Download,label:'导出账本备份',action:onExportData,detail:'零钱小票由 Peter 钱包保存'},
            {icon:Upload,label:'导入账本备份',action:onImportData}
          ].map(({icon:Icon,label,action,detail})=>(
            <button key={label} type="button" onClick={action} className="w-full min-h-[50px] px-4 py-3 flex items-center justify-between text-left hover:bg-[#FAF6F0] active:bg-[#F3ECE2] transition-colors">
              <div className="flex items-center gap-2.5"><Icon className="w-4 h-4 stroke-[1.8] text-[#8C8279]"/><span className="text-[13.5px] font-medium text-[#332B25]">{label}</span>{detail&&<span className="text-[10px] text-[#968B81]">{detail}</span>}</div>
              <ChevronRight className="w-4 h-4 stroke-[1.7] text-[#B4A99E]"/>
            </button>
          ))}
        </div>
      </section>

      <div className="pt-2 text-center text-[11px] text-[#ABA096]">
        {bookName} · Lan &amp; Peter
      </div>
    </div>
  );
};
