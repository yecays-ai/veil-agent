import {ChevronRight} from 'lucide-react';
import {formatCurrency} from '../ledger/ledger';
import {useMemberNames} from '../ledger/memberNames';
import {WarmCategoryIcon} from './HandDrawnIcons';

interface Props {
  cost: number;
  limit: number;
  onOpen: () => void;
  placement: 'header' | 'home' | 'wallet' | 'settings';
}

export function ApiCostLink({cost, limit, onOpen, placement}: Props) {
  const {peter} = useMemberNames();
  const over = cost > limit;
  const price = '¥' + formatCurrency(cost);
  const ceiling = '¥' + formatCurrency(limit);
  const color = over ? 'text-[#C8645E]' : 'text-ledger-ink';
  if (placement === 'header') return (
    <button type="button" onClick={onOpen}
      className="h-9 pl-2.5 pr-3 rounded-full bg-ledger-surface-strong border border-ledger-border inline-flex items-center gap-1.5 hover:bg-ledger-shell-solid">
      <WarmCategoryIcon iconId="gem" className="w-[17px] h-[17px]" />
      <span className="text-[12px] text-ledger-ink-secondary whitespace-nowrap">今日 API</span>
      <span className={'font-serif-num text-[14px] font-semibold tabular-nums ' + color}>{price}</span>
      <span className="text-[11px] text-ledger-ink-muted hidden xl:inline"> / {ceiling}</span>
      <ChevronRight className="w-3.5 h-3.5 text-ledger-ink-faint" />
    </button>
  );

  const home = placement === 'home';
  const wallet = placement === 'wallet';
  const percent = limit > 0 && Number.isFinite(cost) ? Math.min(100, Math.round(cost / limit * 100)) : 0;
  return (
    <button type="button" onClick={onOpen} aria-label={home ? '查看 ' + peter + ' 每日 API 费用与预算详情' : undefined}
      className={'w-full warm-card flex items-center justify-between gap-2 text-left hover:bg-ledger-shell-solid ' +
        (home ? 'rounded-[18px] px-3.5 py-2.5' : 'rounded-[20px] px-4 py-3')}>
      <span className="w-8 h-8 rounded-[10px] bg-[#F6EEF2] flex items-center justify-center shrink-0">
        <WarmCategoryIcon iconId="gem" className="w-[19px] h-[19px]" />
      </span>
      <div className="min-w-0 flex-1">
        <div className="text-[13px] font-medium text-ledger-ink">
          {home ? '今日 API 消耗' : (wallet ? peter + ' ' : '') + 'API 费用与预算'}
        </div>
        {home ? (
          <div className="mt-1.5 max-w-36 h-1 rounded-full bg-ledger-surface-muted overflow-hidden">
            <div className="h-full rounded-full transition-all duration-300"
              style={{width: percent + '%', backgroundColor: over ? '#C8645E' : '#95779E'}} />
          </div>
        ) : (
          <div className="text-[11px] text-ledger-ink-muted tabular-nums">
            {wallet ? '今日已用 ' + price + ' / 上限 ' + ceiling : '日上限 ' + ceiling + ' · 模块额度与 Token 明细'}
          </div>
        )}
      </div>
      {!wallet && <div className="text-right tabular-nums">
        <div className={'font-serif-num text-[15px] font-semibold ' + color}>{price}</div>
        {home && <div className="text-[10px] text-ledger-ink-muted">日上限 {ceiling}</div>}
      </div>}
      <ChevronRight className="w-4 h-4 text-ledger-ink-faint shrink-0" />
    </button>
  );
}
