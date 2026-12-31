import { useMemberNames } from '../ledger/memberNames';
import {BottomSheet,sheetPanelClass,SheetClose} from './BottomSheet';
import React, {useState} from 'react';
import { dateLabel, getCategoryMeta, toCents } from '../ledger/ledger';
import { CategoryMeta, RealAccount, TransactionDraft, TransactionItem } from '../types/ledger';
import { WarmCategoryIcon } from './HandDrawnIcons';
import { MinimalSpiderMark, SilkHeartMark } from './SpiderMotifs';

interface TransactionDetailSheetProps {
  categories: CategoryMeta[];
  accounts:RealAccount[];
  transaction: TransactionItem;
  onClose: () => void;
  onSave:(t:TransactionDraft)=>void;
  onDelete:(id:string)=>void;
  onOpenReceipt: (id: string) => void;
}

export const TransactionDetailSheet: React.FC<TransactionDetailSheetProps> = ({
  categories,accounts,
  transaction,
  onClose,onSave,onDelete,onOpenReceipt,
}) => {
  const names = useMemberNames();
  const initialAccount = accounts.find(a => a.id === transaction.accountId)?.id ?? '';
  const initialAmount = String(transaction.amount_cents / 100);
  const [amount, setAmount] = useState(initialAmount);
  const [comment, setComment] = useState(transaction.comment);
  const [note, setNote] = useState(transaction.note);
  const [title, setTitle] = useState(transaction.title || '');
  const [accountId, setAccountId] = useState(initialAccount);

  const isIncome = transaction.type === 'income';
  const isPeter = transaction.memberId === 'peter';
  const meta = getCategoryMeta(categories, transaction.category);
  const {linkedReceiptId, original} = transaction;
  const removingOnlyComment = !!original.comment && comment === '' && title === original.title &&
    note === transaction.note && amount === initialAmount && accountId === initialAccount;
  const save = (event: React.FormEvent) => {
    event.preventDefault();
    if (linkedReceiptId) return;
    onSave(removingOnlyComment
      ? {...original, comment: ''}
      : {...original, amount_cents: toCents(Number(amount)), title: title.trim(), note, comment, accountId});
  };

  return (
    <BottomSheet label="账单详情" onClose={onClose}>
      <form className={sheetPanelClass} onSubmit={save}>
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
                  {linkedReceiptId
                    ? '来自 '+names.peter+' 零花钱小票'
                    : transaction.isShared
                    ? '双人共同账单'
                    : '个人账单'}
                </span>
              </div>
              <h3 className="mt-0.5 text-[16px] font-semibold text-ledger-ink">
                <input aria-label="名称" readOnly={!!linkedReceiptId} value={title} onChange={e=>setTitle(e.target.value)} className="w-full bg-transparent"/>
              </h3>
            </div>
          </div>

          <SheetClose onClose={onClose} raised />
        </div>

        <div className="mt-4 py-4 border-y border-ledger-surface-muted flex items-baseline justify-between">
          <span className="text-[12px] text-ledger-ink-muted">金额</span>
          <span
            className={`font-serif-num text-[28px] font-semibold tracking-[-0.015em] ${
              isIncome ? 'text-[#4E8A74]' : 'text-ledger-ink'
            }`}
          >
            <input aria-label="金额" readOnly={!!linkedReceiptId} type="number" required min=".01" step=".01" value={amount} onChange={e=>setAmount(e.target.value)} className="w-36 text-right bg-transparent"/>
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
              <span>{names[transaction.memberId]}</span>
            </span>
          </div>

          <div className="flex items-center justify-between">
            <span className="text-ledger-ink-muted">账户</span>
            {linkedReceiptId ? <span>{transaction.accountName}</span> : (
              <select aria-label="支付账户" required={!removingOnlyComment} value={accountId} onChange={e => setAccountId(e.target.value)} className="bg-transparent">
                {!accountId && <option value="" disabled>请选择账户</option>}
                {accounts.map(a => <option value={a.id} key={a.id}>{a.name}</option>)}
              </select>
            )}
          </div>

          <div className="flex items-center justify-between">
            <span className="text-ledger-ink-muted">时间</span>
            <span className="text-ledger-ink tabular-nums">
              {dateLabel(transaction.dateKey)} {transaction.timeLabel}
            </span>
          </div>

          {!linkedReceiptId && transaction.comment && <div className="border-t border-ledger-surface-muted pt-2.5">
            <div className="flex items-center justify-between text-[#537391]">
              <span>{names.peter} 的留言</span>
              <button type="button" className="py-1" onClick={() => setComment(comment ? '' : transaction.comment)}>
                {comment ? '删除留言' : '撤销删除'}
              </button>
            </div>
            <p className="whitespace-pre-wrap break-words leading-relaxed">{comment || '保存后删除这条留言'}</p>
          </div>}
          <div className="pt-2.5 border-t border-ledger-surface-muted">
            <div className="text-[11.5px] text-ledger-ink-muted mb-1">手账小记</div>
            <p className="text-[13px] leading-relaxed text-[#544A42] bg-ledger-shell-solid rounded-[14px] px-3.5 py-2.5 border border-ledger-surface-muted">
              <textarea aria-label="备注" readOnly={!!linkedReceiptId} value={note} onChange={e=>setNote(e.target.value)} className="w-full bg-transparent"/>
            </p>
          </div>
        </div>

        {linkedReceiptId ? (
          <div className="mt-4 text-sm">
            <p className="mb-3 text-ledger-ink-muted">该笔已领取转账来自 {names.peter} 钱包。计入你的{isIncome ? '收入' : '支出'}，支付宝账面余额同步{isIncome ? '增加' : '减少'}。</p>
            <button type="button" className="w-full rounded-[14px] p-3 bg-ledger-ink text-ledger-surface-strong"
              onClick={() => onOpenReceipt(linkedReceiptId)}>前往 {names.peter} 钱包修改小票</button>
          </div>
        ) : (
          <div className="flex gap-2 mt-4">
            <button type="button" className="flex-1 p-3 rounded-[14px] bg-[#FAEEEE] text-[#C8645E]"
              onClick={() => { if (confirm('删除此账单？')) onDelete(transaction.id); }}>删除</button>
            <button type="submit" className="flex-1 p-3 rounded-[14px] bg-ledger-ink text-ledger-surface-strong"
              disabled={!title.trim() || (!removingOnlyComment && !accounts.some(a => a.id === accountId))}>保存</button>
          </div>
        )}
      </form>
    </BottomSheet>
  );
};
