"""Authorize, account for and report runtime spending."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
import json
import re
from pathlib import Path
import threading
import uuid

from veil.core.facts import (
    CacheUsage, MIN_TOKEN_CALIBRATION_BYTES, conservative_token_ratio, reportable_cache_tokens, usage_status_for,
)
from veil.core.facts import estimate_request_tokens, image_tokens_for_provider, native_token_limits
from veil.core.model_client import complete_reserved_request
from veil.core.agent_types import BudgetExceeded, UserError, format_cny, now
from veil.paths import atomic_write_bytes
from veil.system import ledger_recovery
from veil.system.ledger_recovery import synchronized


MILLION = Decimal(1_000_000)


def token_calibration_key(provider_name, provider):
    identity = f"{provider_name}\0{provider.get('base_url', '')}"
    return hashlib.sha256(identity.encode('utf-8')).hexdigest()


def _ledger_cache_tokens(event):
    tokens, reported = event.get('cached_tokens', 0), event.get('cache_reported')
    if (event.get('cache_status') not in (None, '', 'reported') or reported is False
            or (reported is None and tokens == 0)):
        return None
    return reportable_cache_tokens(tokens, event.get('prompt_tokens'), event.get('usage_status'))


class ActivityState:
    """Own the persisted activity switch and activity limits; this does not run tasks."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()

    def enabled(self):
        return self.snapshot()['enabled']

    def snapshot(self):
        with self.lock:
            value = self._read() or {}
            return {**value, 'enabled': value.get('enabled') is True, 'enabled_at': value.get('enabled_at')}

    def set(self, enabled):
        with self.lock:
            saved = self._read()
            previous = saved or {}
            enabled = bool(enabled)
            stamp = now() if enabled and previous.get('enabled') is not True else previous.get('enabled_at')
            limits = {key: str(amount) for key in ('autonomy', 'glance')
                      if (amount := self._limit_from(saved, key, None)) is not None}
            self._save({**previous, 'enabled': enabled, 'enabled_at': stamp, **limits})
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
        raw = saved.get(category)
        if raw is None:
            return fallback
        try:
            value = Decimal(str(raw))
            if category == 'daily_max_runs':
                return int(value) if value.is_finite() and value == value.to_integral_value() and 1 <= value <= 1000 else fallback
            return value if value.is_finite() and 0 <= value <= 1000 else Decimal(0)
        except (ArithmeticError, ValueError):
            return fallback if category == 'daily_max_runs' else Decimal(0)

    def budget_limit(self, category, fallback):
        with self.lock:
            return self._limit_from(self._read(fail_closed=True), category, fallback)

    def set_budget_limits(self, amounts):
        if (not isinstance(amounts, dict) or not amounts
                or set(amounts) - {'autonomy', 'glance', 'daily_max_runs'}):
            raise UserError('预算分类无效。')
        values = {}
        for category, amount in amounts.items():
            try:
                value = Decimal(str(amount))
            except (ArithmeticError, ValueError):
                raise UserError('预算金额要填数字。') from None
            if not value.is_finite() or not 0 <= value <= 1000:
                raise UserError('预算金额需在 0 到 1000 元之间。')
            if category == 'daily_max_runs':
                if value != value.to_integral_value() or value < 1:
                    raise UserError('每日唤醒次数需为 1 到 1000 的整数。')
                value = int(value)
            values[category] = value
        with self.lock:
            previous = self.snapshot()
            self._save({**previous, **{k: str(v) for k, v in values.items()}})
        return values

    def _save(self, values):
        atomic_write_bytes(self.path, (json.dumps(values) + '\n').encode('utf-8'))

    def autonomy_settings(self, cfg):
        with self.lock:
            settings = dict(cfg.autonomy or {})
            saved = self._read(fail_closed=True)
            for key, stored in (('daily_budget_cny', 'autonomy'), ('daily_max_runs', 'daily_max_runs')):
                value = self._limit_from(saved, stored, settings.get(key))
                if value is not None:
                    settings[key] = value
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
        settings = self.autonomy_settings(cfg)
        stamp = stamp or budget.clock()
        day = stamp[:10]
        used = self.wake_count(budget.store.read(f'{cfg.id}/autonomy.jsonl'), day)
        remaining_runs = max(self.wake_limit(cfg, day, settings) - used, 0)
        spent, pending = budget.category_totals(cfg.id, stamp) if totals is None else totals
        remaining = max(settings['daily_budget_cny'] - spent - pending, Decimal(0))
        return {'remaining_runs': remaining_runs, 'remaining_cny': remaining,
                'next_run_budget_cny': remaining / remaining_runs if remaining_runs else Decimal(0)}

    def bind(self, chat):
        self.wake_approvals = getattr(chat, 'pending_approvals', None)
        chat.activity_settings = self
        chat.budget.activity_settings = self


# Reservations that are estimates made before an external call whose start is not recorded:
# an interruption keeps their full conservative charge. Every other kind of reservation is
# charged in full only when mark_dispatched() recorded that its request was about to be sent.
ESTIMATE_ACCOUNTINGS = frozenset({'embedding-estimate', 'ombre-model-estimate', 'memory-extraction',
                                  'short-term-notes-extraction', 'workbench-estimate'})
# Old workbench ledger rows can still be open on upgrade; no runtime uses this accounting now.

NOT_SENT_ACCOUNTINGS = frozenset({'interrupted-not-sent', 'preflight-cancelled', 'embedding-not-sent', 'request-not-sent'})
MAX_RUN_BUDGET_REQUEST = Decimal('50')  # sanity bound on a single ask; the real limit is Lan's yes on the card


class UsageUnavailable(UserError):
    """Provider usage is invalid, independently of the health of the ledger."""


class Budget:
    def __init__(self, store, daily=Decimal('10'), monthly=Decimal('300'), clock=now,
                 autonomy_daily=Decimal('2'), glance_daily=Decimal('1'), cfg=None):
        self.mutex = threading.RLock()
        self.store, self.clock = store, clock
        self.model_settings = None
        self.acceptance_limits = None
        self.daily = daily
        self.monthly = monthly
        self.autonomy_daily = Decimal(str(autonomy_daily))
        self.glance_daily = Decimal(str(glance_daily))
        self.local = threading.local()
        self._running = ledger_recovery.LedgerTotals()
        # Budget is created under the data-folder lock, so any reservation without a settlement
        # belongs to an earlier process that stopped mid-request.
        self.recover_interrupted()

    def bind_model_settings(self, models, *, acceptance_limits=None):
        with self.mutex:
            self.model_settings = models
            self.acceptance_limits = acceptance_limits

    def _base_limits(self):
        models = getattr(self, 'model_settings', None)
        if models is None:
            return self._daily, self._monthly
        daily, monthly = models.limits()
        cap = getattr(self, 'acceptance_limits', None)
        return (min(daily, cap[0]), min(monthly, cap[1])) if cap else (daily, monthly)

    def _effective_limits(self, stamp=None):
        daily, monthly = self._base_limits()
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
    def granted(self, amount, *, claim_id=None):
        """One Lan-approved activity allowance: active only inside this run, never persisted."""
        previous = getattr(self.local, 'grant', None)
        dispatched = previous[2] if previous else set()
        self.local.grant = (
            self.clock()[:10], max(self.current_grant(), Decimal(str(amount))), dispatched,
            claim_id or (previous[3] if previous else None),
        )
        try:
            yield dispatched
        finally:
            self.local.grant = previous

    def current_grant(self, stamp=None):
        grant = getattr(self.local, 'grant', None)
        return grant[1] if grant and grant[0] == (stamp or self.clock())[:10] else Decimal(0)

    def daily_limit(self):
        return self._effective_limits()[0]

    def monthly_limit(self):
        return self._effective_limits()[1]

    @synchronized
    def headroom(self):
        """(day room, month room) left under the current limits, pending reservations included."""
        stamp = self.clock()
        return self._headroom(self._read_cost_totals(), stamp)

    def _headroom(self, ledger, stamp):
        day, month, pending = self._period_totals(ledger, stamp)
        daily_cap, monthly_cap = self._effective_limits(stamp)
        return daily_cap - day - pending, monthly_cap - month - pending

    def _require_verified(self):
        """After a restore or repair left cost records unverified, no new paid request starts."""
        if ledger_recovery.is_unverified(self.store.root):
            raise BudgetExceeded('费用账本有待核实的记录，已暂停所有付费请求，未发送。请先关闭 VEIL，对照供应商账单后运行 '
                                 '.venv\\Scripts\\python.exe -m veil.system.data_repair ledger-status / ledger-verify。')

    def autonomous(self, character, daily=None, *, wake_id=None):
        return self._activity('autonomy', character, daily, wake_id)

    def glancing(self, character, daily=None):
        return self._activity('glance', character, daily, None)

    def background_activity(self, character):
        """Carry the activity cap, not the wake ID or its temporary grant."""
        category, owner, _ = self._activity_context()
        return self._activity(category, owner or character, None, None)

    @contextmanager
    def _activity(self, category, character, daily, wake_id):
        if daily is not None:
            if category == 'autonomy':
                self.autonomy_daily = daily
            else:
                self.glance_daily = daily
        previous = getattr(self.local, 'activity', ('chat', None, None))
        self.local.activity = (category, character, wake_id)
        try:
            yield
        finally:
            self.local.activity = previous

    @synchronized
    def wake_dispatched(self, character, wake_id):
        run = self._read_cost_totals()
        return any(key in run.dispatches and row.get('character') == character
                   and row.get('wake_id') == wake_id
                   and run.settles.get(key, {}).get('accounting') not in NOT_SENT_ACCOUNTINGS
                   for key, row in run.reserves.items())

    @synchronized
    def wake_cost(self, character, wake_id, *, recover_legacy=False):
        run = self._read_cost_totals()
        attempts = {key: row for key, row in run.reserves.items()
                    if row.get('wake_id') == wake_id and row.get('character') == character}
        if not attempts and recover_legacy:
            start = datetime.fromisoformat(wake_id)
            attempts = {key: row for key, row in run.reserves.items()
                        if row.get('category') == 'autonomy' and row.get('character') == character
                        and not row.get('wake_id') and datetime.fromisoformat(row['time']) >= start}
        return sum((Decimal((run.settles.get(key) or row)['amount']) for key, row in attempts.items()
                    if key in run.settles or key in run.dispatches), Decimal(0))

    @synchronized
    def category_totals(self, character=None, stamp=None, category='autonomy'):
        stamp = stamp or self.clock()
        run = self._read_cost_totals()
        return self._category_from_totals(run, character, stamp, category)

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
            raise UserError(self._LEDGER_UNREADABLE) from exc

    def _category_from_totals(self, run, character, stamp, category):
        if category in run.bad_ids.values():
            raise UserError(self._LEDGER_UNREADABLE)
        date = stamp[:10]
        day = sum((v for (c, who, d), v in run.cat_day.items()
                   if c == category and d == date and (character is None or who == character)), Decimal(0))
        pending = sum((v for (c, who), v in run.cat_pending.items()
                       if c == category and (character is None or who == character)), Decimal(0))
        return day, pending

    def _activity_context(self):
        return getattr(self.local, 'activity', ('chat', None, None))

    def _activity_cap(self, category, stamp):
        return (self.glance_daily if category == 'glance' else self.autonomy_daily) + self.current_grant(stamp)

    def _enforce_category_budget(self, category, character, amount, *, stamp, ledger):
        if category not in ('autonomy', 'glance'):
            return ledger
        cap = self._activity_cap(category, stamp)
        used, pending = self._category_from_totals(ledger, character, stamp, category)
        if category == 'glance' and pending > 0 and self.settle_stale_glance():
            ledger = self._read_cost_totals()
            used, pending = self._category_from_totals(ledger, character, stamp, category)
        if used + pending + amount > cap:
            label = '瞄一眼' if category == 'glance' else '自主活动'
            raise BudgetExceeded(f'{label}已达到 ¥{format_cny(cap)}/日上限，聊天不受影响。')
        return ledger

    def _enforce_period_budget(self, ledger, stamp, amount):
        day, month, pending = self._period_totals(ledger, stamp)
        daily_cap, monthly_cap = self._effective_limits(stamp)
        for label, used, cap in (('日', day, daily_cap), ('月', month, monthly_cap)):
            if used + pending + amount > cap:
                raise BudgetExceeded(f'本次请求含预留将超过全程序{label}额度 ¥{cap}，未发送。输入 /cost 查看。')

    @synchronized
    def check_room(self, amount):
        stamp = self.clock()
        category, character, _ = self._activity_context()
        ledger = self._enforce_category_budget(category, character, amount, stamp=stamp, ledger=self._read_cost_totals())
        self._enforce_period_budget(ledger, stamp, amount)

    STALE_GLANCE_SECONDS = 600

    @synchronized
    def settle_stale_glance(self):
        """Settle abandoned glance requests without waiting for a restart."""
        try:
            stamp = datetime.fromisoformat(self.clock())
            run = self._read_cost_totals()
        except (ValueError, TypeError, UserError):
            return 0

        def stale(row):
            if row.get('category') != 'glance':
                return False
            try:
                return (stamp - datetime.fromisoformat(row['period'])).total_seconds() >= self.STALE_GLANCE_SECONDS
            except (KeyError, ValueError, TypeError):
                return False

        return self._recover(run, stale, lambda row: False, lambda row: 'glance-stale-recovered')

    @synchronized
    def totals(self, stamp=None):
        stamp = stamp or self.clock()
        return self._period_totals(self._read_cost_totals(), stamp)

    @staticmethod
    def _period_totals(run, stamp):
        return run.day.get(stamp[:10], Decimal(0)), run.month.get(stamp[:7], Decimal(0)), run.pending

    _LEDGER_UNREADABLE = ('花费账本无法核对，已停止；请保留 data 文件夹，关闭 VEIL 后运行 '
                          '.venv\\Scripts\\python.exe -m veil.system.data_repair diagnose --file data\\costs.jsonl 查看。')

    def input_tokens(self, cfg, messages, tools=None):
        return estimate_request_tokens(messages, tools=tools,
                                       calibration=conservative_token_ratio(self.input_token_ratio(cfg)),
                                       image_tokens=image_tokens_for_provider(cfg.provider))

    @synchronized
    def estimate_reserve_amount(self, cfg, *, estimated_input_tokens=None, messages=None, tools=None):
        """Estimate the worst-case cost for one request using actual input size when available."""
        p = cfg.provider
        if p.get('cny_per_call'):
            return p['cny_per_call']
        max_in = int(p['max_input_tokens'])
        if estimated_input_tokens is not None:
            est_in = min(max_in, max(0, int(estimated_input_tokens)))
        elif messages is not None:
            est_in = min(max_in, self.input_tokens(cfg, messages, tools))
        else:
            est_in = max_in
        return (est_in * p['input_cny_per_million']
                + cfg.max_output_tokens * p['output_cny_per_million']) / MILLION

    @synchronized
    def fit_output(self, cfg, ceiling, *, messages, tools, reserved=Decimal(0), wake_room=None,
                   context_window=None, output_budget_divisor=1, estimated_input_tokens=None):
        """Translate monetary room to tokens, sharing the room left after input when needed."""
        stamp = self.clock()
        ledger = self._read_cost_totals()
        room = min(self._headroom(ledger, stamp)) + reserved
        category, character, _ = self._activity_context()
        if category in ('autonomy', 'glance'):
            spent = sum(self._category_from_totals(ledger, character, stamp, category))
            room = min(room, self._activity_cap(category, stamp) - spent + reserved)
        if wake_room is not None:
            room = min(room, wake_room)
        input_tokens = (self.input_tokens(cfg, messages, tools) if estimated_input_tokens is None
                        else estimated_input_tokens)
        if input_tokens > cfg.provider['max_input_tokens']:
            return 0
        if context_window is not None:
            ceiling = max(0, min(ceiling, context_window - input_tokens))
        input_cost = self.estimate_reserve_amount(replace(cfg, max_output_tokens=0),
                                                  estimated_input_tokens=input_tokens)
        if room < input_cost:
            return 0
        price = cfg.provider['output_cny_per_million']
        if not price or cfg.provider.get('cny_per_call'):
            return ceiling
        return min(ceiling, int((room - input_cost) * MILLION / (price * output_budget_divisor)))

    def _lookup_reservation(self, request_id):
        ledger = self._read_cost_totals()
        if (reserve := ledger.reserves.get(request_id)) is None:
            raise UserError('预算预留无法核对，已停止；请保留 data 文件夹。')
        return reserve, request_id in ledger.settles

    @synchronized
    def matching_hold(self, request_id, cfg):
        if request_id:
            ledger = self._read_cost_totals()
            row = ledger.reserves.get(request_id)
            if row and request_id not in ledger.settles:
                key = token_calibration_key(getattr(cfg, 'provider_name', ''), cfg.provider)
                if row.get('model') == cfg.provider['model'] and row.get('provider_key') == key:
                    return Decimal(row['amount'])

    @synchronized
    def ensure_reserve(self, request_id, cfg, *, accounting=None, category=None, category_daily=None,
                       estimated_input_tokens=None, messages=None, tools=None):
        """Re-check a reservation against the finalized request payload before dispatch."""
        needed = self.estimate_reserve_amount(
            cfg, estimated_input_tokens=estimated_input_tokens, messages=messages, tools=tools)
        reserve, already_settled = self._lookup_reservation(request_id)
        if already_settled:
            return request_id
        current = Decimal(reserve['amount'])
        if needed <= current:
            return request_id
        self.release_not_sent(request_id)
        new_id, _ = self.reserve(
            cfg,
            accounting=accounting or reserve.get('accounting'),
            category=category or reserve.get('category'),
            category_daily=category_daily,
            estimated_input_tokens=estimated_input_tokens,
            messages=messages,
            tools=tools,
        )
        return new_id

    @synchronized
    def reserve(self, cfg, *, accounting=None, category=None, category_daily=None,
                estimated_input_tokens=None, messages=None, tools=None):
        p = cfg.provider
        amount = self.estimate_reserve_amount(
            cfg, estimated_input_tokens=estimated_input_tokens, messages=messages, tools=tools)
        return self._reserve_amount(cfg.id, p['model'], amount, accounting, category=category,
                                    category_daily=category_daily, provider_key=token_calibration_key(
                                        getattr(cfg, 'provider_name', ''), p))

    @synchronized
    def estimate(self, character, model, tokens, rate):
        rate = Decimal(str(rate))
        if type(tokens) is not int or tokens < 0 or not rate.is_finite() or rate < 0:
            raise UserError('向量费用配置无效。')
        return self.reserve_amount(character, model, tokens * rate / MILLION, 'embedding-estimate',
                                   estimated_tokens=tokens, dispatch_tracked=True)

    @synchronized
    def reserve_amount(self, character, model, amount, accounting, **metadata):
        amount = Decimal(str(amount))
        if not amount.is_finite() or amount < 0:
            raise UserError('费用预估无效，未发送。')
        return self._reserve_amount(character, model, amount, accounting, wake_field=True, **metadata)

    def _reserve_amount(self, character, model, amount, accounting, *,
                        category=None, category_daily=None, wake_field=False, **metadata):
        self._require_verified()
        stamp = self.clock()
        active, owner, wake = self._activity_context()
        module = category or active
        category = active if active in ('autonomy', 'glance') else module
        ledger = self._enforce_category_budget(category, owner, amount, stamp=stamp, ledger=self._read_cost_totals())
        if callable(category_daily):
            category_daily = category_daily()
        if category_daily is not None:
            cap = Decimal(str(category_daily))
            if sum(self._category_from_totals(ledger, character, stamp, module)) + amount > cap:
                raise BudgetExceeded(f'{module} 已达到 ¥{cap}/日上限，未发送。')
            if module != category:
                metadata['module_category'] = module  # Both category limits apply; only one overall charge.
        self._enforce_period_budget(ledger, stamp, amount)
        request_id = uuid.uuid4().hex
        wake_id = wake if category == 'autonomy' else None
        event = {'period': stamp, 'amount': str(amount), 'character': character, 'model': model, 'category': category}
        if accounting or wake_field:
            event['accounting'] = accounting
        if wake_id or wake_field:
            event['wake_id'] = wake_id
        self._append('reserve', request_id, **{**event, **metadata})
        return request_id, amount

    def _append(self, kind, request_id, **fields):
        self.store.append('costs.jsonl', {'type': kind, 'id': request_id, **fields})

    @synchronized
    def settle_estimate(self, reservation, accounting='embedding-estimate', *, settled_amount=None,
                        usage_tokens=None, tolerate_over_bound=False):
        request_id, reserved_amount = reservation
        reserve, already_settled = self._lookup_reservation(request_id)
        expected = Decimal(reserve['amount'])
        if reserved_amount is not None and expected != Decimal(reserved_amount):
            raise UserError('预算预留无法核对，已停止；请保留 data 文件夹。')
        if already_settled:
            return False
        reserved_amount = expected if reserved_amount is None else reserved_amount
        settled = Decimal(reserved_amount if settled_amount is None else settled_amount)
        if (not settled.is_finite() or settled < 0
                or (settled > Decimal(reserved_amount) and not tolerate_over_bound)):
            raise UserError('预算结算金额超过预留或无效，已停止；请保留 data 文件夹。')
        if usage_tokens is not None and (type(usage_tokens) is not int or usage_tokens < 0):
            raise UserError('Embedding 接口用量无效；本次保留预算预留。')
        settlement = {'amount': str(settled), 'reserved_amount': str(reserved_amount),
            'released_amount': str(max(Decimal(0), Decimal(reserved_amount) - settled)),
            'accounting': (f'{accounting}+usage-over-bound' if settled > Decimal(reserved_amount) else accounting)}
        if usage_tokens is not None:
            settlement['usage_tokens'] = usage_tokens
        self._append('settle', request_id, **settlement)
        return True

    @synchronized
    def settle_upper_bound(self, request_id, accounting='request-usage-unknown'):
        """Charge one dispatched request at its reserved upper bound when usage is unknown.

        Image-input fallbacks dispatch twice for one turn. The first dispatch already left the
        machine and the provider never reported usage for it, so it keeps its conservative
        charge and the retry must reserve again instead of reusing this budget identity.
        """
        return self.settle_estimate((request_id, None), accounting)

    @synchronized
    def settle_rejected_payload(self, request_id):
        """The provider received the request but rejected its body before generating a reply."""
        return self.settle_estimate((request_id, None), 'provider-rejected-payload', settled_amount=0)

    @synchronized
    def mark_dispatched(self, request_id):
        """Record that the provider request for this reservation is about to be sent.

        If the process stops afterwards, recovery cannot know what the provider charged and keeps
        the reserved upper bound as spend. Without this marker the request never left the machine,
        so recovery releases the reservation."""
        try:
            grant = getattr(self.local, 'grant', None)
            event = {}
            if grant and grant[3]:
                event['grant_claim'] = grant[3]
            self._append('dispatch', request_id, **event)
            if grant:
                grant[2].add(request_id)
        except BaseException:
            self.release_not_sent(request_id)
            raise

    @synchronized
    def release_not_sent(self, request_id, accounting='request-not-sent'):
        """Settle a reservation at zero because its request never left this machine."""
        if not self.settle_estimate((request_id, None), accounting, settled_amount=0):
            return False
        if grant := getattr(self.local, 'grant', None):
            grant[2].discard(request_id)
        return True

    @synchronized
    def sent_model_grant_claims(self):
        self._require_verified()
        run = self._read_cost_totals()
        return {claim for key, claims in run.dispatches.items() for claim in claims
                if claim and run.settles.get(key, {}).get('accounting') not in NOT_SENT_ACCOUNTINGS}

    @synchronized
    def settle_interrupted(self, request_id):
        if request_id in self._read_cost_totals().dispatches:
            return self.settle_upper_bound(request_id)
        return self.release_not_sent(request_id)

    def _recover(self, run, matches, legacy_charge, accounting):
        if ledger_recovery.is_unverified(self.store.root):
            return 0
        count = 0
        for key, row in run.reserves.items():
            if key in run.settles or not matches(row):
                continue
            if key in run.dispatches or legacy_charge(row):
                count += self.settle_upper_bound(key, accounting(row))
            else:
                count += self.release_not_sent(key, 'interrupted-not-sent')
        return count

    @synchronized
    def recover_interrupted(self):
        """Clear abandoned holds; only old untracked estimates can be charged without a dispatch."""
        if ledger_recovery.is_unverified(self.store.root):
            return 0
        return self._recover(
            self._read_cost_totals(), lambda row: True,
            lambda row: row.get('accounting') in ESTIMATE_ACCOUNTINGS and not row.get('dispatch_tracked'),
            lambda row: f"{row.get('accounting') or 'chat'}-recovered",
        )

    @synchronized
    def reconcile_unsettled(self, accountings, *, character=None, request_ids=None):
        """Recover only the specified work; never settle another role's active request."""
        ids = set(request_ids) if request_ids is not None else None

        def matches(row):
            return (row.get('accounting') in accountings
                    and (character is None or row.get('character') == character)
                    and (ids is None or row['id'] in ids))

        return self._recover(self._read_cost_totals(), matches, lambda row: not row.get('dispatch_tracked'),
                             lambda row: f"{row['accounting']}-recovered")

    @synchronized
    def input_token_ratio(self, cfg):
        rows = self.store.read_incremental('costs.jsonl')
        reservations = {row.get('id'): row for row in rows if row.get('type') == 'reserve'}
        provider_key = token_calibration_key(getattr(cfg, 'provider_name', ''), cfg.provider)
        highest_ratio = None
        for row in reversed(rows):
            if (row.get('type') != 'settle' or type(row.get('input_bytes')) is not int
                    or row['input_bytes'] < MIN_TOKEN_CALIBRATION_BYTES):
                continue
            reservation = reservations.get(row.get('id'), {})
            if (reservation.get('character') != cfg.id or reservation.get('model') != cfg.provider['model']
                    or reservation.get('provider_key') != provider_key
                    or type(row.get('prompt_tokens')) is not int or row['prompt_tokens'] <= 0):
                continue
            if row.get('usage_status') not in (None, 'reported'):
                continue
            ratio = row['prompt_tokens'] / row['input_bytes']
            highest_ratio = ratio if highest_ratio is None else max(highest_ratio, ratio)
        return highest_ratio

    def fit_background(self, cfg, messages, category, category_daily=None, *, input_tokens=None):
        _, window = native_token_limits(cfg.provider)
        room = None
        if category_daily is not None:
            cap = category_daily() if callable(category_daily) else category_daily
            if cap is not None:
                room = Decimal(str(cap)) - sum(self.category_totals(cfg.id, category=category))
        tokens = self.fit_output(cfg, cfg.max_output_tokens, messages=messages, tools=None,
                                 context_window=window, wake_room=room, estimated_input_tokens=input_tokens)
        if tokens < 1:
            raise BudgetExceeded('后台请求超过模型窗口或可用预算，未发送。')
        return replace(cfg, max_output_tokens=tokens)

    def request_model(self, cfg, model, messages, *, category, accounting, category_daily=None,
                      role='peter', **options):
        input_tokens = self.input_tokens(cfg, messages)
        cfg = self.fit_background(cfg, messages, category, category_daily, input_tokens=input_tokens)
        request_id, _ = self.reserve(cfg, estimated_input_tokens=input_tokens, category=category,
                                     accounting=accounting, category_daily=category_daily)
        return self.dispatch_reserved_model(request_id, cfg, model, messages,
                                            accounting=accounting, role=role, **options)[0]

    def dispatch_reserved_model(self, request_id, cfg, model, messages, *, accounting,
                                role='peter', category=None, input_bytes=None, accept_unknown_usage=True, **options):
        self.mark_dispatched(request_id)
        response, settled, _ = complete_reserved_request(
            self, model, messages, cfg, role, request_id, accounting=accounting,
            category=category, input_bytes=input_bytes, accept_unknown_usage=accept_unknown_usage,
            unknown_accounting=f'{accounting}-usage-unknown', max_tokens=cfg.max_output_tokens, **options)
        return response, settled

    def settle_response(self, request_id, cfg, response, *, input_bytes=None, accounting=None, category=None,
                        previous_usage=(None, None), accept_unknown_usage=False):
        try:
            _, prompt, completion, cached, *_ = response
        except (TypeError, ValueError):
            self.settle_upper_bound(request_id)
            raise
        previous_tokens, previous_bytes = previous_usage
        status = (usage_status_for(prompt, input_bytes, previous_tokens=previous_tokens,
                                   previous_bytes=previous_bytes) if input_bytes else None)
        try:
            return self.settle(request_id, cfg, prompt, completion, cached, input_bytes=input_bytes,
                               accounting=accounting, category=category, tolerate_over_bound=True, usage_status=status)
        except UsageUnavailable:
            result = self.settle_upper_bound(request_id, accounting=f"{accounting or 'request'}-usage-unknown")
            if not accept_unknown_usage:
                raise
            return result

    @staticmethod
    def usage_amount(provider, prompt, completion, cached):
        return provider.get('cny_per_call') or (
            (prompt - cached) * provider['input_cny_per_million']
            + cached * provider['cached_input_cny_per_million']
            + completion * provider['output_cny_per_million']) / MILLION

    @synchronized
    def settle(self, request_id, cfg, prompt, completion, cached, *, input_bytes=None,
               accounting=None, category=None, tolerate_over_bound=False, usage_status=None):
        details = {}
        cache_status = 'reported' if cached is not None else 'unreported'
        cache_usage_field = None
        if isinstance(cached, CacheUsage):
            cache_status = cached.status
            cache_usage_field = cached.field
            details = {k: v for k, v in (('reasoning_tokens', cached.reasoning_tokens),
                                           ('cache_creation_input_tokens', cached.creation_tokens)) if v is not None}
            cached = cached.tokens
        cache_reported = cache_status == 'reported' and cached is not None
        if (any(type(n) is not int or n < 0 for n in (prompt, completion))
                or (cache_reported and (type(cached) is not int or cached < 0 or cached > prompt))):
            raise UsageUnavailable('接口未返回有效用量；本次按预留上限结算。')
        cached = cached if cache_reported else 0
        if input_bytes is not None and (type(input_bytes) is not int or input_bytes <= 0):
            raise UserError('输入长度记录无效；本次保留预留费用。')
        p = cfg.provider
        # A provider can report more than the configured bounds (for example reasoning tokens
        # counted as output). The request already happened and was charged, so record what it
        # reported instead of stopping the whole service, and keep the numbers for diagnosis.
        over_bound = prompt > p['max_input_tokens'] or completion > cfg.max_output_tokens
        if over_bound and not tolerate_over_bound:
            raise UserError('接口用量超过配置边界；已停止并保留预留费用，请核对供应商。')
        amount = self.usage_amount(p, prompt, completion, cached)
        _, already_settled = self._lookup_reservation(request_id)
        if already_settled:
            return False
        settlement = {'amount': str(amount), 'prompt_tokens': prompt,
                          'completion_tokens': completion, 'cached_tokens': cached,
                      'cache_reported': cache_reported, 'cache_status': cache_status, **details}
        if cache_usage_field:
            settlement['cache_usage_field'] = cache_usage_field
        if category:
            settlement['category'] = category
        if accounting:
            settlement['accounting'] = accounting
        if over_bound:
            settlement['accounting'] = f"{accounting + '+' if accounting else ''}usage-over-bound"
            settlement['bounds'] = {'max_input_tokens': p['max_input_tokens'],
                                    'max_output_tokens': cfg.max_output_tokens}
        if input_bytes is not None:
            settlement['input_bytes'] = input_bytes
        if usage_status:
            settlement['usage_status'] = usage_status
        self._append('settle', request_id, **settlement)
        return True

    def _cache_display(self, run, stamp):
        rows = [row for row in self._breakdown(run, stamp, days=1) if row['date'] == stamp[:10]]
        prompt = sum(row['cache_reported_input_tokens'] for row in rows)
        cached = sum(row['cached_tokens'] for row in rows)
        unknown = sum(row['cache_unknown_calls'] for row in rows)
        if not prompt and not unknown:
            return '今天 VEIL 直连模型缓存命中率暂无可核对用量。'
        if not prompt:
            return f'今天 VEIL 直连模型缓存命中率暂无：{unknown} 次请求未报告缓存用量、无效或无法核实。'
        result = (f'今天 VEIL 直连模型缓存命中 {cached * 100 / prompt:.0f}%'
                  f'（命中 {cached} / 已报告输入 {prompt} tokens；覆盖聊天、自主、瞄一眼和委派）')
        if unknown:
            result += f'；另有 {unknown} 次请求未报告缓存用量、无效或无法核实'
        return result + '。不含无缓存计量的向量与语音请求。'

    @synchronized
    def cost_lines(self, character=None, *, stamp=None):
        stamp, run = stamp or self.clock(), self._read_cost_totals()
        return (self._display(run, stamp, character), self._cache_display(run, stamp),
                self._model_display(run, stamp))

    @synchronized
    def report_summary(self, character):
        stamp = self.clock()
        run = self._read_cost_totals()
        day, month, pending = self._period_totals(run, stamp)
        daily, monthly = self._base_limits()
        grant = self.current_grant(stamp)
        caps = {'autonomy': self.autonomy_daily, 'glance': self.glance_daily}
        categories = []
        for key in ('autonomy', 'glance', 'delegate', 'experience_memory', 'recall_judge',
                    'calendar_agreements', 'cognitive_consolidation'):
            used, reserved = self._category_from_totals(run, None, stamp, key)
            categories.append({'id': key, 'spent_cny': format_cny(used), 'pending_cny': format_cny(reserved),
                               'limit_cny': format_cny(caps[key]) if key in caps else None})

        def period(spent, base):
            cap = base + grant
            return {'spent_cny': format_cny(spent), 'limit_cny': format_cny(cap),
                    'base_limit_cny': format_cny(base), 'remaining_cny': format_cny(cap - spent - pending)}

        return stamp, self._category_from_totals(run, character, stamp, 'autonomy'), {
            'daily': period(day, daily), 'monthly': period(month, monthly),
            'pending_cny': format_cny(pending), 'ledger_unverified': ledger_recovery.is_unverified(self.store.root),
            'categories': categories, 'model_summary': self._model_display(run, stamp),
            'breakdown': self._breakdown(run, stamp),
        }

    def _display(self, run, stamp, character):
        daily_cap, monthly_cap = self._effective_limits(stamp)
        day, month, pending = self._period_totals(run, stamp)
        chat, _ = self._category_from_totals(run, None, stamp, 'chat')
        activity = {key: self._category_from_totals(run, character, stamp, key)[0]
                    for key in ('autonomy', 'glance', 'delegate', 'short_term_notes')}
        extras = (
            ('历史短期便签费用', activity['short_term_notes']),
            *((label, self._category_from_totals(run, None, stamp, key)[0]) for key, label in (
                ('experience_memory', '经历整理'), ('recall_judge', '想起判官'),
                ('calendar_agreements', '日历约定判断'), ('cognitive_consolidation', '认知巩固'),
            )),
        )
        warning = ('【费用账本有待核实的记录，已暂停所有付费请求；见 python -m veil.system.data_repair ledger-status】'
                   if ledger_recovery.is_unverified(self.store.root) else '')
        return (warning + f'今天 ¥{day:.6f} / {daily_cap}；本月 ¥{month:.6f} / {monthly_cap}；'
                f'待核对预留 ¥{pending:.6f}；其中聊天 ¥{chat:.6f}，自主 ¥{activity["autonomy"]:.6f} / '
                f'{self.autonomy_daily}/日（自主是上限，不是消费目标），瞄一眼 ¥{activity["glance"]:.6f} / '
                f'{self.glance_daily}/日，委派任务 ¥{activity["delegate"]:.6f}'
                + ''.join(f'，{label} ¥{amount:.6f}' for label, amount in extras if amount))

    @synchronized
    def context_line(self, stamp=None, character=None):
        """The per-turn spending state in one compact line: today's total, the daily cap and the autonomy cap."""
        stamp = stamp or self.clock()
        run = self._read_cost_totals()
        day, _month, pending = self._period_totals(run, stamp)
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
        for key, row in run.reserves.items():
            if row['period'][:10] != stamp[:10]:
                continue
            settled = run.settles.get(key)
            if with_pending:
                model = str(row.get('model') or '')
                if not model:
                    continue
            else:
                if settled is None or row.get('accounting') == 'bubble-translation':
                    continue
                if (settled.get('accounting') or row.get('accounting')) in NOT_SENT_ACCOUNTINGS:
                    continue
                model = row.get('model', '?')
            amount, count = totals.get(model, (Decimal(0), 0))
            totals[model] = amount + Decimal((settled or row)['amount']), count + 1
        return totals

    @synchronized
    def spend_by_model(self):
        """Amounts already assigned to today's routes, including pending holds."""
        try:
            stamp = self.clock()
            totals = self._today_model_costs(self._read_cost_totals(), stamp, with_pending=True)
        except (OSError, UserError, ValueError, TypeError):
            return {}
        return {model: amount for model, (amount, _) in totals.items()}

    def _model_display(self, run, stamp):
        totals = self._today_model_costs(run, stamp)
        if not totals:
            return ''
        return '今天按模型：' + '；'.join(f'{model} ¥{amount:.4f}（{count} 次）'
                                        for model, (amount, count) in sorted(totals.items()))

    def _breakdown(self, run, stamp, days=30):
        """Module x Model x Token breakdown, without modifying the ledger."""
        try:
            today_date = datetime.fromisoformat(stamp).date()
        except ValueError:
            today_date = None
        cutoff_date = (today_date - timedelta(days=max(1, int(days)) - 1)).isoformat() if today_date else ''
        try:
            buckets = {}
            for key, event in run.reserves.items():
                if event.get('accounting') == 'bubble-translation':
                    continue
                date = str(event.get('period') or '')[:10]
                settled = run.settles.get(key)
                if cutoff_date and date and date < cutoff_date and settled is not None:
                    continue
                category = str(event.get('category') or 'chat')
                model = str(event.get('model') or '未知')
                route = str(event.get('provider_key') or '')
                if not re.fullmatch(r'[a-f0-9]{64}', route):
                    route = ''
                bucket_key = (date or stamp[:10], category, model, route)
                bucket = buckets.get(bucket_key)
                if bucket is None:
                    bucket = {
                        'date': bucket_key[0],
                        'category': category,
                        'model': model,
                        'cache_route': route[:12],
                        'calls': 0,
                        'pending_calls': 0,
                        'spent_cny': Decimal(0),
                        'pending_cny': Decimal(0),
                        'prompt_tokens': 0,
                        'completion_tokens': 0,
                        'cached_tokens': 0,
                        'cache_reported_input_tokens': 0,
                        'cache_reported_calls': 0,
                        'cache_unknown_calls': 0,
                        'estimated_calls': 0,
                        'estimated_tokens': 0,
                    }
                    buckets[bucket_key] = bucket
                if settled is None:
                    bucket['pending_calls'] += 1
                    bucket['pending_cny'] += Decimal(event['amount'])
                    continue
                bucket['spent_cny'] += Decimal(settled['amount'])
                accounting = settled.get('accounting') or event.get('accounting') or ''
                if accounting in NOT_SENT_ACCOUNTINGS:
                    continue
                bucket['calls'] += 1
                if 'prompt_tokens' in settled and type(settled.get('prompt_tokens')) is int:
                    prompt = settled['prompt_tokens']
                    completion = int(settled.get('completion_tokens') or 0)
                    bucket['prompt_tokens'] += prompt
                    bucket['completion_tokens'] += completion
                    if prompt > 0:
                        if (cached := _ledger_cache_tokens(settled)) is None:
                            bucket['cache_unknown_calls'] += 1
                        else:
                            bucket['cache_reported_calls'] += 1
                            bucket['cache_reported_input_tokens'] += prompt
                            bucket['cached_tokens'] += cached
                else:
                    bucket['estimated_calls'] += 1
                    est_tok = settled.get('usage_tokens')
                    if type(est_tok) is not int:
                        est_tok = event.get('estimated_tokens')
                    if type(est_tok) is int and est_tok > 0:
                        bucket['estimated_tokens'] += est_tok
        except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
            raise UserError(self._LEDGER_UNREADABLE) from exc

        rows = []
        for bucket in sorted(buckets.values(), key=lambda b: (b['date'], b['spent_cny'], b['category'], b['model']),
                             reverse=True):
            rows.append({
                **bucket,
                'spent_cny': format_cny(bucket['spent_cny']),
                'pending_cny': format_cny(bucket['pending_cny']),
            })
        return rows
