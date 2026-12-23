import React from 'react';
import { ChevronRight } from 'lucide-react';
import { formatCurrency } from '../ledger/ledger';
import {
  CategoryMeta,
  MemberId,
  TransactionCategory,
  TransactionItem,
  WalletProfile,
} from '../types/ledger';
import { CoupleSpendingChart } from './CoupleSpendingChart';
import { DualWalletCard } from './DualWalletCard';
import { WarmCategoryIcon } from './HandDrawnIcons';
import { MonthlyCategorySection } from './MonthlyCategorySection';
import {EditableHeadline} from './EditableHeadline';
import { PeriodSummaryCard } from './PeriodSummaryCard';

interface HomePageProps {
  homeHeadline: string;
  onChangeHomeHeadline: (next: string) => void;
  lanWallet: WalletProfile;
  peterWallet: WalletProfile;
  activeCardSide: MemberId;
  categories: CategoryMeta[];
  transactions: TransactionItem[];
  todayApiCost: number;
  dailyApiLimit: number;
  onFlipCard: () => void;
  onSelectCardSide: (side: MemberId) => void;
  onOpenBgPicker: (side: MemberId) => void;
  onOpenBudgetEditor: (side: MemberId) => void;
  onOpenWalletDetail: (side: MemberId) => void;
  onOpenApiBudget: () => void;
  onDrillDownCategory: (category: TransactionCategory, type: 'expense' | 'income') => void;
  onNavigateRecords: (period:string) => void;
}

export const HomePage: React.FC<HomePageProps> = ({
  homeHeadline,
  onChangeHomeHeadline,
  lanWallet,
  peterWallet,
  activeCardSide,
  categories,
  transactions,
  todayApiCost,
  dailyApiLimit,
  onFlipCard,
  onSelectCardSide,
  onOpenBgPicker,
  onOpenBudgetEditor,
  onOpenWalletDetail,
  onOpenApiBudget,
  onDrillDownCategory,
  onNavigateRecords,
}) => {
  const apiPct =
    dailyApiLimit > 0 ? Math.min(100, Math.round((todayApiCost / dailyApiLimit) * 100)) : 100;
  const apiOver = todayApiCost > dailyApiLimit;

  return (
    <div className="px-4 pt-2 pb-6 space-y-4">
      {/* Editable Warm Couple Title */}
      <div className="px-1">
        <EditableHeadline value={homeHeadline} onSave={onChangeHomeHeadline}/>
      </div>

      {/* 1. Shared Flippable Couple Wallet Card */}
      <DualWalletCard
        lanWallet={lanWallet}
        peterWallet={peterWallet}
        activeSide={activeCardSide}
        onFlip={onFlipCard}
        onSelectSide={onSelectCardSide}
        onOpenBgPicker={onOpenBgPicker}
        onOpenBudgetEditor={onOpenBudgetEditor}
        onOpenWalletDetail={onOpenWalletDetail}
      />

      {/* 2. Real-time Peter Daily API Spend Strip (At-a-glance live tracker) */}
      <button
        type="button"
        onClick={onOpenApiBudget}
        aria-label="查看 Peter 每日 API 费用与预算详情"
        className="w-full warm-card rounded-[18px] px-3.5 py-2.5 text-left hover:bg-[#FAF6F0] active:scale-[0.995] transition-all focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#95779E]/30"
      >
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="w-8 h-8 rounded-[10px] bg-[#F6EEF2] flex items-center justify-center shrink-0">
              <WarmCategoryIcon iconId="gem" className="w-[19px] h-[19px]" />
            </div>
            <div className="min-w-0">
              <div className="flex items-center gap-1.5">
                <span className="text-[12.5px] font-medium text-[#332B25] whitespace-nowrap">
                  今日 API 消耗
                </span>
                <span className="text-[10.5px] text-[#9E9388] tabular-nums whitespace-nowrap">
                </span>
              </div>
              <div className="mt-1.5 w-36 h-[4px] rounded-full bg-[#EFE7DC] overflow-hidden">
                <div
                  className="h-full rounded-full transition-all duration-300"
                  style={{
                    width: `${Math.max(6, apiPct)}%`,
                    backgroundColor: apiOver ? '#C8645E' : '#95779E',
                  }}
                />
              </div>
            </div>
          </div>

          <div className="flex items-center gap-1 shrink-0">
            <div className="text-right tabular-nums">
              <div
                className={`font-serif-num text-[15px] font-semibold leading-tight ${
                  apiOver ? 'text-[#C8645E]' : 'text-[#332B25]'
                }`}
              >
                ¥{formatCurrency(todayApiCost)}
              </div>
              <div className="text-[10px] text-[#9E9388]">
                日上限 ¥{formatCurrency(dailyApiLimit)}
              </div>
            </div>
            <ChevronRight className="w-4 h-4 text-[#B4A99E] stroke-[1.75]" />
          </div>
        </div>
      </button>

      {/* 3. Combined Period Summary (Live from Transactions) */}
      <PeriodSummaryCard
        transactions={transactions}
        onSelectPeriod={onNavigateRecords}
      />

      {/* 4. Interactive Dual-Person Spending Bar Chart (Live from Transactions) */}
      <CoupleSpendingChart transactions={transactions} />

      {/* 5. Monthly Categorized Expense & Income */}
      <MonthlyCategorySection
        categories={categories}
        transactions={transactions}
        onDrillDownCategory={onDrillDownCategory}
      />
    </div>
  );
};
