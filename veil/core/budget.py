"""Authorize, account for and report runtime spending."""
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import threading
import uuid

from veil.chat.request_context import (
    CacheUsage, MIN_TOKEN_CALIBRATION_BYTES, conservative_token_ratio,
    estimate_request_tokens, image_tokens_for_provider,
)
from veil.core.agent_types import identity_text, BudgetExceeded, UserError, format_cny, now
from veil.paths import atomic_write_bytes
from veil.system import ledger_recovery
from veil.system.ledger_recovery import synchronized


MILLION = Decimal(1_000_000)


def token_calibration_key(provider_name, provider):
    identity = f"{provider_name}\0{provider.get('base_url', '')}"
    return hashlib.sha256(identity.encode('utf-8')).hexdigest()


class ActivityState:
    """Own the persisted activity switch and activity limits; this does not run tasks."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()

    def enabled(self):
        with self.lock:
            try:
                value = json.loads(self.path.read_text(encoding='utf-8'))
                return value.get('enabled') is True
            except FileNotFoundError:
                return False
            except (ValueError, UnicodeError, AttributeError):
                return False

    def snapshot(self):
        with self.lock:
            try:
                value = json.loads(self.path.read_text(encoding='utf-8'))
                return {**value, 'enabled': value.get('enabled') is True,
                        'enabled_at': value.get('enabled_at')}
            except FileNotFoundError:
                return {'enabled': False, 'enabled_at': None}
            except (ValueError, UnicodeError, AttributeError, TypeError):
                return {'enabled': False, 'enabled_at': None}

    def set(self, enabled):
        with self.lock:
            previous = self.snapshot()
            enabled = bool(enabled)
            stamp = now() if enabled and not previous['enabled'] else previous['enabled_at']
            limits = {}
            for key in ('autonomy', 'glance'):
                amount = self.budget_limit(key, None)
                if amount is not None:
                    limits[key] = str(amount)
            self._save({**previous, 'enabled': enabled, 'enabled_at': stamp, **limits})
            return enabled

    def budget_limit(self, category, fallback):
        if category not in ('autonomy', 'glance', 'daily_max_runs'):
            raise ValueError('invalid budget category')
        with self.lock:
            try:
                raw = json.loads(self.path.read_text(encoding='utf-8')).get(category)
            except FileNotFoundError:
                return fallback
            except (ValueError, UnicodeError, AttributeError, OSError):
                return Decimal(0)
            if raw is None:
                return fallback
            try:
                value = Decimal(str(raw))
                if category == 'daily_max_runs':
                    return int(value) if value.is_finite() and value == value.to_integral_value() and 1 <= value <= 1000 else fallback
                return value if value.is_finite() and 0 <= value <= 1000 else Decimal(0)
            except (ArithmeticError, ValueError):
                return fallback if category == 'daily_max_runs' else Decimal(0)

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
            settings.pop('run_budget_cny', None)  # Legacy fixed thresholds no longer govern wakes.
            for key, stored in (('daily_budget_cny', 'autonomy'), ('daily_max_runs', 'daily_max_runs')):
                value = self.budget_limit(stored, settings.get(key))
                if value is not None:
                    settings[key] = value
            return settings

    def wake_limit(self, cfg, day):
        approvals = getattr(self, 'wake_approvals', None)
        try:
            extra = approvals.extra_wakes(day) if approvals is not None else 0
        except UserError:
            extra = 0
        return self.autonomy_settings(cfg)['daily_max_runs'] + extra

    def wake_budget(self, cfg, budget):
        settings = self.autonomy_settings(cfg)
        day = budget.clock()[:10]
        used = sum(1 for row in budget.store.read(f'{cfg.id}/autonomy.jsonl')
                   if str(row.get('started_at', '')).startswith(day))
        remaining_runs = max(self.wake_limit(cfg, day) - used, 0)
        spent, pending = budget.category_totals(cfg.id)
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

MAX_RUN_BUDGET_REQUEST = Decimal('50')  # sanity bound on a single ask; the real limit is Lan's yes on the card


class Budget:
    def __init__(self, store, daily=Decimal('10'), monthly=Decimal('300'), clock=now,
                 autonomy_daily=Decimal('2'), glance_daily=Decimal('1'), cfg=None):
        self.cfg = cfg
        self.mutex = threading.RLock()
        self.store, self.clock = store, clock
        self.model_settings = None
        self.acceptance_limits = None
        self.daily = daily
        self.monthly = monthly
        self.autonomy_daily = Decimal(str(autonomy_daily))
        self.glance_daily = Decimal(str(glance_daily))
        self.local = threading.local()
        self._raise = ('', Decimal(0))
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

    def _effective_limits(self):
        daily, monthly = self._base_limits()
        raised = self._raised()
        return daily + raised + getattr(self.local, 'grant', Decimal(0)), monthly + raised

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

    # Lan-approved raise (ticket 340 step 3): Peter asks, lan approves on the card, and the day's limit goes up by
    # the shortfall for today only. It is memory-only, so a restart falls back to the configured limits.
    def raise_today(self, amount):
        amount = Decimal(str(amount))
        day = self.clock()[:10]
        previous = self._raise[1] if self._raise[0] == day else Decimal(0)
        self._raise = (day, previous + amount)

    def _raised(self):
        if not self._raise[1]:
            return Decimal(0)  # nothing approved: leave the clock alone
        return self._raise[1] if self._raise[0] == self.clock()[:10] else Decimal(0)

    @contextmanager
    def granted(self, amount):
        """One Lan-approved activity allowance: active only inside this run, never persisted."""
        previous = getattr(self.local, 'grant', Decimal(0))
        self.local.grant = previous + Decimal(str(amount))
        try:
            yield
        finally:
            self.local.grant = previous

    def daily_limit(self):
        return self.daily + self._raised() + getattr(self.local, 'grant', Decimal(0))

    def monthly_limit(self):
        return self.monthly + self._raised()

    def headroom(self):
        """(day room, month room) left under the current limits, pending reservations included."""
        day, month, pending = self.totals()
        daily_cap, monthly_cap = self._effective_limits()
        return daily_cap - day - pending, monthly_cap - month - pending

    def _require_verified(self):
        """After a restore or repair left cost records unverified, no new paid request starts."""
        if ledger_recovery.is_unverified(self.store.root):
            raise BudgetExceeded('费用账本有待核实的记录，已暂停所有付费请求，未发送。请先关闭 VEIL，对照供应商账单后运行 '
                                 '.venv\\Scripts\\python.exe -m veil.system.data_repair ledger-status / ledger-verify。')

    @contextmanager
    def autonomous(self, character, daily=None):
        previous = (getattr(self.local, 'autonomy', None), getattr(self.local, 'category', None))
        if daily is not None:
            self.autonomy_daily = Decimal(str(daily))
        self.local.autonomy = character
        self.local.category = 'autonomy'
        try:
            yield
        finally:
            self.local.autonomy, self.local.category = previous

    @contextmanager
    def glancing(self, character, daily=None):
        previous = (getattr(self.local, 'autonomy', None), getattr(self.local, 'category', None))
        if daily is not None:
            self.glance_daily = Decimal(str(daily))
        self.local.autonomy = character
        self.local.category = 'glance'
        try:
            yield
        finally:
            self.local.autonomy, self.local.category = previous

    @synchronized
    def category_totals(self, character=None, stamp=None, category='autonomy'):
        stamp = stamp or self.clock()
        try:
            state, extra = self.store.incremental_state('costs.jsonl')
            self._running.update(state, extra)
            run = self._running
            if category in run.bad_ids.values():
                raise ValueError('invalid autonomy character')
            date = stamp[:10]
            day = sum((v for (c, who, d), v in run.cat_day.items()
                       if c == category and d == date and (character is None or who == character)), Decimal(0))
            pending = sum((v for (c, who), v in run.cat_pending.items()
                           if c == category and (character is None or who == character)), Decimal(0))
            return day, pending
        except ledger_recovery.UnaggregatedLedger:
            return self._category_totals_full(character, stamp, category)
        except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
            raise UserError(self._LEDGER_UNREADABLE) from exc

    def _category_totals_full(self, character, stamp, category):
        reservations, settlements = {}, {}
        try:
            for event in self.store.read_incremental('costs.jsonl'):
                if event['type'] == 'reserve':
                    reservations[event['id']] = event
                elif event['type'] == 'settle':
                    settlements[event['id']] = event
            day = pending = Decimal(0)
            for key, event in reservations.items():
                if category not in (event.get('category'), event.get('module_category')):
                    continue
                active_character = event.get('character')
                if not isinstance(active_character, str) or not active_character:
                    raise ValueError('invalid autonomy character')
                if character is not None and active_character != character:
                    continue
                settled = settlements.get(key)
                amount = Decimal((settled or event)['amount'])
                if not amount.is_finite() or amount < 0:
                    raise ValueError('invalid amount')
                if settled is None:
                    pending += amount
                elif event['period'][:10] == stamp[:10]:
                    day += amount
            return day, pending
        except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
            raise UserError(self._LEDGER_UNREADABLE) from exc

    def _reserve_category(self, amount):
        character = getattr(self.local, 'autonomy', None)
        return (getattr(self.local, 'category', None) or ('autonomy' if character else 'chat'), character)

    def _enforce_category_budget(self, category, character, amount):
        if category not in ('autonomy', 'glance'):
            return
        cap = (self.glance_daily if category == 'glance' else self.autonomy_daily) + getattr(
            self.local, 'grant', Decimal(0))
        used, pending = self.category_totals(character, category=category)
        if category == 'glance' and pending > 0 and self.settle_stale_glance():
            used, pending = self.category_totals(character, category=category)
        if used + pending + amount > cap:
            label = '瞄一眼' if category == 'glance' else '自主活动'
            raise BudgetExceeded(f'{label}已达到 ¥{format_cny(cap)}/日上限，聊天不受影响。')

    STALE_GLANCE_SECONDS = 600

    @synchronized
    def settle_stale_glance(self):
        """Ticket 211: a glance request that was dispatched but never settled (process or provider
        stopped mid-request) must not occupy the daily glance budget until the next restart. After
        10 minutes it is settled like a restart would: dispatched ones at the reserved upper bound
        (counted once as spend), never-sent ones at zero. Returns how many were settled."""
        try:
            now = datetime.fromisoformat(self.clock())
            rows = self.store.read_incremental('costs.jsonl')
        except (ValueError, TypeError, UserError):
            return 0
        settled = {row.get('id') for row in rows if row.get('type') == 'settle'}
        dispatched = {row.get('id') for row in rows if row.get('type') == 'dispatch'}
        count = 0
        for row in rows:
            if row.get('type') != 'reserve' or row.get('category') != 'glance' or row.get('id') in settled:
                continue
            try:
                age = (now - datetime.fromisoformat(row['period'])).total_seconds()
            except (KeyError, ValueError, TypeError):
                continue
            if age < self.STALE_GLANCE_SECONDS:
                continue
            reservation = (row['id'], Decimal(row['amount']))
            if row['id'] in dispatched:
                self.settle_estimate(reservation, accounting='glance-stale-recovered')
            else:
                self.settle_estimate(reservation, accounting='interrupted-not-sent', settled_amount=0)
            count += 1
        return count

    @synchronized
    def totals(self, stamp=None):
        stamp = stamp or self.clock()
        try:
            state, extra = self.store.incremental_state('costs.jsonl')
            self._running.update(state, extra)
            run = self._running
            return (run.day.get(stamp[:10], Decimal(0)), run.month.get(stamp[:7], Decimal(0)), run.pending)
        except ledger_recovery.UnaggregatedLedger:
            return self._totals_full(stamp)
        except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
            raise UserError(self._LEDGER_UNREADABLE) from exc

    _LEDGER_UNREADABLE = ('花费账本无法核对，已停止；请保留 data 文件夹，关闭 VEIL 后运行 '
                          '.venv\\Scripts\\python.exe -m veil.system.data_repair diagnose --file data\\costs.jsonl 查看。')

    def _totals_full(self, stamp):
        reservations, settlements = {}, {}
        try:
            for event in self.store.read_incremental('costs.jsonl'):
                if event['type'] == 'reserve':
                    reservations[event['id']] = event
                elif event['type'] == 'settle':
                    settlements[event['id']] = event
                elif event['type'] != 'dispatch':
                    raise ValueError('unknown cost event')
            day = month = pending = Decimal(0)
            for key, event in reservations.items():
                settled = settlements.get(key)
                amount = Decimal((settled or event)['amount'])
                if not amount.is_finite() or amount < 0:
                    raise ValueError('invalid amount')
                if settled is None:
                    # Uncertain requests remain reserved, including after midnight.
                    pending += amount
                else:
                    if event['period'][:10] == stamp[:10]:
                        day += amount
                    if event['period'][:7] == stamp[:7]:
                        month += amount
            return day, month, pending
        except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
            raise UserError(self._LEDGER_UNREADABLE) from exc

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
            calibration = conservative_token_ratio(self.input_token_ratio(cfg))
            image_tokens = image_tokens_for_provider(p)
            est_in = min(max_in, max(0, estimate_request_tokens(
                messages, tools=tools, calibration=calibration, image_tokens=image_tokens)))
        else:
            est_in = max_in
        return (est_in * p['input_cny_per_million']
                + cfg.max_output_tokens * p['output_cny_per_million']) / MILLION

    @synchronized
    def ensure_reserve(self, request_id, cfg, *, accounting=None, category=None, category_daily=None,
                       estimated_input_tokens=None, messages=None, tools=None):
        """Re-check a reservation against the finalized request payload before dispatch."""
        needed = self.estimate_reserve_amount(
            cfg, estimated_input_tokens=estimated_input_tokens, messages=messages, tools=tools)
        rows = self.store.read_incremental('costs.jsonl')
        reserve = next((row for row in rows if row.get('type') == 'reserve' and row.get('id') == request_id), None)
        if reserve is None:
            raise UserError('预算预留无法核对，已停止；请保留 data 文件夹。')
        if any(row.get('type') == 'settle' and row.get('id') == request_id for row in rows):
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
        self._require_verified()
        day, month, pending = self.totals()
        active_category, character = self._reserve_category(amount)
        module = category or active_category
        category = active_category if active_category in ('autonomy', 'glance') else module
        self._enforce_category_budget(category, character, amount)
        if callable(category_daily):
            category_daily = category_daily()
        if category_daily is not None:
            cap = Decimal(str(category_daily))
            used, category_pending = self.category_totals(cfg.id, category=module)
            if used + category_pending + amount > cap:
                raise BudgetExceeded(f'{module} 已达到 ¥{cap}/日上限，未发送。')
        daily_cap, monthly_cap = self._effective_limits()
        if day + pending + amount > daily_cap:
            raise BudgetExceeded(f'本次请求含预留将超过全程序日额度 ¥{daily_cap}，未发送。输入 /cost 查看。')
        if month + pending + amount > monthly_cap:
            raise BudgetExceeded(f'本次请求含预留将超过全程序月额度 ¥{monthly_cap}，未发送。输入 /cost 查看。')
        request_id = uuid.uuid4().hex
        event = {'type': 'reserve', 'id': request_id,
                          'period': self.clock(), 'amount': str(amount),
                          'character': cfg.id, 'model': p['model'],
                          'provider_key': token_calibration_key(getattr(cfg, 'provider_name', ''), p),
                          'category': category}
        if category_daily is not None and module != category:
            event['module_category'] = module  # Same request counts against both limits, once in the total.
        if accounting:
            event['accounting'] = accounting
        self.store.append('costs.jsonl', event)
        return request_id, amount

    @synchronized
    def estimate(self, character, model, tokens, rate):
        rate = Decimal(str(rate))
        if type(tokens) is not int or tokens < 0 or not rate.is_finite() or rate < 0:
            raise UserError('向量费用配置无效。')
        amount = tokens * rate / MILLION
        self._require_verified()
        day, month, pending = self.totals()
        category, active_character = self._reserve_category(amount)
        self._enforce_category_budget(category, active_character, amount)
        daily_cap, monthly_cap = self._effective_limits()
        if day + pending + amount > daily_cap or month + pending + amount > monthly_cap:
            raise UserError('向量请求超过共享预算，未发送。')
        request_id = uuid.uuid4().hex
        self.store.append('costs.jsonl', {'type': 'reserve', 'id': request_id,
            'period': self.clock(), 'amount': str(amount), 'character': character,
            'model': model, 'accounting': 'embedding-estimate', 'estimated_tokens': tokens,
            'category': category})
        return request_id, amount

    @synchronized
    def reserve_amount(self, character, model, amount, accounting, **metadata):
        amount = Decimal(str(amount))
        if not amount.is_finite() or amount < 0:
            raise UserError('费用预估无效，未发送。')
        self._require_verified()
        day, month, pending = self.totals()
        category, active_character = self._reserve_category(amount)
        self._enforce_category_budget(category, active_character, amount)
        daily_cap, monthly_cap = self._effective_limits()
        if day + pending + amount > daily_cap:
            raise BudgetExceeded(f'本次请求含预留将超过全程序日额度 ¥{daily_cap}，未发送。输入 /cost 查看。')
        if month + pending + amount > monthly_cap:
            raise BudgetExceeded(f'本次请求含预留将超过全程序月额度 ¥{monthly_cap}，未发送。输入 /cost 查看。')
        request_id = uuid.uuid4().hex
        self.store.append('costs.jsonl', {'type': 'reserve', 'id': request_id,
            'period': self.clock(), 'amount': str(amount), 'character': character,
            'model': model, 'accounting': accounting, 'category': category, **metadata})
        return request_id, amount

    @synchronized
    def estimate_model(self, character, model, tokens_in, tokens_out, in_rate, out_rate, *, fixed=None):
        # Ombre's own model calls happen inside the child process, so they are estimated here.
        in_rate, out_rate = Decimal(str(in_rate)), Decimal(str(out_rate))
        if (type(tokens_in) is not int or type(tokens_out) is not int or tokens_in < 0 or tokens_out < 0
                or not in_rate.is_finite() or not out_rate.is_finite() or in_rate < 0 or out_rate < 0):
            raise UserError('记忆模型费用配置无效。')
        amount = Decimal(str(fixed)) if fixed is not None else (tokens_in * in_rate + tokens_out * out_rate) / MILLION
        self._require_verified()
        day, month, pending = self.totals()
        category, active_character = self._reserve_category(amount)
        self._enforce_category_budget(category, active_character, amount)
        daily_cap, monthly_cap = self._effective_limits()
        if day + pending + amount > daily_cap or month + pending + amount > monthly_cap:
            raise UserError('记忆模型请求超过共享预算，未发送。')
        request_id = uuid.uuid4().hex
        self.store.append('costs.jsonl', {'type': 'reserve', 'id': request_id,
            'period': self.clock(), 'amount': str(amount), 'character': character,
            'model': model, 'accounting': 'ombre-model-estimate',
            'estimated_tokens': tokens_in + tokens_out, 'category': category})
        return request_id, amount

    @synchronized
    def settle_estimate(self, reservation, accounting='embedding-estimate', *, settled_amount=None,
                        usage_tokens=None):
        request_id, reserved_amount = reservation
        rows = self.store.read_incremental('costs.jsonl')
        reserve = next((row for row in rows if row.get('type') == 'reserve'
                        and row.get('id') == request_id), None)
        if reserve is None or Decimal(reserve['amount']) != Decimal(reserved_amount):
            raise UserError('预算预留无法核对，已停止；请保留 data 文件夹。')
        if any(row.get('type') == 'settle' and row.get('id') == request_id for row in rows):
            return False
        settled = Decimal(reserved_amount if settled_amount is None else settled_amount)
        # The reservation is the hard cap: a settlement above it would release a negative amount
        # and let a recorded usage report bypass the daily and monthly limits.
        if not settled.is_finite() or settled < 0 or settled > Decimal(reserved_amount):
            raise UserError('预算结算金额超过预留或无效，已停止；请保留 data 文件夹。')
        if usage_tokens is not None and (type(usage_tokens) is not int or usage_tokens < 0):
            raise UserError('Embedding 接口用量无效；本次保留预算预留。')
        settlement = {'type': 'settle', 'id': request_id,
            'amount': str(settled), 'reserved_amount': str(reserved_amount),
            'released_amount': str(Decimal(reserved_amount) - settled), 'accounting': accounting}
        if usage_tokens is not None:
            settlement['usage_tokens'] = usage_tokens
        self.store.append('costs.jsonl', settlement)
        return True

    @synchronized
    def settle_upper_bound(self, request_id, accounting='request-usage-unknown'):
        """Charge one dispatched request at its reserved upper bound when usage is unknown.

        Image-input fallbacks dispatch twice for one turn. The first dispatch already left the
        machine and the provider never reported usage for it, so it keeps its conservative
        charge and the retry must reserve again instead of reusing this budget identity.
        """
        rows = self.store.read_incremental('costs.jsonl')
        reserve = next((row for row in rows if row.get('type') == 'reserve'
                        and row.get('id') == request_id), None)
        if reserve is None:
            raise UserError('预算预留无法核对，已停止；请保留 data 文件夹。')
        return self.settle_estimate((request_id, Decimal(reserve['amount'])),
                                    accounting=accounting)

    @synchronized
    def release_estimate(self, reservation, accounting='preflight-cancelled'):
        """Release only when the external call was never entered."""
        request_id, amount = reservation
        rows = self.store.read_incremental('costs.jsonl')
        reserve = next((row for row in rows if row.get('type') == 'reserve'
                        and row.get('id') == request_id), None)
        if reserve is None or Decimal(reserve['amount']) != Decimal(amount):
            raise UserError('预算预留无法核对，已停止；请保留 data 文件夹。')
        if any(row.get('type') == 'settle' and row.get('id') == request_id for row in rows):
            return False
        self.store.append('costs.jsonl', {'type': 'settle', 'id': request_id,
            'amount': '0', 'accounting': accounting})
        return True

    @synchronized
    def mark_dispatched(self, request_id):
        """Record that the provider request for this reservation is about to be sent.

        If the process stops afterwards, recovery cannot know what the provider charged and keeps
        the reserved upper bound as spend. Without this marker the request never left the machine,
        so recovery releases the reservation."""
        self.store.append('costs.jsonl', {'type': 'dispatch', 'id': request_id})

    @synchronized
    def release_not_sent(self, request_id):
        """Settle a reservation at zero because its request never left this machine."""
        rows = self.store.read_incremental('costs.jsonl')
        reserve = next((row for row in rows if row.get('type') == 'reserve' and row.get('id') == request_id), None)
        if reserve is None:
            raise UserError('预算预留无法核对，已停止；请保留 data 文件夹。')
        if any(row.get('type') == 'settle' and row.get('id') == request_id for row in rows):
            return False
        self.settle_estimate((request_id, Decimal(reserve['amount'])), accounting='request-not-sent',
                             settled_amount=0)
        return True

    @synchronized
    def recover_interrupted(self):
        """Settle reservations left open by a stopped process, so they stop occupying the budget.

        Memory/embedding/notes estimates keep their conservative full charge. Chat, autonomy and
        glance requests are charged in full only if they were marked as dispatched; otherwise the
        provider was never called and nothing is charged. Returns the number of settled entries."""
        if ledger_recovery.is_unverified(self.store.root):
            return 0  # never settle anything while the ledger is unverified
        self.totals()  # Validate the full ledger before recovering any entry.
        rows = self.store.read_incremental('costs.jsonl')
        settled = {row.get('id') for row in rows if row.get('type') == 'settle'}
        dispatched = {row.get('id') for row in rows if row.get('type') == 'dispatch'}
        count = 0
        for row in rows:
            if row.get('type') != 'reserve' or row.get('id') in settled:
                continue
            reservation = (row['id'], Decimal(row['amount']))
            accounting = row.get('accounting')
            if accounting in ESTIMATE_ACCOUNTINGS or row['id'] in dispatched:
                self.settle_estimate(reservation, accounting=f"{accounting or 'chat'}-recovered")
            else:
                self.settle_estimate(reservation, accounting='interrupted-not-sent', settled_amount=0)
            count += 1
        return count

    @synchronized
    def reconcile_unsettled(self, accountings, *, character=None, request_ids=None):
        """Convert interrupted memory reservations to their full conservative charge.

        Unknown outcomes are never released: after restart the reserved upper
        estimate becomes settled spend, so it cannot permanently occupy pending.
        Optional `character` and `request_ids` scope recovery so one role never
        prematurely settles another role's active in-flight reservation.
        """
        self.totals()  # Validate the full ledger before recovering any entry.
        rows = self.store.read_incremental('costs.jsonl')
        settled = {row.get('id') for row in rows if row.get('type') == 'settle'}
        req_filter = set(request_ids) if request_ids is not None else None
        count = 0
        for row in rows:
            if (row.get('type') == 'reserve' and row.get('accounting') in accountings
                    and row.get('id') not in settled
                    and (character is None or row.get('character') == character)
                    and (req_filter is None or row.get('id') in req_filter)):
                self.settle_estimate((row['id'], Decimal(row['amount'])),
                                     accounting=f"{row['accounting']}-recovered")
                count += 1
        return count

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

    @synchronized
    def settle(self, request_id, cfg, prompt, completion, cached, *, input_bytes=None,
               accounting=None, category=None, tolerate_over_bound=False, usage_status=None):
        cache_status = 'reported' if cached is not None else 'unreported'
        cache_usage_field = None
        if isinstance(cached, CacheUsage):
            cache_status = cached.status
            cache_usage_field = cached.field
            cached = cached.tokens
        cache_reported = cache_status == 'reported' and cached is not None
        if (any(type(n) is not int or n < 0 for n in (prompt, completion))
                or (cache_reported and (type(cached) is not int or cached < 0 or cached > prompt))):
            raise UserError('接口未返回有效用量；本次保留预留费用。')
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
        # Ticket 134: some relays charge a flat price per request whatever its length.
        amount = p['cny_per_call'] if p.get('cny_per_call') else (
            (prompt - cached) * p['input_cny_per_million']
            + cached * p['cached_input_cny_per_million']
            + completion * p['output_cny_per_million']) / MILLION
        rows = self.store.read_incremental('costs.jsonl')
        if any(row.get('type') == 'settle' and row.get('id') == request_id for row in rows):
            return False
        settlement = {'type': 'settle', 'id': request_id,
                          'amount': str(amount), 'prompt_tokens': prompt,
                          'completion_tokens': completion, 'cached_tokens': cached,
                          'cache_reported': cache_reported, 'cache_status': cache_status}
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
        self.store.append('costs.jsonl', settlement)
        return True

    @synchronized
    def cache_display(self, stamp=None):
        """Today's cache usage reported for direct Chat Completions requests."""
        stamp = stamp or self.clock()
        try:
            periods, prompt, cached, unknown = {}, 0, 0, 0
            for event in self.store.read_incremental('costs.jsonl'):
                if event['type'] == 'reserve':
                    periods[event['id']] = (event['period'], event.get('category', 'chat'))
                elif event['type'] == 'settle' and 'prompt_tokens' in event:
                    period, _ = periods.get(event['id'], ('', 'chat'))
                    if period[:10] == stamp[:10]:
                        # Legacy zeroes did not distinguish an explicit zero from an absent field.
                        reported = event.get('cache_reported')
                        if not event['prompt_tokens']:
                            continue  # placeholder settlement for a request that never reached the provider
                        status = event.get('cache_status')
                        if status and status != 'reported':
                            unknown += 1
                        elif reported is False or (reported is None and event['cached_tokens'] == 0):
                            unknown += 1
                        else:
                            prompt += event['prompt_tokens']
                            cached += event['cached_tokens']
        except (KeyError, TypeError) as exc:
            raise UserError('花费账本无法核对，已停止；请保留 data 文件夹，关闭 VEIL 后运行 .venv\\Scripts\\python.exe -m veil.system.data_repair diagnose --file data\\costs.jsonl 查看。') from exc
        if not prompt and not unknown:
            return '今天 VEIL 直连模型缓存命中率暂无可核对用量。'
        if not prompt:
            return (f'今天 VEIL 直连模型缓存命中率暂无：{unknown} 次请求未报告缓存用量、无效或无法核实。'
                    'Ombre 子进程模型按估算记账，不包含在命中率内。')
        result = (f'今天 VEIL 直连模型缓存命中 {cached * 100 / prompt:.0f}%'
                  f'（命中 {cached} / 已报告输入 {prompt} tokens；覆盖聊天、自主、瞄一眼和委派）')
        if unknown:
            result += f'；另有 {unknown} 次请求未报告缓存用量、无效或无法核实'
        return result + '。不含无缓存计量的向量、语音及 Ombre 子进程估算请求。'

    def display(self, stamp=None, character=None):
        day, month, pending = self.totals(stamp)
        all_autonomy, _ = self.category_totals(None, stamp)
        all_glance, _ = self.category_totals(None, stamp, 'glance')
        all_short_term, _ = self.category_totals(None, stamp, 'short_term_notes')
        all_delegate, _ = self.category_totals(None, stamp, 'delegate')
        all_experience, _ = self.category_totals(None, stamp, 'experience_memory')
        all_judge, _ = self.category_totals(None, stamp, 'recall_judge')
        all_calendar, _ = self.category_totals(None, stamp, 'calendar_agreements')
        all_consolidation, _ = self.category_totals(None, stamp, 'cognitive_consolidation')
        autonomy = all_autonomy if character is None else self.category_totals(character, stamp)[0]
        glance = all_glance if character is None else self.category_totals(character, stamp, 'glance')[0]
        short_term = (all_short_term if character is None else
                      self.category_totals(character, stamp, 'short_term_notes')[0])
        delegate = (all_delegate if character is None else
                    self.category_totals(character, stamp, 'delegate')[0])
        chat = (day - all_autonomy - all_glance - all_short_term - all_delegate
                - all_experience - all_judge - all_calendar - all_consolidation)
        warning = ('【费用账本有待核实的记录，已暂停所有付费请求；见 python -m veil.system.data_repair ledger-status】'
                   if ledger_recovery.is_unverified(self.store.root) else '')
        return (warning + f'今天 ¥{day:.6f} / {self.daily_limit()}；本月 ¥{month:.6f} / {self.monthly_limit()}；'
                f'待核对预留 ¥{pending:.6f}；其中聊天 ¥{chat:.6f}，自主 ¥{autonomy:.6f} / '
                f'{self.autonomy_daily}/日（自主是上限，不是消费目标），瞄一眼 ¥{glance:.6f} / '
                f'{self.glance_daily}/日，委派任务 ¥{delegate:.6f}'
                + (f'，历史短期便签费用 ¥{short_term:.6f}' if short_term else '')
                + (f'，经历整理 ¥{all_experience:.6f}' if all_experience else '')
                + (f'，想起判官 ¥{all_judge:.6f}' if all_judge else '')
                + (f'，日历约定判断 ¥{all_calendar:.6f}' if all_calendar else '')
                + (f'，认知巩固 ¥{all_consolidation:.6f}' if all_consolidation else ''))

    def context_line(self, stamp=None, character=None):
        """The per-turn spending state in one compact line: today's total, the daily cap and the autonomy cap."""
        day, _month, pending = self.totals(stamp)
        autonomy, _ = self.category_totals(character, stamp)
        line = (f'Spent today before this reply: CNY {day:.3f} of {self.daily_limit()}; '
                f'autonomous activity {autonomy:.3f} of its {self.autonomy_daily}/day cap (a cap, not a target). '
                'If asked about spending, quote this; /cost includes this reply.')
        if pending:
            line += f' Pending confirmation: CNY {pending:.3f}.'
        if ledger_recovery.is_unverified(self.store.root):
            line += ' The cost ledger has unverified records, so paid requests are paused.'
        return line

    @synchronized
    def model_display(self, stamp=None):
        """Ticket 134: today's spend and request count per model, so a switched model is visible in /cost."""
        stamp = stamp or self.clock()
        try:
            reservations, settlements = {}, {}
            for event in self.store.read_incremental('costs.jsonl'):
                if event['type'] == 'reserve':
                    reservations[event['id']] = event
                elif event['type'] == 'settle':
                    settlements[event['id']] = event
            totals = {}
            for key, event in reservations.items():
                if event['period'][:10] != stamp[:10] or key not in settlements:
                    continue
                amount, count = totals.get(event.get('model', '?'), (Decimal(0), 0))
                totals[event.get('model', '?')] = (amount + Decimal(settlements[key]['amount']), count + 1)
        except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
            raise UserError('花费账本无法核对，已停止；请保留 data 文件夹，关闭 VEIL 后运行 .venv\\Scripts\\python.exe -m veil.system.data_repair diagnose --file data\\costs.jsonl 查看。') from exc
        if not totals:
            return ''
        return '今天按模型：' + '；'.join(f'{model} ¥{amount:.4f}（{count} 次）'
                                        for model, (amount, count) in sorted(totals.items()))

    @synchronized
    def breakdown(self, stamp=None, days=30):
        """Module x Model x Token breakdown derived from costs.jsonl without modifying the ledger."""
        stamp = stamp or self.clock()
        try:
            today_date = datetime.fromisoformat(stamp).date()
        except ValueError:
            today_date = None
        cutoff_date = (today_date - timedelta(days=max(1, int(days)) - 1)).isoformat() if today_date else ''
        try:
            reservations, settlements = {}, {}
            for event in self.store.read_incremental('costs.jsonl'):
                if event['type'] == 'reserve':
                    reservations[event['id']] = event
                elif event['type'] == 'settle':
                    settlements[event['id']] = event
            buckets = {}
            for key, event in reservations.items():
                date = str(event.get('period') or '')[:10]
                settled = settlements.get(key)
                if cutoff_date and date and date < cutoff_date and settled is not None:
                    continue
                category = str(event.get('category') or 'chat')
                model = str(event.get('model') or '未知')
                bucket_key = (date or stamp[:10], category, model)
                bucket = buckets.get(bucket_key)
                if bucket is None:
                    bucket = {
                        'date': bucket_key[0],
                        'category': category,
                        'model': model,
                        'calls': 0,
                        'pending_calls': 0,
                        'cancelled_calls': 0,
                        'spent_cny': Decimal(0),
                        'pending_cny': Decimal(0),
                        'prompt_tokens': 0,
                        'completion_tokens': 0,
                        'cached_tokens': 0,
                        'cache_reported_calls': 0,
                        'cache_unknown_calls': 0,
                        'estimated_calls': 0,
                        'estimated_tokens': 0,
                    }
                    buckets[bucket_key] = bucket
                if settled is None:
                    amount = Decimal(event['amount'])
                    if not amount.is_finite() or amount < 0:
                        raise ValueError('invalid amount')
                    bucket['pending_calls'] += 1
                    bucket['pending_cny'] += amount
                    continue
                amount = Decimal(settled['amount'])
                if not amount.is_finite() or amount < 0:
                    raise ValueError('invalid amount')
                bucket['spent_cny'] += amount
                accounting = settled.get('accounting') or event.get('accounting') or ''
                if accounting in ('interrupted-not-sent', 'preflight-cancelled', 'request-not-sent'):
                    bucket['cancelled_calls'] += 1
                    continue
                bucket['calls'] += 1
                if 'prompt_tokens' in settled and type(settled.get('prompt_tokens')) is int:
                    prompt = settled['prompt_tokens']
                    completion = int(settled.get('completion_tokens') or 0)
                    bucket['prompt_tokens'] += prompt
                    bucket['completion_tokens'] += completion
                    if prompt > 0:
                        status = settled.get('cache_status')
                        reported = settled.get('cache_reported')
                        if (status and status != 'reported') or reported is False or (
                                reported is None and settled.get('cached_tokens', 0) == 0):
                            bucket['cache_unknown_calls'] += 1
                        else:
                            bucket['cache_reported_calls'] += 1
                            bucket['cached_tokens'] += int(settled.get('cached_tokens') or 0)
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

    def approve_workbench_run(self, task, limits, requested, ask, *, should_stop=None):
        """Peter asked for a bigger cost limit for this one job. Lan decides via unified approval;
        a yes raises this run's limit, plus today's day/month limit by whatever the job would not fit in.
        Returns a refusal text, or None when the limit was raised."""
        from veil.tools import approvals
        try:
            wanted = Decimal(str(requested))
        except (ArithmeticError, ValueError):
            return 'budget_cny must be a number of yuan.'
        if not wanted.is_finite() or wanted <= 0 or wanted > MAX_RUN_BUDGET_REQUEST:
            return f'budget_cny must be more than 0 and at most {MAX_RUN_BUDGET_REQUEST} yuan.'
        wanted = wanted.quantize(Decimal('0.01'))
        current = Decimal(limits['run_budget_cny'])
        if wanted <= current:
            return None
        day_room, month_room = self.headroom()
        shortfall = max(wanted - day_room, wanted - month_room, Decimal(0))
        extra = (f'，并把今天的总上限（¥{self.daily_limit()}/天、¥{self.monthly_limit()}/月）'
                 f'临时提高 ¥{shortfall.quantize(Decimal("0.01"))}，仅限今天' if shortfall > 0 else '')
        shown = ' '.join(str(task).split())[:120]
        scope = {'op': 'workbench_budget', 'task': shown, 'wanted': str(wanted)}
        prompt = identity_text(f'{{character_name}} 想把这次工作台任务的费用上限从 ¥{current} 提到 ¥{wanted}（只管这一次任务，'
                               f'用多少花多少){extra}。任务：{shown}。同意吗？y/N ', self.cfg)
        try:
            approvals.authorize_now(
                ask, kind='budget', summary=shown, scope=scope, prompt=prompt,
                amount_cny=str(wanted), should_stop=should_stop)
        except approvals.ApprovalDenied as exc:
            detail = exc.raw_answer or exc.reason
            return identity_text(f'{{user_name}} did not approve the higher cost limit ({detail}). The job was not run. '
                                 f'You can run it again within ¥{current}, or split it.', self.cfg)
        if shortfall > 0:
            self.raise_today(shortfall)
        limits['run_budget_cny'] = str(wanted)
        return None
