import React, { useState } from 'react';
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
  onChangeBookName: (name: string) => void;
  onChangeHomeHeadline: (headline: string) => void;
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
    setEditingField(field);
    setDraftValue(field === 'book' ? bookName : homeHeadline);
  };

  const commitEdit = () => {
    const trimmed = draftValue.trim();
    if (trimmed) {
      if (editingField === 'book') onChangeBookName(trimmed);
      if (editingField === 'headline') onChangeHomeHeadline(trimmed);
    }
    setEditingField(null);
  };


  return (
    <div className="px-4 pt-2 pb-6 space-y-4">
      {/* Group 1: 生活预算与分类 */}
      <section aria-label="生活预算与分类">
        <div className="px-1.5 mb-1.5 text-[11px] font-medium text-[#988E84]">
          生活预算与分类
        </div>
        <div className="warm-card rounded-[20px] overflow-hidden divide-y divide-[#F2ECE2]">
          {/* 分类管理 */}
          <button
            type="button"
            onClick={onOpenCategoryManager}
            className="w-full min-h-[54px] px-4 py-3 flex items-center justify-between gap-3 text-left hover:bg-[#FAF6F0] active:bg-[#F3ECE2] transition-colors"
          >
            <div className="flex items-center gap-3">
              <div className="w-8 h-8 rounded-[10px] bg-[#FAEEEE] text-[#C8645E] flex items-center justify-center shrink-0">
                <Tag className="w-4 h-4 stroke-[1.8]" />
              </div>
              <span className="text-[13.5px] font-medium text-[#332B25]">分类管理</span>
            </div>
            <div className="flex items-center gap-1 text-[12px] text-[#968B81] tabular-nums">
              <span>
                支出 {expenseCount} · 收入 {incomeCount}
              </span>
              <ChevronRight className="w-4 h-4 stroke-[1.7] text-[#B4A99E]" />
            </div>
          </button>

          {/* 账户管理 */}
          <button
            type="button"
            onClick={() => onOpenWallet('lan')}
            className="w-full min-h-[54px] px-4 py-3 flex items-center justify-between gap-3 text-left hover:bg-[#FAF6F0] active:bg-[#F3ECE2] transition-colors"
          >
            <div className="flex items-center gap-3">
              <div className="w-8 h-8 rounded-[10px] bg-[#EEF3F7] text-[#537391] flex items-center justify-center shrink-0">
                <Wallet className="w-4 h-4 stroke-[1.8]" />
              </div>
              <span className="text-[13.5px] font-medium text-[#332B25]">真实账户</span>
            </div>
            <div className="flex items-center gap-1 text-[12px] text-[#968B81] tabular-nums">
              <span>{accountCount} 个账户</span>
              <ChevronRight className="w-4 h-4 stroke-[1.7] text-[#B4A99E]" />
            </div>
          </button>

          {/* Lan 预算与卡面 */}
          <div className="px-4 py-3 flex items-center justify-between gap-2">
            <div className="flex items-center gap-2.5 min-w-0">
              <div className="w-8 h-8 rounded-[10px] bg-[#FAEEEE] text-[#C8645E] flex items-center justify-center shrink-0">
                <SilkHeartMark className="w-4 h-4" />
              </div>
              <div className="min-w-0">
                <div className="text-[13.5px] font-medium text-[#332B25]">Lan</div>
                <div className="text-[11px] text-[#968B81] tabular-nums">
                  月预算 ¥{formatCurrency(lanWallet.monthlyBudget)}
                </div>
              </div>
            </div>

            <div className="flex items-center gap-1.5 shrink-0">
              <button
                type="button"
                onClick={() => onOpenBgPicker('lan')}
                className="h-8 px-2.5 rounded-[9px] bg-[#F5EFE6] text-[#5C5249] text-[11.5px] font-medium inline-flex items-center gap-1 hover:bg-[#ECE3D6] transition-colors"
              >
                <ImageIcon className="w-3 h-3 stroke-[1.8]" />
                <span>卡面</span>
              </button>
              <button
                type="button"
                onClick={() => onOpenBudgetEditor('lan')}
                className="h-8 px-2.5 rounded-[9px] bg-[#F5EFE6] text-[#5C5249] text-[11.5px] font-medium inline-flex items-center gap-1 hover:bg-[#ECE3D6] transition-colors"
              >
                <SlidersHorizontal className="w-3 h-3 stroke-[1.8]" />
                <span>预算</span>
              </button>
            </div>
          </div>

          {/* Peter 预算与卡面 */}
          <div className="px-4 py-3 flex items-center justify-between gap-2">
            <div className="flex items-center gap-2.5 min-w-0">
              <div className="w-8 h-8 rounded-[10px] bg-[#EEF3F7] text-[#537391] flex items-center justify-center shrink-0">
                <MinimalSpiderMark className="w-4 h-4" />
              </div>
              <div className="min-w-0">
                <div className="text-[13.5px] font-medium text-[#332B25]">Peter</div>
                <div className="text-[11px] text-[#968B81] tabular-nums">
                  月预算 ¥{formatCurrency(peterWallet.monthlyBudget)}
                </div>
              </div>
            </div>

            <div className="flex items-center gap-1.5 shrink-0">
              <button
                type="button"
                onClick={() => onOpenBgPicker('peter')}
                className="h-8 px-2.5 rounded-[9px] bg-[#F5EFE6] text-[#5C5249] text-[11.5px] font-medium inline-flex items-center gap-1 hover:bg-[#ECE3D6] transition-colors"
              >
                <ImageIcon className="w-3 h-3 stroke-[1.8]" />
                <span>卡面</span>
              </button>
              <button
                type="button"
                onClick={() => onOpenBudgetEditor('peter')}
                className="h-8 px-2.5 rounded-[9px] bg-[#F5EFE6] text-[#5C5249] text-[11.5px] font-medium inline-flex items-center gap-1 hover:bg-[#ECE3D6] transition-colors"
              >
                <SlidersHorizontal className="w-3 h-3 stroke-[1.8]" />
                <span>预算</span>
              </button>
            </div>
          </div>

          {/* 月度起始日 */}
          <div className="px-4 py-3 flex items-center justify-between gap-2">
            <span className="text-[13.5px] font-medium text-[#332B25]">月度起始日</span>
            <div className="inline-flex items-center p-0.5 rounded-[9px] bg-[#F3EEE6]">
              {[1, 15, 25].map((day) => (
                <button
                  key={day}
                  type="button"
                  onClick={() => onChangeMonthStartDay(day)}
                  className={`px-2.5 py-1 text-[11px] font-medium rounded-[7px] tabular-nums transition-all whitespace-nowrap ${
                    monthStartDay === day
                      ? 'bg-[#FFFDF9] text-[#332B25] shadow-[0_1px_2px_rgba(61,51,42,0.08)]'
                      : 'text-[#8C8279] hover:text-[#332B25]'
                  }`}
                >
                  每月{day}日
                </button>
              ))}
            </div>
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
          <div className="min-h-[52px] px-4 py-3 flex items-center justify-between gap-3">
            <span className="text-[13.5px] font-medium text-[#332B25] shrink-0">账本名称</span>
            {editingField === 'book' ? (
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  commitEdit();
                }}
                className="flex items-center gap-1.5 flex-1 justify-end"
              >
                <input
                  type="text"
                  maxLength={12}
                  value={draftValue}
                  onChange={(e) => setDraftValue(e.target.value)}
                  onBlur={commitEdit}
                  autoFocus
                  className="w-36 text-right bg-[#F5EFE6] px-2.5 py-1 rounded-[8px] text-[13px] text-[#332B25] focus:outline-none"
                />
                <button
                  type="submit"
                  onMouseDown={(e) => e.preventDefault()}
                  aria-label="保存账本名称"
                  className="w-7 h-7 rounded-full bg-[#3A312B] text-[#FFFDF9] flex items-center justify-center"
                >
                  <Check className="w-3.5 h-3.5" />
                </button>
              </form>
            ) : (
              <button
                type="button"
                onClick={() => startEditing('book')}
                className="flex items-center gap-1 text-[12.5px] text-[#8E8379] hover:text-[#332B25] truncate"
              >
                <span className="truncate">{bookName}</span>
                <ChevronRight className="w-4 h-4 stroke-[1.7] text-[#B4A99E] shrink-0" />
              </button>
            )}
          </div>

          <div className="min-h-[52px] px-4 py-3 flex items-center justify-between gap-3">
            <span className="text-[13.5px] font-medium text-[#332B25] shrink-0">首页标语</span>
            {editingField === 'headline' ? (
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  commitEdit();
                }}
                className="flex items-center gap-1.5 flex-1 justify-end"
              >
                <input
                  type="text"
                  maxLength={24}
                  value={draftValue}
                  onChange={(e) => setDraftValue(e.target.value)}
                  onBlur={commitEdit}
                  autoFocus
                  className="w-44 text-right bg-[#F5EFE6] px-2.5 py-1 rounded-[8px] text-[13px] text-[#332B25] focus:outline-none"
                />
                <button
                  type="submit"
                  onMouseDown={(e) => e.preventDefault()}
                  aria-label="保存首页标语"
                  className="w-7 h-7 rounded-full bg-[#3A312B] text-[#FFFDF9] flex items-center justify-center"
                >
                  <Check className="w-3.5 h-3.5" />
                </button>
              </form>
            ) : (
              <button
                type="button"
                onClick={() => startEditing('headline')}
                className="flex items-center gap-1 text-[12.5px] text-[#8E8379] hover:text-[#332B25] min-w-0"
              >
                <span className="truncate max-w-[175px]">{homeHeadline}</span>
                <ChevronRight className="w-4 h-4 stroke-[1.7] text-[#B4A99E] shrink-0" />
              </button>
            )}
          </div>
        </div>
      </section>

      {/* Group 4: 数据 */}
      <section aria-label="数据管理">
        <div className="px-1.5 mb-1.5 text-[11px] font-medium text-[#988E84]">数据</div>
        <div className="warm-card rounded-[20px] overflow-hidden divide-y divide-[#F2ECE2]">
          <button
            type="button"
            onClick={onExportData}
            className="w-full min-h-[50px] px-4 py-3 flex items-center justify-between text-left hover:bg-[#FAF6F0] active:bg-[#F3ECE2] transition-colors"
          >
            <div className="flex items-center gap-2.5">
              <Download className="w-4 h-4 stroke-[1.8] text-[#8C8279]" />
              <span className="text-[13.5px] font-medium text-[#332B25]">导出账本备份</span><span className="text-[10px] text-[#968B81]">零钱小票由 Peter 钱包保存</span>
            </div>
            <ChevronRight className="w-4 h-4 stroke-[1.7] text-[#B4A99E]" />
          </button>

          <button
            type="button"
            onClick={onImportData}
            className="w-full min-h-[50px] px-4 py-3 flex items-center justify-between text-left hover:bg-[#FAF6F0] active:bg-[#F3ECE2] transition-colors"
          >
            <div className="flex items-center gap-2.5">
              <Upload className="w-4 h-4 stroke-[1.8] text-[#8C8279]" />
              <span className="text-[13.5px] font-medium text-[#332B25]">导入账本备份</span>
            </div>
            <ChevronRight className="w-4 h-4 stroke-[1.7] text-[#B4A99E]" />
          </button>


        </div>
      </section>

      <div className="pt-2 text-center text-[11px] text-[#ABA096]">
        {bookName} · Lan &amp; Peter
      </div>
    </div>
  );
};
