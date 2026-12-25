import {BottomSheet,sheetPanelClass} from './BottomSheet';
import React, {useState} from 'react';
import { X } from 'lucide-react';
import { getCategoryMeta } from '../ledger/ledger';
import { CategoryMeta, RealAccount, TransactionItem } from '../types/ledger';
import { WarmCategoryIcon } from './HandDrawnIcons';
import { MinimalSpiderMark, SilkHeartMark } from './SpiderMotifs';

interface TransactionDetailSheetProps {
  categories: CategoryMeta[];
  accounts:RealAccount[];
  transaction: TransactionItem | null;
  onClose: () => void;
  onSave:(t:TransactionItem)=>void;
  onDelete:(id:string)=>void;
  onOpenWallet:()=>void;
}

export const TransactionDetailSheet: React.FC<TransactionDetailSheetProps> = ({
  categories,accounts,
  transaction,
  onClose,onSave,onDelete,onOpenWallet,
}) => {
  const [amount,setAmount]=useState(String(transaction?.amount||""));
  const [note,setNote]=useState(transaction?.note||"");
  const [title,setTitle]=useState(transaction?.title||"");
  const [accountId,setAccountId]=useState(accounts.some(a=>a.id===transaction?.accountId)?transaction!.accountId!:"");
  if (!transaction) return null;

  const isIncome = transaction.type === 'income';
  const isPeter = transaction.memberId === 'peter';
  const meta = getCategoryMeta(categories, transaction.category);

  return (
    <BottomSheet label="账单详情" onClose={onClose}>

      <div className={sheetPanelClass}>
        <div className="w-9 h-1 rounded-full bg-ledger-border mx-auto mb-3.5" />

        <div className="flex items-start justify-between gap-3">
          <div className="flex items-center gap-3">
            <div
              className={`w-10 h-10 rounded-[14px] ${meta.tintBg} flex items-center justify-center shrink-0`}
            >
              <WarmCategoryIcon iconId={meta.iconId} className="w-6 h-6" />
            </div>
            <div>
              <div className="text-[11.5px] text-ledger-ink-muted flex items-center gap-1.5">
                <span>{meta.label}</span>
                <span aria-hidden="true">·</span>
                <span>
                  {transaction.linkedReceiptId
                    ? '来自 Peter 零花钱小票'
                    : transaction.isShared
                    ? '双人共同账单'
                    : '个人账单'}
                </span>
              </div>
              <h3 className="mt-0.5 text-[16px] font-semibold text-ledger-ink">
                <input aria-label="名称" readOnly={!!transaction.linkedReceiptId} value={title} onChange={e=>setTitle(e.target.value)} className="w-full bg-transparent"/>
              </h3>
            </div>
          </div>

          <button
            type="button"
            onClick={onClose}
            aria-label="关闭"
            className="w-9 h-9 -mr-1.5 -mt-1 flex items-center justify-center rounded-full text-ledger-ink-muted hover:bg-ledger-surface-muted transition-colors"
          >
            <X className="w-4.5 h-4.5 stroke-[1.8]" />
          </button>
        </div>

        <div className="mt-4 py-4 border-y border-ledger-surface-muted flex items-baseline justify-between">
          <span className="text-[12px] text-ledger-ink-muted">金额</span>
          <span
            className={`font-serif-num text-[28px] font-semibold tracking-[-0.015em] ${
              isIncome ? 'text-[#4E8A74]' : 'text-ledger-ink'
            }`}
          >
            <input aria-label="金额" readOnly={!!transaction.linkedReceiptId} type="number" min=".01" step=".01" value={amount} onChange={e=>setAmount(e.target.value)} className="w-36 text-right bg-transparent"/>
          </span>
        </div>

        <div className="mt-3.5 space-y-2.5 text-[12.5px]">
          <div className="flex items-center justify-between">
            <span className="text-ledger-ink-muted">记账成员</span>
            <span className="inline-flex items-center gap-1.5 font-medium text-ledger-ink">
              {isPeter ? (
                <MinimalSpiderMark className="w-3.5 h-3.5 text-[#537391]" />
              ) : (
                <SilkHeartMark className="w-3.5 h-3.5 text-[#C8645E]" />
              )}
              <span>{transaction.memberName}</span>
            </span>
          </div>

          {(transaction.accountName || transaction.linkedReceiptId) && (
            <div className="flex items-center justify-between">
              <span className="text-ledger-ink-muted">账户</span>
              <span className="text-ledger-ink">{transaction.linkedReceiptId?transaction.accountName:<select aria-label="支付账户" value={accountId} onChange={e=>setAccountId(e.target.value)} className="bg-transparent">{!accountId&&<option value="" disabled>请选择账户</option>}{accounts.map(a=><option value={a.id} key={a.id}>{a.name}</option>)}</select>}</span>
            </div>
          )}

          <div className="flex items-center justify-between">
            <span className="text-ledger-ink-muted">时间</span>
            <span className="text-ledger-ink tabular-nums">
              {transaction.dateLabel} {transaction.timeLabel}
            </span>
          </div>

          <div className="pt-2.5 border-t border-ledger-surface-muted">
            <div className="text-[11.5px] text-ledger-ink-muted mb-1">手账小记</div>
            <p className="text-[13px] leading-relaxed text-[#544A42] bg-ledger-shell-solid rounded-[14px] px-3.5 py-2.5 border border-ledger-surface-muted">
              <textarea aria-label="备注" readOnly={!!transaction.linkedReceiptId} value={note} onChange={e=>setNote(e.target.value)} className="w-full bg-transparent"/>
            </p>
          </div>
        </div>

        {transaction.linkedReceiptId?<div className="mt-4 text-sm"><p className="mb-3 text-ledger-ink-muted">该笔已领取转账来自 Peter 钱包。计入你的{isIncome?'收入':'支出'}，支付宝账面余额同步{isIncome?'增加':'减少'}。</p><button className="w-full rounded-[14px] p-3 bg-ledger-ink text-ledger-surface-strong" onClick={onOpenWallet}>前往 Peter 钱包修改小票</button></div>:<div className="flex gap-2 mt-4"><button type="button" className="flex-1 p-3 rounded-[14px] bg-[#FAEEEE] text-[#C8645E]" onClick={()=>{if(confirm('删除此账单？'))onDelete(transaction.id)}}>删除</button><button type="button" className="flex-1 p-3 rounded-[14px] bg-ledger-ink text-ledger-surface-strong" disabled={!accounts.some(a=>a.id===accountId)||!Number.isFinite(Number(amount))||Number(amount)<=0||!title.trim()} onClick={()=>onSave({...transaction,amount:Number(amount),title:title.trim(),note,accountId:accountId||undefined,accountName:accounts.find(a=>a.id===accountId)?.name||(accountId===transaction.accountId?transaction.accountName:undefined)})}>保存</button></div>}
        <button
          type="button"
          onClick={onClose}
          className="mt-5 w-full h-11 rounded-[14px] bg-ledger-surface-muted text-ledger-ink text-[13px] font-medium hover:bg-[#EAE2D6] active:scale-[0.99] transition-all"
        >
          收好这张小票
        </button>
      </div>
    </BottomSheet>
  );
};
