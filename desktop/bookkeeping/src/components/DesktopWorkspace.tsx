import React, { useState } from 'react';
import {
  ChevronRight,
  Plus,
  Settings,
  Smartphone,
  X,
} from 'lucide-react';
import {EditableHeadline} from './EditableHeadline';
import {openBudget} from '../ledger/backend';
import { formatCurrency, currentMonthKey } from '../ledger/ledger';
import {
  CategoryMeta,
  MemberId,
  PeterReceiptItem,
  PeterWalletState,
  RealAccount,
  RecordsFilterState,
  TransactionCategory,
  TransactionItem,
  WalletProfile,
} from '../types/ledger';
import { AddRecordPage } from './AddRecordPage';
import { CoupleSpendingChart } from './CoupleSpendingChart';
import { DualWalletCard } from './DualWalletCard';
import { WarmCategoryIcon } from './HandDrawnIcons';
import { MonthlyCategorySection } from './MonthlyCategorySection';
import { PeriodSummaryCard } from './PeriodSummaryCard';
import { PeterSheetActionMode } from './PeterWalletSheets';
import { RecordsPage } from './RecordsPage';
import { ReportsPage } from './ReportsPage';
import { SettingsPage } from './SettingsPage';
import { WalletPage } from './WalletPage';

export type DesktopDrawerType = null | 'add' | 'settings';

interface DesktopWorkspaceProps {
  bookName: string;
  homeHeadline: string;
  monthStartDay: number;
  lanWallet: WalletProfile;
  peterWallet: WalletProfile;
  activeCardSide: MemberId;
  categories: CategoryMeta[];
  transactions: TransactionItem[];
  accounts: RealAccount[];
  peterWalletState: PeterWalletState;
  recordsFilter: RecordsFilterState;
  dailyApiLimit:number;
  todayApiCost: number;
  onChangeBookName: (name: string) => void;
  onChangeHomeHeadline: (next: string) => void;
  onChangeMonthStartDay: (day: number) => void;
  onFlipCard: () => void;
  onSelectCardSide: (side: MemberId) => void;
  onOpenBgPicker: (side: MemberId) => void;
  onOpenBudgetEditor: (side: MemberId) => void;
  onOpenCategoryManager: (type: 'expense' | 'income') => void;
  onSaveRecord: (item: TransactionItem) => Promise<boolean>;
  onChangeRecordsFilter: (next: RecordsFilterState) => void;
  onSelectTransaction: (tx: TransactionItem) => void;
  onPeterAction: (payload: {
    mode: PeterSheetActionMode;
    amount: number;
    title: string;
  }) => Promise<boolean>;
  onEditPeterReceipt: (updated: PeterReceiptItem) => Promise<boolean>;
  onDeletePeterReceipt: (id: string) => Promise<boolean>;
  onAddAccount: (account: RealAccount) => Promise<boolean>;
  onDeleteAccount:(id:string)=>Promise<boolean>;
  onExportData: () => void;
  onImportData: () => void;
  onSwitchToPhonePreview: () => void;
}

export const DesktopWorkspace: React.FC<DesktopWorkspaceProps> = ({
  bookName,
  homeHeadline,
  monthStartDay,
  lanWallet,
  peterWallet,
  activeCardSide,
  categories,
  transactions,
  accounts,
  peterWalletState,
  recordsFilter,
  dailyApiLimit,
  todayApiCost,
  onChangeBookName,
  onChangeHomeHeadline,
  onChangeMonthStartDay,
  onFlipCard,
  onSelectCardSide,
  onOpenBgPicker,
  onOpenBudgetEditor,
  onOpenCategoryManager,
  onSaveRecord,
  onChangeRecordsFilter,
  onSelectTransaction,
  onPeterAction,
  onEditPeterReceipt,
  onDeletePeterReceipt,
  onAddAccount,
  onDeleteAccount,
  onExportData,
  onImportData,
  onSwitchToPhonePreview,
}) => {
  const [centerMode, setCenterMode] = useState<'overview' | 'records' | 'reports'>('overview');
  const [drawer, setDrawer] = useState<DesktopDrawerType>(null);

  const handleDrillDownCategory = (
    category: TransactionCategory,
    type: 'expense' | 'income',
    monthKey?: string
  ) => {
    onChangeRecordsFilter({
      monthKey: monthKey ?? currentMonthKey(),
      member: 'all',
      type,
      category,
    });
    setCenterMode('records');
  };

  const walletProps={embedded:true,lanWallet,accounts,peterWalletState,todayApiCost,dailyApiLimit,onPeterAction,onEditPeterReceipt,onDeletePeterReceipt,onAddAccount,onDeleteAccount,onOpenApiBudget:openBudget,onChangeMember:()=>{}};
  const apiOver = todayApiCost > dailyApiLimit;

  return (
    <div className="relative h-dvh w-full bg-[#F9F6F0] flex flex-col overflow-hidden">
      {/* Slim Editorial Top Bar — Single-Page Panoramic MCP Header */}
      <header className="shrink-0 z-30 h-[62px] bg-[#F9F6F0]/92 backdrop-blur-xl border-b border-[#EAE1D4]">
        <div className="max-w-[1400px] h-full mx-auto px-6 flex items-center justify-between gap-4">
          {/* Left: Book Name & Editable Couple Headline */}
          <div className="flex items-center gap-3 min-w-0">
            <span className="text-[16px] font-semibold text-[#332B25] tracking-[-0.015em] whitespace-nowrap">
              {bookName}
            </span>
            <span className="h-3.5 w-px bg-[#DFD5C7]" aria-hidden="true" />
            <EditableHeadline compact value={homeHeadline} onSave={onChangeHomeHeadline}/>
          </div>

          {/* Right: Live API Pill + Quick Add + Phone Preview Toggle + Settings */}
          <div className="flex items-center gap-2.5 shrink-0">
            {/* Live Today API Cost Pill */}
            <button
              type="button"
              onClick={openBudget}
              className="h-9 pl-2.5 pr-3 rounded-full bg-[#FFFDF9] border border-[#EAE0D2] shadow-[0_2px_8px_-4px_rgba(61,51,42,0.1)] inline-flex items-center gap-2 hover:bg-[#FAF6F0] active:scale-[0.98] transition-all"
            >
              <WarmCategoryIcon iconId="gem" className="w-[17px] h-[17px]" />
              <span className="text-[12px] text-[#7D7268] whitespace-nowrap">今日 API</span>
              <span
                className={`font-serif-num text-[14px] font-semibold tabular-nums ${
                  apiOver ? 'text-[#C8645E]' : 'text-[#332B25]'
                }`}
              >
                ¥{formatCurrency(todayApiCost)}
              </span>
              <span className="text-[11px] text-[#9E9388] hidden xl:inline"> / ¥{formatCurrency(dailyApiLimit)}</span>
              <ChevronRight className="w-3.5 h-3.5 text-[#B4A99E]" />
            </button>

            {/* Primary Quick Add Record Button */}
            <button
              type="button"
              onClick={() => setDrawer('add')}
              className="h-9 px-4 rounded-full bg-[#3A312B] text-[#FFFDF9] text-[12.5px] font-medium inline-flex items-center gap-1.5 hover:bg-[#4D423A] active:scale-[0.98] shadow-[0_6px_16px_-6px_rgba(58,49,43,0.4)] transition-all whitespace-nowrap"
            >
              <Plus className="w-4 h-4 stroke-[2.2]" />
              <span>记一笔</span>
            </button>

            {/* Switch to iPhone 14 Pro Max Preview */}
            <button
              type="button"
              onClick={onSwitchToPhonePreview}
              aria-label="切换到手机预览"
              className="h-9 px-3 rounded-full bg-[#EFE8DD] text-[#5C5249] text-[12px] font-medium inline-flex items-center gap-1.5 hover:bg-[#E6DDD0] hover:text-[#332B25] transition-colors whitespace-nowrap"
            >
              <Smartphone className="w-3.5 h-3.5 stroke-[1.8]" />
              <span>手机预览</span>
            </button>

            {/* Settings Gear */}
            <button
              type="button"
              onClick={() => setDrawer('settings')}
              aria-label="打开设置"
              className="w-9 h-9 rounded-full bg-[#FFFDF9] border border-[#EAE0D2] text-[#6E645C] flex items-center justify-center hover:bg-[#FAF6F0] hover:text-[#332B25] active:scale-95 transition-all"
            >
              <Settings className="w-[17.5px] h-[17.5px] stroke-[1.75]" />
            </button>
          </div>
        </div>
      </header>

      {/* Single-Page Panoramic 3-Column Workspace (Independent gentle scrolling per column) */}
      <div className="flex-1 min-h-0 overflow-hidden">
        <div className="max-w-[1400px] h-full mx-auto px-6 py-5 grid grid-cols-12 gap-5">
          {/* LEFT COLUMN: Dual Flip Card + Period Summary + Lan Real Accounts */}
          <aside className="col-span-4 xl:col-span-3 h-full overflow-y-auto overscroll-contain no-scrollbar space-y-4 pb-8">
            <DualWalletCard
              lanWallet={lanWallet}
              peterWallet={peterWallet}
              activeSide={activeCardSide}
              onFlip={onFlipCard}
              onSelectSide={onSelectCardSide}
              onOpenBgPicker={onOpenBgPicker}
              onOpenBudgetEditor={onOpenBudgetEditor}
              onOpenWalletDetail={(side) => {
                onSelectCardSide(side);
              }}
            />

            <PeriodSummaryCard
              transactions={transactions}
              onSelectPeriod={(period)=>{onChangeRecordsFilter({monthKey:period,member:"all",type:"all",category:"all"});setCenterMode("records")}}
            />

            <WalletPage {...walletProps} activeMember="lan" />
          </aside>

          {/* CENTER COLUMN: Switchable Overview (Trends + Category Breakdown) / Records / Reports */}
          <main className="col-span-4 xl:col-span-5 h-full flex flex-col min-h-0">
            {/* Sleek Inline Switcher */}
            <div className="shrink-0 mb-3.5 flex items-center justify-between gap-2">
              <div
                className="inline-flex items-center p-1 rounded-[13px] bg-[#EFE8DD]"
                role="tablist"
                aria-label="主视图切换"
              >
                {(
                  [
                    { id: 'overview', label: '本月总览' },
                    { id: 'records', label: '双人流水' },
                    { id: 'reports', label: '收支报表' },
                  ] as const
                ).map((tab) => (
                  <button
                    key={tab.id}
                    type="button"
                    role="tab"
                    aria-selected={centerMode === tab.id}
                    onClick={() => setCenterMode(tab.id)}
                    className={`px-4 py-1.5 rounded-[10px] text-[12.5px] font-medium transition-all whitespace-nowrap ${
                      centerMode === tab.id
                        ? 'bg-[#FFFDF9] text-[#332B25] shadow-[0_1px_4px_rgba(61,51,42,0.08)]'
                        : 'text-[#8C8279] hover:text-[#332B25]'
                    }`}
                  >
                    {tab.label}
                  </button>
                ))}
              </div>

              <span className="text-[11.5px] text-[#968B81] tabular-nums">{new Date().toLocaleDateString("zh-CN",{year:"numeric",month:"long"})}</span>
            </div>

            {/* Center Scrollable Content */}
            <div className="flex-1 min-h-0 overflow-y-auto overscroll-contain no-scrollbar pb-8">
              {centerMode === 'overview' && (
                <div className="space-y-4">
                  <CoupleSpendingChart transactions={transactions} />
                  <MonthlyCategorySection
                    categories={categories}
                    transactions={transactions}
                    onDrillDownCategory={(cat, t) => handleDrillDownCategory(cat, t)}
                  />
                </div>
              )}

              {centerMode === 'records' && (
                <div className="-mx-4">
                  <RecordsPage
                    categories={categories}
                    transactions={transactions}
                    filter={recordsFilter}
                    onChangeFilter={onChangeRecordsFilter}
                    onSelectTransaction={onSelectTransaction}
                  />
                </div>
              )}

              {centerMode === 'reports' && (
                <div className="-mx-4">
                  <ReportsPage
                    categories={categories}
                    transactions={transactions}
                    onDrillDownCategory={(mKey, cat, t) =>
                      handleDrillDownCategory(cat, t, mKey)
                    }
                    onSelectTransaction={onSelectTransaction}
                  />
                </div>
              )}
            </div>
          </main>

          {/* RIGHT COLUMN: Peter's Complete Pocket Wallet (Reward/Spend/Fine, Piggy Bank & Receipts) */}
          <aside className="col-span-4 xl:col-span-4 h-full overflow-y-auto overscroll-contain no-scrollbar pb-8">
            <WalletPage {...walletProps} activeMember="peter" />
          </aside>
        </div>
      </div>

      {/* === RIGHT SLIDE-OVER DRAWER FOR ADD RECORD / SETTINGS / API BUDGET === */}
      {drawer && (
        <div
          className="absolute inset-0 z-40 flex justify-end"
          role="dialog"
          aria-modal="true"
          aria-label={
            drawer === 'add'
              ? '记一笔'
              : drawer === 'settings'
              ? '设置'
              : 'API 费用与预算'
          }
        >
          <div
            className="absolute inset-0 bg-[#231D19]/30 backdrop-blur-[2px] animate-backdrop"
            onClick={() => setDrawer(null)}
          />

          <div className="relative z-10 w-[430px] max-w-full h-full bg-[#F9F6F0] border-l border-[#E6DDD0] shadow-2xl flex flex-col overflow-hidden">
            {/* Drawer Header */}
            <div className="shrink-0 h-[56px] px-4 flex items-center justify-between border-b border-[#EFE7DC] bg-[#F9F6F0]/95">
              <h2 className="text-[15.5px] font-semibold text-[#332B25]">
                {drawer === 'add'
                  ? '记一笔'
                  : drawer === 'settings'
                  ? '设置'
                  : 'API 费用与预算'}
              </h2>
              <button
                type="button"
                onClick={() => setDrawer(null)}
                aria-label="关闭抽屉"
                className="w-9 h-9 rounded-full flex items-center justify-center text-[#7D7268] hover:bg-[#EFE8DD] transition-colors"
              >
                <X className="w-4.5 h-4.5 stroke-[1.9]" />
              </button>
            </div>

            {/* Drawer Scroll Body */}
            <div className="flex-1 min-h-0 overflow-y-auto overscroll-contain no-scrollbar">
              {drawer === 'add' && (
                <AddRecordPage
              accounts={accounts}
                  defaultMember={activeCardSide}
                  categories={categories}
                  onSaveRecord={async(item) => {
                    const saved=await onSaveRecord(item);if(saved)setDrawer(null);return saved;
                  }}
                  onOpenCategoryManager={onOpenCategoryManager}
                />
              )}

              {drawer === 'settings' && (
                <SettingsPage
                  bookName={bookName}
                  homeHeadline={homeHeadline}
                  monthStartDay={monthStartDay}
                  categories={categories}
                  lanWallet={lanWallet}
                  peterWallet={peterWallet}
                  todayApiCost={todayApiCost}
                  dailyApiLimit={dailyApiLimit}
                  accountCount={accounts.length}
                  onChangeBookName={onChangeBookName}
                  onChangeHomeHeadline={onChangeHomeHeadline}
                  onChangeMonthStartDay={onChangeMonthStartDay}
                  onOpenCategoryManager={() => onOpenCategoryManager('expense')}
                  onOpenBgPicker={onOpenBgPicker}
                  onOpenBudgetEditor={onOpenBudgetEditor}
                  onOpenWallet={() => setDrawer(null)}
                  onOpenApiBudget={openBudget}
                  onExportData={onExportData}
                  onImportData={onImportData}
                />
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
