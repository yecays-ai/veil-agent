import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ChevronLeft, Monitor, Settings } from 'lucide-react';
import { AddRecordPage } from './components/AddRecordPage';
import { ApiBudgetPage,type BudgetSummary } from './components/ApiBudgetPage';
import { BackgroundPickerSheet } from './components/BackgroundPickerSheet';
import { BottomTabBar } from './components/BottomTabBar';
import { BudgetEditSheet } from './components/BudgetEditSheet';
import { CategoryManagerSheet } from './components/CategoryManagerSheet';
import { DesktopWorkspace } from './components/DesktopWorkspace';
import { HomePage } from './components/HomePage';
import { PeterReceiptEditSheet, PeterSheetActionMode } from './components/PeterWalletSheets';
import { RecordsPage } from './components/RecordsPage';
import { ReportsPage } from './components/ReportsPage';
import { SettingsPage } from './components/SettingsPage';
import { TransactionDetailSheet } from './components/TransactionDetailSheet';
import { WalletPage } from './components/WalletPage';
import { newId, currentMonthKey, shiftMonth, INITIAL_WALLETS, formatCurrency, totals } from './ledger/ledger';
import {
  AppTab,
  CardBackgroundPreset,
  CategoryMeta,
  MemberId,
  PeterReceiptItem,
  PeterWalletState,
  RealAccount,
  RecordsFilterState,
  TransactionCategory,
  TransactionItem,
  TransactionDraft,
  WalletProfile,
} from './types/ledger';

import { snapshotToView, walletToView, request, fromParent, postParent } from './ledger/backend';
import { MemberNamesContext, defaultMemberNames } from './ledger/memberNames';
export default function App() {
  const phoneShell=new URLSearchParams(location.search).get('phone')==='1';
  const [isWideScreen, setIsWideScreen] = useState<boolean>(() =>
    typeof window !== 'undefined' ? window.innerWidth >= 1024 : false
  );
  const [forcePhonePreview, setForcePhonePreview] = useState<boolean>(false);

  const initialView=new URLSearchParams(location.search).get('view');
  const [activeTab, setActiveTab] = useState<AppTab>(()=>initialView==='wallet'?'wallet':initialView==='api_budget'?'api_budget':'home');
  const [budgetReturn,setBudgetReturn]=useState<AppTab>('home');
  const [returnTab, setReturnTab] = useState<AppTab>('home');
  const [memberNames, setMemberNames] = useState(defaultMemberNames);
  const [snapshot, setSnapshot] = useState<ReturnType<typeof snapshotToView> | null>(null);
  const [peterWalletState, setPeterWalletState] = useState<PeterWalletState>(
    {pocketBalance:0,piggyBalance:0,goalTitle:"",goalAmount:0,goalRemaining:0,receipts:[]}
  );
  const [walletActiveMember, setWalletActiveMember] = useState<MemberId>(()=>new URLSearchParams(location.search).get('member')==='lan'?'lan':'peter');

  const [apiBudget,setApiBudget]=useState<BudgetSummary|null>(null);
  const [loadError,setLoadError] = useState("");

  const [activeCardSide, setActiveCardSide] = useState<MemberId>('lan');
  const [bgPickerTarget, setBgPickerTarget] = useState<MemberId | null>(null);
  const [budgetEditorTarget, setBudgetEditorTarget] = useState<MemberId | null>(null);
  const [categoryManagerType, setCategoryManagerType] = useState<'expense' | 'income' | null>(null);
  const [selectedTransaction, setSelectedTransaction] = useState<TransactionItem | null>(null);
  const [editingReceipt, setEditingReceipt] = useState<PeterReceiptItem | null>(null);
  const [toast, setToast] = useState<{text: string; target: Element} | null>(null);

  const [recordsFilter, setRecordsFilter] = useState<RecordsFilterState>({
    monthKey: 'current',
    member: 'all',
    type: 'all',
    category: 'all',
  });

  const mainScrollRef = useRef<HTMLElement | null>(null);
  const toastTimerRef = useRef<number | null>(null);

  useEffect(() => {
    const mq = window.matchMedia('(min-width: 1024px)');
    const sync = () => setIsWideScreen(mq.matches);
    sync();
    mq.addEventListener('change', sync);
    return () => mq.removeEventListener('change', sync);
  }, []);

  useEffect(() => {
    if (mainScrollRef.current) {
      mainScrollRef.current.scrollTop = 0;
    }
  }, [activeTab]);

  useEffect(() => {
    return () => {
      if (toastTimerRef.current) window.clearTimeout(toastTimerRef.current);
    };
  }, []);

  const showToast = (text: string, target: Element = document.body) => {
    setToast({text, target});
    if (toastTimerRef.current) window.clearTimeout(toastTimerRef.current);
    toastTimerRef.current = window.setTimeout(() => {
      setToast(null);
    }, 2200);
  };
  const showError = (error: unknown) => showToast(String(error), document.querySelector('dialog[open]') ?? document.body);

  const requestVersion=useRef(0);
  const walletRevision=useRef(-1);
  const pendingWallet=useRef(new Map<string,string>());
  const applyWallet=(raw:any)=>{if(raw.revision>=walletRevision.current){walletRevision.current=raw.revision;setPeterWalletState(walletToView(raw))}};
  const applySnapshot = (raw:any) => {
    setSnapshot(snapshotToView(raw));
    applyWallet(raw.wallet);
  };
  const budgetVersion = useRef(0);
  const refreshBudget = async () => {
    const version = ++budgetVersion.current;
    try {
      const data = await request('/api/budget/summary');
      if (data?.schema_version !== 1 || !data.daily || !data.monthly || !Array.isArray(data.categories))
        throw Error('预算账本不可用');
      if (version === budgetVersion.current) setApiBudget(data);
    } catch (error) {
      if (version === budgetVersion.current) setApiBudget(previous => previous && {...previous, stale: true});
      throw error;
    }
  };
  const refresh = async () => {
    void refreshBudget().catch(()=>{});
    const version=++requestVersion.current;
    try {
      const raw = await request('/api/bookkeeping');
      if(version!==requestVersion.current)return;applySnapshot(raw);
      setLoadError("");
    } catch(e) {if(version===requestVersion.current)setLoadError(String(e));}
  };
  useEffect(()=>{
    void refresh();
    const onFocus=()=>void refresh();
    const onMessage=(event:MessageEvent)=>{
      if(!fromParent(event))return;
      const {type,alpha,palette,refresh:shouldRefresh}=event.data??{};
      const style=document.documentElement.style;
      if(type==='bookkeepingRefresh'){
        if(typeof alpha==='number'&&Number.isFinite(alpha)&&alpha>=0&&alpha<=1){
          style.setProperty('--bookkeeping-alpha',String(alpha));
          style.setProperty('--bookkeeping-page-alpha',alpha<0.99?'0':'1');
        }
        if(shouldRefresh!==false)void refresh();
      }else if(type==='bookkeepingTheme'){
        const names = event.data.memberNames;
        if (typeof names?.lan === 'string' && typeof names?.peter === 'string') {
          const next = {
            lan: names.lan.trim() || defaultMemberNames.lan,
            peter: names.peter.trim() || defaultMemberNames.peter,
          };
          setMemberNames(current => current.lan === next.lan && current.peter === next.peter ? current : next);
        }
        if(typeof event.data?.theme==='string') document.documentElement.dataset.theme=event.data.theme;
        if(typeof event.data?.safeTop==='number'&&Number.isFinite(event.data.safeTop)) style.setProperty('--bk-safe-top',`${Math.max(0,event.data.safeTop)}px`);
        if(typeof event.data?.safeBottom==='number'&&Number.isFinite(event.data.safeBottom)) style.setProperty('--bk-safe-bottom',`${Math.max(0,event.data.safeBottom)}px`);
        for(const key of ['shell-solid','surface-strong','surface-muted','ink','ink-secondary','ink-muted','ink-faint','border']){
          const value=palette?.[key];
          if(typeof value==='string'&&CSS.supports('color',value)) style.setProperty(`--veil-ledger-${key}`,value);
          else style.removeProperty(`--veil-ledger-${key}`);
        }
      }
    };
    window.addEventListener('focus',onFocus);window.addEventListener('message',onMessage);
    return()=>{window.removeEventListener('focus',onFocus);window.removeEventListener('message',onMessage)};
  },[]);
  const mutate = async (action: string, data: unknown = {},
    {success, ...options}: {id?: string; token?: string; expected?: object | null; success?: string} = {}) => {
    const version = ++requestVersion.current;
    try {
      const raw = await request('/api/bookkeeping', {action, data, ...options});
      if (version === requestVersion.current) applySnapshot(raw);
      else void refresh();
      if (raw.warning || success) showToast(raw.warning || success);
      return true;
    } catch (e) {
      showError(e);
      if ('expected' in options) void refresh();
      return false;
    }
  };
  const walletAction = async (data: {action: string; target_id?: string; target_revision?: string; amount_cents?: number; reason?: string}) => {
    const key = JSON.stringify(data);
    const id = pendingWallet.current.get(key) || newId();
    pendingWallet.current.set(key, id);
    try {
      const raw = await request('/api/wallet', {...data, id});
      applyWallet(raw);
      pendingWallet.current.delete(key);
      if (raw.warning) showToast(raw.warning);
      void refresh();
      return true;
    } catch (e) {
      showError(e);
      if (data.target_id) void refresh();
      return false;
    }
  };
  const daily = apiBudget?.stale ? null : apiBudget?.daily;
  const todayApiCost = Number(daily?.spent_cny ?? NaN);
  const dailyApiLimit = Number(daily?.limit_cny ?? NaN);
  const month = currentMonthKey();
  const wallets = useMemo<Record<MemberId, WalletProfile>>(() => {
    if (!snapshot) return INITIAL_WALLETS;
    const {transactions, accounts, prefs: {walletPrefs}} = snapshot;
    const current = transactions.filter(tx => tx.monthKey === month);
    const lanTotalBalance = accounts.reduce((sum, a) => sum + Math.round(a.balance * 100), 0) / 100;

    const buildWallet = (id: MemberId): WalletProfile => {
      const base = INITIAL_WALLETS[id];
      const pref = walletPrefs[id];
      const {income, expense} = totals(current.filter(tx => tx.memberId === id));

      return {
        ...base,
        displayName: memberNames[id],
        balance: id === 'lan' ? lanTotalBalance : peterWalletState.pocketBalance,
        monthlyIncome: income,
        monthlyExpense: expense,
        monthlyBudget: pref.monthlyBudget,
        background: pref.background,
      };
    };

    return {
      lan: buildWallet('lan'),
      peter: buildWallet('peter'),
    };
  }, [snapshot, peterWalletState.pocketBalance, month, memberNames]);

  if (!snapshot) return <div className="p-5 text-sm">{loadError?<><p>{loadError}</p><button onClick={refresh}>重试</button></>:"正在加载账本…"}</div>;
  const {accounts, transactions, categories, prefs: {bookName, homeHeadline, monthStartDay}} = snapshot;

  const handleFlipCard = () => {
    setActiveCardSide((prev) => (prev === 'lan' ? 'peter' : 'lan'));
  };

  const handleOpenSettings = () => {
    if (activeTab !== 'settings') {
      setReturnTab(activeTab);
    }
    setActiveTab('settings');
  };

  const openBudget=()=>{setBudgetReturn(activeTab);setActiveTab('api_budget')};
  const handleBackFromSubpage = () => {
    if(activeTab==='api_budget'){setActiveTab(budgetReturn);return;}
    setActiveTab(returnTab === 'settings' ? 'home' : returnTab);
  };

  const handleOpenWalletDetail = (side: MemberId) => {
    setWalletActiveMember(side);
    setActiveTab('wallet');
  };

  const savePrefs=(data:any)=>mutate('save_prefs',data);
  const handleUpdateBackground=(side:MemberId,bg:CardBackgroundPreset)=>savePrefs({walletPrefs:{[side]:{background:bg.kind==='custom'?bg:{id:bg.id}}}});
  const handleSaveBudget=(side:MemberId,monthlyBudget:number)=>savePrefs({walletPrefs:{[side]:{monthlyBudget_cents:Math.round(monthlyBudget*100)}}});
  const handleSaveCategory = (cat: CategoryMeta, expected: CategoryMeta | null) =>
    mutate('save_category', cat, {expected});
  const handleDeleteCategory = (cat: CategoryMeta) =>
    mutate('delete_category', undefined, {id: cat.id, expected: cat});
  const handlePeterAction = ({mode, amount, title}: {mode: PeterSheetActionMode; amount: number; title: string}) =>
    walletAction({action: mode, amount_cents: Math.round(amount * 100), reason: title});
  const handleEditPeterReceipt = (r: PeterReceiptItem) => walletAction({
    action: 'edit', target_id: r.id, target_revision: r.revision,
    amount_cents: Math.round(r.amount * 100), reason: r.title,
  });
  const handleDeletePeterReceipt = (r: PeterReceiptItem) =>
    walletAction({action: 'delete', target_id: r.id, target_revision: r.revision});
  const handleAddAccount = ({id, name, subtitle, kind, accentColor, balance, original}: RealAccount) => {
    const cents = Math.round(balance * 100);
    return mutate('save_account', {
      id, name, subtitle, kind, accentColor,
      ...(original?.balance_cents === cents ? {} : {balance_cents: cents}),
    }, {expected: original ?? null});
  };
  const handleDeleteAccount = (account: RealAccount) =>
    mutate('delete_account', undefined, {id: account.id, expected: account.original});
  const handleExportData = async () => {
    try {
      const {wallet, transactions, ...ledger} = await request('/api/bookkeeping');
      const backup = {
        ...ledger,
        transactions: transactions.filter((tx: TransactionItem) => !tx.linkedReceiptId),
        linkedAllowance: transactions.filter((tx: TransactionItem) => tx.linkedReceiptId),
      };
      const file = new Blob([JSON.stringify(backup, null, 2)], {type: 'application/json'});
      const link = document.createElement('a');
      link.href = URL.createObjectURL(file);
      link.download = 'our-ledger-backup.json';
      link.click();
      URL.revokeObjectURL(link.href);
    } catch (e) {
      showError(e);
    }
  };
  const handleImportData=()=>{
    const input=document.createElement('input');input.type='file';input.accept='.json,application/json';
    input.onchange = async () => {
      try {
        const file = input.files?.[0];
        if (!file) return;
        const data = JSON.parse(await file.text());
        const {counts, restore, token} = await request('/api/bookkeeping', {action: 'import_preview', data});
        const mode = restore ? '空白账本将按备份恢复设置、默认账户和预置分类。' : '合并时保留当前账本设置与已有记录。';
        const summary = `新增账单 ${counts.transactions} 笔、账户 ${counts.accounts} 个、分类 ${counts.categories} 个。`;
        if (window.confirm(`导入账本备份？\n${summary}\n${mode}\n聊天转账小票由 ${memberNames.peter} 钱包保留，不重复导入。`))
          await mutate('import_commit', data, {token});
      } catch (e) { showError(e); }
    };
    input.click();
  };
  const recordData = (t: TransactionDraft) => ({
    id: t.id, title: t.title, category: t.category, memberId: t.memberId, type: t.type,
    amount_cents: Math.round(t.amount * 100), dateKey: t.dateKey, timeLabel: t.timeLabel,
    note: t.note, accountId: t.accountId, isShared: t.isShared,
  });
  const handleAddRecord = async (t: TransactionDraft) => {
    if (!await mutate('add_transaction', recordData(t), {success: '已记账 · ¥' + formatCurrency(t.amount)})) return false;
    setActiveCardSide(t.memberId);
    if (!isWideScreen || forcePhonePreview) setActiveTab('home');
    return true;
  };
  const handleEditTransaction = async (t: TransactionDraft) => {
    if (selectedTransaction && await mutate('edit_transaction', recordData(t), {expected: selectedTransaction.original}))
      setSelectedTransaction(null);
  };
  const handleDeleteTransaction = async (id: string) => {
    if (selectedTransaction && await mutate('delete_transaction', undefined, {id, expected: selectedTransaction.original}))
      setSelectedTransaction(null);
  };
  const openRecords = (monthKey = 'current', category: TransactionCategory = 'all', type: RecordsFilterState['type'] = 'all') => {
    setRecordsFilter({monthKey, member: 'all', type, category});
    setActiveTab('records');
  };

  const showDesktopView = isWideScreen && !forcePhonePreview && new URLSearchParams(location.search).get('view')!=='wallet';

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

  const settingsProps = {
    bookName, homeHeadline, monthStartDay, categories, lanWallet: wallets.lan, peterWallet: wallets.peter,
    todayApiCost, dailyApiLimit, accountCount: accounts.length,
    onChangeBookName: (bookName: string) => savePrefs({bookName}),
    onChangeHomeHeadline: (homeHeadline: string) => savePrefs({homeHeadline}),
    onChangeMonthStartDay: (monthStartDay: number) => savePrefs({monthStartDay}),
    onOpenCategoryManager: () => setCategoryManagerType('expense'),
    onOpenBgPicker: setBgPickerTarget,
    onOpenBudgetEditor: setBudgetEditorTarget,
    onExportData: handleExportData,
    onImportData: handleImportData,
  };
  const walletProps = {
    lanWallet: wallets.lan, accounts, peterWalletState, todayApiCost, dailyApiLimit,
    onPeterAction: handlePeterAction,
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
        onSaveBudget={(amount)=>handleSaveBudget(budgetEditorTarget,amount)}
      />}

      <PeterReceiptEditSheet
        receipt={editingReceipt}
        onClose={() => setEditingReceipt(null)}
        onSave={handleEditPeterReceipt}
        onDelete={handleDeletePeterReceipt}
      />
      {categoryManagerType && <CategoryManagerSheet
        initialType={categoryManagerType}
        categories={categories}
        onClose={() => setCategoryManagerType(null)}
        onSaveCategory={handleSaveCategory}
        onDeleteCategory={handleDeleteCategory}
      />}

      <TransactionDetailSheet
        categories={categories}
        transaction={selectedTransaction}
        key={selectedTransaction?.id}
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
      />
    </>
  );

  // === DESKTOP SINGLE-PAGE PANORAMIC VIEW (>= 1024px) ===
  if (showDesktopView) {
    return (
      <MemberNamesContext.Provider value={memberNames}><div className="relative h-dvh w-full overflow-hidden">
        <DesktopWorkspace
          settings={settingsProps}
          wallet={walletProps}
          activeCardSide={activeCardSide}
          transactions={transactions}
          recordsFilter={recordsFilter}
          apiBudget={apiBudget}
          refreshBudget={refreshBudget}
          initialBudget={initialView==='api_budget'}
          onFlipCard={handleFlipCard}
          onSelectCardSide={setActiveCardSide}
          onOpenCategoryManager={setCategoryManagerType}
          onSaveRecord={handleAddRecord}
          onChangeRecordsFilter={setRecordsFilter}
          onSelectTransaction={setSelectedTransaction}
          onSwitchToPhonePreview={() => setForcePhonePreview(true)}
        />
        {sharedOverlays}
      </div></MemberNamesContext.Provider>
    );
  }

  // === MOBILE / iPHONE 14 PRO MAX SHELL (430×932) ===
  return (
    <MemberNamesContext.Provider value={memberNames}><div className="relative h-dvh w-full overflow-hidden bookkeeping-page bookkeeping-preview sm:flex sm:items-center sm:justify-center sm:p-4">
      {/* Return to Desktop Panoramic Mode button when previewing phone on a wide screen */}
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

      {/* iPhone 14 Pro Max Calibrated Shell */}
      <div className="relative w-full h-full sm:w-[430px] sm:h-[932px] sm:max-h-[94dvh] bookkeeping-page sm:[--bookkeeping-page-alpha:1] sm:[--bookkeeping-alpha:1] sm:rounded-[50px] sm:shadow-[0_28px_72px_-18px_rgba(61,51,42,0.22)] sm:ring-1 sm:ring-ledger-ink/[0.08] flex flex-col overflow-hidden">
        {/* Fixed Top Bar extending seamlessly behind iPhone Dynamic Island */}
        <header
          className="shrink-0 z-30 bookkeeping-top backdrop-blur-xl border-b border-ledger-surface-muted/60"
          style={phoneShell ? { paddingTop: 'var(--bk-safe-top, 0px)' } : undefined}
        >
          <div className="h-[50px] px-4 flex items-center justify-between">
            <div className="min-w-[56px] flex items-center justify-start">
              {isSubPage ? (
                <button
                  type="button"
                  onClick={handleBackFromSubpage}
                  aria-label="返回上一页"
                  className="-ml-1.5 h-9 px-1.5 rounded-lg inline-flex items-center gap-0.5 text-[13px] font-medium text-ledger-ink-secondary hover:text-ledger-ink active:scale-95 transition-all"
                >
                  <ChevronLeft className="w-4.5 h-4.5 stroke-[2]" />
                  <span>返回</span>
                </button>
              ) : phoneShell ? (
                <button type="button" aria-label="返回应用首页" onClick={()=>postParent({type:'bookkeepingExit'})} className="-ml-1.5 h-11 px-1.5 flex items-center gap-0.5 text-[13px] font-medium text-ledger-ink-secondary"><ChevronLeft className="w-4.5 h-4.5"/>返回</button>
              ) : (
                <span className="text-[11.5px] font-medium text-ledger-ink-muted tabular-nums whitespace-nowrap">
                  {activeTab === 'home' ? shiftMonth(month).label : ''}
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
                  onClick={handleOpenSettings}
                  aria-label="打开设置"
                  className="-mr-1.5 w-9 h-9 rounded-full flex items-center justify-center text-ledger-ink-secondary hover:bg-ledger-surface-muted/80 hover:text-ledger-ink active:scale-95 transition-all focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#C8645E]/30"
                >
                  <Settings className="w-[18.5px] h-[18.5px] stroke-[1.75]" />
                </button>
              )}
            </div>
          </div>
        </header>

        {/* Internal Scrollable Content Area */}
        <main
          ref={mainScrollRef}
          className="flex-1 min-h-0 overflow-y-auto overscroll-contain no-scrollbar"
        >
          {activeTab === 'home' && (
            <HomePage
              homeHeadline={homeHeadline}
              onChangeHomeHeadline={(homeHeadline)=>savePrefs({homeHeadline})}
              lanWallet={wallets.lan}
              peterWallet={wallets.peter}
              activeCardSide={activeCardSide}
              categories={categories}
              transactions={transactions}
              todayApiCost={todayApiCost}
              dailyApiLimit={dailyApiLimit}
              onFlipCard={handleFlipCard}
              onSelectCardSide={setActiveCardSide}
              onOpenBgPicker={(side) => setBgPickerTarget(side)}
              onOpenBudgetEditor={(side) => setBudgetEditorTarget(side)}
              onOpenWalletDetail={handleOpenWalletDetail}
              onOpenApiBudget={openBudget}
              onDrillDownCategory={(category,type) => openRecords(undefined,category,type)}
              onNavigateRecords={openRecords}
            />
          )}

          {activeTab === 'records' && (
            <RecordsPage
              categories={categories}
              transactions={transactions}
              filter={recordsFilter}
              onChangeFilter={setRecordsFilter}
              onSelectTransaction={(tx) => setSelectedTransaction(tx)}
            />
          )}

          {activeTab === 'add' && (
            <AddRecordPage
              accounts={accounts}
              defaultMember={activeCardSide}
              categories={categories}
              onSaveRecord={handleAddRecord}
              onOpenCategoryManager={setCategoryManagerType}
            />
          )}

          {activeTab === 'reports' && (
            <ReportsPage
              categories={categories}
              transactions={transactions}
              onDrillDownCategory={openRecords}
              onSelectTransaction={(tx) => setSelectedTransaction(tx)}
            />
          )}

          {activeTab === 'wallet' && (
            <WalletPage
              activeMember={walletActiveMember}
              onChangeMember={setWalletActiveMember}
              {...walletProps}
              onOpenApiBudget={openBudget}
            />
          )}

          <div hidden={activeTab !== 'api_budget'}><ApiBudgetPage data={apiBudget} onRefresh={refreshBudget}/></div>
          {activeTab === 'settings' && (
            <SettingsPage
              {...settingsProps}
              onOpenWallet={handleOpenWalletDetail}
              onOpenApiBudget={openBudget}
            />
          )}
        </main>

        {/* Fixed Bottom 5-Slot Navigation (首页 · 流水 · + · 报表 · 钱包) */}
        <BottomTabBar
          activeTab={activeTab}
          onChangeTab={(next) => {
            if (next === 'records' && activeTab !== 'records') {
              openRecords();
            } else {
              setActiveTab(next);
            }
          }}
        />

        {sharedOverlays}
      </div>
    </div></MemberNamesContext.Provider>
  );
}
