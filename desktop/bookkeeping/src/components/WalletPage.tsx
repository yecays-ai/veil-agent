import {BottomSheet,sheetPanelClass} from './BottomSheet';
import React, { useState } from 'react';
import {
  Banknote,
  ChevronRight,
  CreditCard,
  Heart,
  Plus,
  Smartphone,
  Sparkles,
  X,
} from 'lucide-react';
import { formatCurrency, formatSignedCurrency } from '../ledger/ledger';
import {
  MemberId,
  PeterReceiptItem,
  PeterWalletState,
  RealAccount,
  WalletProfile,
} from '../types/ledger';
import { WarmCategoryIcon } from './HandDrawnIcons';
import {
  PeterActionSheet,
  PeterReceiptEditSheet,
  PeterSheetActionMode, RECEIPT_TYPE_LABEL,
} from './PeterWalletSheets';
import { MinimalSpiderMark, SilkHeartMark } from './SpiderMotifs';

interface WalletPageProps {
  activeMember: MemberId;
  onChangeMember: (member: MemberId) => void;
  lanWallet: WalletProfile;
  accounts: RealAccount[];
  peterWalletState: PeterWalletState;
  todayApiCost: number;
  dailyApiLimit: number;
  onPeterAction: (payload: {
    mode: PeterSheetActionMode;
    amount: number;
    title: string;
  }) => Promise<boolean>;
  onEditPeterReceipt: (updated: PeterReceiptItem) => Promise<boolean>;
  onDeletePeterReceipt: (id: string) => Promise<boolean>;
  onAddAccount: (account: RealAccount) => Promise<boolean>;
  onDeleteAccount:(id:string)=>Promise<boolean>;
  onOpenApiBudget: () => void;
  embedded?: boolean;
}

export const WalletPage: React.FC<WalletPageProps> = ({
  activeMember,
  onChangeMember,
  lanWallet,
  accounts,
  peterWalletState,
  todayApiCost,
  dailyApiLimit,
  onPeterAction,
  onEditPeterReceipt,
  onDeletePeterReceipt,
  onAddAccount,
  onDeleteAccount,
  onOpenApiBudget,
  embedded = false,
}) => {
  const [peterActionMode, setPeterActionMode] = useState<PeterSheetActionMode | null>(null);
  const [editingReceipt, setEditingReceipt] = useState<PeterReceiptItem | null>(null);
  const [editingAccount, setEditingAccount] = useState<RealAccount | null>(null);
  const [accountBalanceText, setAccountBalanceText] = useState('');
  const [saving,setSaving]=useState(false);

  // Peter piggy bank math (debt included in target gap)
  const debt = peterWalletState.pocketBalance < 0 ? Math.abs(peterWalletState.pocketBalance) : 0;
  const totalGap = Math.max(0,Math.round((peterWalletState.goalAmount-peterWalletState.piggyBalance+debt)*100)/100);
  const goalProgress =
    peterWalletState.goalAmount > 0
      ? Math.min(100, Math.round((peterWalletState.piggyBalance / peterWalletState.goalAmount) * 100))
      : 0;
  const isGoalAchieved = peterWalletState.goalAmount > 0 && totalGap === 0;

  const totalRealAssets = lanWallet.balance;

  const renderAccountIcon = (kind: RealAccount['kind']) => {
    switch (kind) {
      case 'bank':
        return <CreditCard className="w-4 h-4 stroke-[1.8]" />;
      case 'wechat':
      case 'alipay':
        return <Smartphone className="w-4 h-4 stroke-[1.8]" />;
      case 'cash':
        return <Banknote className="w-4 h-4 stroke-[1.8]" />;
    }
  };

  const openAccountEditor = (acc: RealAccount) => {
    setEditingAccount(acc);
    setAccountBalanceText(String(acc.balance));
  };

  const isNew=!!editingAccount&&!accounts.some(a=>a.id===editingAccount.id);
  const newAccount=()=>openAccountEditor({id:crypto.randomUUID(),name:'',subtitle:'自定义账户',kind:'bank',accentColor:'#95779E',balance:0});
  const saveAccount=async(e:React.FormEvent)=>{
    e.preventDefault();if(!editingAccount||saving)return;
    const balance=Number(accountBalanceText);
    if(!editingAccount.name.trim()||!Number.isFinite(balance))return;
    setSaving(true);try{if(await onAddAccount({...editingAccount,balance}))setEditingAccount(null)}finally{setSaving(false)}
  };
  return (
    <div className={embedded ? 'space-y-4' : 'px-4 pt-2 pb-6 space-y-4'}>
      {/* Top Dual Member Switcher (hidden when embedded separately on desktop) */}
      {!embedded && (
        <div
          className="grid grid-cols-2 p-1 rounded-[14px] bg-[#EFE8DD]"
          role="tablist"
          aria-label="切换钱包成员"
        >
          <button
            type="button"
            role="tab"
            aria-selected={activeMember === 'peter'}
            onClick={() => onChangeMember('peter')}
            className={`h-9 rounded-[11px] text-[12.5px] font-medium inline-flex items-center justify-center gap-1.5 transition-all whitespace-nowrap ${
              activeMember === 'peter'
                ? 'bg-[#FFFDF9] text-[#332B25] shadow-[0_1px_4px_rgba(61,51,42,0.08)]'
                : 'text-[#8C8279] hover:text-[#332B25]'
            }`}
          >
            <MinimalSpiderMark className="w-3.5 h-3.5 text-[#537391]" />
            <span>Peter 的小钱包</span>
          </button>

          <button
            type="button"
            role="tab"
            aria-selected={activeMember === 'lan'}
            onClick={() => onChangeMember('lan')}
            className={`h-9 rounded-[11px] text-[12.5px] font-medium inline-flex items-center justify-center gap-1.5 transition-all whitespace-nowrap ${
              activeMember === 'lan'
                ? 'bg-[#FFFDF9] text-[#332B25] shadow-[0_1px_4px_rgba(61,51,42,0.08)]'
                : 'text-[#8C8279] hover:text-[#332B25]'
            }`}
          >
            <SilkHeartMark className="w-3.5 h-3.5 text-[#C8645E]" />
            <span>Lan 的账户</span>
          </button>
        </div>
      )}

      {/* === PETER'S VIRTUAL POCKET WALLET === */}
      {activeMember === 'peter' ? (
        <div className="space-y-4">
          {/* 1. Peter Pocket Card (Linen Parchment) */}
          <section
            aria-label="Peter 的口袋零花钱"
            className="rounded-[24px] bg-[#F2ECE0] border border-[#E0D5C5] px-5 pt-4 pb-3.5 shadow-[0_10px_28px_-16px_rgba(61,51,42,0.16)]"
          >
            <div className="flex items-center justify-between">
              <span className="text-[15px] font-semibold text-[#332B25]">Peter 的小钱包</span>
              <MinimalSpiderMark className="w-6 h-6 text-[#3A312B]" />
            </div>

            <div className="mt-3 text-[11.5px] text-[#8E8379]">总余额 · 口袋里的零花钱</div>
            <div className="mt-1 font-serif-num text-[38px] leading-[1.08] font-semibold tracking-[-0.02em] text-[#332B25]">
              {formatSignedCurrency(peterWalletState.pocketBalance)}
            </div>

            {/* Three Independent Quick Actions: +奖励 / -支出 / -罚款 */}
            <div className="mt-4 grid grid-cols-3 gap-2">
              <button
                type="button"
                onClick={() => setPeterActionMode('reward')}
                className="h-9 rounded-full bg-[#FFFDF9] border border-[#E6DCCE] text-[12px] font-medium text-[#332B25] shadow-[0_1px_2px_rgba(61,51,42,0.04)] hover:bg-[#FAF5EE] active:scale-[0.97] transition-all whitespace-nowrap"
              >
                + 奖励
              </button>
              <button
                type="button"
                onClick={() => setPeterActionMode('spend')}
                className="h-9 rounded-full bg-[#FFFDF9] border border-[#E6DCCE] text-[12px] font-medium text-[#332B25] shadow-[0_1px_2px_rgba(61,51,42,0.04)] hover:bg-[#FAF5EE] active:scale-[0.97] transition-all whitespace-nowrap"
              >
                − 支出
              </button>
              <button
                type="button"
                onClick={() => setPeterActionMode('fine')}
                className="h-9 rounded-full bg-[#FFFDF9] border border-[#E6DCCE] text-[12px] font-medium text-[#C8645E] shadow-[0_1px_2px_rgba(61,51,42,0.04)] hover:bg-[#FAF0EF] active:scale-[0.97] transition-all whitespace-nowrap"
              >
                − 罚款
              </button>
            </div>
          </section>

          {/* 2. 储蓄罐 (Piggy Bank & Goal Progress) */}
          <section aria-label="储蓄罐与目标" className="warm-card rounded-[22px] px-4 py-4">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                <Heart className="w-4 h-4 text-[#C8645E] stroke-[1.8]" />
                <span className="text-[14.5px] font-semibold text-[#332B25]">储蓄罐</span>
                {isGoalAchieved && (
                  <span className="ml-1 inline-flex items-center gap-0.5 px-2 py-0.5 rounded-full bg-[#EDF5F0] text-[#4E8A74] text-[10px] font-medium">
                    <Sparkles className="w-2.5 h-2.5" />
                    <span>目标达成</span>
                  </span>
                )}
              </div>
              <span className="font-serif-num text-[17px] font-semibold text-[#332B25]">
                ¥{formatCurrency(peterWalletState.piggyBalance)}
              </span>
            </div>

            <div className="mt-2 text-[12px] leading-relaxed text-[#7D7268]">
              {peterWalletState.goalAmount > 0 ? (
                <>
                  <span className="text-[#5C5249]">{peterWalletState.goalTitle}</span>
                  <span> · </span>
                  <span className="tabular-nums">
                    ¥{formatCurrency(peterWalletState.piggyBalance)} / ¥
                    {formatCurrency(peterWalletState.goalAmount)}
                  </span>
                  {!isGoalAchieved && (
                    <span className="tabular-nums">
                      ，还差{' '}
                      <span className="font-medium text-[#332B25]">
                        ¥{formatCurrency(totalGap)}
                      </span>
                      {debt > 0 ? '（含欠款）' : ''}
                    </span>
                  )}
                </>
              ) : (
                <span className="text-[#9E9388]">还没有设储蓄目标，给 Peter 定一个小愿望吧</span>
              )}
            </div>

            {/* Progress Track */}
            <div className="mt-3 h-[6px] w-full rounded-full bg-[#EFE7DC] overflow-hidden">
              <div
                className="h-full rounded-full transition-all duration-300"
                style={{
                  width: `${isGoalAchieved ? 100 : goalProgress}%`,
                  backgroundColor: isGoalAchieved ? '#4E8A74' : '#C8645E',
                }}
              />
            </div>

            {/* Piggy Bank Actions */}
            <div className="mt-3.5 flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setPeterActionMode('piggy_in')}
                  className="h-8 px-3.5 rounded-[10px] bg-[#FAF6F0] border border-[#E6DCCE] text-[12px] font-medium text-[#332B25] hover:bg-[#F3EBE0] active:scale-95 transition-all whitespace-nowrap"
                >
                  存一点
                </button>
                <button
                  type="button"
                  onClick={() => setPeterActionMode('piggy_out')}
                  disabled={peterWalletState.piggyBalance <= 0}
                  className="h-8 px-3.5 rounded-[10px] bg-[#FAF6F0] border border-[#E6DCCE] text-[12px] font-medium text-[#332B25] hover:bg-[#F3EBE0] disabled:opacity-40 active:scale-95 transition-all whitespace-nowrap"
                >
                  取一点
                </button>
              </div>

              <button
                type="button"
                onClick={() => setPeterActionMode('goal')}
                className="h-8 px-3.5 rounded-[10px] bg-[#FAF6F0] border border-[#E6DCCE] text-[12px] font-medium text-[#332B25] hover:bg-[#F3EBE0] active:scale-95 transition-all whitespace-nowrap"
              >
                设置目标
              </button>
            </div>
          </section>

          {/* 3. 零花钱小票 (Receipt Timeline — Tap to Edit/Delete) */}
          <section
            aria-label="零花钱小票"
            className="bg-[#FFFDF9] rounded-[22px] border border-[#EAE0D2] shadow-[0_6px_20px_-14px_rgba(61,51,42,0.14)] px-4 pt-4 pb-2"
          >
            <h3 className="text-center text-[13.5px] font-semibold text-[#5C5249] pb-3 border-b border-dashed border-[#E6DDD0]">
              零花钱小票
            </h3>

            {peterWalletState.receipts.length === 0 ? (
              <div className="py-10 text-center text-[12px] text-[#A2978C]">
                小票还是空的，试试上面的奖励或罚款记一笔
              </div>
            ) : (
              <div className="divide-y divide-dashed divide-[#EFE7DC]">
                {peterWalletState.receipts.map((item) => {
                  const isPlus =
                    item.actionType === 'reward' ||
                    item.actionType === 'chat_transfer' ||
                    item.actionType === 'piggy_out';
                  const isMinus =
                    item.actionType === 'spend' ||
                    item.actionType === 'fine' ||
                    item.actionType === 'debt' ||
                    item.actionType === 'piggy_in';

                  return (
                    <button
                      key={item.id}
                      type="button"
                      onClick={() => setEditingReceipt(item)}
                      className="w-full py-3.5 flex items-start justify-between gap-3 text-left hover:bg-[#FAF6F0]/70 active:bg-[#F4EDE3] rounded-lg px-1 -mx-1 transition-colors"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="text-[13px] leading-snug text-[#332B25] break-words">
                          {item.title}
                        </div>
                        <div className="mt-1.5 text-[10.5px] text-[#9E9388] tabular-nums">
                          {item.actor} · {RECEIPT_TYPE_LABEL[item.actionType]} · {item.timestamp}
                        </div>
                      </div>

                      <div
                        className={`shrink-0 font-serif-num text-[14.5px] font-semibold tabular-nums pt-0.5 ${
                          isPlus
                            ? 'text-[#4E8A74]'
                            : isMinus
                            ? 'text-[#C8645E]'
                            : 'text-[#332B25]'
                        }`}
                      >
                        {isPlus ? '+' : isMinus ? '−' : ''}¥{formatCurrency(item.amount)}
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
          </section>
        </div>
      ) : (
        /* === LAN'S WALLET (Matched Linen Card Style + Real Accounts) === */
        <div className="space-y-4">
          {/* Matched Warm Linen Summary Card */}
          <section
            aria-label="Lan 的小钱包"
            className="rounded-[24px] bg-[#F2ECE0] border border-[#E0D5C5] px-5 pt-4 pb-4 shadow-[0_10px_28px_-16px_rgba(61,51,42,0.16)]"
          >
            <div className="flex items-center justify-between">
              <span className="text-[15px] font-semibold text-[#332B25]">Lan 的小钱包</span>
              <SilkHeartMark className="w-5 h-5 text-[#C8645E]" />
            </div>

            <div className="mt-3 text-[11.5px] text-[#8E8379]">总余额 · 名下账户汇总</div>
            <div className="mt-1 font-serif-num text-[38px] leading-[1.08] font-semibold tracking-[-0.02em] text-[#332B25]">
              {formatSignedCurrency(totalRealAssets)}
            </div>

            <div className="mt-3.5 pt-3 border-t border-[#E3D9CA] flex items-center justify-between text-[11.5px] text-[#7D7268] tabular-nums">
              <span>
                本月收入{' '}
                <strong className="font-medium text-[#4E8A74]">
                  ¥{formatCurrency(lanWallet.monthlyIncome)}
                </strong>
              </span>
              <span>
                本月支出{' '}
                <strong className="font-medium text-[#332B25]">
                  ¥{formatCurrency(lanWallet.monthlyExpense)}
                </strong>
              </span>
            </div>
          </section>

          {/* Real Accounts List */}
          <section aria-label="账户列表">
            <div className="px-1.5 mb-1.5 flex items-center justify-between">
              <span className="text-[11px] font-medium text-[#988E84]">
                名下账户（点击可校对余额）
              </span>
              <button
                type="button"
                onClick={newAccount}
                className="inline-flex items-center gap-0.5 text-[11px] font-medium text-[#C8645E] hover:underline"
              >
                <Plus className="w-3 h-3 stroke-[2.2]" />
                <span>新增</span>
              </button>
            </div>

            <div className="warm-card rounded-[20px] overflow-hidden divide-y divide-[#F2ECE2]">
              {accounts.map((acc) => (
                <button
                  key={acc.id}
                  type="button"
                  onClick={() => openAccountEditor(acc)}
                  className="w-full min-h-[60px] px-4 py-3 flex items-center justify-between gap-3 text-left hover:bg-[#FAF6F0] active:bg-[#F3ECE2] transition-colors"
                >
                  <div className="flex items-center gap-3 min-w-0">
                    <div
                      className="w-9 h-9 rounded-[11px] flex items-center justify-center text-[#FFFDF9] shrink-0"
                      style={{ backgroundColor: acc.accentColor }}
                    >
                      {renderAccountIcon(acc.kind)}
                    </div>
                    <div className="min-w-0">
                      <div className="text-[13.5px] font-medium text-[#332B25] truncate">
                        {acc.name}
                      </div>
                      <div className="text-[11px] text-[#968B81] truncate">{acc.subtitle}</div>
                    </div>
                  </div>

                  <div className="flex items-center gap-1 shrink-0">
                    <span className="font-serif-num text-[15px] font-semibold text-[#332B25] tabular-nums">
                      ¥{formatCurrency(acc.balance)}
                    </span>
                    <ChevronRight className="w-4 h-4 text-[#B4A99E] stroke-[1.7]" />
                  </div>
                </button>
              ))}
            </div>
          </section>

          {/* Quick Jump to API Cost (shown on mobile wallet tab; desktop already has top live API bar) */}
          {!embedded && (
            <button
              type="button"
              onClick={onOpenApiBudget}
              className="w-full warm-card rounded-[20px] px-4 py-3.5 flex items-center justify-between gap-3 text-left hover:bg-[#FAF6F0] active:scale-[0.995] transition-all"
            >
              <div className="flex items-center gap-3 min-w-0">
                <div className="w-9 h-9 rounded-[11px] bg-[#F6EEF2] flex items-center justify-center shrink-0">
                  <WarmCategoryIcon iconId="gem" className="w-5 h-5" />
                </div>
                <div className="min-w-0">
                  <div className="text-[13.5px] font-medium text-[#332B25]">
                    Peter API 费用与预算
                  </div>
                  <div className="text-[11px] text-[#968B81] tabular-nums">
                    今日已用 ¥{formatCurrency(todayApiCost)} / 上限 ¥{formatCurrency(dailyApiLimit)}
                  </div>
                </div>
              </div>
              <ChevronRight className="w-4 h-4 text-[#B4A99E] stroke-[1.7] shrink-0" />
            </button>
          )}
        </div>
      )}

      {/* Peter Action Bottom Sheet */}
      <PeterActionSheet
        mode={peterActionMode}
        currentGoalTitle={peterWalletState.goalTitle}
        currentGoalAmount={peterWalletState.goalAmount}
        pocketBalance={peterWalletState.pocketBalance}
        piggyBalance={peterWalletState.piggyBalance}
        onClose={() => setPeterActionMode(null)}
        onConfirm={onPeterAction}
      />

      {/* Peter Receipt Edit Bottom Sheet */}
      <PeterReceiptEditSheet
        receipt={editingReceipt}
        onClose={() => setEditingReceipt(null)}
        onSave={onEditPeterReceipt}
        onDelete={onDeletePeterReceipt}
      />

      {editingAccount&&(
        <BottomSheet label={isNew?'新增账户':'编辑账户'} onClose={()=>setEditingAccount(null)}>
          <form onSubmit={saveAccount} className={sheetPanelClass}>
            <div className="w-9 h-1 rounded-full bg-[#DFD7CB] mx-auto mb-3.5"/>
            <div className="flex items-center justify-between mb-4">
              <h3 className="text-[16px] font-semibold">{isNew?'新增账户':'编辑账户'}</h3>
              <button type="button" onClick={()=>setEditingAccount(null)} aria-label="关闭" className="w-9 h-9 rounded-full flex items-center justify-center"><X className="w-4.5 h-4.5"/></button>
            </div>
            <div className="space-y-2.5">
              <input aria-label="账户名称" required maxLength={24} value={editingAccount.name} onChange={e=>setEditingAccount({...editingAccount,name:e.target.value})} placeholder="账户名称（如：信用卡、外币卡）" className="w-full h-11 rounded-[14px] bg-[#FAF6F0] border border-[#EAE0D2] px-3.5 text-[13px]"/>
              <select aria-label="账户类型" value={editingAccount.kind} onChange={e=>setEditingAccount({...editingAccount,kind:e.target.value as RealAccount['kind']})} className="w-full h-11 rounded-[14px] bg-[#FAF6F0] border border-[#EAE0D2] px-3.5 text-[13px]"><option value="bank">银行卡</option><option value="wechat">微信</option><option value="alipay">支付宝</option><option value="cash">现金</option></select>
              <div className="rounded-[14px] bg-[#FAF6F0] border border-[#EAE0D2] px-3.5 h-11 flex items-center gap-1.5"><span className="text-[14px] text-[#8C8279]">余额 ¥</span><input aria-label="余额" type="number" step=".01" placeholder="0.00" value={accountBalanceText} onChange={e=>setAccountBalanceText(e.target.value)} className="flex-1 bg-transparent font-serif-num text-[16px]"/></div>
            </div>
            <button disabled={saving||!editingAccount.name.trim()} type="submit" className="mt-4 w-full h-11 rounded-[14px] bg-[#3A312B] text-[#FFFDF9] text-[13.5px] font-medium">{isNew?'添加账户':'保存余额'}</button>
            {!isNew&&<button disabled={saving} type="button" className="w-full text-[#C8645E] text-sm py-2" onClick={async()=>{if(confirm('删除此账户？')&&await onDeleteAccount(editingAccount.id))setEditingAccount(null)}}>删除账户</button>}
          </form>
        </BottomSheet>
      )}
    </div>
  );
};
