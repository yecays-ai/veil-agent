import { CardBackgroundPreset, CategoryMeta, MemberId, TransactionCategory, TransactionItem, WalletProfile } from '../types/ledger';

export const localDate = (date = new Date()) => [String(date.getFullYear()).padStart(4,'0'), String(date.getMonth()+1).padStart(2,'0'), String(date.getDate()).padStart(2,'0')].join('-');
let cycleStart=1;
export function periodKey(dateKey:string){
  const d=new Date(dateKey+'T12:00:00');
  if(d.getDate()<cycleStart)d.setMonth(d.getMonth()-1,1);
  return localDate(d).slice(0,7);
}
export const currentMonthKey=()=>periodKey(localDate());
export function daysLeftInMonth(){
  const now=new Date(),key=currentMonthKey();
  const end=new Date(Number(key.slice(0,4)),Number(key.slice(5,7)),cycleStart);
  return Math.max(1,Math.round((end.getTime()-new Date(now.getFullYear(),now.getMonth(),now.getDate()).getTime())/86400000));
}
export function configurePeriod(day:number){cycleStart=day||1}
export function weekStart(){const d=new Date();d.setDate(d.getDate()-((d.getDay()+6)%7));return localDate(d);}
export function periodMatches(tx:{dateKey:string,monthKey:string},key:string){
  const today=localDate();
  if(key==='today')return tx.dateKey===today;
  if(key==='week')return tx.dateKey>=weekStart()&&tx.dateKey<=today;
  if(key==='year')return tx.dateKey.startsWith(today.slice(0,4));
  return key.length===4?tx.monthKey.startsWith(key+'-'):tx.monthKey===key;
}
export function monthBounds(key=currentMonthKey()){
 const [y,m]=key.split('-').map(Number);return [new Date(y,m-1,cycleStart),new Date(y,m,cycleStart)];
}
export function shiftMonth(key:string,offset=0){
 const [year,month]=key.split('-').map(Number),d=new Date(2000,0,1);
 d.setFullYear(year,month-1+offset);
 return {key:localDate(d).slice(0,7),label:d.toLocaleDateString('zh-CN',{year:'numeric',month:'long'})};
}
export const CATEGORY_COLOR_SWATCHES: { color: string; tintBg: string; name: string }[] = [
  { color: '#5B9A8E', tintBg: 'bg-[#EEF6F4]', name: '雾青' },
  { color: '#5B7FA3', tintBg: 'bg-[#EEF3F7]', name: '丹宁' },
  { color: '#C8645E', tintBg: 'bg-[#FAEEEE]', name: '绯红' },
  { color: '#C49A62', tintBg: 'bg-[#F8F2E7]', name: '暖麦' },
  { color: '#95779E', tintBg: 'bg-[#F4EFF7]', name: '烟紫' },
  { color: '#C96F53', tintBg: 'bg-[#FAF1E9]', name: '陶橘' },
];

export function getCategoryMeta(
  categories: CategoryMeta[],
  id: TransactionCategory
): CategoryMeta {
  return (
    categories.find((c) => c.id === id) ??
    {
      id,
      label: '其他',
      type: 'expense',
      iconId: 'tote',
      barColor: '#988E84',
      tintBg: 'bg-[#F5EFE6]',
    }
  );
}

export const CARD_BACKGROUND_PRESETS: CardBackgroundPreset[] = [
  {
    id: 'silk-dusk',
    name: '雾蓝黄昏',
    subtitle: '微光海岸线',
    kind: 'image',
    imageUrl: new URL('../assets/images/card_bg_silk_dusk_1798053950226.jpg', import.meta.url).href,
    gradientClass: 'from-[#364954] via-[#405561] to-[#26343D]',
    accentDot: '#5C7787',
  },
  {
    id: 'midtown-night',
    name: '中城天台',
    subtitle: '雨后纽约夜色',
    kind: 'image',
    imageUrl: new URL('../assets/images/card_bg_midtown_night_1798053950185.jpg', import.meta.url).href,
    gradientClass: 'from-[#22344D] via-[#2B3D57] to-[#1A2434]',
    accentDot: '#537391',
  },
  {
    id: 'crimson-silk',
    name: '蛛丝绯绸',
    subtitle: '暗红哑光丝纹',
    kind: 'image',
    imageUrl: new URL('../assets/images/card_bg_crimson_silk_1798053951428.jpg', import.meta.url).href,
    gradientClass: 'from-[#5A262D] via-[#451D23] to-[#291115]',
    accentDot: '#C8645E',
  },
  {
    id: 'warm-espresso',
    name: '暖栗拿铁',
    subtitle: '温柔可可纸感',
    kind: 'gradient',
    gradientClass: 'from-[#57483F] via-[#473B34] to-[#342B26]',
    accentDot: '#6E5B50',
  },
  {
    id: 'midnight-web',
    name: '晚风暮红',
    subtitle: '蓝红微光渐变',
    kind: 'gradient',
    gradientClass: 'from-[#2D445E] via-[#443C54] to-[#69393E]',
    accentDot: '#6C4A52',
  },
  {
    id: 'sage-mist',
    name: '冬日桉叶',
    subtitle: '静谧鼠尾草绿',
    kind: 'gradient',
    gradientClass: 'from-[#425B54] via-[#354B45] to-[#263733]',
    accentDot: '#55756C',
  },
];

export const INITIAL_WALLETS: Record<MemberId, WalletProfile> = {
  lan: {
    id: 'lan',
    displayName: 'Lan',
    cardTitle: '我的账户余额',
    roleLabel: '我的钱包',
    balance: 0,
    monthlyIncome: 0,
    monthlyExpense: 0,
    monthlyBudget: 0,
    accentColor: '#C8645E',
    background: CARD_BACKGROUND_PRESETS[0],
  },
  peter: {
    id: 'peter',
    displayName: 'Peter',
    cardTitle: 'Peter 的账户余额',
    roleLabel: '他的钱包',
    balance: 0,
    monthlyIncome: 0,
    monthlyExpense: 0,
    monthlyBudget: 0,
    accentColor: '#537391',
    background: CARD_BACKGROUND_PRESETS[1],
  },
};

export function formatCurrency(value: number): string {
  return Number.isFinite(value) ? value.toLocaleString('zh-CN', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }) : '—';
}

export function formatSignedCurrency(value: number): string {
  const abs = formatCurrency(Math.abs(value));
  if (value < 0) return `-¥${abs}`;
  return `¥${abs}`;
}


export function categoryTotals(categories:CategoryMeta[],rows:TransactionItem[]){
  const counts=new Map<string,{count:number,lan:number,peter:number}>();
  for(const row of rows){
    const c=counts.get(row.category)||{count:0,lan:0,peter:0};
    c.count++;c[row.memberId]+=Math.round(row.amount*100);counts.set(row.category,c);
  }
  const total=Array.from(counts.values()).reduce((sum,c)=>sum+c.lan+c.peter,0);
  return Array.from(counts,([category,c])=>{
    const meta=getCategoryMeta(categories,category),amount=c.lan+c.peter;
    return {...meta,category,count:c.count,amount:amount/100,lanAmount:c.lan/100,peterAmount:c.peter/100,percent:total?amount/total*100:0,color:meta.barColor};
  }).sort((a,b)=>b.amount-a.amount);
}

export function totals(rows:TransactionItem[]){
 const result={income:0,expense:0};
 for(const row of rows)result[row.type]+=Math.round(row.amount*100);
 return {income:result.income/100,expense:result.expense/100};
}
export function groupRecords(rows:TransactionItem[]){
 const groups=new Map<string,TransactionItem[]>();
 for(const row of rows){const list=groups.get(row.dateKey)||[];list.push(row);groups.set(row.dateKey,list)}
 return Array.from(groups,([dateKey,items])=>{
  const {income,expense}=totals(items);
  return {dateKey,label:items[0].dateGroupLabel,dayIncome:income,dayExpense:expense,items};
 });
}

export const newId=()=>crypto.randomUUID?.()||Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join('');
