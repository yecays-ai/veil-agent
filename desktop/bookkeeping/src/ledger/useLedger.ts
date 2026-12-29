import {useEffect, useMemo, useRef, useState} from 'react';
import {currentMonthKey, newId, totals} from './ledger';
import {fromParent, request, snapshotToView, walletToView, type LedgerData, type WalletData} from './backend';
import {defaultMemberNames} from './memberNames';
import type {MemberId, PeterWalletState, WalletProfile} from '../types/ledger';
import type {BudgetSummary} from '../components/ApiBudgetPage';

function useLedgerHost(refresh: () => void, loaded: {current: number | undefined}) {
  const [memberNames, setMemberNames] = useState(defaultMemberNames);
  useEffect(() => {
    refresh();
    const onMessage = (event: MessageEvent) => {
      if (!fromParent(event)) return;
      if (event.data?.type === 'bookkeepingRefresh') {
        if (event.data.force || loaded.current === undefined || loaded.current !== event.data.revision) refresh();
        return;
      }
      if (event.data?.type !== 'bookkeepingTheme') return;

      const {memberNames: names, theme, safeTop, safeBottom, palette} = event.data;
      if (typeof names?.lan === 'string' && typeof names?.peter === 'string') {
        const next = {
          lan: names.lan.trim() || defaultMemberNames.lan,
          peter: names.peter.trim() || defaultMemberNames.peter,
        };
        setMemberNames(current => current.lan === next.lan && current.peter === next.peter ? current : next);
      }
      const {style, dataset} = document.documentElement;
      if (typeof theme === 'string') dataset.theme = theme;
      if (Number.isFinite(safeTop)) style.setProperty('--bk-safe-top', `${Math.max(0, safeTop)}px`);
      if (Number.isFinite(safeBottom)) style.setProperty('--bk-safe-bottom', `${Math.max(0, safeBottom)}px`);
      for (const key of ['shell-solid', 'surface-strong', 'surface-muted', 'ink', 'ink-secondary', 'ink-muted', 'ink-faint', 'border']) {
        const value = palette?.[key];
        if (typeof value === 'string' && CSS.supports('color', value)) style.setProperty(`--veil-ledger-${key}`, value);
        else style.removeProperty(`--veil-ledger-${key}`);
      }
    };
    let midnight: number;
    function nextDay() {
      const end = new Date();
      end.setHours(24, 0, 0, 0);
      midnight = window.setTimeout(() => { refresh(); nextDay(); }, end.getTime() - Date.now());
    }
    nextDay();
    window.addEventListener('focus', refresh);
    window.addEventListener('message', onMessage);
    return () => {
      window.clearTimeout(midnight);
      window.removeEventListener('focus', refresh);
      window.removeEventListener('message', onMessage);
    };
  }, []);
  return memberNames;
}

export function useLedger() {
  const [snapshot, setSnapshot] = useState<ReturnType<typeof snapshotToView> | null>(null);
  const [peterWalletState, setPeterWalletState] = useState<PeterWalletState>(
    {pocketBalance: 0, piggyBalance: 0, goalTitle: '', goalAmount: 0, goalRemaining: 0, receipts: []}
  );
  const [apiBudget, setApiBudget] = useState<BudgetSummary | null>(null);
  const [loadError, setLoadError] = useState('');
  const [toast, setToast] = useState<{text: string; target: Element} | null>(null);
  const toastTimerRef = useRef<number | null>(null);

  useEffect(() => () => {
    if (toastTimerRef.current) window.clearTimeout(toastTimerRef.current);
  }, []);

  const showToast = (text: string, target: Element = document.body) => {
    setToast({text, target});
    if (toastTimerRef.current) window.clearTimeout(toastTimerRef.current);
    toastTimerRef.current = window.setTimeout(() => setToast(null), 2200);
  };
  const showError = (error: unknown) => showToast(String(error), document.querySelector('dialog[open]') ?? document.body);

  const requestVersion = useRef(0);
  const walletRevision = useRef(-1);
  const pendingWallet = useRef(new Map<string, string>());
  function applyWallet(raw: WalletData) {
    if (raw.revision >= walletRevision.current) {
      walletRevision.current = raw.revision;
      setPeterWalletState(walletToView(raw));
    }
  }
  const loaded = useRef<number | undefined>(undefined);
  const applySnapshot = (raw: LedgerData & {ledger_revision?: number}) => {
    loaded.current = raw.ledger_revision;
    setSnapshot(snapshotToView(raw));
    applyWallet(raw.wallet);
  };
  const budgetVersion = useRef(0);
  const refreshBudget = async () => {
    const version = ++budgetVersion.current;
    try {
      const data = await request<BudgetSummary>('/api/budget/summary');
      if (data?.schema_version !== 1 || !data.daily || !data.monthly || !Array.isArray(data.categories))
        throw Error('预算账本不可用');
      if (version === budgetVersion.current) setApiBudget(data);
    } catch (error) {
      if (version === budgetVersion.current) setApiBudget(previous => previous && {...previous, stale: true});
      throw error;
    }
  };
  const refresh = async () => {
    void refreshBudget().catch(() => {});
    const version = ++requestVersion.current;
    try {
      const raw = await request<LedgerData>('/api/bookkeeping');
      if (version !== requestVersion.current) return;
      applySnapshot(raw);
      setLoadError("");
    } catch (error) {
      if (version === requestVersion.current) setLoadError(String(error));
    }
  };
  const memberNames = useLedgerHost(refresh, loaded);

  const mutate = async (action: string, data: unknown = {},
    {success, ...options}: {id?: string; token?: string; expected?: object | null; success?: string} = {}) => {
    const version = ++requestVersion.current;
    try {
      const raw = await request<LedgerData>('/api/bookkeeping', {action, data, ...options, with_revision: true});
      if (version === requestVersion.current) applySnapshot(raw);
      else void refresh();
      const notice = raw.warning || success;
      if (notice) showToast(notice);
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
      const raw = await request<WalletData>('/api/wallet', {...data, id});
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
  const month = currentMonthKey();
  const wallets = useMemo(() => {
    if (!snapshot) return null;
    const {transactions, accounts, prefs: {walletPrefs}} = snapshot;
    const current = transactions.filter(tx => tx.monthKey === month);
    const lanTotalBalance = accounts.reduce((sum, a) => sum + a.original.balance_cents, 0) / 100;

    const buildWallet = (id: MemberId): WalletProfile => {
      const {income, expense} = totals(current.filter(tx => tx.memberId === id));

      return {
        id,
        ...walletPrefs[id],
        displayName: memberNames[id],
        balance: id === 'lan' ? lanTotalBalance : peterWalletState.pocketBalance,
        monthlyIncome: income,
        monthlyExpense: expense,
      };
    };

    return {
      lan: buildWallet('lan'),
      peter: buildWallet('peter'),
    };
  }, [snapshot, peterWalletState.pocketBalance, month, memberNames]);

  const handleExportData = async () => {
    try {
      const {wallet, transactions, periods, ...ledger} = await request<LedgerData>('/api/bookkeeping');
      const backup = {
        ...ledger,
        transactions: transactions.filter(tx => !tx.linkedReceiptId),
        linkedAllowance: transactions.filter(tx => tx.linkedReceiptId),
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
  const handleImportData = () => {
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = '.json,application/json';
    input.onchange = async () => {
      try {
        const file = input.files?.[0];
        if (!file) return;
        const data = JSON.parse(await file.text());
        const {counts, restore, token} = await request<{
          counts: Record<'transactions' | 'accounts' | 'categories', number>; restore: boolean; token: string;
        }>('/api/bookkeeping', {action: 'import_preview', data});
        const mode = restore ? '空白账本将按备份恢复设置、默认账户和预置分类。' : '合并时保留当前账本设置与已有记录。';
        const summary = `新增账单 ${counts.transactions} 笔、账户 ${counts.accounts} 个、分类 ${counts.categories} 个。`;
        if (window.confirm(`导入账本备份？\n${summary}\n${mode}\n聊天转账小票由 ${memberNames.peter} 钱包保留，不重复导入。`))
          await mutate('import_commit', data, {token});
      } catch (e) { showError(e); }
    };
    input.click();
  };

  return {
    snapshot, wallets, peterWalletState, memberNames, apiBudget,
    loadError, refresh, refreshBudget, toast, showToast, mutate, walletAction, handleImportData, handleExportData,
  };
}
