import type {ReactNode} from 'react';
export const sheetPanelClass="relative z-10 w-full max-w-[460px] bg-[#FFFDF9] rounded-t-[28px] px-5 pt-2.5 pb-[max(1.5rem,env(safe-area-inset-bottom))] shadow-2xl border-t border-[#EAE1D5] animate-sheet-up";
export function BottomSheet({label,onClose,children}:{label:string,onClose:()=>void,children:ReactNode}){
 return <div role="dialog" aria-modal="true" aria-label={label} className="absolute inset-0 z-50 flex items-end justify-center">
   <div className="absolute inset-0 bg-[#231D19]/38 backdrop-blur-[2px] animate-backdrop" onClick={onClose}/>
   {children}
 </div>;
}
