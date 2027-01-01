"""Store scheduled wakes and their continuations together."""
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
    def __init__(self, chat):
        self.chat, self.router, self.store = chat, chat.model_router, chat.store
        self.path = self.router.path.with_name('autonomy-alarm.json')
        self._claimed_task_id = None
        with self.store.mutex:
            try:
                routes = read_routing_state(self.router.path)
            except UserError:
                return
            if tasks := routes.pop('paused_tasks', None):
                state = self.read()
                known = {t['id'] for t in state['paused_tasks']}
                for task in tasks:
                    if task['id'] not in known:
                        if ids := task.pop('alarm_ids', None):
                            self._attach(state, task, ids)
                        state['paused_tasks'].append(task)
                self.save(state)
                save_routing_state(self.router.path, routes)

    def read(self):
        try:
            state = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {'alarms': [], 'paused_tasks': []}
        except (OSError, ValueError) as exc:
            raise UserError('Scheduled wakes could not be read.') from exc
        if (not isinstance(state, dict) or not isinstance(state.get('alarms'), list)
                or not isinstance(state.setdefault('paused_tasks', []), list)):
            raise UserError('Scheduled wake state is incomplete.')
        return state

    @staticmethod
    def _attach(state, task, ids):
        task['alarms'] = [a for a in state['alarms'] if a['alarm_id'] in ids and a['state'] == 'claimed']
        state['alarms'] = [a for a in state['alarms'] if a not in task['alarms']]
        task.pop('wake_reason', None)

    def save(self, state):
        alarms = state['alarms']
        for task in state['paused_tasks']:
            if not (batch := task.get('alarms')):
                continue
            if task['status'] not in ('waiting', 'resuming'):
                for alarm in batch:
                    alarm.update(state='missed', missed_reason='wake recovery ended before model input')
            alarms.extend(a for a in batch if a['state'] != 'claimed')
            task['alarms'] = [a for a in batch if a['state'] == 'claimed']
            if not task['alarms']:
                del task['alarms']
                if batch[0]['state'] == 'cancelled':
                    task.update(status='cancelled', cancel_reason='alarm_cancelled')
                elif batch[0]['state'] == 'consumed':
                    task['status'] = 'completed'
        keep, done = [], []
        for alarm in alarms:
            if alarm['state'] in ('pending', 'claimed') or alarm['state'] == 'missed' and not alarm.get('missed_reported'):
                keep.append(alarm)
            else:
                done.append(alarm)
        state['alarms'] = done[-10:] + keep
        try:
            self.store.replace(f'{self.chat.cfg.id}/autonomy-alarm.json', state)
        except OSError as exc:
            raise UserError('Scheduled wakes could not be saved.') from exc

    def paused_task(self, task_id=None):
        task = self._find(self.read(), task_id)
        if task:
            return {**task, **self._charges(task.get('autonomy_run_id'))}

    def _charges(self, run_id):
        if not run_id:
            return {}
        return self.chat.budget.wake_receipts(self.chat.cfg.id, [run_id]).get(run_id, {})

    def _earliest_resume_after(self, chat, role, state):
        now_dt = self.router._now()
        times = (_parse_iso(self.router.candidate_health(item['provider'], state)['cooldown_until'])
                 for item in self.router._candidates_for_role(chat.cfg, role))
        return min((t for t in times if t), default=now_dt + timedelta(seconds=RATE_LIMIT_COOLDOWN_BASE_SECONDS)).isoformat()

    def save_paused_task(self, chat, *, request_id, goal, input_text,
                         failure_reason, failed_candidates=(),
                         task_id='', reply_route=None, reply_origin=None):
        run_id = chat.bg.run_id if chat.bg else None
        with self.store.mutex:
            state = self.read()
            if chat.bg and chat.bg.stopped:
                return None
            pending = state['paused_tasks']
            existing = next((task for task in pending if task['request_id'] == str(request_id or '')
                             and task['status'] in ('waiting', 'resuming')), None)
            attempts = existing['resume_attempts'] if existing else 0
            max_attempts = existing['max_resume_attempts'] if existing else DEFAULT_MAX_RESUME_ATTEMPTS
            status = ('exhausted' if attempts >= max_attempts or not _can_auto_resume(failed_candidates)
                      else 'waiting')
            now_iso = self.router._now().isoformat()
            record = {
                'id': existing['id'] if existing else uuid.uuid4().hex,
                'created_at': existing['created_at'] if existing else now_iso,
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
                'resume_after': self._earliest_resume_after(chat, 'autonomy', read_routing_state(self.router.path)),
                'status': status,
                'resume_attempts': attempts,
                'max_resume_attempts': max_attempts,
            }
            ids = getattr(chat.autonomy_controller, 'claimed_alarm_ids', None)
            if existing:
                state['alarms'].extend(existing.get('alarms', ()))
                pending[pending.index(existing)] = record
            else:
                pending[:] = [task for task in pending if task['status'] in ('waiting', 'resuming')]
                pending.append(record)
            if ids and not chat.turn.model_received_input:
                self._attach(state, record, ids)
            self.save(state)
            if record.get('alarms'):
                chat.autonomy_controller.claimed_alarm_ids = set()
            return record

    @staticmethod
    def _find(state, task_id=None):
        tasks = state['paused_tasks']
        if task_id:
            return next((task for task in tasks if task['id'] == task_id), None)
        return next((task for task in tasks if task['status'] == 'resuming'),
                    next((task for task in tasks if task['status'] == 'waiting'), tasks[-1] if tasks else None))

    def has_paused_tasks(self):
        try:
            state = self.read()
        except UserError:
            return False
        return any(task['status'] in ('waiting', 'resuming') for task in state['paused_tasks'])

    def cancel_paused_task(self, reason='user_cancelled', task_id=None, request_id=None):
        """Cancel all pending runs unless a particular task or request was selected."""
        with self.store.mutex:
            state = self.read()
            changed = False
            for task in state['paused_tasks']:
                if task_id is not None and task['id'] != task_id:
                    continue
                if request_id is not None and task.get('request_id') != request_id:
                    continue
                if task['status'] in ('waiting', 'resuming'):
                    task.update(status='cancelled', cancel_reason=str(reason or 'user_cancelled')[:100],
                                updated_at=self.router._now().isoformat())
                    if task['id'] == self._claimed_task_id:
                        self._claimed_task_id = None
                    changed = True
            if changed:
                self.save(state)
            return changed

    def is_paused_task_cancelled(self, task_id=None):
        with self.store.mutex:
            task = self._find(self.read(), task_id)
            return not task or task['status'] in ('cancelled', 'completed', 'exhausted')

    def _finish_claim(self, claimed, completed, failure=None, *, suspended=False):
        task_id = claimed['id']
        with self.store.mutex:
            state = self.read()
            task = self._find(state, task_id)
            if task_id == self._claimed_task_id:
                self._claimed_task_id = None
            if not task or task['status'] != 'resuming':
                return task
            if suspended:
                task.update(status='waiting', resume_attempts=max(0, task['resume_attempts'] - 1))
                self.save(state)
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
            self.save(state)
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
            state = self.read()
            routes = read_routing_state(self.router.path)
            now_dt = self.router._now()
            task, changed = None, False
            for item in state['paused_tasks']:
                if item['status'] == 'resuming':
                    if item['id'] == self._claimed_task_id:
                        return None
                    item['status'] = 'waiting'
                    changed = True
                if item['status'] != 'waiting' or not item.get('autonomy'):
                    continue
                goal = chat.long_tasks.find(item['task_id']) if item.get('task_id') else None
                status = self._goal_status(item, goal)
                if status in ('completed', 'replaced'):
                    item.update(status='cancelled', cancel_reason='goal_' + status, updated_at=now_dt.isoformat())
                    changed = True
                elif status == 'active' and task is None and (_parse_iso(item.get('resume_after')) or now_dt) <= now_dt:
                    task = item
            if changed:
                self.save(state)
            if task is None:
                return None
            runner = chat.autonomy_controller
            if not (runner.wake_allowed() if runner else chat.activity_enabled()):
                return None
            role = task['role']
            if chat.user_stop.is_set():
                task.update(status='cancelled', cancel_reason='user_stop')
            elif role == 'glance' or not _can_auto_resume(task['failed_candidates']) or task['resume_attempts'] >= task['max_resume_attempts']:
                task['status'] = 'exhausted'
            elif ledger_recovery.is_unverified(chat.store.root) or activity_paused(chat.cfg, role):
                return None
            else:
                needs_key = self.router._should_check_key(chat.cfg, chat.model)
                eligible = [c for c in self.router._candidates_for_role(chat.cfg, role) if not needs_key or c.get('key_set')]
                if not eligible:
                    task.update(status='cancelled', cancel_reason='authorization_or_key_revoked')
                elif all(self.router.candidate_health(c['provider'], routes)['in_cooldown'] for c in eligible):
                    task['resume_after'] = self._earliest_resume_after(chat, role, routes)
                else:
                    task.update(status='resuming', resume_attempts=task['resume_attempts'] + 1)
            task['updated_at'] = now_dt.isoformat()
            self.save(state)
            if task['status'] == 'resuming':
                self._claimed_task_id = task['id']
                return task

    def resume(self, chat, task, output, runner, publish_receipt):
        task_id = task.get('id')
        task = self._find(self.read(), task_id)
        if not task or task['status'] in ('cancelled', 'completed', 'exhausted'):
            return
        if chat.user_stop.is_set():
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
            if task.get('alarms'):
                runner.claimed_alarm_ids = {a['alarm_id'] for a in task['alarms']}
                task = {**task, 'wake_reason': runner.alarm_notes(task['alarms'])}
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
