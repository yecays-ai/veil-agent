import {useLayoutEffect,useRef,type ReactNode} from 'react';
export const sheetPanelClass="relative z-10 w-full max-w-[460px] bg-ledger-surface-strong rounded-t-[28px] px-5 pt-2.5 pb-6 shadow-2xl border-t border-[#EAE1D5] animate-sheet-up";
export function BottomSheet({label,onClose,children}:{label:string,onClose:()=>void,children:ReactNode}){
 const ref=useRef<HTMLDialogElement>(null);
 useLayoutEffect(()=>{const dialog=ref.current!;dialog.showModal();return()=>{dialog.close()}},[]);
 return <dialog ref={ref} aria-label={label} className="bookkeeping-sheet fixed inset-0 h-full w-full max-h-none max-w-none m-0 p-0 bg-transparent"
   onCancel={event=>{event.preventDefault();onClose()}} onClick={event=>{if(event.target===event.currentTarget)onClose()}}>
   {children}
 </dialog>;
}
