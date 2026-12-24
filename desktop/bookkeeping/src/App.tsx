import { useEffect, useMemo, useRef, useState } from 'react';
import { ChevronLeft, Monitor, Settings } from 'lucide-react';
import { AddRecordPage } from './components/AddRecordPage';
import { ApiBudgetPage,type BudgetSummary } from './components/ApiBudgetPage';
import { BackgroundPickerSheet } from './components/BackgroundPickerSheet';
import { BottomTabBar } from './components/BottomTabBar';
import { BudgetEditSheet } from './components/BudgetEditSheet';
import { CategoryManagerSheet } from './components/CategoryManagerSheet';
import { DesktopWorkspace } from './components/DesktopWorkspace';
import { HomePage } from './components/HomePage';
import { PeterSheetActionMode } from './components/PeterWalletSheets';
import { RecordsPage } from './components/RecordsPage';
import { ReportsPage } from './components/ReportsPage';
import { SettingsPage } from './components/SettingsPage';
import { TransactionDetailSheet } from './components/TransactionDetailSheet';
import { WalletPage } from './components/WalletPage';
import {newId, currentMonthKey, INITIAL_WALLETS, formatCurrency,
} from './ledger/ledger';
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
  WalletProfile,
} from './types/ledger';

import { snapshotToView, walletToView, request } from './ledger/backend';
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
  const [bookName, setBookName] = useState<string>('我们的账本');
  const [homeHeadline, setHomeHeadline] = useState<string>('柴米油盐，外加一只蜘蛛');
  const [monthStartDay, setMonthStartDay] = useState<number>(1);
  const [categories, setCategories] = useState<CategoryMeta[]>([]);
  const [transactions, setTransactions] = useState<TransactionItem[]>([]);
  const [accounts, setAccounts] = useState<RealAccount[]>([]);
  const [peterWalletState, setPeterWalletState] = useState<PeterWalletState>(
    {pocketBalance:0,piggyBalance:0,goalTitle:"",goalAmount:0,goalRemaining:0,receipts:[]}
  );
  const [walletActiveMember, setWalletActiveMember] = useState<MemberId>(()=>new URLSearchParams(location.search).get('member')==='lan'?'lan':'peter');

  const [apiBudget,setApiBudget]=useState<BudgetSummary|null>(null);
  const [ready,setReady] = useState(false);
  const [loadError,setLoadError] = useState("");

  const [walletPrefs, setWalletPrefs] = useState<
    Record<MemberId, { monthlyBudget: number; background: CardBackgroundPreset }>
  >({
    lan: {
      monthlyBudget: INITIAL_WALLETS.lan.monthlyBudget,
      background: INITIAL_WALLETS.lan.background,
    },
    peter: {
      monthlyBudget: INITIAL_WALLETS.peter.monthlyBudget,
      background: INITIAL_WALLETS.peter.background,
    },
  });

  const [activeCardSide, setActiveCardSide] = useState<MemberId>('lan');
  const [bgPickerTarget, setBgPickerTarget] = useState<MemberId | null>(null);
  const [budgetEditorTarget, setBudgetEditorTarget] = useState<MemberId | null>(null);
  const [categoryManagerState, setCategoryManagerState] = useState<{
    open: boolean;
    initialType: 'expense' | 'income';
  }>({ open: false, initialType: 'expense' });
  const [selectedTransaction, setSelectedTransaction] = useState<TransactionItem | null>(
    null
  );
  const [toastText, setToastText] = useState<string | null>(null);

  const [recordsFilter, setRecordsFilter] = useState<RecordsFilterState>({
    monthKey: currentMonthKey(),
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

  const showToast = (msg: string) => {
    setToastText(msg);
    if (toastTimerRef.current) window.clearTimeout(toastTimerRef.current);
    toastTimerRef.current = window.setTimeout(() => {
      setToastText(null);
    }, 2200);
  };

  const requestVersion=useRef(0);
  const walletRevision=useRef(-1);
  const pendingWallet=useRef(new Map<string,string>());
  const applyWallet=(raw:any)=>{if(raw.revision>=walletRevision.current){walletRevision.current=raw.revision;setPeterWalletState(walletToView(raw))}};
  const applySnapshot = (raw:any) => {
    const previousMonth = currentMonthKey();
    const view = snapshotToView(raw);
    applyWallet(raw.wallet);
    if(previousMonth!==currentMonthKey())setRecordsFilter(f=>f.monthKey===previousMonth?{...f,monthKey:currentMonthKey()}:f);
    setTransactions(view.transactions);setAccounts(view.accounts);setCategories(view.categories);
    const p = view.prefs;
    setBookName(p.bookName);setHomeHeadline(p.homeHeadline);setMonthStartDay(p.monthStartDay);
    setWalletPrefs(p.walletPrefs);
  };
  const budgetVersion=useRef(0);
  const refreshBudget=async()=>{const version=++budgetVersion.current;const data=await request('/api/budget/summary');if(data?.schema_version!==1||!data.daily||!data.monthly||!Array.isArray(data.categories))throw Error('预算账本不可用');if(version===budgetVersion.current)setApiBudget(data);return data};
  const refresh = async () => {
    void refreshBudget().catch(()=>{});
    const version=++requestVersion.current;
    try {
      const raw = await request('/api/bookkeeping');
      if(version!==requestVersion.current)return;applySnapshot(raw);
      setReady(true);setLoadError("");
    } catch(e) {if(version===requestVersion.current)setLoadError(String(e));}
  };
  useEffect(()=>{
    void refresh();
    const onFocus=()=>void refresh();
    const onMessage=(event:MessageEvent)=>{if(event.source===window.parent&&event.data?.type==='bookkeepingRefresh'){if(typeof event.data.alpha==='number')document.documentElement.style.setProperty('--bookkeeping-alpha',String(event.data.alpha));if(event.data.refresh!==false)void refresh()}};
    window.addEventListener('focus',onFocus);window.addEventListener('message',onMessage);
    return()=>{window.removeEventListener('focus',onFocus);window.removeEventListener('message',onMessage)};
  },[]);
  const mutate = async(action:string,data?:any,id?:string,token?:string)=>{
    const version=++requestVersion.current;
    try {const raw=await request('/api/bookkeeping',{action,data,id,token});if(version===requestVersion.current)applySnapshot(raw);else void refresh();return true;}catch(e){showToast(String(e));return false;}
  };
  const walletAction=async(data:any)=>{
    const key=JSON.stringify(data);
    const id=pendingWallet.current.get(key)||newId();pendingWallet.current.set(key,id);
    try{applyWallet(await request('/api/wallet',{...data,id}));pendingWallet.current.delete(key);void refresh();return true;}catch(e){showToast(String(e));return false;}
  };
  const todayApiCost=Number(apiBudget?.daily.spent_cny??NaN);
  const dailyApiLimit=Number(apiBudget?.daily.limit_cny??NaN);
  const wallets = useMemo<Record<MemberId, WalletProfile>>(() => {
    const totals: Record<MemberId, { income: number; expense: number }> = {
      lan: { income: 0, expense: 0 },
      peter: { income: 0, expense: 0 },
    };

    for (const tx of transactions) {
      if (tx.monthKey !== currentMonthKey()) continue;
      if (tx.type === 'income') totals[tx.memberId].income += tx.amount;
      else if (tx.type === 'expense') totals[tx.memberId].expense += tx.amount;
    }

    // Single source of truth: Home flip-card total balance === Wallet total balance
    const lanTotalBalance =
      Math.round(accounts.reduce((sum, acc) => sum + acc.balance, 0) * 100) / 100;
    const peterTotalBalance = Math.round(peterWalletState.pocketBalance * 100) / 100;

    const buildWallet = (id: MemberId): WalletProfile => {
      const base = INITIAL_WALLETS[id];
      const pref = walletPrefs[id];
      const inc = Math.round(totals[id].income * 100) / 100;
      const exp = Math.round(totals[id].expense * 100) / 100;
      const balance = id === 'lan' ? lanTotalBalance : peterTotalBalance;

      return {
        ...base,
        balance,
        monthlyIncome: inc,
        monthlyExpense: exp,
        monthlyBudget: pref.monthlyBudget,
        background: pref.background,
      };
    };

    return {
      lan: buildWallet('lan'),
      peter: buildWallet('peter'),
    };
  }, [transactions, accounts, peterWalletState.pocketBalance, walletPrefs]);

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
  const handleAddCategory=(cat:CategoryMeta)=>mutate('save_category',cat);
  const handleDeleteCategory=(id:string)=>mutate('delete_category',undefined,id);
  const handlePeterAction=({mode,amount,title}:{mode:PeterSheetActionMode,amount:number,title:string})=>{
    const action=({spend:'expense',piggy_in:'save',piggy_out:'withdraw'} as Record<string,string>)[mode]||mode;
    return walletAction({action,amount_cents:Math.round(amount*100),reason:title});
  };
  const handleEditPeterReceipt=(r:PeterReceiptItem)=>walletAction({action:'edit',target_id:r.id,target_revision:r.revision,amount_cents:Math.round(r.amount*100),reason:r.title});
  const handleDeletePeterReceipt=(id:string)=>walletAction({action:'delete',target_id:id,target_revision:peterWalletState.receipts.find(r=>r.id===id)?.revision});
  const handleAddAccount=(acc:RealAccount)=>mutate('save_account',{id:acc.id,name:acc.name,subtitle:acc.subtitle,kind:acc.kind,accentColor:acc.accentColor,balance_cents:Math.round(acc.balance*100)});
  const handleDeleteAccount=(id:string)=>mutate('delete_account',undefined,id);
  const handleExportData=async()=>{
    try{const payload=await request('/api/bookkeeping');delete payload.wallet;payload.linkedAllowance=payload.transactions.filter((t:any)=>t.linkedReceiptId);payload.transactions=payload.transactions.filter((t:any)=>!t.linkedReceiptId);const url=URL.createObjectURL(new Blob([JSON.stringify(payload,null,2)],{type:'application/json'}));const a=document.createElement('a');a.href=url;a.download='our-ledger-backup.json';a.click();URL.revokeObjectURL(url);}catch(e){showToast(String(e));}
  };
  const handleImportData=()=>{
    const input=document.createElement('input');input.type='file';input.accept='.json,application/json';
    input.onchange=async()=>{try{const file=input.files?.[0];if(!file)return;const data=JSON.parse(await file.text());const preview=await request('/api/bookkeeping',{action:'import_preview',data});
    if(window.confirm('导入账本备份？\n新增账单 '+preview.counts.transactions+' 笔、账户 '+preview.counts.accounts+' 个、分类 '+preview.counts.categories+' 个；聊天转账小票由 Peter 钱包保留，不在此重复导入。'))await mutate('import_commit',data,undefined,preview.token);}catch(e){showToast(String(e));}};input.click();
  };
  const recordData=(t:TransactionItem)=>({id:t.id,title:t.title,category:t.category,memberId:t.memberId,type:t.type,amount_cents:Math.round(t.amount*100),dateKey:t.dateKey,timeLabel:t.timeLabel,note:t.note,accountId:t.accountId,accountName:t.accountName,isShared:t.isShared});
  const handleAddRecord=async(t:TransactionItem)=>{
    if(!await mutate('add_transaction',recordData(t)))return false;
    setActiveCardSide(t.memberId);if(!isWideScreen||forcePhonePreview)setActiveTab('home');
    showToast('已记账 · ¥'+formatCurrency(t.amount));return true;
  };
  const handleEditTransaction=async(t:TransactionItem)=>{if(await mutate('edit_transaction',recordData(t)))setSelectedTransaction(null);};
  const handleDeleteTransaction=async(id:string)=>{if(await mutate('delete_transaction',undefined,id))setSelectedTransaction(null);};
  const handleDrillDownFromHome = (
    category: TransactionCategory,
    type: 'expense' | 'income'
  ) => {
    setRecordsFilter({
      monthKey: currentMonthKey(),
      member: 'all',
      type,
      category,
    });
    setActiveTab('records');
  };

  const handleDrillDownFromReports = (
    monthKey: string,
    category: TransactionCategory,
    type: 'expense' | 'income'
  ) => {
    setRecordsFilter({
      monthKey,
      member: 'all',
      type,
      category,
    });
    setActiveTab('records');
  };

  const handleOpenAllRecords = () => {
    setRecordsFilter({
      monthKey: currentMonthKey(),
      member: 'all',
      type: 'all',
      category: 'all',
    });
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

  const sharedOverlays = (
    <>
      {loadError && ready && <button onClick={refresh} className="absolute z-[70] top-2 left-2 rounded-lg p-2 text-xs bg-[#FAEEEE] text-[#C8645E]">账本未刷新 · 重试</button>}
      {toastText && (
        <div
          role="status"
          aria-live="polite"
          className="pointer-events-none absolute top-16 left-1/2 -translate-x-1/2 z-[60] px-3.5 py-2 rounded-full bg-[#3A312B]/92 text-[#FFFDF9] text-[12px] font-medium whitespace-nowrap shadow-lg animate-sheet-up"
        >
          {toastText}
        </div>
      )}

      <BackgroundPickerSheet
        wallet={bgPickerTarget ? wallets[bgPickerTarget] : null}
        onClose={() => setBgPickerTarget(null)}
        onSelectBackground={(bg)=>bgPickerTarget?handleUpdateBackground(bgPickerTarget,bg):Promise.resolve(false)}
      />

      <BudgetEditSheet
        wallet={budgetEditorTarget ? wallets[budgetEditorTarget] : null}
        onClose={() => setBudgetEditorTarget(null)}
        onSaveBudget={(amount)=>budgetEditorTarget?handleSaveBudget(budgetEditorTarget,amount):Promise.resolve(false)}
      />

      <CategoryManagerSheet
        isOpen={categoryManagerState.open}
        initialType={categoryManagerState.initialType}
        categories={categories}
        onClose={() => setCategoryManagerState((prev) => ({ ...prev, open: false }))}
        onAddCategory={handleAddCategory}
        onUpdateCategory={handleAddCategory}
        onDeleteCategory={handleDeleteCategory}
      />

      <TransactionDetailSheet
        categories={categories}
        transaction={selectedTransaction}
        key={selectedTransaction?.id}
        accounts={accounts}
        onSave={handleEditTransaction}
        onDelete={handleDeleteTransaction}
        onOpenWallet={()=>{setSelectedTransaction(null);handleOpenWalletDetail("peter")}}
        onClose={() => setSelectedTransaction(null)}
      />
    </>
  );

  if(!ready) return <div className="p-5 text-sm">{loadError?<><p>{loadError}</p><button onClick={refresh}>重试</button></>:"正在加载账本…"}</div>;

  // === DESKTOP SINGLE-PAGE PANORAMIC VIEW (>= 1024px) ===
  if (showDesktopView) {
    return (
      <div className="relative h-dvh w-full overflow-hidden">
        <DesktopWorkspace
          bookName={bookName}
          homeHeadline={homeHeadline}
          monthStartDay={monthStartDay}
          lanWallet={wallets.lan}
          peterWallet={wallets.peter}
          activeCardSide={activeCardSide}
          categories={categories}
          transactions={transactions}
          accounts={accounts}
          peterWalletState={peterWalletState}
          recordsFilter={recordsFilter}
          dailyApiLimit={dailyApiLimit}
          apiBudget={apiBudget}
          refreshBudget={refreshBudget}
          initialBudget={initialView==='api_budget'}
          todayApiCost={todayApiCost}
          onChangeBookName={(bookName)=>savePrefs({bookName})}
          onChangeHomeHeadline={(homeHeadline)=>savePrefs({homeHeadline})}
          onChangeMonthStartDay={(monthStartDay)=>savePrefs({monthStartDay})}
          onFlipCard={handleFlipCard}
          onSelectCardSide={setActiveCardSide}
          onOpenBgPicker={(side) => setBgPickerTarget(side)}
          onOpenBudgetEditor={(side) => setBudgetEditorTarget(side)}
          onOpenCategoryManager={(type) =>
            setCategoryManagerState({ open: true, initialType: type })
          }
          onSaveRecord={handleAddRecord}
          onChangeRecordsFilter={setRecordsFilter}
          onSelectTransaction={(tx) => setSelectedTransaction(tx)}
          onPeterAction={handlePeterAction}
          onEditPeterReceipt={handleEditPeterReceipt}
          onDeletePeterReceipt={handleDeletePeterReceipt}
          onAddAccount={handleAddAccount}
          onDeleteAccount={handleDeleteAccount}
          onExportData={handleExportData}
          onImportData={handleImportData}
          onSwitchToPhonePreview={() => setForcePhonePreview(true)}
        />
        {sharedOverlays}
      </div>
    );
  }

  // === MOBILE / iPHONE 14 PRO MAX SHELL (430×932) ===
  return (
    <div className="relative h-dvh w-full overflow-hidden bookkeeping-page bookkeeping-preview sm:flex sm:items-center sm:justify-center sm:p-4">
      {/* Return to Desktop Panoramic Mode button when previewing phone on a wide screen */}
      {isWideScreen && forcePhonePreview && (
        <button
          type="button"
          onClick={() => setForcePhonePreview(false)}
          className="fixed top-4 right-5 z-50 h-9 px-3.5 rounded-full bg-[#3A312B] text-[#FFFDF9] text-[12px] font-medium inline-flex items-center gap-1.5 shadow-lg hover:bg-[#4D423A] active:scale-95 transition-all"
        >
          <Monitor className="w-3.5 h-3.5 stroke-[1.9]" />
          <span>回到桌面全览</span>
        </button>
      )}

      {/* iPhone 14 Pro Max Calibrated Shell */}
      <div className="relative w-full h-full sm:w-[430px] sm:h-[932px] sm:max-h-[94dvh] bookkeeping-page sm:rounded-[50px] sm:shadow-[0_28px_72px_-18px_rgba(61,51,42,0.22)] sm:ring-1 sm:ring-[#332B25]/[0.08] flex flex-col overflow-hidden">
        {/* Fixed Top Bar honoring iPhone 14 Pro Max Dynamic Island top safe area */}
        <header className="shrink-0 z-30 bookkeeping-top backdrop-blur-xl border-b border-[#EFE7DC]/60">
          <div className="h-[50px] px-4 flex items-center justify-between">
            <div className="min-w-[56px] flex items-center justify-start">
              {isSubPage ? (
                <button
                  type="button"
                  onClick={handleBackFromSubpage}
                  aria-label="返回上一页"
                  className="-ml-1.5 h-9 px-1.5 rounded-lg inline-flex items-center gap-0.5 text-[13px] font-medium text-[#5C5249] hover:text-[#332B25] active:scale-95 transition-all"
                >
                  <ChevronLeft className="w-4.5 h-4.5 stroke-[2]" />
                  <span>返回</span>
                </button>
              ) : phoneShell ? (
                <button type="button" aria-label="返回应用首页" onClick={()=>window.parent.postMessage({type:'bookkeepingExit'},'*')} className="-ml-1.5 h-11 px-1.5 flex items-center gap-0.5 text-[13px] font-medium text-[#5C5249]"><ChevronLeft className="w-4.5 h-4.5"/>返回</button>
              ) : (
                <span className="text-[11.5px] font-medium text-[#968B81] tabular-nums whitespace-nowrap">
                  {activeTab === 'home' ? (new Date().getMonth()+1)+'月' : ''}
                </span>
              )}
            </div>

            <h1 className="text-[15.5px] font-semibold text-[#332B25] tracking-[-0.01em] whitespace-nowrap truncate">
              {pageTitleMap[activeTab]}
            </h1>

            <div className="min-w-[56px] flex items-center justify-end">
              {!isSubPage && (
                <button
                  type="button"
                  onClick={handleOpenSettings}
                  aria-label="打开设置"
                  className="-mr-1.5 w-9 h-9 rounded-full flex items-center justify-center text-[#6E645C] hover:bg-[#EFE8DD]/80 hover:text-[#332B25] active:scale-95 transition-all focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#C8645E]/30"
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
              onDrillDownCategory={handleDrillDownFromHome}
              onNavigateRecords={(period)=>{setRecordsFilter({monthKey:period,member:"all",type:"all",category:"all"});setActiveTab("records")}}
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
              onOpenCategoryManager={(type) =>
                setCategoryManagerState({ open: true, initialType: type })
              }
            />
          )}

          {activeTab === 'reports' && (
            <ReportsPage
              categories={categories}
              transactions={transactions}
              onDrillDownCategory={handleDrillDownFromReports}
              onSelectTransaction={(tx) => setSelectedTransaction(tx)}
            />
          )}

          {activeTab === 'wallet' && (
            <WalletPage
              activeMember={walletActiveMember}
              onChangeMember={setWalletActiveMember}
              lanWallet={wallets.lan}
              accounts={accounts}
              peterWalletState={peterWalletState}
              todayApiCost={todayApiCost}
              dailyApiLimit={dailyApiLimit}
              onPeterAction={handlePeterAction}
              onEditPeterReceipt={handleEditPeterReceipt}
              onDeletePeterReceipt={handleDeletePeterReceipt}
              onAddAccount={handleAddAccount}
          onDeleteAccount={handleDeleteAccount}
              onOpenApiBudget={openBudget}
            />
          )}

          <div hidden={activeTab !== 'api_budget'}><ApiBudgetPage data={apiBudget} onRefresh={refreshBudget}/></div>
          {activeTab === 'settings' && (
            <SettingsPage
              bookName={bookName}
              homeHeadline={homeHeadline}
              monthStartDay={monthStartDay}
              categories={categories}
              lanWallet={wallets.lan}
              peterWallet={wallets.peter}
              todayApiCost={todayApiCost}
              dailyApiLimit={dailyApiLimit}
              accountCount={accounts.length}
              onChangeBookName={(bookName)=>savePrefs({bookName})}
              onChangeHomeHeadline={(homeHeadline)=>savePrefs({homeHeadline})}
              onChangeMonthStartDay={(monthStartDay)=>savePrefs({monthStartDay})}
              onOpenCategoryManager={() =>
                setCategoryManagerState({ open: true, initialType: 'expense' })
              }
              onOpenBgPicker={(side) => setBgPickerTarget(side)}
              onOpenBudgetEditor={(side) => setBudgetEditorTarget(side)}
              onOpenWallet={handleOpenWalletDetail}
              onOpenApiBudget={openBudget}
              onExportData={handleExportData}
              onImportData={handleImportData}
            />
          )}
        </main>

        {/* Fixed Bottom 5-Slot Navigation (首页 · 流水 · + · 报表 · 钱包) */}
        <BottomTabBar
          activeTab={activeTab}
          onChangeTab={(next) => {
            if (next === 'records' && activeTab !== 'records') {
              handleOpenAllRecords();
            } else {
              setActiveTab(next);
            }
          }}
        />

        {sharedOverlays}
      </div>
    </div>
  );
}
