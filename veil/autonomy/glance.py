"""Short Windows desktop check-ins, independent of scheduled autonomy."""
import json
import random
import sys
import time
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

from veil import prompts
from veil.autonomy import wake_context
from veil.core.agent_types import (
    BudgetExceeded,
    EmptyReplyError,
    RequestFailed,
    TooLong,
    UserError,
    identity_text,
    not_asked,
    now,
)
from veil.core.model_settings import activity_paused


class GlanceController:
    """Short-lived, Windows-only check-ins while the user is actively using the desktop."""

    def __init__(self, chat, hub, *, clock=None, rng=None):
        self.chat, self.hub, self.activity = chat, hub, hub.activity
        self.config = getattr(chat.cfg, 'glance', None) or {}
        self.platform_enabled = sys.platform == 'win32' and bool(self.config) and self.config.get('enabled') is True
        self.minimum, self.maximum = int(self.config.get('min_interval_minutes', 15)), int(self.config.get('max_interval_minutes', 40))
        self.idle_seconds_limit, self.max_steps = int(self.config.get('idle_seconds', 300)), int(self.config.get('max_steps', 4))
        self.activity.bind(chat)
        chat.budget.glance_daily = self.config.get('daily_budget_cny', Decimal('1'))
        self.last_path, self.settings_path = f'{chat.cfg.id}/glance-last.json', chat.store.root / chat.cfg.id / 'glance-settings.json'
        self._rng, self._next_at, self._last_lock_check, self._desktop_ready = rng or random, None, 0.0, False
        self._budget_day, self._budget_cap, self._budget_checked_at, self._budget_available_cache = datetime.now().astimezone().date().isoformat(), None, 0.0, True
        self._input_clock = clock
        if self.platform_enabled and self._input_clock is None:
            from veil.windows.desktop_access import (
                IdleClock,
                _windows_input_clock,
                register_input_tracker,
            )
            self._input_clock = IdleClock(*_windows_input_clock())
            register_input_tracker(self._input_clock)
        self._enabled = self._read_enabled()

    def _read_enabled(self):
        if not self.platform_enabled:
            return False
        try:
            value = json.loads(self.settings_path.read_text(encoding='utf-8'))
            return value['enabled'] if type(value.get('enabled')) is bool else True
        except FileNotFoundError:
            return True
        except (OSError, ValueError, UnicodeError, AttributeError):
            return False

    def enabled(self):
        return self.platform_enabled and self._enabled

    def set_enabled(self, enabled):
        if type(enabled) is not bool:
            raise UserError('瞄一眼设置无效。')
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        self.chat.store.replace(f'{self.chat.cfg.id}/glance-settings.json', {'enabled': enabled})
        self._enabled = enabled if self.platform_enabled else False
        self._next_at = None
        return self.enabled()

    def _desktop_is_open(self):
        return self.enabled() and not (self.hub.stopping or self.hub.stopped) and self.desktop_recent_unlocked(self.idle_seconds_limit)

    def desktop_recent_unlocked(self, idle_seconds=300):
        try:
            if self._input_clock is None or self._input_clock.idle_seconds() >= idle_seconds:
                return False
            if (current := time.monotonic()) - self._last_lock_check >= 1.0:
                self._desktop_ready, self._last_lock_check = wake_context.desktop_unlocked(), current
            return self._desktop_ready
        except Exception:
            self._desktop_ready, self._last_lock_check = False, time.monotonic()
            return False

    def invalidate_budget_cache(self):
        self._budget_checked_at = 0.0

    def _budget_available(self):
        today, cap = self.chat.budget.clock()[:10], self.chat.budget.glance_daily
        models = getattr(self.chat.cfg, 'models', None)
        if models and (choice := models.startup_choice('glance')):
            cfg = replace(self.chat.cfg, provider=choice[2], max_output_tokens=1)
            if not self.chat.budget.estimate_reserve_amount(cfg):
                self._budget_day = today
                return today, True
        if today == self._budget_day and cap == self._budget_cap and time.monotonic() - self._budget_checked_at < 30:
            return today, self._budget_available_cache
        spent, pending = self.chat.budget.category_totals(self.chat.cfg.id, category='glance')
        if pending > 0 and spent + pending >= cap:
            try:
                if self.chat.budget.settle_stale_glance():
                    spent, pending = self.chat.budget.category_totals(self.chat.cfg.id, category='glance')
            except (OSError, UserError):
                pass
        self._budget_day, self._budget_cap, self._budget_checked_at = today, cap, time.monotonic()
        grant = self.chat.pending_approvals.next_budget_grant('glance') if spent + pending >= cap else None
        self._budget_available_cache = spent + pending < cap + (Decimal(grant['amount_cny']) if grant else 0)
        return today, self._budget_available_cache

    def due(self):
        if activity_paused(self.chat.cfg, 'glance'):
            return False
        prev_day = self._budget_day
        today, ok = self._budget_available() if self._desktop_is_open() else (prev_day, False)
        if prev_day != today or not ok:
            self._next_at = None
        if not ok:
            return False
        current = datetime.now().astimezone()
        if self._next_at is None:
            self._next_at = current + timedelta(minutes=self._rng.randint(self.minimum, self.maximum))
            return False
        return current >= self._next_at

    def claim_due(self):
        if not self.due():
            return False
        self._next_at = None
        return True

    def desktop_items(self):
        from veil.windows.desktop_access import desktop_item_names
        return desktop_item_names()

    def _observe(self):
        tools = self.chat.windows
        if tools is None:
            return None, None, 'Windows 桌面观察不可用。'
        foreground, state, _ = tools.invoke('peek_pc_screen', {})
        if state not in ('成功', '已降级'):
            return None, str(foreground), None
        if state == '已降级':
            reason, _, details = str(foreground).partition('\n')
            metadata = json.loads(details) if details else {}
            if metadata.get('application') != 'desktop':
                return metadata, reason, None
            listing = self.desktop_items()
            owner = identity_text('{user_name}', self.chat.cfg)
            if listing is None:
                items = f"{owner}'s desktop items could not be listed."
            else:
                names, more = listing
                items = (f"Items on {owner}'s desktop, newest first: " + ', '.join(names) + (', …' if more else '')
                         if names else f"{owner}'s desktop has no items on it.")
            return metadata, reason + ' ' + items, None
        try:
            metadata = json.loads(str(foreground).partition('\n')[2])
            window_id = metadata['window_id']
            if not isinstance(window_id, str):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            return None, None, '无法安全确认当前前台窗口。'
        if callable(getattr(tools, 'begin_request', None)):
            tools.begin_request()
        observed, state, _ = tools.invoke(
            'eye_window', {'window_id': window_id, 'visual_fallback': 'force'},
            should_stop=self.should_yield)
        if state != '成功':
            # Window known but its contents unreadable (games, canvases, or protected):
            # keep the glance going with the application name and title only, never faking sight.
            return metadata, (
                identity_text(f"{{user_name}}'s front window is {metadata.get('application')!s:.80} titled "
                f"{metadata.get('title')!s:.200}; its contents could not be read. Reason: {str(observed)[:300]}", getattr(getattr(self, 'chat', None), 'cfg', None))), None
        return metadata, observed, None

    def _background_state(self):
        return getattr(self.hub, 'background_state', None)

    def should_yield(self):
        state = self._background_state()
        if state is not None:
            return state.should_yield(stopping=self.hub.stopping or self.hub.stopped, enabled=self._desktop_is_open())
        return self.hub.stopping or self.hub.stopped or self.hub.autonomy_interrupted.is_set() or not self._desktop_is_open()

    def run(self):
        if activity_paused(self.chat.cfg, 'glance'):
            if state := self._background_state():
                state.reset_claim()
            return
        started_at = now()
        from veil.brain.recent_experiences import (
            begin_glance,
            glance_activity_outcome,
            record_glance,
        )
        row = {'started_at': started_at, 'finished_at': None, 'decision': '', 'result': '搁置', 'result_reason': '', 'foreground': {}, 'tools': [], 'cost_cny': '0'}
        run_id, delivery, bg = 'glance:' + started_at, ExitStack(), None
        try:
            bg = delivery.enter_context(self.chat.background_turn(
                run_id,
                background_state=self._background_state(),
                message_lock=getattr(self.hub, 'cond', None),
                composing_active=getattr(self.hub, 'is_user_composing', None),
                should_yield=self.should_yield,
                approval=not_asked,
                glance_steps=self.max_steps,
            ))
            begin_glance(self.chat.store, self.chat.cfg, started_at)
            metadata, observed, error = self._observe()
            if metadata:
                row['foreground'] = {k: metadata.get(k) for k in ('application', 'title', 'state')}
                record_glance(self.chat.store, self.chat.cfg, row)
            if error:
                row['result_reason'] = error
                return
            img = getattr(observed, 'image_data_uri', None)
            captured = isinstance(img, str) and img.startswith('data:image/')
            row['visual_status'] = 'not_sent' if captured else ('not_applicable' if (metadata or {}).get('application') == 'desktop' else 'unavailable')
            context = '\n'.join((identity_text(prompts.text('autonomy.glance.rules'), self.chat.cfg), str(observed), prompts.text('autonomy.glance.note')))
            send_kwargs = {'autonomy': True, 'extra_context': context, **({'transient_images': [img]} if captured else {})}
            if self.should_yield():
                row.update(result='被打断', result_reason='观察结束后已离开或停止，未发送模型请求。')
                return
            try:
                prompt = identity_text('Take a brief look at what {user_name} is doing now.', self.chat.cfg)
                answer = self.chat.send(prompt, **send_kwargs)
            finally:
                img = None
                send_kwargs.pop('transient_images', None)
            gturn = bg.turn if bg is not None else None
            if captured:
                row['visual_status'] = 'rejected_by_model' if (gturn and gturn.transient_image_rejected) else 'seen'
            decision = answer.strip()[:1000] or '这次安静离开。'
            row.update(decision=decision, note=decision, result_reason=decision, result='完成')
        except BudgetExceeded as exc:
            row['result_reason'] = str(exc)
        except (EmptyReplyError, RequestFailed, TooLong, UserError) as exc:
            row.update(result='失败', result_reason=str(exc)[:500])
            if bg and bg.turn and bg.turn.transient_image_rejected:
                row['visual_status'] = 'rejected_by_model'
        except Exception:
            row.update(result='失败', result_reason='瞄一眼意外中断；没有自动重试。')
        finally:
            try:
                row['finished_at'] = now()
                row['tools'] = list(bg.turn.tool_summaries) if bg and bg.turn else []
                row.update(self.chat.budget.wake_receipts(self.chat.cfg.id, [run_id]).get(run_id, {}))
                self.invalidate_budget_cache()
                self.chat.store.replace(self.last_path, {'activity': {**row, 'result': glance_activity_outcome(row, self.chat.cfg)['result']}})
                record_glance(self.chat.store, self.chat.cfg, row)
            finally:
                delivery.close()

    def status(self):
        try:
            saved = json.loads(self.settings_path.read_text(encoding='utf-8'))
            enabled = self.platform_enabled and saved.get('enabled') is True
        except (FileNotFoundError, OSError, ValueError, UnicodeError, AttributeError):
            enabled = self.enabled()
        from veil.brain.recent_experiences import glance_activity_outcome
        try:
            last = json.loads((self.chat.store.root / self.last_path).read_text(encoding='utf-8')).get('activity')
        except (OSError, ValueError, UnicodeError, AttributeError):
            last = None
        if isinstance(last, dict) and last.get('started_at'):
            run_id = 'glance:' + last['started_at']
            last.update(self.chat.budget.wake_receipts(self.chat.cfg.id, [run_id]).get(run_id, {}))
        next_at = self._next_at if not activity_paused(self.chat.cfg, 'glance') else None
        return {'glance_enabled': enabled, 'glance_next_at': next_at.isoformat() if next_at else None,
                'glance_activity': [glance_activity_outcome(last, self.chat.cfg, self.chat.store)] if isinstance(last, dict) else []}
