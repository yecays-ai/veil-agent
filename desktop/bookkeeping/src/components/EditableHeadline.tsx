import {useRef,useState} from 'react';
import {Check,Pencil} from 'lucide-react';
export function EditableHeadline({value,onSave,compact=false}:{value:string,onSave:(next:string)=>Promise<boolean>,compact?:boolean}){
 const [editing,setEditing]=useState(false),[draft,setDraft]=useState(value);
 const saving=useRef(false),[pending,setPending]=useState(false);
 const commit=async()=>{if(saving.current)return;const text=draft.trim();if(!text||text===value){setEditing(false);return}saving.current=true;setPending(true);try{if(await onSave(text))setEditing(false)}finally{saving.current=false;setPending(false)}};
 const textClass=compact?'text-[13.5px] text-ledger-ink-secondary':'text-[20px] font-semibold text-ledger-ink tracking-[-0.015em] leading-snug';
 return editing?(
  <form className="flex items-center gap-2 border-b border-[#C8645E]/55 pb-1" onSubmit={e=>{e.preventDefault();commit()}}>
   <input autoFocus onFocus={e=>e.target.select()} aria-label="编辑首页标语" value={draft} readOnly={pending} maxLength={24} onChange={e=>setDraft(e.target.value)} onBlur={commit} className={textClass+' bg-transparent min-w-0 focus:outline-none '+(compact?'w-56':'flex-1')}/>
   <button type="submit" disabled={pending} onMouseDown={e=>e.preventDefault()} aria-label="保存标题" className="w-7 h-7 rounded-full bg-ledger-ink text-ledger-surface-strong flex items-center justify-center shrink-0"><Check className="w-3.5 h-3.5"/></button>
  </form>
 ):<button type="button" aria-label="点击修改首页标题" className="group inline-flex items-center gap-1.5 text-left max-w-full min-w-0 truncate" onClick={()=>{setDraft(value);setEditing(true)}}><span className={textClass+' truncate'}>{value}</span><Pencil className="w-3.5 h-3.5 text-ledger-ink-faint shrink-0"/></button>;
}
