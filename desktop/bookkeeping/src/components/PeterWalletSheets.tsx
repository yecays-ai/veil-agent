import {BottomSheet,sheetPanelClass,SheetClose} from './BottomSheet';
import React, { useState } from 'react';
import { Trash2 } from 'lucide-react';
import { formatCurrency } from '../ledger/ledger';
import { MemberId, PeterReceiptActionType, PeterReceiptItem } from '../types/ledger';
import { useMemberNames } from '../ledger/memberNames';

export type PeterSheetActionMode =
  | 'reward'
  | 'expense'
  | 'fine'
  | 'save'
  | 'withdraw'
  | 'goal';

interface PeterActionSheetProps {
  mode: PeterSheetActionMode | null;
  currentGoalTitle: string;
  currentGoalAmount: number;
  pocketBalance: number;
  piggyBalance: number;
  onClose: () => void;
  onConfirm: (payload: {
    mode: PeterSheetActionMode;
    amount: number;
    title: string;
  }) => Promise<boolean>;
}

const modeMeta = (names: Record<MemberId, string>): Record<
  PeterSheetActionMode,
  {
    heading: string;
    subtitle: string;
    amountLabel: string;
    placeholder: string;
    defaultTitle: string;
    presets: number[];
    buttonLabel: string;
    accentClass: string;
  }
> => ({
  reward: {
    heading: '给 '+names.peter+' 发奖励',
    subtitle: '将计入 '+names.peter+' 口袋零花钱与小票，不直接付款',
    amountLabel: '奖励金额',
    placeholder: '比如：乖乖提醒喝水、哄睡满分...',
    defaultTitle: names.lan+' 的小奖励',
    presets: [1, 2, 5, 10],
    buttonLabel: '确认发奖励',
    accentClass: 'bg-[#4E8A74] hover:bg-[#427864]',
  },
  expense: {
    heading: '记一笔 '+names.peter+' 支出',
    subtitle: '从口袋零花钱扣除，余额不足时记为欠款',
    amountLabel: '支出金额',
    placeholder: '比如：买贴纸、热可可...',
    defaultTitle: '零花钱支出',
    presets: [1, 2.79, 5, 10],
    buttonLabel: '确认扣除',
    accentClass: 'bg-ledger-ink hover:bg-ledger-ink-secondary',
  },
  fine: {
    heading: '记一笔小罚款',
    subtitle: '独立罚款记录，直接扣除零花钱并印上小票',
    amountLabel: '罚款金额',
    placeholder: '比如：哼哼、巡逻不报备...',
    defaultTitle: '哼哼',
    presets: [0.5, 1, 2, 5],
    buttonLabel: '确认罚款',
    accentClass: 'bg-[#C8645E] hover:bg-[#B45650]',
  },
  save: {
    heading: '往储蓄罐存一点',
    subtitle: '从口袋零花钱转入储蓄罐',
    amountLabel: '存入金额',
    placeholder: '留空默认“往储蓄罐存了一点”',
    defaultTitle: '往储蓄罐存了一点',
    presets: [1, 2, 5, 10],
    buttonLabel: '存进储蓄罐',
    accentClass: 'bg-[#537391] hover:bg-[#46637E]',
  },
  withdraw: {
    heading: '从储蓄罐取一点',
    subtitle: '从储蓄罐取出回到口袋零花钱',
    amountLabel: '取出金额',
    placeholder: '留空默认“从储蓄罐取了一点”',
    defaultTitle: '从储蓄罐取了一点',
    presets: [1, 2, 5, 10],
    buttonLabel: '取出到口袋',
    accentClass: 'bg-ledger-ink hover:bg-ledger-ink-secondary',
  },
  goal: {
    heading: '设置储蓄目标',
    subtitle: '设定目标名称和金额，欠款会自动计入还差额度',
    amountLabel: '目标金额',
    placeholder: '写下 '+names.peter+' 想攒钱买什么...',
    defaultTitle: '新储蓄目标',
    presets: [2.79, 10, 25, 50],
    buttonLabel: '保存目标',
    accentClass: 'bg-ledger-ink hover:bg-ledger-ink-secondary',
  },
});

interface PeterReceiptEditSheetProps {
  receipt: PeterReceiptItem | null;
  onClose: () => void;
  onSave: (updated: PeterReceiptItem) => Promise<boolean>;
  onDelete: (receipt: PeterReceiptItem) => Promise<boolean>;
}

const RECEIPT_TYPE_LABEL: Record<PeterReceiptActionType, string> = {
  reward: '奖励',
  expense: '支出',
  fine: '罚款',
  gift: '赠送',
  owe: '欠款',
  owed: '应收',
  goal: '储蓄目标',
  save: '存入储蓄罐',
  withdraw: '取出储蓄罐',
};

export function receiptLabel(receipt: PeterReceiptItem) {
  return receipt.id.startsWith('transfer-') ? '转账卡 · 已接收' : RECEIPT_TYPE_LABEL[receipt.actionType];
}

export function PeterActionSheet({mode,currentGoalTitle,currentGoalAmount,pocketBalance,piggyBalance,onClose,onConfirm}:PeterActionSheetProps){
 const names = useMemberNames();
 if(!mode)return null;
 const meta=modeMeta(names)[mode];
 return <ReceiptForm key={mode} heading={meta.heading} subtitle={meta.subtitle} amountLabel={meta.amountLabel} placeholder={meta.placeholder}
   defaultTitle={meta.defaultTitle} initialTitle={mode==='goal'?currentGoalTitle:''} initialAmount={mode==='goal'?currentGoalAmount:0}
   presets={meta.presets} accentClass={meta.accentClass} buttonLabel={meta.buttonLabel}
   available={mode==='withdraw'?piggyBalance:undefined} balanceHint={mode==='withdraw'?'储蓄罐当前 ¥'+formatCurrency(piggyBalance):mode==='save'?'口袋当前 ¥'+formatCurrency(pocketBalance):undefined}
   onClose={onClose} onSubmit={(amount,title)=>onConfirm({mode,amount,title})}/>;
}
export function PeterReceiptEditSheet({receipt,onClose,onSave,onDelete}:PeterReceiptEditSheetProps){
 const names = useMemberNames();
 if(!receipt)return null;
 return <ReceiptForm key={receipt.id} heading="编辑小票记录" subtitle={names[receipt.actor === 'user' ? 'lan' : 'peter']+' · '+receiptLabel(receipt)+' · '+receipt.timestamp}
   amountLabel="金额" initialTitle={receipt.title} initialAmount={receipt.amount} buttonLabel="保存修改" accentClass="bg-ledger-ink hover:bg-ledger-ink-secondary"
   requireTitle={receipt.actionType==='goal'} onClose={onClose} onSubmit={(amount,title)=>onSave({...receipt,amount,title})} onDelete={()=>onDelete(receipt)}/>;
}
interface ReceiptFormProps{
 heading:string;
 subtitle:string;
 amountLabel:string;
 placeholder?:string;
 defaultTitle?:string;
 initialTitle:string;
 initialAmount:number;
 presets?:number[];
 accentClass:string;
 buttonLabel:string;
 available?:number;
 balanceHint?:string;
 requireTitle?:boolean;
 onClose:()=>void;
 onSubmit:(amount:number,title:string)=>Promise<boolean>;
 onDelete?:()=>Promise<boolean>;
}
function ReceiptForm({heading,subtitle,amountLabel,placeholder,defaultTitle,initialTitle,initialAmount,presets=[],accentClass,buttonLabel,available,balanceHint,requireTitle,onClose,onSubmit,onDelete}:ReceiptFormProps){
 const [saving,setSaving]=useState(false);
 const [amountText,setAmountText]=useState(initialAmount?String(initialAmount):'');
 const [titleText,setTitleText]=useState(initialTitle);
 const parsed=Number(amountText);
 const isValid=Number.isFinite(parsed)&&parsed>0&&parsed<=Math.min(available??Infinity,onDelete?Infinity:99999)&&(!requireTitle||!!titleText.trim());
 const submit=async(e:React.FormEvent)=>{
   e.preventDefault();if(!isValid||saving)return;
   setSaving(true);try{if(await onSubmit(Math.round(parsed*100)/100,titleText.trim()||defaultTitle||''))onClose()}finally{setSaving(false)}
 };
 return (
  <BottomSheet label={onDelete?'编辑零花钱小票':heading} onClose={onClose}>
   <form onSubmit={submit} noValidate className={sheetPanelClass}>
    <div className="w-9 h-1 rounded-full bg-ledger-border mx-auto mb-3.5"/>
    <div className="flex items-start justify-between gap-3 mb-4">
     <div><h3 className="text-[16px] font-semibold text-ledger-ink">{heading}</h3><p className="mt-0.5 text-[11.5px] text-ledger-ink-muted">{subtitle}</p></div>
     <SheetClose onClose={onClose} raised />
    </div>
    <div className="rounded-[16px] bg-ledger-shell-solid border border-ledger-border px-4 py-2.5">
     <div className="text-[11px] text-ledger-ink-muted mb-1 flex justify-between"><span>{amountLabel}</span>{balanceHint&&<span className="tabular-nums">{balanceHint}</span>}</div>
     <div className="flex items-baseline gap-1.5">
      <span className="text-[18px] font-medium text-ledger-ink-muted">¥</span>
      <input type="text" inputMode="decimal" value={amountText} placeholder="0.00" autoFocus
        onChange={e=>{const value=e.target.value.replace(/[^0-9.]/g,'');if(/^\d*(\.\d{0,2})?$/.test(value))setAmountText(value)}}
        className={'w-full bg-transparent font-serif-num font-semibold text-ledger-ink placeholder:text-[#CFC5B9] focus:outline-none '+(onDelete?'text-[26px]':'text-[28px]')}/>
     </div>
    </div>
    {presets.length>0&&<div className="mt-2.5 flex items-center gap-1.5">
      {presets.map(value=><button key={value} type="button" onClick={()=>setAmountText(String(value))} className="flex-1 h-8 rounded-[10px] bg-ledger-surface-muted text-[11.5px] font-medium text-[#6B6158] tabular-nums hover:bg-ledger-border active:scale-95 transition-all">¥{value}</button>)}
    </div>}
    <div className="mt-3">
      {onDelete?<><div className="text-[11px] text-ledger-ink-muted mb-1 px-0.5">备注内容</div><textarea rows={2} maxLength={120} value={titleText} onChange={e=>setTitleText(e.target.value)} className="w-full rounded-[14px] bg-ledger-shell-solid border border-ledger-border px-3.5 py-2.5 text-[13px] text-ledger-ink leading-relaxed focus:outline-none focus:border-[#C8645E]/50 resize-none"/></>:
      <input type="text" maxLength={90} value={titleText} onChange={e=>setTitleText(e.target.value)} placeholder={placeholder} className="w-full h-11 rounded-[14px] bg-ledger-shell-solid border border-ledger-border px-3.5 text-[13px] text-ledger-ink placeholder:text-[#B0A69B] focus:outline-none focus:border-[#C8645E]/50"/>}
    </div>
    {available!==undefined&&parsed>available&&<p className="mt-2 text-[11px] text-[#C8645E]">不能超过储蓄罐当前余额</p>}
    <div className="mt-4 flex items-center gap-2.5">
      {onDelete&&<button type="button" disabled={saving} onClick={async()=>{setSaving(true);try{if(await onDelete())onClose()}finally{setSaving(false)}}} className="h-11 px-4 rounded-[14px] bg-[#FAEEEE] text-[#C8645E] text-[13px] font-medium inline-flex items-center gap-1.5 hover:bg-[#F4DFDF] active:scale-[0.98] transition-all"><Trash2 className="w-4 h-4 stroke-[1.8]"/>删除</button>}
      <button type="submit" disabled={!isValid||saving} className={'flex-1 h-11 rounded-[14px] text-[13.5px] font-medium transition-all active:scale-[0.99] '+(isValid&&!saving?accentClass+(accentClass.startsWith('bg-ledger-ink')?' text-ledger-surface-strong':' text-[#FFFDF9]'):'bg-[#E7DFD3] text-[#A49A90] cursor-not-allowed')}>{buttonLabel}</button>
    </div>
   </form>
  </BottomSheet>
 );
}
