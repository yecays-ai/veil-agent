"""Recover unavailable autonomous requests using the router's existing cooldown ledger."""
import json
import uuid
from datetime import timedelta
from decimal import Decimal

from veil.autonomy.wake_record import wake_actions
from veil.core.agent_types import RequestFailed, TooLong, UserError
from veil.core.model_routing import (
    RATE_LIMIT_COOLDOWN_BASE_SECONDS,
    _can_auto_resume,
    _parse_iso,
    _redact,
    read_routing_state,
    save_routing_state,
)
from veil.core.model_settings import activity_paused
from veil.system import ledger_recovery
from veil.tools.recorded_tools import recorded_tool_name

DEFAULT_MAX_RESUME_ATTEMPTS = 3


class PausedTasks:
    """Own paused records; persist atomically alongside candidate cooldowns."""

    def __init__(self, chat):
        self.chat, self.router, self.store = chat, chat.model_router, chat.store
        self.path = self.router.path
        self._claimed_task_id = None

    def paused_task(self, task_id=None):
        with self.store.mutex:
            state = read_routing_state(self.path)
        return self.find(state, task_id)

    def _charges(self, run_id):
        if not run_id:
            return {}
        return self.chat.budget.wake_receipts(self.chat.cfg.id, [run_id]).get(run_id, {})

    def find(self, state, task_id=None):
        task = self._find(state, task_id)
        if task:
            return {**task, **self._charges(task.get('autonomy_run_id'))}

    def _earliest_resume_after(self, chat, role, state):
        now_dt = self.router._now()
        earliest = None
        for item in self.router._candidates_for_role(chat.cfg, role):
            health = self.router.candidate_health(item['provider'], state)
            until = _parse_iso(health.get('cooldown_until'))
            if until and until > now_dt:
                if earliest is None or until < earliest:
                    earliest = until
        return (earliest or (now_dt + timedelta(seconds=RATE_LIMIT_COOLDOWN_BASE_SECONDS))).isoformat()

    def save_paused_task(self, chat, *, request_id, goal, input_text,
                         failure_reason, failed_candidates=(),
                         task_id='', reply_route=None, reply_origin=None):
        run_id = chat.bg.run_id if chat.bg else None
        with self.store.mutex:
            state = read_routing_state(self.path)
            if chat.bg and chat.bg.stopped:
                return None
            pending = self._records(state)
            existing = next((task for task in pending if task['request_id'] == str(request_id or '')
                             and task['status'] in ('waiting', 'resuming')), None)
            same_task = existing is not None
            attempts = int(existing.get('resume_attempts', 0)) if same_task else 0
            max_attempts = int(existing.get('max_resume_attempts', DEFAULT_MAX_RESUME_ATTEMPTS)) if same_task else DEFAULT_MAX_RESUME_ATTEMPTS
            status = ('exhausted' if attempts >= max_attempts or not _can_auto_resume(failed_candidates)
                      else 'waiting')
            now_iso = self.router._now().isoformat()
            record = {
                'id': existing['id'] if same_task else uuid.uuid4().hex,
                'created_at': existing['created_at'] if same_task else now_iso,
                'updated_at': now_iso,
                'role': 'autonomy',
                'autonomy': True,
                'autonomy_run_id': run_id,
                'autonomy_base_budget': (
                    str(max(Decimal(0), chat.bg.run_budget - chat.budget.current_grant()))
                    if chat.bg and chat.bg.run_budget is not None else None
                ),
                'request_id': str(request_id or ''),
                'reply_route': reply_route, 'reply_origin': reply_origin,
                'task_id': str(task_id or ''),
                'goal': str(goal or ''),
                'wake_reason': chat.bg.wake_reason if chat.bg else None,
                **({'input_text': str(input_text or '')} if not getattr(chat, 'autonomy_controller', None) else {}),
                'failure_reason': _redact(failure_reason),
                'failed_candidates': list(failed_candidates or ())[:10],
                'resume_after': self._earliest_resume_after(chat, 'autonomy', state),
                'status': status,
                'resume_attempts': attempts,
                'max_resume_attempts': max_attempts,
            }
            ids = getattr(chat.autonomy_controller, 'claimed_alarm_ids', None)
            if ids and not chat.turn.model_received_input:
                record['alarm_ids'] = sorted(ids)
                record.pop('wake_reason')
            if same_task:
                pending[pending.index(existing)] = record
            else:
                pending[:] = [task for task in pending if task['status'] in ('waiting', 'resuming')]
                pending.append(record)
            self._save(state)
            if record.get('alarm_ids'):
                chat.autonomy_controller.claimed_alarm_ids = set()
            return record

    @staticmethod
    def _records(state):
        if state.get('paused_task'):
            raise UserError('Old paused-task records require the previous VEIL version for recovery.')
        tasks = state.setdefault('paused_tasks', [])
        if not isinstance(tasks, list):
            raise UserError('Paused-task records are unreadable.')
        return tasks

    @classmethod
    def _find(cls, state, task_id=None):
        tasks = cls._records(state)
        if task_id:
            return next((task for task in tasks if task['id'] == task_id), None)
        return next((task for task in tasks if task['status'] == 'resuming'),
                    next((task for task in tasks if task['status'] == 'waiting'), tasks[-1] if tasks else None))

    def _save(self, state):
        ended = [key for task in self._records(state) if task['status'] not in ('waiting', 'resuming')
                 for key in task.pop('alarm_ids', ())]
        save_routing_state(self.path, state)
        if ended:
            self.chat.autonomy_controller._transition_alarms(ended, 'missed', 'wake recovery ended before model input')

    def waiting_alarm_ids(self):
        return {key for task in self._records(read_routing_state(self.path)) if task['status'] in ('waiting', 'resuming')
                for key in task.get('alarm_ids', ())}

    def has_paused_tasks(self):
        try:
            state = read_routing_state(self.path)
        except UserError:
            return False
        return any(task['status'] in ('waiting', 'resuming') for task in self._records(state))

    def cancel_paused_task(self, reason='user_cancelled', task_id=None, request_id=None, remaining_alarms=None):
        """Cancel all pending runs unless a particular task or request was selected."""
        with self.store.mutex:
            state = read_routing_state(self.path)
            changed = False
            for task in self._records(state):
                if task_id is not None and task['id'] != task_id:
                    continue
                if request_id is not None and task.get('request_id') != request_id:
                    continue
                if remaining_alarms is not None and (not task.get('alarm_ids') or remaining_alarms.intersection(task['alarm_ids'])):
                    continue
                if task['status'] in ('waiting', 'resuming'):
                    task.update(status='cancelled', cancel_reason=str(reason or 'user_cancelled')[:100],
                                updated_at=self.router._now().isoformat())
                    if task['id'] == self._claimed_task_id:
                        self._claimed_task_id = None
                    changed = True
            if changed:
                self._save(state)
            return changed

    def is_paused_task_cancelled(self, task_id=None):
        with self.store.mutex:
            task = self._find(read_routing_state(self.path), task_id)
            return not task or task['status'] in ('cancelled', 'completed', 'exhausted')

    def _finish_claim(self, claimed, completed, failure=None, *, suspended=False):
        task_id = claimed['id']
        with self.store.mutex:
            state = read_routing_state(self.path)
            task = self._find(state, task_id)
            if task_id == self._claimed_task_id:
                self._claimed_task_id = None
            if not task or task['status'] != 'resuming':
                return task
            if suspended:
                task.update(status='waiting', resume_attempts=max(0, task['resume_attempts'] - 1))
                self._save(state)
                return task
            failures = getattr(failure, 'failed_candidates', ()) if failure is not None else ()
            retry = failure is None or (getattr(failure, 'all_candidates_unavailable', False)
                                        and bool(failures) and _can_auto_resume(failures))
            task['status'] = ('completed' if completed else 'exhausted'
                              if not retry or task['resume_attempts'] >= task['max_resume_attempts'] else 'waiting')
            task['updated_at'] = self.router._now().isoformat()
            if failure is not None:
                task['failure_reason'] = _redact(str(failure))
                task['failed_candidates'] = list(failures)[:10]
            if not completed and task['status'] == 'waiting':
                task['resume_after'] = (self.router._now() + timedelta(seconds=RATE_LIMIT_COOLDOWN_BASE_SECONDS)).isoformat()
            self._save(state)
            return task

    @staticmethod
    def _goal_status(continuation, goal):
        if not continuation.get('task_id'):
            return 'active'
        if not goal or continuation['task_id'] != goal['task_id']:
            return 'replaced'
        return goal['status']

    def claim_due_paused_task(self, chat):
        with self.store.mutex:
            state = read_routing_state(self.path)
            previous = next((item for item in self._records(state) if item['status'] == 'resuming'), None)
            if previous is not None:
                if previous['id'] == self._claimed_task_id:
                    return None
                previous['status'] = 'waiting'
                self._save(state)
            now_dt = self.router._now()
            waiting = [item for item in self._records(state) if item['status'] == 'waiting' and item.get('autonomy')]
            if not waiting:
                return None
            task, changed = None, False
            for item in waiting:
                goal = chat.long_tasks.find(item['task_id']) if item.get('task_id') else None
                status = self._goal_status(item, goal)
                if status in ('completed', 'replaced'):
                    item.update(status='cancelled', cancel_reason='goal_' + status, updated_at=now_dt.isoformat())
                    changed = True
                elif status == 'active' and task is None and (_parse_iso(item.get('resume_after')) or now_dt) <= now_dt:
                    task = item
            if changed:
                self._save(state)
            if task is None:
                return None
            if chat.autonomy_controller:
                if not chat.autonomy_controller.wake_allowed():
                    return None
            elif not chat.activity_enabled():
                return None
            if chat.user_stop.is_set():
                task['status'] = 'cancelled'
                task['cancel_reason'] = 'user_stop'
                task['updated_at'] = self.router._now().isoformat()
                self._save(state)
                return None
            if (task.get('role') == 'glance' or not _can_auto_resume(task.get('failed_candidates'))
                    or int(task.get('resume_attempts') or 0) >= int(task.get('max_resume_attempts') or DEFAULT_MAX_RESUME_ATTEMPTS)):
                task['status'] = 'exhausted'
                task['updated_at'] = now_dt.isoformat()
                self._save(state)
                return None
            if ledger_recovery.is_unverified(chat.store.root):
                return None
            role = task.get('role') or 'autonomy'
            if activity_paused(chat.cfg, role):
                return None
            candidates = self.router._candidates_for_role(chat.cfg, role)
            has_real_models = self.router._should_check_key(chat.cfg, chat.model)
            eligible_any = [c for c in candidates if (not has_real_models or c.get('key_set'))]
            if not eligible_any:
                task['status'] = 'cancelled'
                task['cancel_reason'] = 'authorization_or_key_revoked'
                task['updated_at'] = now_dt.isoformat()
                self._save(state)
                return None
            ready = [c for c in eligible_any if not self.router.candidate_health(c['provider'], state)['in_cooldown']]
            if not ready:
                task['resume_after'] = self._earliest_resume_after(chat, role, state)
                task['updated_at'] = now_dt.isoformat()
                self._save(state)
                return None
            task['resume_attempts'] = int(task.get('resume_attempts') or 0) + 1
            task['status'] = 'resuming'
            task['updated_at'] = now_dt.isoformat()
            self._save(state)
            self._claimed_task_id = task['id']
        return task

    def resume(self, chat, task, output, runner, publish_receipt):
        task_id = task.get('id')
        if chat.user_stop.is_set() or self.is_paused_task_cancelled(task_id):
            self.cancel_paused_task('user_stop', task_id=task_id)
            return
        if not task.get('autonomy'):
            self.cancel_paused_task('manual_retry_required', task_id=task_id)
            return

        starting = chat.long_tasks.read_all()
        starting_task = chat.long_tasks.find(key) if (key := task.get('task_id')) else None
        pause_guard = chat.long_tasks.pause_guard(chat, starting, task.get('task_id'))
        was_suspended = False

        def suspended():
            nonlocal was_suspended
            paused = pause_guard()
            was_suspended |= paused
            return paused

        runner = runner or chat.autonomy_controller
        status = self._goal_status(task, starting_task)
        if status in ('completed', 'replaced'):
            self.cancel_paused_task('goal_' + status, task_id=task_id)
            return
        if status != 'active' or (runner and not runner.wake_allowed()):
            self._finish_claim(task, False, suspended=True)
            return
        reason = task.get('wake_reason')
        if isinstance(reason, dict) and reason.get('source') == 'garden' and not (runner and runner.garden_wake_enabled()):
            self.cancel_paused_task('garden_unavailable', task_id=task_id)
            return
        if task.get('task_id'):
            task = {**task, 'goal': starting_task['goal']}
        send = {'persist_user': False, 'retry_of_request_id': task.get('request_id') or None,
                'paused_task_id': task_id, 'extra_context': self.resume_context(task),
                'reply_route': task.get('reply_route'), 'reply_origin': task.get('reply_origin')}
        try:
            if task.get('alarm_ids'):
                batch = [a for a in runner._read_alarms()
                         if a['state'] == 'claimed' and a['alarm_id'] in task['alarm_ids']]
                if not batch:
                    self.cancel_paused_task('alarm_cancelled', task_id=task_id)
                    return
                task = {**task, 'wake_reason': runner.claim_alarm_batch(batch, recovering=True)}
            self._resume_wake(chat, task, send, output, runner, suspended)
        except (TooLong, RequestFailed, UserError) as exc:
            terminal = self._finish_claim(task, False, exc, suspended=(was_suspended or suspended()) and not chat.turn.closing_wake)
            if terminal and (terminal['status'] == 'exhausted' or
                             terminal['status'] == 'cancelled' and terminal.get('cancel_reason') != 'user_stop'
                             and not chat.user_stop.is_set()):
                publish_receipt(chat, task, output, terminal=terminal)
        except BaseException:
            self._finish_claim(task, False)
            raise
        else:
            self._finish_claim(task, True, suspended=(was_suspended or suspended()) and not chat.turn.closing_wake)
        finally:
            if runner:
                runner.claimed_alarm_ids = set()

    @staticmethod
    def _resume_wake(chat, task, send, output, runner, suspended):
        run_id = task.get('autonomy_run_id')
        if not run_id:
            raise UserError('这条旧续跑记录没有原自主活动编号，本次没有重放。')
        pending = getattr(chat, 'pending_approvals', None)
        grant = pending.autonomy_grant_for_wake(run_id) if pending is not None else Decimal(0)
        base_cap = task.get('autonomy_base_budget')
        run_budget = Decimal(base_cap) + grant if base_cap is not None else None
        if runner:
            scope = runner.wake_turn(run_id, suspended, on_message=output, run_budget=run_budget)
        else:
            scope = chat.background_turn(run_id, on_message=output, run_budget=run_budget, should_yield=suspended)
        with scope as bg:
            bg.goal_id = task.get('task_id') or None
            bg.wake_reason = task.get('wake_reason')
            try:
                with chat.budget.granted(grant):
                    if runner:
                        answer = runner.send_wake(**send)
                    else:
                        text = task.get('input_text') or task.get('goal') or 'continue'
                        answer = chat.send(text, autonomy=True, **send)
                attempts = [row for row in bg.turn.tool_summaries if row.get('path') == 'bubble_up'
                            and recorded_tool_name(row) == 'bubble_up']
                if attempts and all(row.get('state') in ('被拒绝', '出错') for row in attempts) and not bg.turn.sent_messages:
                    raise UserError('续跑尝试发送消息，但都没有送达。')
            except UserError as exc:
                if runner:
                    runner.finish_resumed_wake(run_id, bg, failure=exc)
                raise
            if runner:
                runner.finish_resumed_wake(run_id, bg, answer)

    def resume_context(self, task):
        task = {**task, **self._charges(task.get('autonomy_run_id'))}
        wake_id = task.get('autonomy_run_id')
        actions = wake_actions(self.store, self.chat.cfg.id, wake_id) if wake_id else []
        return json.dumps({
            'resume_request_id': task.get('request_id') or '',
            'task_id': task.get('task_id') or None,
            'goal': task.get('goal') or '',
            'spent_cny': task.get('cost_cny') or '0',
            'pending_cny': task.get('pending_cny') or '0',
            'prior_tools': actions[-4:],
            'prior_tool_count': len(actions),
            'receipts': 'my_log(view=current)',
            'previous_failure': task.get('failure_reason') or '',
        }, ensure_ascii=False, separators=(',', ':'))


def record_paused_task(chat, exc, *, request_id, text):
    """Persist an interrupted task when all authorized model candidates are unavailable."""
    tasks = getattr(chat, 'paused_tasks', None)
    if tasks is None or not getattr(exc, 'all_candidates_unavailable', False) or chat.user_stop.is_set():
        return None
    # A glance is about the current moment. A delayed replay is a different action.
    if chat.bg and chat.bg.is_glance:
        return None
    task_id = chat.bg.goal_id if chat.bg else None
    task = chat.long_tasks.read(task_id) if task_id else None
    goal = task['goal'] if task else ''
    return tasks.save_paused_task(
        chat, request_id=request_id, goal=goal,
        input_text=text,
        failure_reason=str(exc), failed_candidates=getattr(exc, 'failed_candidates', ()),
        task_id=task_id,
        reply_route=chat.turn.reply_route, reply_origin=chat.turn.reply_origin,
    )
