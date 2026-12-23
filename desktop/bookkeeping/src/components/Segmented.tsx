import type {ReactNode} from 'react';
interface Props<T extends string|number>{
 options:readonly {id:T,label:ReactNode}[];
 value:T;
 onChange:(value:T)=>void;
 label?:string;
 className?:string;
 buttonClass?:string;
}
export function Segmented<T extends string|number>({options,value,onChange,label,className="inline-flex items-center p-0.5 rounded-[10px] bg-[#F3EEE6]",buttonClass="px-2.5 py-1 text-[11px] rounded-[8px]"}:Props<T>){
 return (
  <div className={className} role="tablist" aria-label={label}>
   {options.map(option=>(
    <button key={option.id} type="button" role="tab" aria-selected={value===option.id}
      onClick={()=>onChange(option.id)} className={buttonClass+' font-medium transition-all whitespace-nowrap '+(value===option.id?'bg-[#FFFDF9] text-[#332B25] shadow-[0_1px_2px_rgba(61,51,42,0.08)]':'text-[#8C8279] hover:text-[#332B25]')}>
     {option.label}
    </button>
   ))}
  </div>
 );
}
