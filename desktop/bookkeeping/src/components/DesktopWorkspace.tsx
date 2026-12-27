import {Segmented} from './Segmented';
import React, { useRef, useState } from 'react';
import {
  ChevronRight,
  Plus,
  Settings,
  Smartphone,
  X,
} from 'lucide-react';
import {EditableHeadline} from './EditableHeadline';
import {ApiBudgetPage,type BudgetSummary} from './ApiBudgetPage';
import { formatCurrency, currentMonthKey, shiftMonth } from '../ledger/ledger';
import {
  MemberId,
  RecordsFilterState,
  TransactionCategory,
  TransactionItem,
  TransactionDraft,
} from '../types/ledger';
import { AddRecordPage } from './AddRecordPage';
import { CoupleSpendingChart } from './CoupleSpendingChart';
import { DualWalletCard } from './DualWalletCard';
import { WarmCategoryIcon } from './HandDrawnIcons';
import { MonthlyCategorySection } from './MonthlyCategorySection';
import { PeriodSummaryCard } from './PeriodSummaryCard';
import { RecordsPage } from './RecordsPage';
import { ReportsPage } from './ReportsPage';
import { SettingsPage } from './SettingsPage';
import { WalletPage } from './WalletPage';

export type DesktopDrawerType = null | 'add' | 'settings' | 'api_budget';

interface DesktopWorkspaceProps {
  settings: Omit<React.ComponentProps<typeof SettingsPage>, 'onOpenWallet' | 'onOpenApiBudget'>;
  wallet: Omit<React.ComponentProps<typeof WalletPage>, 'activeMember' | 'onChangeMember' | 'onOpenApiBudget'>;
  activeCardSide: MemberId;
  transactions: TransactionItem[];
  recordsFilter: RecordsFilterState;
  apiBudget:BudgetSummary|null;
  refreshBudget:()=>Promise<unknown>;
  initialBudget:boolean;
  onFlipCard: () => void;
  onSelectCardSide: (side: MemberId) => void;
  onOpenCategoryManager: (type: 'expense' | 'income') => void;
  onSaveRecord: (item: TransactionDraft) => Promise<boolean>;
  onChangeRecordsFilter: (next: RecordsFilterState) => void;
  onSelectTransaction: (tx: TransactionItem) => void;
  onSwitchToPhonePreview: () => void;
}

export const DesktopWorkspace: React.FC<DesktopWorkspaceProps> = ({
  settings,
  wallet,
  activeCardSide,
  transactions,
  recordsFilter,
  apiBudget,refreshBudget,initialBudget,
  onFlipCard,
  onSelectCardSide,
  onOpenCategoryManager,
  onSaveRecord,
  onChangeRecordsFilter,
  onSelectTransaction,
  onSwitchToPhonePreview,
}) => {
  const {bookName, homeHeadline, categories, lanWallet, peterWallet, onChangeHomeHeadline, onOpenBgPicker, onOpenBudgetEditor} = settings;
  const {accounts, todayApiCost, dailyApiLimit} = wallet;
  const [centerMode, setCenterMode] = useState<'overview' | 'records' | 'reports'>('overview');
  const [drawer, setDrawer] = useState<DesktopDrawerType>(initialBudget?'api_budget':null);
  const [budgetReturn,setBudgetReturn]=useState<DesktopDrawerType>(null);
  const openBudget=()=>{setBudgetReturn(drawer);setDrawer('api_budget')};
  const closeDrawer=()=>setDrawer(drawer==='api_budget'?budgetReturn:null);

  const handleDrillDownCategory = (
    category: TransactionCategory,
    type: 'expense' | 'income',
    monthKey?: string
  ) => {
    onChangeRecordsFilter({
      monthKey: monthKey ?? 'current',
      member: 'all',
      type,
      category,
    });
    setCenterMode('records');
  };

  const walletProps = {...wallet, onOpenApiBudget: openBudget};
  const lanAccounts = useRef<HTMLDivElement>(null);
  const peterPocket = useRef<HTMLElement>(null);
  const openWallet = (side: MemberId) => {
    setDrawer(null);
    const panel = side === 'lan' ? lanAccounts.current : peterPocket.current;
    panel?.focus({preventScroll: true});
    panel?.scrollIntoView({block: 'start'});
    if (side === 'peter') panel?.scrollTo({top: 0});
  };
  const apiOver = todayApiCost > dailyApiLimit;

  return (
    <div className="relative h-dvh w-full bookkeeping-page flex flex-col overflow-hidden">
      {/* Slim Editorial Top Bar — Single-Page Panoramic MCP Header */}
      <header className="shrink-0 z-30 h-[62px] bookkeeping-top backdrop-blur-xl border-b border-ledger-border">
        <div className="max-w-[1400px] h-full mx-auto px-6 flex items-center justify-between gap-4">
          {/* Left: Book Name & Editable Couple Headline */}
          <div className="flex items-center gap-3 min-w-0">
            <span className="text-[16px] font-semibold text-ledger-ink tracking-[-0.015em] whitespace-nowrap">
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
              className="h-9 pl-2.5 pr-3 rounded-full bg-ledger-surface-strong border border-ledger-border shadow-[0_2px_8px_-4px_rgba(61,51,42,0.1)] inline-flex items-center gap-2 hover:bg-ledger-shell-solid active:scale-[0.98] transition-all"
            >
              <WarmCategoryIcon iconId="gem" className="w-[17px] h-[17px]" />
              <span className="text-[12px] text-ledger-ink-secondary whitespace-nowrap">今日 API</span>
              <span
                className={`font-serif-num text-[14px] font-semibold tabular-nums ${
                  apiOver ? 'text-[#C8645E]' : 'text-ledger-ink'
                }`}
              >
                ¥{formatCurrency(todayApiCost)}
              </span>
              <span className="text-[11px] text-ledger-ink-muted hidden xl:inline"> / ¥{formatCurrency(dailyApiLimit)}</span>
              <ChevronRight className="w-3.5 h-3.5 text-ledger-ink-faint" />
            </button>

            {/* Primary Quick Add Record Button */}
            <button
              type="button"
              onClick={() => setDrawer('add')}
              className="h-9 px-4 rounded-full bg-ledger-ink text-ledger-surface-strong text-[12.5px] font-medium inline-flex items-center gap-1.5 hover:bg-ledger-ink-secondary active:scale-[0.98] shadow-[0_6px_16px_-6px_rgba(58,49,43,0.4)] transition-all whitespace-nowrap"
            >
              <Plus className="w-4 h-4 stroke-[2.2]" />
              <span>记一笔</span>
            </button>

            {/* Switch to iPhone 14 Pro Max Preview */}
            <button
              type="button"
              onClick={onSwitchToPhonePreview}
              aria-label="切换到手机预览"
              className="h-9 px-3 rounded-full bg-ledger-surface-muted text-ledger-ink-secondary text-[12px] font-medium inline-flex items-center gap-1.5 hover:bg-ledger-border hover:text-ledger-ink transition-colors whitespace-nowrap"
            >
              <Smartphone className="w-3.5 h-3.5 stroke-[1.8]" />
              <span>手机预览</span>
            </button>

            {/* Settings Gear */}
            <button
              type="button"
              onClick={() => setDrawer('settings')}
              aria-label="打开设置"
              className="w-9 h-9 rounded-full bg-ledger-surface-strong border border-ledger-border text-ledger-ink-secondary flex items-center justify-center hover:bg-ledger-shell-solid hover:text-ledger-ink active:scale-95 transition-all"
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
              onOpenWalletDetail={openWallet}
            />

            <PeriodSummaryCard
              transactions={transactions}
              onSelectPeriod={(period)=>{onChangeRecordsFilter({monthKey:period,member:"all",type:"all",category:"all"});setCenterMode("records")}}
            />

            <div ref={lanAccounts} tabIndex={-1}>
              <WalletPage {...walletProps} activeMember="lan" />
            </div>
          </aside>

          {/* CENTER COLUMN: Switchable Overview (Trends + Category Breakdown) / Records / Reports */}
          <main className="col-span-4 xl:col-span-5 h-full flex flex-col min-h-0">
            {/* Sleek Inline Switcher */}
            <div className="shrink-0 mb-3.5 flex items-center justify-between gap-2">
              <Segmented<"overview"|"records"|"reports"> label="主视图切换" className="inline-flex items-center p-1 rounded-[13px] bg-ledger-surface-muted" buttonClass="px-4 py-1.5 rounded-[10px] text-[12.5px]" value={centerMode}
                 options={[{id:'overview',label:'本月总览'},{id:'records',label:'双人流水'},{id:'reports',label:'收支报表'}]} onChange={setCenterMode}/>
              {centerMode === 'overview' && (
                <span className="text-[11.5px] text-ledger-ink-muted tabular-nums">{shiftMonth(currentMonthKey()).label}</span>
              )}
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
          <aside ref={peterPocket} tabIndex={-1} className="col-span-4 xl:col-span-4 h-full overflow-y-auto overscroll-contain no-scrollbar pb-8">
            <WalletPage {...walletProps} activeMember="peter" />
          </aside>
        </div>
      </div>

      {/* === RIGHT SLIDE-OVER DRAWER FOR ADD RECORD / SETTINGS / API BUDGET === */}
        <div
          style={{display:drawer?undefined:'none'}}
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
            onClick={closeDrawer}
          />

          <div className="relative z-10 w-[430px] max-w-full h-full bookkeeping-page [--bookkeeping-page-alpha:1] [--bookkeeping-alpha:1] border-l border-ledger-border shadow-2xl flex flex-col overflow-hidden">
            {/* Drawer Header */}
            <div className="shrink-0 h-[56px] px-4 flex items-center justify-between border-b border-ledger-surface-muted bookkeeping-top">
              <h2 className="text-[15.5px] font-semibold text-ledger-ink">
                {drawer === 'add'
                  ? '记一笔'
                  : drawer === 'settings'
                  ? '设置'
                  : 'API 费用与预算'}
              </h2>
              <button
                type="button"
                onClick={closeDrawer}
                aria-label="关闭抽屉"
                className="w-9 h-9 rounded-full flex items-center justify-center text-ledger-ink-secondary hover:bg-ledger-surface-muted transition-colors"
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

              <div hidden={drawer !== 'api_budget'}><ApiBudgetPage data={apiBudget} onRefresh={refreshBudget}/></div>
              {drawer === 'settings' && (
                <SettingsPage
                  {...settings}
                  onOpenWallet={openWallet}
                  onOpenApiBudget={openBudget}
                />
              )}
            </div>
          </div>
        </div>
    </div>
  );
};
