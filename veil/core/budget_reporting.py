"""Read-only views of Budget's locked ledger totals."""

import re
from datetime import datetime, timedelta
from decimal import Decimal

from veil.core.agent_types import UserError
from veil.core.facts import reportable_cache_tokens
from veil.system.ledger_recovery import LEDGER_UNREADABLE, NOT_SENT_ACCOUNTINGS


def _ledger_cache_tokens(event):
    tokens, reported = event.get('cached_tokens', 0), event.get('cache_reported')
    if event.get('cache_status') not in (None, '', 'reported') or reported is False or (reported is None and tokens == 0):
        return None
    return reportable_cache_tokens(tokens, event.get('prompt_tokens'), event.get('usage_status'))


def cache_display(run, stamp):
    rows = [r for r in breakdown(run, stamp, days=1) if r['date'] == stamp[:10]]
    prompt = sum(r['cache_reported_input_tokens'] for r in rows)
    cached = sum(r['cached_tokens'] for r in rows)
    unknown = sum(r['cache_unknown_calls'] for r in rows)
    if not prompt and not unknown:
        return '今天 VEIL 直连模型缓存命中率暂无可核对用量。'
    if not prompt:
        return f'今天 VEIL 直连模型缓存命中率暂无：{unknown} 次请求未报告缓存用量、无效或无法核实。'
    res = f'今天 VEIL 直连模型缓存命中 {cached * 100 / prompt:.0f}%（命中 {cached} / 已报告输入 {prompt} tokens；覆盖聊天、自主、瞄一眼和委派）'
    return res + (f'；另有 {unknown} 次请求未报告缓存用量、无效或无法核实' if unknown else '') + '。不含无缓存计量的向量与语音请求。'


def today_model_costs(run, stamp, *, by_route=False):
    totals = {}
    for k, row in run.report_rows(stamp[:10]):
        settled = run.settles.get(k)
        if settled is not None and row['period'][:10] != stamp[:10]:
            continue
        if settled is None and not by_route:
            continue
        if ((settled or {}).get('accounting') or row.get('accounting')) in NOT_SENT_ACCOUNTINGS:
            continue
        model = row.get('model', '?')
        key = (row.get('route_key'), model) if by_route else model
        spent, calls, pending = totals.get(key, (Decimal(0), 0, Decimal(0)))
        if settled is None:
            totals[key] = spent, calls, pending + Decimal(row['amount'])
        else:
            totals[key] = spent + Decimal(settled['amount']), calls + 1, pending
    return totals


def model_display(run, stamp):
    totals = today_model_costs(run, stamp)
    return '今天按模型：' + '；'.join(f'{m} ¥{a:.4f}（{c} 次）' for m, (a, c, _) in sorted(totals.items())) if totals else ''


def breakdown(run, stamp, days=30, *, category_spend=None):
    try:
        today_date = datetime.fromisoformat(stamp).date()
    except ValueError:
        today_date = None
    cutoff = (today_date - timedelta(days=max(1, int(days)) - 1)).isoformat() if today_date else ''
    try:
        buckets = {}
        for key, ev in run.report_rows(cutoff):
            date, settled = str(ev.get('period') or '')[:10], run.settles.get(key)
            route = str(ev.get('route_key') or '')
            route = route if re.fullmatch(r'[a-f0-9]{64}', route) else ''
            bkey = (date or stamp[:10], str(ev.get('category') or 'chat'), str(ev.get('model') or '未知'), route)
            if (b := buckets.get(bkey)) is None:
                b = buckets[bkey] = {
                    'date': bkey[0], 'category': bkey[1], 'model': bkey[2], 'cache_route': route[:12],
                    'calls': 0, 'pending_calls': 0, 'spent_cny': Decimal(0), 'pending_cny': Decimal(0),
                    'prompt_tokens': 0, 'completion_tokens': 0, 'cached_tokens': 0,
                    'cache_reported_input_tokens': 0, 'cache_reported_calls': 0, 'cache_unknown_calls': 0,
                    'estimated_calls': 0, 'estimated_tokens': 0,
                }
            amount = Decimal((ev if settled is None else settled)['amount'])
            # Count only the primary category. Outstanding holds carry across days.
            if category_spend is not None and (settled is None or date == stamp[:10]):
                category = b['category']
                paid, held = category_spend.get(category, (Decimal(0), Decimal(0)))
                category_spend[category] = (paid, held + amount) if settled is None else (paid + amount, held)
            if settled is None:
                b['pending_calls'] += 1
                b['pending_cny'] += amount
                continue
            b['spent_cny'] += amount
            if (settled.get('accounting') or ev.get('accounting') or '') in NOT_SENT_ACCOUNTINGS:
                continue
            b['calls'] += 1
            if 'prompt_tokens' in settled and type(settled.get('prompt_tokens')) is int:
                prompt = settled['prompt_tokens']
                b['prompt_tokens'] += prompt
                b['completion_tokens'] += int(settled.get('completion_tokens') or 0)
                if prompt > 0:
                    if (cached := _ledger_cache_tokens(settled)) is None:
                        b['cache_unknown_calls'] += 1
                    else:
                        b['cache_reported_calls'] += 1
                        b['cache_reported_input_tokens'] += prompt
                        b['cached_tokens'] += cached
            else:
                b['estimated_calls'] += 1
                est_tok = settled.get('usage_tokens') if type(settled.get('usage_tokens')) is int else ev.get('estimated_tokens')
                if type(est_tok) is int and est_tok > 0:
                    b['estimated_tokens'] += est_tok
    except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
        raise UserError(LEDGER_UNREADABLE) from exc
    return sorted(buckets.values(), key=lambda r: (r['date'], r['spent_cny'], r['category'], r['model']), reverse=True)
