import {useEffect, useRef, useState} from 'react';
import { createPortal } from 'react-dom';
import { ChevronLeft, Monitor, Settings } from 'lucide-react';
import { AddRecordPage } from './components/AddRecordPage';
import {ApiBudgetPage} from './components/ApiBudgetPage';
import {ApiCostLink} from './components/ApiCostLink';
import { BackgroundPickerSheet } from './components/BackgroundPickerSheet';
import { BottomTabBar } from './components/BottomTabBar';
import { BudgetEditSheet } from './components/BudgetEditSheet';
import { CategoryManagerSheet } from './components/CategoryManagerSheet';
import { DesktopWorkspace } from './components/DesktopWorkspace';
import {CoupleSpendingChart} from './components/CoupleSpendingChart';
import {DualWalletCard} from './components/DualWalletCard';
import {EditableHeadline} from './components/EditableHeadline';
import {MonthlyCategorySection} from './components/MonthlyCategorySection';
import {PeriodSummaryCard} from './components/PeriodSummaryCard';
import { PeterReceiptEditSheet } from './components/PeterWalletSheets';
import { RecordsPage } from './components/RecordsPage';
import { ReportsPage } from './components/ReportsPage';
import { SettingsPage } from './components/SettingsPage';
import { TransactionDetailSheet } from './components/TransactionDetailSheet';
import { WalletPage } from './components/WalletPage';
import {formatCurrency, toCents} from './ledger/ledger';
import {
  AppTab,
  CardBackgroundPreset,
  CategoryMeta,
  MemberId,
  PeterReceiptItem,
  RealAccount,
  RecordsFilterState,
  TransactionCategory,
  TransactionItem,
  TransactionDraft,
} from './types/ledger';

import {postParent} from './ledger/backend';
import {useLedger} from './ledger/useLedger';
import {MemberNamesContext} from './ledger/memberNames';

const params = new URLSearchParams(location.search);
const phoneShell = params.get('phone') === '1';
const initialView = params.get('view');
const wide = window.matchMedia('(min-width: 1024px)');

export default function App() {
  const {
    snapshot, wallets, peterWalletState, memberNames, apiBudget,
    loadError, refresh, refreshBudget, toast, showToast, mutate, walletAction, handleImportData, handleExportData,
  } = useLedger();
  const [isWideScreen, setIsWideScreen] = useState(wide.matches);
  const [forcePhonePreview, setForcePhonePreview] = useState(false);
  const desktop = isWideScreen && !forcePhonePreview && initialView !== 'wallet';
  const [path, setPath] = useState<AppTab[]>(() => {
    if (initialView === 'wallet') return ['wallet'];
    return initialView === 'api_budget' ? ['home', 'api_budget'] : ['home'];
  });
  const activeTab = path[path.length - 1];
  const [walletActiveMember, setWalletActiveMember] = useState<MemberId>(params.get('member') === 'lan' ? 'lan' : 'peter');

  const [activeCardSide, setActiveCardSide] = useState<MemberId>('lan');
  const [bgPickerTarget, setBgPickerTarget] = useState<MemberId | null>(null);
  const [budgetEditorTarget, setBudgetEditorTarget] = useState<MemberId | null>(null);
  const [categoryManagerType, setCategoryManagerType] = useState<'expense' | 'income' | null>(null);
  const [selectedTransaction, setSelectedTransaction] = useState<TransactionItem | null>(null);
  const [editingReceipt, setEditingReceipt] = useState<PeterReceiptItem | null>(null);

  const [recordsFilter, setRecordsFilter] = useState<RecordsFilterState>({
    monthKey: 'current',
    member: 'all',
    type: 'all',
    category: 'all',
  });

  const mainScrollRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    const sync = () => setIsWideScreen(wide.matches);
    wide.addEventListener('change', sync);
    return () => wide.removeEventListener('change', sync);
  }, []);

  useEffect(() => {
    if (mainScrollRef.current) {
      mainScrollRef.current.scrollTop = 0;
    }
  }, [activeTab]);

  const exitButton = phoneShell && (
    <button type="button" aria-label="返回应用首页" onClick={() => postParent({ type: 'bookkeepingExit' })}
      className="-ml-1.5 h-11 px-1.5 flex items-center gap-0.5 text-[13px] font-medium text-ledger-ink-secondary">
      <ChevronLeft className="w-4.5 h-4.5" />返回
    </button>
  );
  if (!snapshot || !wallets) return (
    <div className="p-5 text-sm" style={{ paddingTop: 'var(--bk-safe-top, 20px)' }}>
      {exitButton}
      {loadError ? <><p>{loadError}</p><button onClick={refresh}>重试</button></> : "正在加载账本…"}
    </div>
  );
  const {period, currentRows, accounts, transactions, categories, prefs: {bookName, homeHeadline, monthStartDay}} = snapshot;

  const back = () => setPath(previous => previous.length > 1 ? previous.slice(0, -1) : ['home']);
  const navigate = (next: AppTab) => {
    if (next === activeTab) return;
    if (next === 'records' && !desktop) return openRecords();
    const overlay = next === 'settings' || next === 'api_budget' || (desktop && next === 'add');
    setPath(overlay ? [...path, next] : [next]);
  };
  function openWallet(side: MemberId) {
    if (!desktop) {
      setWalletActiveMember(side);
      return setPath(['wallet']);
    }
    const panel = document.getElementById('wallet-' + side);
    setPath([path[0]]);
    panel?.focus({preventScroll: true});
    panel?.scrollIntoView({block: 'start'});
    if (side === 'peter') panel?.scrollTo({top: 0});
  }

  const handleUpdateBackground = (side: MemberId, bg: CardBackgroundPreset) => {
    const background = bg.kind === 'custom' ? bg : {id: bg.id};
    return mutate('save_prefs', {walletPrefs: {[side]: {background}}});
  };
  const handleSaveBudget = (side: MemberId, cents: number, previousCents: number) =>
    mutate('save_prefs', {walletPrefs: {[side]: {monthlyBudget_cents: cents}}}, {expected: {[side]: previousCents}});
  const handleSaveCategory = (cat: CategoryMeta, expected: CategoryMeta | null) =>
    mutate('save_category', cat, {expected});
  const handleDeleteCategory = (cat: CategoryMeta) =>
    mutate('delete_category', undefined, {id: cat.id, expected: cat});
  const handleAddAccount = ({id, name, subtitle, kind, accentColor, balance, original}: RealAccount) => {
    const cents = toCents(balance);
    return mutate('save_account', {
      id, name, subtitle, kind, accentColor,
      ...(original?.balance_cents === cents ? {} : {balance_cents: cents}),
    }, {expected: original ?? null});
  };
  const handleDeleteAccount = (account: RealAccount) =>
    mutate('delete_account', undefined, {id: account.id, expected: account.original});
  const handleAddRecord = async (t: TransactionDraft) => {
    if (!await mutate('add_transaction', t, {success: '已记账 · ¥' + formatCurrency(t.amount_cents / 100)})) return false;
    setActiveCardSide(t.memberId);
    if (desktop) back();
    else setPath(['home']);
    return true;
  };
  const handleEditTransaction = async (t: TransactionDraft) => {
    if (selectedTransaction && await mutate('edit_transaction', t, {expected: selectedTransaction.original}))
      setSelectedTransaction(null);
  };
  const handleDeleteTransaction = async (id: string) => {
    if (selectedTransaction && await mutate('delete_transaction', undefined, {id, expected: selectedTransaction.original}))
      setSelectedTransaction(null);
  };
  const openRecords = (monthKey = 'current', category: TransactionCategory = 'all', type: RecordsFilterState['type'] = 'all') => {
    setRecordsFilter({monthKey, member: 'all', type, category});
    setPath(['records']);
  };

  const isSubPage = activeTab === 'settings' || activeTab === 'api_budget';

  const pageTitleMap: Record<AppTab, string> = {
    home: bookName,
    records: '流水',
    add: '记一笔',
    reports: '报表',
    wallet: '钱包',
    settings: '设置',
    api_budget:'API 费用与预算',
  };

  const cost = {daily: apiBudget?.stale ? undefined : apiBudget?.daily, onOpen: () => navigate('api_budget')};
  const settingsProps = {
    bookName, homeHeadline, monthStartDay, categories, wallets,
    accountCount: accounts.length, onOpenWallet: openWallet,
    allowComments: snapshot.prefs.allowComments ?? true,
    onChangeComments: (allowComments: boolean) => mutate('save_prefs', {allowComments}),
    onChangeBookName: (bookName: string) => mutate('save_prefs', {bookName}),
    onChangeHomeHeadline: (homeHeadline: string) => mutate('save_prefs', {homeHeadline}),
    onChangeMonthStartDay: (monthStartDay: number) => mutate('save_prefs', {monthStartDay}),
    onOpenCategoryManager: () => setCategoryManagerType('expense'),
    onOpenBgPicker: setBgPickerTarget,
    onOpenBudgetEditor: setBudgetEditorTarget,
    onExportData: handleExportData,
    onImportData: handleImportData,
  };
  const walletProps = {
    lanWallet: wallets.lan, accounts, peterWalletState,
    onPeterAction: walletAction,
    onSelectReceipt: setEditingReceipt,
    onAddAccount: handleAddAccount,
    onDeleteAccount: handleDeleteAccount,
  };

  const sharedOverlays = (
    <>
      {loadError && <button onClick={refresh} className="absolute z-[70] top-2 left-2 rounded-lg p-2 text-xs bg-[#FAEEEE] text-[#C8645E]">账本未刷新 · 重试</button>}
      {toast && createPortal(
        <div
          role="status"
          aria-live="polite"
          className="pointer-events-none fixed top-16 left-1/2 -translate-x-1/2 z-[60] px-3.5 py-2 rounded-full bg-ledger-ink/92 text-ledger-surface-strong text-[12px] font-medium max-w-[90vw] w-max shadow-lg animate-sheet-up"
        >
          {toast.text}
        </div>, toast.target
      )}

      {bgPickerTarget && <BackgroundPickerSheet
        key={bgPickerTarget}
        wallet={wallets[bgPickerTarget]}
        onClose={() => setBgPickerTarget(null)}
        onSelectBackground={(bg)=>handleUpdateBackground(bgPickerTarget,bg)}
      />}

      {budgetEditorTarget && <BudgetEditSheet
        key={budgetEditorTarget}
        wallet={wallets[budgetEditorTarget]}
        onClose={() => setBudgetEditorTarget(null)}
        onSaveBudget={(cents, previous) => handleSaveBudget(budgetEditorTarget, cents, previous)}
      />}

      {editingReceipt && <PeterReceiptEditSheet
        receipt={editingReceipt}
        onClose={() => setEditingReceipt(null)}
        onAction={walletAction}
      />}
      {categoryManagerType && <CategoryManagerSheet
        initialType={categoryManagerType}
        categories={categories}
        onClose={() => setCategoryManagerType(null)}
        onSaveCategory={handleSaveCategory}
        onDeleteCategory={handleDeleteCategory}
      />}

      {selectedTransaction && <TransactionDetailSheet
        categories={categories}
        transaction={selectedTransaction}
        key={selectedTransaction.id}
        accounts={accounts}
        onSave={handleEditTransaction}
        onDelete={handleDeleteTransaction}
        onOpenReceipt={id => {
          const receipt = peterWalletState.receipts.find(r => r.id === id);
          setSelectedTransaction(null);
          if (receipt) setEditingReceipt(receipt);
          else {
            showToast('小票已变更，请重新打开后再操作。');
            void refresh();
          }
        }}
        onClose={() => setSelectedTransaction(null)}
      />}
    </>
  );

  const headline = <EditableHeadline compact={desktop} value={homeHeadline} onSave={settingsProps.onChangeHomeHeadline} />;
  const cards = <>
    <DualWalletCard daysLeft={period.daysLeft} wallets={wallets} activeSide={activeCardSide} onSelectSide={setActiveCardSide}
      onOpenBgPicker={setBgPickerTarget} onOpenBudgetEditor={setBudgetEditorTarget} onOpenWalletDetail={openWallet} />
    {!desktop && <ApiCostLink {...cost} placement="home" />}
    <PeriodSummaryCard year={period.key.slice(0, 4)} transactions={transactions} onSelectPeriod={openRecords} />
  </>;
  const overview = <>
    <CoupleSpendingChart period={period} transactions={transactions} />
    <MonthlyCategorySection transactions={currentRows} categories={categories}
      onDrillDownCategory={(category, type) => openRecords(undefined, category, type)} />
  </>;
  const historyProps = {currentMonth: period.key, categories, transactions, onSelectTransaction: setSelectedTransaction};
  const records = <RecordsPage {...historyProps} filter={recordsFilter} onChangeFilter={setRecordsFilter} />;
  const reports = <ReportsPage {...historyProps} onDrillDownCategory={openRecords} />;
  const drawer = <>
    {activeTab === 'add' && <AddRecordPage accounts={accounts} defaultMember={activeCardSide}
      categories={categories} onSaveRecord={handleAddRecord} onOpenCategoryManager={setCategoryManagerType} />}
    <div hidden={activeTab !== 'api_budget'}><ApiBudgetPage data={apiBudget} onRefresh={refreshBudget} /></div>
    {activeTab === 'settings' && <SettingsPage {...settingsProps} apiLink={<ApiCostLink {...cost} placement="settings" />} />}
  </>;

  const center = path[0] === 'records' || path[0] === 'reports' ? path[0] : 'home';
  return (
    <MemberNamesContext.Provider value={memberNames}>
      {desktop ? (
        <div className="relative h-dvh w-full overflow-hidden">
          <DesktopWorkspace monthLabel={period.label} bookName={bookName} headline={headline} apiLink={<ApiCostLink {...cost} placement="header" />}
            cards={cards} accounts={<WalletPage {...walletProps} activeMember="lan" />}
            pocket={<WalletPage {...walletProps} activeMember="peter" />}
            center={center} navigate={navigate} drawer={drawer} onClose={back}
            drawerTitle={isSubPage || activeTab === 'add' ? pageTitleMap[activeTab] : undefined}
            onSwitchToPhonePreview={() => {
              setPath(['home']);
              setForcePhonePreview(true);
            }}>
            {{home: overview, reports, records}[center]}
          </DesktopWorkspace>
          {sharedOverlays}
        </div>
      ) : (
        <div className="relative h-dvh w-full overflow-hidden bookkeeping-page bookkeeping-preview sm:flex sm:items-center sm:justify-center sm:p-4">
          {isWideScreen && forcePhonePreview && (
            <button
              type="button"
              onClick={() => setForcePhonePreview(false)}
              className="fixed top-4 right-5 z-50 h-9 px-3.5 rounded-full bg-ledger-ink text-ledger-surface-strong text-[12px] font-medium inline-flex items-center gap-1.5 shadow-lg hover:bg-ledger-ink-secondary active:scale-95 transition-all"
            >
              <Monitor className="w-3.5 h-3.5 stroke-[1.9]" />
              <span>回到桌面全览</span>
            </button>
          )}

          <div className="relative w-full h-full sm:w-[430px] sm:h-[932px] sm:max-h-[94dvh] bookkeeping-page sm:[--bookkeeping-page-alpha:1] sm:[--bookkeeping-alpha:1] sm:rounded-[50px] sm:shadow-[0_28px_72px_-18px_rgba(61,51,42,0.22)] sm:ring-1 sm:ring-ledger-ink/[0.08] flex flex-col overflow-hidden">
            <header
              className="shrink-0 z-30 bookkeeping-top backdrop-blur-xl border-b border-ledger-surface-muted/60"
              style={phoneShell ? { paddingTop: 'var(--bk-safe-top, 0px)' } : undefined}
            >
              <div className="h-[50px] px-4 flex items-center justify-between">
                <div className="min-w-[56px] flex items-center justify-start">
                  {isSubPage ? (
                    <button
                      type="button"
                      onClick={back}
                      aria-label="返回上一页"
                      className="-ml-1.5 h-9 px-1.5 rounded-lg inline-flex items-center gap-0.5 text-[13px] font-medium text-ledger-ink-secondary hover:text-ledger-ink active:scale-95 transition-all"
                    >
                      <ChevronLeft className="w-4.5 h-4.5 stroke-[2]" />
                      <span>返回</span>
                    </button>
                  ) : exitButton || (
                    <span className="text-[11.5px] font-medium text-ledger-ink-muted tabular-nums whitespace-nowrap">
                      {activeTab === 'home' ? period.label : ''}
                    </span>
                  )}
                </div>

                <h1 className="text-[15.5px] font-semibold text-ledger-ink tracking-[-0.01em] whitespace-nowrap truncate">
                  {pageTitleMap[activeTab]}
                </h1>

                <div className="min-w-[56px] flex items-center justify-end">
                  {!isSubPage && (
                    <button
                      type="button"
                      onClick={() => navigate('settings')}
                      aria-label="打开设置"
                      className="-mr-1.5 w-9 h-9 rounded-full flex items-center justify-center text-ledger-ink-secondary hover:bg-ledger-surface-muted/80 hover:text-ledger-ink active:scale-95 transition-all focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#C8645E]/30"
                    >
                      <Settings className="w-[18.5px] h-[18.5px] stroke-[1.75]" />
                    </button>
                  )}
                </div>
              </div>
            </header>

            <main
              ref={mainScrollRef}
              className="flex-1 min-h-0 overflow-y-auto overscroll-contain no-scrollbar"
            >
              {activeTab === 'home' && (
                <div className="px-4 pt-2 pb-6 space-y-4">
                  <div className="px-1">{headline}</div>
                  {cards}
                  {overview}
                </div>
              )}
              {activeTab === 'wallet' && (
                <WalletPage {...walletProps} activeMember={walletActiveMember} onChangeMember={setWalletActiveMember}
                  apiLink={<ApiCostLink {...cost} placement="wallet" />} />
              )}
              {activeTab === 'records' && records}
              {activeTab === 'reports' && reports}
              {drawer}
            </main>

            <BottomTabBar activeTab={activeTab} onChangeTab={navigate} />

            {sharedOverlays}
          </div>
        </div>
      )}
    </MemberNamesContext.Provider>
  );
}
