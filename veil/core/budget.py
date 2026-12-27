"""Authorize and account for runtime spending."""
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import threading
import uuid

from veil.core.agent_types import BudgetExceeded, RequestFailed, RequestNotSent, UserError, format_cny, now
from veil.core import budget_reporting
from veil.core.facts import (
    CacheUsage, MIN_TOKEN_CALIBRATION_BYTES, conservative_token_ratio, estimate_request_tokens,
    image_tokens_for_provider, is_deepseek_official, native_token_limits, usage_status_for,
)
from veil.core.model_client import complete_reserved_request, invalid_payload
from veil.core.model_settings import PLAN_PROTOCOL, billing_route_key
from veil.paths import atomic_write_bytes
from veil.system import ledger_recovery
from veil.system.ledger_recovery import NOT_SENT_ACCOUNTINGS, synchronized

MILLION = Decimal(1_000_000)
ESTIMATE_ACCOUNTINGS = frozenset({'embedding-estimate', 'ombre-model-estimate', 'memory-extraction',
                                  'short-term-notes-extraction', 'workbench-estimate'})
MAX_RUN_BUDGET_REQUEST = Decimal('50')


def token_calibration_key(provider_name, provider):
    return hashlib.sha256(f"{provider_name}\0{provider.get('base_url', '')}".encode('utf-8')).hexdigest()


class ActivityState:
    """Persist activity switch and activity limits."""

    def __init__(self, path):
        self.path, self.lock = Path(path), threading.RLock()

    def enabled(self):
        return self.snapshot()['enabled']

    def snapshot(self):
        with self.lock:
            val = self._read() or {}
            return {**val, 'enabled': val.get('enabled') is True, 'enabled_at': val.get('enabled_at')}

    def set(self, enabled):
        with self.lock:
            saved = self._read()
            prev, enabled = saved or {}, bool(enabled)
            stamp = now() if enabled and prev.get('enabled') is not True else prev.get('enabled_at')
            limits = {k: str(v) for k in ('autonomy', 'glance') if (v := self._limit_from(saved, k, None)) is not None}
            self._save({**prev, 'enabled': enabled, 'enabled_at': stamp, **limits})
            return enabled

    def _read(self, *, fail_closed=False):
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                return data
        except FileNotFoundError:
            return {}
        except (ValueError, UnicodeError):
            pass
        except OSError:
            if not fail_closed:
                raise
        return None

    @staticmethod
    def _limit_from(saved, category, fallback):
        if category not in ('autonomy', 'glance', 'daily_max_runs'):
            raise ValueError('invalid budget category')
        if saved is None:
            return 0 if category == 'daily_max_runs' else Decimal(0)
        if (raw := saved.get(category)) is None:
            return fallback
        try:
            val = Decimal(str(raw))
            if category == 'daily_max_runs':
                return int(val) if val.is_finite() and val == val.to_integral_value() and 1 <= val <= 1000 else fallback
            return val if val.is_finite() and 0 <= val <= 1000 else Decimal(0)
        except (ArithmeticError, ValueError):
            return fallback if category == 'daily_max_runs' else Decimal(0)

    def budget_limit(self, category, fallback):
        with self.lock:
            return self._limit_from(self._read(fail_closed=True), category, fallback)

    def set_budget_limits(self, amounts):
        if not isinstance(amounts, dict) or not amounts or set(amounts) - {'autonomy', 'glance', 'daily_max_runs'}:
            raise UserError('预算分类无效。')
        values = {}
        for cat, amount in amounts.items():
            try:
                val = Decimal(str(amount))
            except (ArithmeticError, ValueError):
                raise UserError('预算金额要填数字。') from None
            if not val.is_finite() or not 0 <= val <= 1000:
                raise UserError('预算金额需在 0 到 1000 元之间。')
            if cat == 'daily_max_runs':
                if val != val.to_integral_value() or val < 1:
                    raise UserError('每日唤醒次数需为 1 到 1000 的整数。')
                val = int(val)
            values[cat] = val
        with self.lock:
            self._save({**self.snapshot(), **{k: str(v) for k, v in values.items()}})
        return values

    def _save(self, values):
        atomic_write_bytes(self.path, (json.dumps(values) + '\n').encode('utf-8'))

    def autonomy_settings(self, cfg):
        with self.lock:
            settings, saved = dict(cfg.autonomy or {}), self._read(fail_closed=True)
            for key, stored in (('daily_budget_cny', 'autonomy'), ('daily_max_runs', 'daily_max_runs')):
                if (val := self._limit_from(saved, stored, settings.get(key))) is not None:
                    settings[key] = val
            return settings

    def wake_limit(self, cfg, day, settings=None):
        approvals = getattr(self, 'wake_approvals', None)
        try:
            extra = approvals.extra_wakes(day) if approvals is not None else 0
        except UserError:
            extra = 0
        return (settings or self.autonomy_settings(cfg))['daily_max_runs'] + extra

    @staticmethod
    def wake_count(rows, day):
        return sum(1 for row in rows if str(row.get('started_at', '')).startswith(day))

    def wake_budget(self, cfg, budget, *, stamp=None, totals=None):
        settings, stamp = self.autonomy_settings(cfg), stamp or budget.clock()
        used = self.wake_count(budget.store.read(f'{cfg.id}/autonomy.jsonl'), stamp[:10])
        runs = max(self.wake_limit(cfg, stamp[:10], settings) - used, 0)
        spent, pending = budget.category_totals(cfg.id, stamp) if totals is None else totals
        rem = max(settings['daily_budget_cny'] - spent - pending, Decimal(0))
        return {'remaining_runs': runs, 'remaining_cny': rem, 'next_run_budget_cny': rem / runs if runs else Decimal(0)}

    def bind(self, chat):
        self.wake_approvals = getattr(chat, 'pending_approvals', None)
        chat.activity_settings = chat.budget.activity_settings = self


@dataclass
class _Grant:
    day: str
    amount: Decimal
    dispatched: set[str]
    claim_id: str | None
    release_unused: Callable[[], None] | None

    def finish(self):
        if self.release_unused and not self.dispatched:
            self.release_unused()


class UsageUnavailable(RequestFailed):
    """Provider usage is invalid, independently of ledger health."""


class Budget:
    STALE_GLANCE_SECONDS = 600

    def __init__(self, store, daily=Decimal('10'), monthly=Decimal('300'), clock=now,
                 autonomy_daily=Decimal('2'), glance_daily=Decimal('1'), recovery_matches=lambda _: True):
        self.mutex, self.store, self.clock = threading.RLock(), store, clock
        self.model_settings = self.acceptance_limits = None
        self.daily, self.monthly = daily, monthly
        self.autonomy_daily, self.glance_daily = Decimal(str(autonomy_daily)), Decimal(str(glance_daily))
        self.local, self._running = threading.local(), ledger_recovery.LedgerTotals()
        self.recover_interrupted(matches=recovery_matches)

    def bind_model_settings(self, models, *, acceptance_limits=None):
        with self.mutex:
            self.model_settings, self.acceptance_limits = models, acceptance_limits

    def _base_limits(self):
        if (models := getattr(self, 'model_settings', None)) is None:
            return self._daily, self._monthly
        daily, monthly = models.limits()
        cap = getattr(self, 'acceptance_limits', None)
        return (min(daily, cap[0]), min(monthly, cap[1])) if cap else (daily, monthly)

    def _effective_limits(self, stamp=None, *, base=None):
        daily, monthly = self._base_limits() if base is None else base
        grant = self.current_grant(stamp)
        return daily + grant, monthly + grant

    @property
    def daily(self):
        return self._base_limits()[0]

    @daily.setter
    def daily(self, value):
        self._daily = Decimal(str(value))

    @property
    def monthly(self):
        return self._base_limits()[1]

    @monthly.setter
    def monthly(self, value):
        self._monthly = Decimal(str(value))

    @property
    def autonomy_daily(self):
        owner = getattr(self, 'activity_settings', None)
        return owner.budget_limit('autonomy', self._autonomy_daily) if owner else self._autonomy_daily

    @autonomy_daily.setter
    def autonomy_daily(self, value):
        self._autonomy_daily = Decimal(str(value))

    @property
    def glance_daily(self):
        owner = getattr(self, 'activity_settings', None)
        return owner.budget_limit('glance', self._glance_daily) if owner else self._glance_daily

    @glance_daily.setter
    def glance_daily(self, value):
        self._glance_daily = Decimal(str(value))

    @contextmanager
    def granted(self, amount, *, claim_id=None, release_unused=None):
        prev = getattr(self.local, 'grant', None)
        grant = _Grant(self.clock()[:10], max(self.current_grant(), Decimal(str(amount))),
                       prev.dispatched if prev else set(), claim_id or (prev.claim_id if prev else None), release_unused)
        self.local.grant = grant
        try:
            yield grant.dispatched
        finally:
            self.local.grant = prev
            grant.finish()

    def current_grant(self, stamp=None):
        grant = getattr(self.local, 'grant', None)
        return grant.amount if grant and grant.day == (stamp or self.clock())[:10] else Decimal(0)

    def daily_limit(self):
        return self._effective_limits()[0]

    def monthly_limit(self):
        return self._effective_limits()[1]

    @synchronized
    def headroom(self):
        stamp = self.clock()
        return self._headroom(self._read_cost_totals(), stamp)

    def _headroom(self, ledger, stamp):
        day, month, pending = self._period_totals(ledger, stamp)
        dcap, mcap = self._effective_limits(stamp)
        return dcap - day - pending, mcap - month - pending

    def require_verified(self):
        if ledger_recovery.is_unverified(self.store.root):
            raise BudgetExceeded('费用账本有待核实的记录，已暂停所有付费请求，未发送。请先关闭 VEIL，对照供应商账单后运行 '
                                 '.venv\\Scripts\\python.exe -m veil.system.data_repair ledger-status / ledger-verify。')

    def autonomous(self, character, daily=None, *, wake_id=None):
        return self._activity('autonomy', character, daily, wake_id)

    def in_autonomous_wake(self, character):
        cat, role, wake_id = self._activity_context()
        return cat == 'autonomy' and role == character and bool(wake_id)

    def glancing(self, character, daily=None, *, wake_id=None):
        return self._activity('glance', character, daily, wake_id)

    def background_activity(self, character):
        cat, owner, wake = self._activity_context()
        return self._activity(cat, owner or character, None, wake)

    @contextmanager
    def _activity(self, category, character, daily, wake_id):
        if daily is not None:
            setattr(self, 'autonomy_daily' if category == 'autonomy' else 'glance_daily', daily)
        prev = self._activity_context()
        self.local.activity = (category, character, wake_id)
        try:
            yield
        finally:
            self.local.activity = prev

    @synchronized
    def wake_paid_dispatched(self, character, wake_id):
        run = self._read_cost_totals()
        return any(k in run.dispatches and Decimal(run.reserves[k]['amount']) > 0
                   and run.settles.get(k, {}).get('accounting') not in NOT_SENT_ACCOUNTINGS
                   for k in run.wake_requests.get((character, wake_id), ()))

    @staticmethod
    def _wake_amounts(run, ids):
        spent = sum((Decimal(run.settles[k]['amount']) for k in ids if k in run.settles), Decimal(0))
        pending = sum((Decimal(run.reserves[k]['amount']) for k in ids if k in run.dispatches and k not in run.settles), Decimal(0))
        return spent, pending

    @synchronized
    def wake_receipts(self, character, wake_ids):
        """Project settled and pending charges without replacing legacy activity amounts."""
        try:
            run = self._read_cost_totals()
        except UserError:
            return {}  # Keep the last saved receipt when the ledger is unavailable.
        receipts = {}
        for wake_id in wake_ids:
            if ids := run.wake_requests.get((character, wake_id)):
                spent, pending = self._wake_amounts(run, ids)
                receipts[wake_id] = {'cost_cny': format_cny(spent), 'pending_cny': format_cny(pending)}
        return receipts

    @synchronized
    def wake_cost(self, character, wake_id, *, recover_legacy=False):
        run = self._read_cost_totals()
        ids = run.wake_requests.get((character, wake_id), ())
        if not ids and recover_legacy:
            start = datetime.fromisoformat(wake_id)
            ids = [k for k, r in run.reserves.items() if r.get('category') == 'autonomy' and r.get('character') == character
                   and not r.get('wake_id') and datetime.fromisoformat(r['time']) >= start]
        return sum(self._wake_amounts(run, ids))

    @synchronized
    def category_totals(self, character=None, stamp=None, category='autonomy'):
        return self._category_from_totals(self._read_cost_totals(), character, stamp or self.clock(), category)

    def _read_cost_totals(self):
        try:
            state, extra = self.store.incremental_state('costs.jsonl')
            if extra:
                run = ledger_recovery.LedgerTotals()
                run.update({'rows': state['rows'] + extra, 'gen': object()})
                return run
            self._running.update(state)
            return self._running
        except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
            raise UserError(ledger_recovery.LEDGER_UNREADABLE) from exc

    def _category_from_totals(self, run, character, stamp, category):
        if category in run.bad_ids.values():
            raise UserError(ledger_recovery.LEDGER_UNREADABLE)
        date = stamp[:10]
        day = sum((v for (c, w, d), v in run.cat_day.items() if c == category and d == date and (character is None or w == character)), Decimal(0))
        pending = sum((v for (c, w), v in run.cat_pending.items() if c == category and (character is None or w == character)), Decimal(0))
        return day, pending

    def _activity_context(self):
        return getattr(self.local, 'activity', ('chat', None, None))

    def _activity_cap(self, category, stamp):
        return (self.glance_daily if category == 'glance' else self.autonomy_daily) + self.current_grant(stamp)

    def _enforce_category_budget(self, category, character, amount, *, stamp, ledger):
        if not amount or category not in ('autonomy', 'glance'):
            return ledger
        cap = self._activity_cap(category, stamp)
        used, pending = self._category_from_totals(ledger, character, stamp, category)
        if category == 'glance' and pending > 0 and self.settle_stale_glance():
            ledger = self._read_cost_totals()
            used, pending = self._category_from_totals(ledger, character, stamp, category)
        if used + pending + amount > cap:
            raise BudgetExceeded(f'{"瞄一眼" if category == "glance" else "自主活动"}已达到 ¥{format_cny(cap)}/日上限，聊天不受影响。')
        return ledger

    def _enforce_period_budget(self, ledger, stamp, amount):
        if not amount:
            return
        day, month, pending = self._period_totals(ledger, stamp)
        dcap, mcap = self._effective_limits(stamp)
        for label, used, cap in (('日', day, dcap), ('月', month, mcap)):
            if used + pending + amount > cap:
                raise BudgetExceeded(f'本次请求含预留将超过全程序{label}额度 ¥{cap}，未发送。输入 /cost 查看。')

    @synchronized
    def settle_stale_glance(self):
        try:
            stamp = datetime.fromisoformat(self.clock())
        except (ValueError, TypeError):
            return 0
        def stale(row):
            try:
                return row.get('category') == 'glance' and (stamp - datetime.fromisoformat(row['period'])).total_seconds() >= self.STALE_GLANCE_SECONDS
            except (KeyError, ValueError, TypeError):
                return False
        try:
            return self._recover(stale, lambda _: False, lambda _: 'glance-stale-recovered')
        except UserError:
            return 0

    @synchronized
    def totals(self, stamp=None):
        return self._period_totals(self._read_cost_totals(), stamp or self.clock())

    @staticmethod
    def _period_totals(run, stamp):
        return run.day.get(stamp[:10], Decimal(0)), run.month.get(stamp[:7], Decimal(0)), run.pending

    def input_tokens(self, cfg, messages, tools=None):
        return estimate_request_tokens(messages, tools=tools, calibration=conservative_token_ratio(self.input_token_ratio(cfg)),
                                       image_tokens=image_tokens_for_provider(cfg.provider))

    @staticmethod
    def _reserve_input(provider, messages, tools):
        # Reserve the input margin before another request can spend it. Context fitting stays calibrated.
        upper = estimate_request_tokens(messages, tools, calibration=1, image_tokens=image_tokens_for_provider(provider))
        return min(int(provider['max_input_tokens']), upper)

    def estimate_reserve_amount(self, cfg, *, estimated_input_tokens=None, messages=None, tools=None):
        provider = cfg.provider
        if provider.get('cny_per_call'):
            return provider['cny_per_call']
        inputs = int(provider['max_input_tokens'])
        if estimated_input_tokens is not None:
            inputs = min(inputs, max(0, int(estimated_input_tokens)))
        elif messages is not None:
            inputs = self._reserve_input(provider, messages, tools)
        return self.usage_amount(provider, inputs, cfg.max_output_tokens)

    @synchronized
    def fit_request(self, cfg, ceiling, *, messages, tools, reserved=Decimal(0), remaining_cny=None,
                    context_window=None, output_budget_divisor=1, estimated_input_tokens=None):
        """Return the output limit and the input count to reserve for the same request."""
        stamp, ledger = self.clock(), self._read_cost_totals()
        room = min(self._headroom(ledger, stamp)) + reserved
        cat, who, _ = self._activity_context()
        if cat in ('autonomy', 'glance'):
            used = sum(self._category_from_totals(ledger, who, stamp, cat))
            room = min(room, self._activity_cap(cat, stamp) - used + reserved)
        if remaining_cny is not None:
            room = min(room, remaining_cny)

        provider = cfg.provider
        if estimated_input_tokens is None:
            estimated_input_tokens = self.input_tokens(cfg, messages, tools)
        if estimated_input_tokens > provider['max_input_tokens']:
            return 0, estimated_input_tokens
        if context_window is not None:
            ceiling = max(0, min(ceiling, context_window - estimated_input_tokens))
        if not any(provider.get(key) for key in ('cny_per_call', 'input_cny_per_million', 'output_cny_per_million')):
            return ceiling, estimated_input_tokens

        if fee := provider.get('cny_per_call'):
            return (ceiling if room >= fee else 0), estimated_input_tokens
        reserve_tokens = estimated_input_tokens
        if provider['input_cny_per_million']:
            reserve_tokens = max(reserve_tokens, self._reserve_input(provider, messages, tools))
        room -= self.usage_amount(provider, reserve_tokens, 0)
        if room < 0:
            return 0, reserve_tokens
        if price := provider['output_cny_per_million']:
            ceiling = min(ceiling, int(room * MILLION / (price * output_budget_divisor)))
        return ceiling, reserve_tokens

    def _lookup_reservation(self, request_id):
        ledger = self._read_cost_totals()
        if (reserve := ledger.reserves.get(request_id)) is None:
            raise UserError('预算预留无法核对，已停止；请保留 data 文件夹。')
        return reserve, request_id in ledger.settles

    @synchronized
    def reservation_period(self, request_id):
        row, _ = self._lookup_reservation(request_id)
        return row['period']

    @synchronized
    def matching_hold(self, request_id, cfg=None):
        if request_id:
            row, settled = self._lookup_reservation(request_id)
            if settled:
                return None
            # Selection can replace its own hold. Reuse at dispatch also requires the same route and day.
            if cfg is not None and (row['period'][:10] != self.clock()[:10] or row.get('route_key') != billing_route_key(cfg.provider)):
                return None
            return Decimal(row['amount'])

    @synchronized
    def reserve(self, cfg, *, accounting=None, category=None, category_daily=None,
                estimated_input_tokens=None, messages=None, tools=None, hold=None):
        p = cfg.provider
        amount = self.estimate_reserve_amount(cfg, estimated_input_tokens=estimated_input_tokens, messages=messages, tools=tools)
        if hold:
            reserved = self.matching_hold(hold, cfg)
            if reserved is not None and reserved >= amount:
                return hold, reserved
            self.release_not_sent(hold)
        return self._reserve_amount(cfg.id, p['model'], amount, accounting, category=category, category_daily=category_daily,
                                    route_key=billing_route_key(p), provider_key=token_calibration_key(getattr(cfg, 'provider_name', ''), p))

    @synchronized
    def estimate(self, character, model, tokens, rate):
        rate = Decimal(str(rate))
        if type(tokens) is not int or tokens < 0 or not rate.is_finite() or rate < 0:
            raise UserError('向量费用配置无效。')
        return self.reserve_amount(character, model, tokens * rate / MILLION, 'embedding-estimate', estimated_tokens=tokens, dispatch_tracked=True)

    @synchronized
    def reserve_amount(self, character, model, amount, accounting, **metadata):
        amount = Decimal(str(amount))
        if not amount.is_finite() or amount < 0:
            raise UserError('费用预估无效，未发送。')
        return self._reserve_amount(character, model, amount, accounting, wake_field=True, **metadata)

    def _reserve_amount(self, character, model, amount, accounting, *, category=None, category_daily=None, wake_field=False, **metadata):
        self.require_verified()
        stamp, (active, owner, wake) = self.clock(), self._activity_context()
        module = category or active
        category = active if active in ('autonomy', 'glance') else module
        ledger = self._enforce_category_budget(category, owner, amount, stamp=stamp, ledger=self._read_cost_totals())
        if callable(category_daily):
            category_daily = category_daily()
        if category_daily is not None:
            cap = Decimal(str(category_daily))
            if amount and sum(self._category_from_totals(ledger, character, stamp, module)) + amount > cap:
                raise BudgetExceeded(f'{module} 已达到 ¥{cap}/日上限，未发送。')
        if module != category:
            metadata['module_category'] = module
        self._enforce_period_budget(ledger, stamp, amount)
        req_id = uuid.uuid4().hex
        event = {'period': stamp, 'amount': str(amount), 'character': character, 'model': model, 'category': category}
        if accounting or wake_field:
            event['accounting'] = accounting
        if wake or wake_field:
            event['wake_id'] = wake
        self._append('reserve', req_id, **{**event, **metadata})
        return req_id, amount

    def _append(self, kind, request_id, **fields):
        self.store.append('costs.jsonl', {'type': kind, 'id': request_id, **fields})

    @synchronized
    def settle_estimate(self, reservation, accounting='embedding-estimate', *, settled_amount=None, usage_tokens=None, tolerate_over_bound=False):
        req_id, reserved_amount = reservation
        reserve, already_settled = self._lookup_reservation(req_id)
        expected = Decimal(reserve['amount'])
        if reserved_amount is not None and expected != Decimal(reserved_amount):
            raise UserError('预算预留无法核对，已停止；请保留 data 文件夹。')
        if already_settled:
            return False
        reserved_amount = expected if reserved_amount is None else Decimal(reserved_amount)
        settled = Decimal(reserved_amount if settled_amount is None else settled_amount)
        if not settled.is_finite() or settled < 0 or (settled > reserved_amount and not tolerate_over_bound):
            raise UserError('预算结算金额超过预留或无效，已停止；请保留 data 文件夹。')
        if usage_tokens is not None and (type(usage_tokens) is not int or usage_tokens < 0):
            raise UserError('Embedding 接口用量无效；本次保留预算预留。')
        settlement = {'amount': str(settled), 'reserved_amount': str(reserved_amount),
                      'released_amount': str(max(Decimal(0), reserved_amount - settled)),
                      'accounting': f'{accounting}+usage-over-bound' if settled > reserved_amount else accounting}
        if usage_tokens is not None:
            settlement['usage_tokens'] = usage_tokens
        self._append('settle', req_id, **settlement)
        return True

    @synchronized
    def settle_upper_bound(self, request_id, accounting='request-usage-unknown'):
        return self.settle_estimate((request_id, None), accounting)

    def settle_failure(self, request_id, cfg, exc, accounting):
        if invalid_payload(exc) and is_deepseek_official(cfg.provider):
            return self.settle_estimate((request_id, None), 'provider-rejected-payload', settled_amount=0)
        return self.settle_upper_bound(request_id, accounting=accounting)

    @synchronized
    def mark_dispatched(self, request_id):
        try:
            grant = getattr(self.local, 'grant', None)
            if grant and not Decimal(self._lookup_reservation(request_id)[0]['amount']):
                grant = None
            self._append('dispatch', request_id, **({'grant_claim': grant.claim_id} if grant and grant.claim_id else {}))
            if grant:
                grant.dispatched.add(request_id)
        except BaseException:
            self.release_not_sent(request_id)
            raise

    @synchronized
    def release_not_sent(self, request_id, accounting='request-not-sent'):
        if not self.settle_estimate((request_id, None), accounting, settled_amount=0):
            return False
        if grant := getattr(self.local, 'grant', None):
            grant.dispatched.discard(request_id)
        return True

    def settle_after_stop(self, future, request_id, cfg, *, unknown_accounting, provider_failure=None, **details):
        # Capture the original claim. The worker must not borrow a later turn's allowance.
        grant = getattr(self.local, 'grant', None)

        def finish_bill(done):
            try:
                response = done.result()
            except RequestNotSent:
                if self.release_not_sent(request_id) and grant:
                    grant.dispatched.discard(request_id)
                    grant.finish()
                return
            except BaseException as exc:
                if provider_failure and isinstance(exc, Exception) and not isinstance(exc, (UserError, EOFError)):
                    provider_failure(exc, late=True)
                    return
                self.settle_failure(request_id, cfg, exc, unknown_accounting)
                return
            if response is None:
                self.settle_upper_bound(request_id, accounting=unknown_accounting)
            else:
                self.settle_response(request_id, cfg, response, accept_unknown_usage=True, **details)

        future.add_done_callback(finish_bill)

    @synchronized
    def sent_model_grant_claims(self):
        self.require_verified()
        run = self._read_cost_totals()
        return {claim for k, claims in run.dispatches.items() for claim in claims
                if claim and run.settles.get(k, {}).get('accounting') not in NOT_SENT_ACCOUNTINGS}

    def _recover(self, matches, legacy_charge, accounting):
        if ledger_recovery.is_unverified(self.store.root):
            return 0
        run = self._read_cost_totals()
        count = 0
        for key, row in run.reserves.items():
            if key in run.settles or not matches(row):
                continue
            count += (self.settle_upper_bound(key, accounting(row)) if key in run.dispatches or legacy_charge(row)
                      else self.release_not_sent(key, 'interrupted-not-sent'))
        return count

    @synchronized
    def settled_amount(self, request_id):
        self.require_verified()
        row = self._read_cost_totals().settles.get(request_id)
        if row is None:
            raise UserError('费用尚未结算，无法核对本次费用。')
        return Decimal(row['amount'])

    @synchronized
    def confirmed_not_sent(self, request_id):
        self.require_verified()
        settled = self._read_cost_totals().settles.get(request_id, {})
        return settled.get('accounting') in NOT_SENT_ACCOUNTINGS

    @synchronized
    def recover_interrupted(self, *, matches=lambda _: True):
        return self._recover(matches,
                             lambda r: r.get('accounting') in ESTIMATE_ACCOUNTINGS and not r.get('dispatch_tracked'),
                             lambda r: f"{r.get('accounting') or 'chat'}-recovered")

    def reconcile_unsettled(self, accountings, *, character=None, request_ids=None):
        ids = set(request_ids) if request_ids is not None else None

        def matches(row):
            return (row.get('accounting') in accountings
                    and (character is None or row.get('character') == character)
                    and (ids is None or row['id'] in ids))

        return self.recover_interrupted(matches=matches)

    @synchronized
    def input_token_ratio(self, cfg):
        rows = self.store.read_incremental('costs.jsonl')
        reserves = {r.get('id'): r for r in rows if r.get('type') == 'reserve'}
        pkey, highest = token_calibration_key(getattr(cfg, 'provider_name', ''), cfg.provider), None
        for row in reversed(rows):
            if row.get('type') != 'settle' or type(row.get('input_bytes')) is not int or row['input_bytes'] < MIN_TOKEN_CALIBRATION_BYTES:
                continue
            res = reserves.get(row.get('id'), {})
            if (res.get('character') != cfg.id or res.get('model') != cfg.provider['model'] or res.get('provider_key') != pkey
                    or type(row.get('prompt_tokens')) is not int or row['prompt_tokens'] <= 0 or row.get('usage_status') not in (None, 'reported')):
                continue
            ratio = row['prompt_tokens'] / row['input_bytes']
            highest = ratio if highest is None else max(highest, ratio)
        return highest

    def fit_background(self, cfg, messages, category, category_daily=None, *, input_tokens=None, context_window=None):
        _, window = native_token_limits(cfg.provider)
        room = None
        if category_daily is not None and (cap := category_daily() if callable(category_daily) else category_daily) is not None:
            room = Decimal(str(cap)) - sum(self.category_totals(cfg.id, category=category))
        tokens, in_tok = self.fit_request(cfg, cfg.max_output_tokens, messages=messages, tools=None,
                                          context_window=window or context_window, remaining_cny=room, estimated_input_tokens=input_tokens)
        if tokens < 1:
            raise BudgetExceeded('后台请求超过模型窗口或可用预算，未发送。')
        return replace(cfg, max_output_tokens=tokens), in_tok

    def request_model(self, cfg, model, messages, *, category, accounting, category_daily=None, role='peter', context_window=None, **options):
        cfg, in_tok = self.fit_background(cfg, messages, category, category_daily, context_window=context_window)
        req_id, _ = self.reserve(cfg, estimated_input_tokens=in_tok, category=category, accounting=accounting, category_daily=category_daily)
        return self.dispatch_reserved_model(req_id, cfg, model, messages, accounting=accounting, role=role, **options)[0]

    def dispatch_reserved_model(self, request_id, cfg, model, messages, *, accounting, role='peter', category=None,
                                input_bytes=None, accept_unknown_usage=True, **options):
        try:
            self.mark_dispatched(request_id)
        except (OSError, UserError) as exc:
            raise RequestNotSent('费用账本无法登记发送，请求未发出。') from exc
        resp, settled, _ = complete_reserved_request(
            self, model, messages, cfg, role, request_id, accounting=accounting, category=category, input_bytes=input_bytes,
            accept_unknown_usage=accept_unknown_usage, unknown_accounting=f'{accounting}-usage-unknown', max_tokens=cfg.max_output_tokens, **options)
        return resp, settled

    def settle_response(self, request_id, cfg, response, *, input_bytes=None, accounting=None, category=None,
                        previous_usage=(None, None), accept_unknown_usage=False):
        try:
            _, prompt, completion, cached, *_ = response
        except (TypeError, ValueError):
            self.settle_upper_bound(request_id)
            raise
        status = usage_status_for(prompt, input_bytes, previous_tokens=previous_usage[0], previous_bytes=previous_usage[1]) if input_bytes else None
        try:
            return self.settle(request_id, cfg, prompt, completion, cached, input_bytes=input_bytes,
                               accounting=accounting, category=category, tolerate_over_bound=True, usage_status=status)
        except UsageUnavailable:
            result = self.settle_upper_bound(request_id, accounting=f"{accounting or 'request'}-usage-unknown")
            if not accept_unknown_usage:
                raise
            return result

    @staticmethod
    def usage_amount(provider, prompt, completion, cached=0):
        if fee := provider.get('cny_per_call'):
            return fee
        cost = (prompt - cached) * provider['input_cny_per_million']
        if cached:
            cost += cached * provider['cached_input_cny_per_million']
        return (cost + completion * provider['output_cny_per_million']) / MILLION

    @synchronized
    def settle(self, request_id, cfg, prompt, completion, cached, *, input_bytes=None,
               accounting=None, category=None, tolerate_over_bound=False, usage_status=None):
        details, cache_status, cache_field = {}, ('reported' if cached is not None else 'unreported'), None
        if isinstance(cached, CacheUsage):
            cache_status, cache_field = cached.status, cached.field
            details = {k: v for k, v in (('reasoning_tokens', cached.reasoning_tokens),
                                         ('cache_creation_input_tokens', cached.creation_tokens),
                                         ('modality_tokens', cached.modality_tokens)) if v is not None}
            cached = cached.tokens
        cache_reported = cache_status == 'reported' and cached is not None
        p = cfg.provider
        if (any(type(n) is not int or n < 0 for n in (prompt, completion))
                or (prompt == completion == 0 and not p.get('cny_per_call')
                    and (p.get('input_cny_per_million') or p.get('output_cny_per_million')))
                or (cache_reported and (type(cached) is not int or cached < 0 or cached > prompt))):
            raise UsageUnavailable('接口未返回有效用量；本次按预留上限结算。')
        cached = cached if cache_reported else 0
        if input_bytes is not None and (type(input_bytes) is not int or input_bytes <= 0):
            raise UserError('输入长度记录无效；本次保留预留费用。')
        over_bound = prompt > p['max_input_tokens'] or (
            p.get('protocol') != PLAN_PROTOCOL and completion > cfg.max_output_tokens)
        if over_bound and not tolerate_over_bound:
            raise UserError('接口用量超过配置边界；已停止并保留预留费用，请核对供应商。')
        amount = self.usage_amount(p, prompt, completion, cached)
        reserve, settled = self._lookup_reservation(request_id)
        if settled:
            return False
        settlement = {'amount': str(amount), 'prompt_tokens': prompt, 'completion_tokens': completion,
                      'cached_tokens': cached, 'cache_reported': cache_reported, 'cache_status': cache_status, **details}
        if cache_field:
            settlement['cache_usage_field'] = cache_field
        if category:
            settlement['category'] = category
        if accounting:
            settlement['accounting'] = accounting
        if over_bound or amount > Decimal(reserve['amount']):
            settlement['reserved_amount'] = reserve['amount']
            settlement['accounting'] = f"{accounting + '+' if accounting else ''}usage-over-bound"
            settlement['bounds'] = {'max_input_tokens': p['max_input_tokens'], 'max_output_tokens': cfg.max_output_tokens}
        if input_bytes is not None:
            settlement['input_bytes'] = input_bytes
        if usage_status:
            settlement['usage_status'] = usage_status
        self._append('settle', request_id, **settlement)
        return True

    @synchronized
    def cost_lines(self, character=None, *, stamp=None):
        stamp, run = stamp or self.clock(), self._read_cost_totals()
        return (self._display(run, stamp, character), budget_reporting.cache_display(run, stamp),
                budget_reporting.model_display(run, stamp))

    @synchronized
    def reporting_snapshot(self, character):
        stamp, run = self.clock(), self._read_cost_totals()
        day, month, pending = self._period_totals(run, stamp)
        base = self._base_limits()
        limits = self._effective_limits(stamp, base=base)
        periods = {p: {'spent': u, 'limit': l, 'base_limit': n, 'remaining': l - u - pending}
                   for p, u, l, n in zip(('daily', 'monthly'), (day, month), limits, base)}
        caps = {'autonomy': self.autonomy_daily, 'glance': self.glance_daily}
        if run.bad_ids:
            raise UserError(ledger_recovery.LEDGER_UNREADABLE)
        # Module caps can overlap activity caps. Count each request under its primary category only.
        spend = {key: (Decimal(0), Decimal(0)) for key in caps}
        for key, row in run.reserves.items():
            settled = run.settles.get(key)
            if settled is not None and row['period'][:10] != stamp[:10]:
                continue
            category = row.get('category') or 'chat'
            paid, held = spend.get(category, (Decimal(0), Decimal(0)))
            if settled is None:
                held += Decimal(row['amount'])
            else:
                paid += Decimal(settled['amount'])
            spend[category] = paid, held
        return stamp, self._category_from_totals(run, character, stamp, 'autonomy'), {
            'periods': periods, 'pending': pending,
            'category_caps': caps, 'category_spend': spend,
            'ledger_unverified': ledger_recovery.is_unverified(self.store.root),
            'model_summary': budget_reporting.model_display(run, stamp),
            'breakdown': budget_reporting.breakdown(run, stamp),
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

    @synchronized
    def spend_by_route(self):
        try:
            return budget_reporting.today_model_costs(self._read_cost_totals(), self.clock(), by_route=True)
        except (OSError, UserError, ValueError, TypeError):
            return {}
