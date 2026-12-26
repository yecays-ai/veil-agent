"""Read-only views of Budget's locked ledger totals."""

import re
from datetime import datetime, timedelta
from decimal import Decimal

from veil.core.agent_types import UserError
from veil.core.facts import reportable_cache_tokens
from veil.system import ledger_recovery
from veil.system.ledger_recovery import NOT_SENT_ACCOUNTINGS, synchronized


def _ledger_cache_tokens(event):
    tokens, reported = event.get('cached_tokens', 0), event.get('cache_reported')
    if event.get('cache_status') not in (None, '', 'reported') or reported is False or (reported is None and tokens == 0):
        return None
    return reportable_cache_tokens(tokens, event.get('prompt_tokens'), event.get('usage_status'))


class BudgetReporting:
    """Use the owning Budget's mutex and incremental snapshot for every report."""

    def _cache_display(self, run, stamp):
        rows = [r for r in self._breakdown(run, stamp, days=1) if r['date'] == stamp[:10]]
        prompt = sum(r['cache_reported_input_tokens'] for r in rows)
        cached = sum(r['cached_tokens'] for r in rows)
        unknown = sum(r['cache_unknown_calls'] for r in rows)
        if not prompt and not unknown:
            return '今天 VEIL 直连模型缓存命中率暂无可核对用量。'
        if not prompt:
            return f'今天 VEIL 直连模型缓存命中率暂无：{unknown} 次请求未报告缓存用量、无效或无法核实。'
        res = f'今天 VEIL 直连模型缓存命中 {cached * 100 / prompt:.0f}%（命中 {cached} / 已报告输入 {prompt} tokens；覆盖聊天、自主、瞄一眼和委派）'
        return res + (f'；另有 {unknown} 次请求未报告缓存用量、无效或无法核实' if unknown else '') + '。不含无缓存计量的向量与语音请求。'

    @synchronized
    def cost_lines(self, character=None, *, stamp=None):
        stamp, run = stamp or self.clock(), self._read_cost_totals()
        return self._display(run, stamp, character), self._cache_display(run, stamp), self._model_display(run, stamp)

    @synchronized
    def reporting_snapshot(self, character, categories):
        stamp, run = self.clock(), self._read_cost_totals()
        day, month, pending = self._period_totals(run, stamp)
        base = self._base_limits()
        limits = self._effective_limits(stamp, base=base)
        periods = {p: {'spent': u, 'limit': l, 'base_limit': n, 'remaining': l - u - pending}
                   for p, u, l, n in zip(('daily', 'monthly'), (day, month), limits, base)}
        return stamp, self._category_from_totals(run, character, stamp, 'autonomy'), {
            'periods': periods, 'pending': pending,
            'category_caps': {'autonomy': self.autonomy_daily, 'glance': self.glance_daily},
            'category_spend': {k: self._category_from_totals(run, None, stamp, k) for k in categories},
            'ledger_unverified': ledger_recovery.is_unverified(self.store.root),
            'model_summary': self._model_display(run, stamp), 'breakdown': self._breakdown(run, stamp),
        }

    def _display(self, run, stamp, character):
        dcap, mcap = self._effective_limits(stamp)
        day, month, pending = self._period_totals(run, stamp)
        chat, _ = self._category_from_totals(run, None, stamp, 'chat')
        act = {k: self._category_from_totals(run, character, stamp, k)[0] for k in ('autonomy', 'glance', 'delegate', 'short_term_notes')}
        extras = (('历史短期便签费用', act['short_term_notes']),
                  *((lbl, self._category_from_totals(run, None, stamp, k)[0]) for k, lbl in (
                      ('image_gen', '生图'), ('experience_memory', '经历整理'), ('recall_judge', '想起判官'),
                      ('calendar_agreements', '日历约定判断'), ('cognitive_consolidation', '认知巩固'))))
        warn = ('【费用账本有待核实的记录，已暂停所有付费请求；见 python -m veil.system.data_repair ledger-status】'
                if ledger_recovery.is_unverified(self.store.root) else '')
        return (f'{warn}今天 ¥{day:.6f} / {dcap}；本月 ¥{month:.6f} / {mcap}；待核对预留 ¥{pending:.6f}；'
                f'其中聊天 ¥{chat:.6f}，自主 ¥{act["autonomy"]:.6f} / {self.autonomy_daily}/日（自主是上限，不是消费目标），'
                f'瞄一眼 ¥{act["glance"]:.6f} / {self.glance_daily}/日，委派任务 ¥{act["delegate"]:.6f}'
                + ''.join(f'，{lbl} ¥{amt:.6f}' for lbl, amt in extras if amt))

    @synchronized
    def context_line(self, stamp=None, character=None):
        stamp, run = stamp or self.clock(), self._read_cost_totals()
        day, _, pending = self._period_totals(run, stamp)
        autonomy, _ = self._category_from_totals(run, character, stamp, 'autonomy')
        line = (f'Spent today before this reply: CNY {day:.3f} of {self._effective_limits(stamp)[0]}; '
                f'autonomous activity {autonomy:.3f} of its {self.autonomy_daily}/day cap (a cap, not a target). '
                'If asked about spending, quote this; /cost includes this reply.')
        if pending:
            line += f' Pending confirmation: CNY {pending:.3f}.'
        if ledger_recovery.is_unverified(self.store.root):
            line += ' The cost ledger has unverified records, so paid requests are paused.'
        return line

    @staticmethod
    def _today_model_costs(run, stamp, *, with_pending=False):
        totals = {}
        for k, row in run.reserves.items():
            if row['period'][:10] != stamp[:10]:
                continue
            settled = run.settles.get(k)
            if with_pending:
                if not (model := str(row.get('model') or '')):
                    continue
            else:
                if settled is None or row.get('accounting') == 'bubble-translation' or (settled.get('accounting') or row.get('accounting')) in NOT_SENT_ACCOUNTINGS:
                    continue
                model = row.get('model', '?')
            amt, cnt = totals.get(model, (Decimal(0), 0))
            totals[model] = amt + Decimal((settled or row)['amount']), cnt + 1
        return totals

    @synchronized
    def spend_by_model(self):
        try:
            return {m: amt for m, (amt, _) in self._today_model_costs(self._read_cost_totals(), self.clock(), with_pending=True).items()}
        except (OSError, UserError, ValueError, TypeError):
            return {}

    def _model_display(self, run, stamp):
        totals = self._today_model_costs(run, stamp)
        return '今天按模型：' + '；'.join(f'{m} ¥{a:.4f}（{c} 次）' for m, (a, c) in sorted(totals.items())) if totals else ''

    def _breakdown(self, run, stamp, days=30):
        try:
            today_date = datetime.fromisoformat(stamp).date()
        except ValueError:
            today_date = None
        cutoff = (today_date - timedelta(days=max(1, int(days)) - 1)).isoformat() if today_date else ''
        try:
            buckets = {}
            for key, ev in run.reserves.items():
                if ev.get('accounting') == 'bubble-translation':
                    continue
                date, settled = str(ev.get('period') or '')[:10], run.settles.get(key)
                if cutoff and date and date < cutoff and settled is not None:
                    continue
                route = str(ev.get('provider_key') or '')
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
                if settled is None:
                    b['pending_calls'] += 1
                    b['pending_cny'] += Decimal(ev['amount'])
                    continue
                b['spent_cny'] += Decimal(settled['amount'])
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
            raise UserError(self._LEDGER_UNREADABLE) from exc
        return sorted(buckets.values(), key=lambda r: (r['date'], r['spent_cny'], r['category'], r['model']), reverse=True)
