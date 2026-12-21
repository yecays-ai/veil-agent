"""Local browser front end for the same chat loop the terminal uses."""
import argparse
import bisect
from collections import OrderedDict, deque
from decimal import Decimal
import hashlib
import logging
from pathlib import Path
import queue
import re
import secrets
import sys
import threading
import time

from veil.autonomy import phone_push
from veil.autonomy.autonomy import AutonomyController, BackgroundRunState, GlanceController
from veil.chat import tool_schemas as chat_tools, voice_output
from veil.chat.attachment_utils import MEDIA_ID_PATTERN, MediaFiles
from veil.chat.delivery import autonomy_delivery_lock, deliver_held_autonomy_message, pop_held_autonomy_message, settle_submission
from veil.chat.session import run_chat
from veil.core.agent_types import SavedBubble, UserError, external_chat_source, identity_names, identity_text, now
from veil.core.budget import ActivityState
from veil.core.model_settings import SettingsConflict
from veil.core.veil_agent import load_chat_profile, prepare_chat
from veil.paths import PROJECT_ROOT as ROOT
from veil.server import activity_view, settings_notices
from veil.server.chat_timeline import ChatAction, bubble_fields, project_timeline_quotes, queue_request_reply, restore_chat_timeline
from veil.server.local_http import Listener, LocalRequestHandler, clear_endpoint, save_endpoint
from veil.system.ledger_recovery import Store
from veil.tools import user_notices
from veil.tools.tool_activity import visible_tool_timeline
from veil.tools.tool_facts import append_tool_receipt

TYPING_MAX_WAIT_SECONDS, MAX_ACTIVE_VOICE_TRANSCRIPTIONS, MAX_SUBMISSIONS = 90.0, 4, 1024
MAX_LIVE_EVENTS, EVENT_TRIM_SLACK, APPROVAL_WAIT_SECONDS = 5000, 500, 600
_NO_ANSWER, logger = object(), logging.getLogger(__name__)


def _submission_digest(text, media_ids):
    return hashlib.sha256(text.encode('utf-8') + b'\0' + ','.join(media_ids).encode()).digest()


class ChatInput(str):
    def __new__(cls, text, media, complete=None, message_id=None, user_events=None, persisted=False, source=None):
        v = super().__new__(cls, text)
        v.media, v.complete = media, complete or (lambda _: None)
        v.message_id, v.user_events, v.persisted, v.source = message_id, user_events, persisted, source
        return v


class InputCoordinator:
    """Single-lock queue, multi-client composing state, batching, and steer claiming."""

    def __init__(self, *, clock=None, composing_timeout=None, is_stopping=None, is_user_stop=None, is_action=None):
        self._clock = clock
        self._composing_timeout = None if composing_timeout is None else float(composing_timeout)
        self._is_stopping = is_stopping or (lambda: False)
        self._is_user_stop = is_user_stop or (lambda: False)
        self._is_action = is_action or (lambda item: hasattr(item, 'action') and not isinstance(item, str))
        self.cond, self._queue = threading.Condition(), deque()
        self.composing_clients, self.composing_client_seqs = {}, {}
        self.transcribing_voice = self.submission_pending = False

    def clock(self):
        return self._clock() if self._clock is not None else time.monotonic()

    @property
    def composing_timeout(self):
        return TYPING_MAX_WAIT_SECONDS if self._composing_timeout is None else self._composing_timeout

    @staticmethod
    def is_command(item):
        return isinstance(item, str) and item.lstrip().startswith('/')

    def is_action(self, item):
        return bool(self._is_action(item))

    def _is_barrier(self, item):
        return self.is_action(item) or self.is_command(item)

    def notify_all(self):
        with self.cond:
            self.cond.notify_all()

    def is_empty(self):
        with self.cond:
            return not self._queue

    def peek_head(self):
        with self.cond:
            return self._queue[0] if self._queue else None

    def has_action(self, action_name):
        with self.cond:
            return any(self.is_action(i) and getattr(i, 'action', None) == action_name for i in self._queue)

    def enqueue(self, item):
        with self.cond:
            self._queue.append(item)
            self.cond.notify_all()

    def get_nowait(self):
        with self.cond:
            if not self._queue:
                raise queue.Empty
            return self._queue.popleft()

    def get(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        with self.cond:
            while not self._queue:
                if deadline is not None and (rem := deadline - time.monotonic()) <= 0:
                    raise queue.Empty
                self.cond.wait(None if deadline is None else rem)
            return self._queue.popleft()

    def set_transcribing(self, active):
        with self.cond:
            self.transcribing_voice = bool(active)
            self.cond.notify_all()

    def prune_composing(self, current=None):
        now_t = self.clock() if current is None else current
        for cid in [k for k, seen in self.composing_clients.items() if now_t - seen >= self.composing_timeout]:
            del self.composing_clients[cid]
        return bool(self.composing_clients)

    def set_composing(self, composing, client_id=None, seq=None):
        with self.cond:
            if self._is_stopping():
                return False
            key = str(client_id or 'default')
            if seq is not None:
                if (prev := self.composing_client_seqs.get(key)) is not None and seq <= prev:
                    return True
                self.composing_client_seqs[key] = seq
            now_t = self.clock()
            if composing:
                self.composing_clients[key] = now_t
            else:
                self.composing_clients.pop(key, None)
            self.prune_composing(now_t)
            self.cond.notify_all()
            return True

    def is_composing(self, *, include_queued=True):
        with self.cond:
            return bool(self.prune_composing() or self.transcribing_voice or self.submission_pending or (include_queued and self._queue))

    def wait_for_complete_expression(self, *, interruptible=False):
        with self.cond:
            while not self._is_stopping():
                if interruptible and self._is_user_stop():
                    return False
                if not self.is_composing(include_queued=False):
                    return True
                self.cond.wait(0.1)
        return False

    def drain_batch(self, first):
        if self._is_barrier(first):
            return [first]
        rows = [first]
        with self.cond:
            while self._queue and not self._is_barrier(self._queue[0]):
                rows.append(self._queue.popleft())
        return rows

    def steer_pending(self):
        return not self.is_command(self.peek_head()) and self.is_composing()

    def preview_steer(self, *, assemble, is_input=None):
        with self.cond:
            if self.is_composing(include_queued=False):
                return None
            rows = []
            for item in self._queue:
                if self._is_barrier(item) or (is_input is not None and not is_input(item)):
                    break
                rows.append(item)
        if not rows:
            return None

        def consume():
            with self.cond:
                for _ in rows:
                    if self._queue:
                        self._queue.popleft()
                self.cond.notify_all()

        return assemble(rows, consume)

    def pop_steer_head(self):
        with self.cond:
            return None if not self._queue or self._is_barrier(self._queue[0]) else self._queue.popleft()


class Hub:
    """Message list, single-lock input queue, and screen-pop bridge shared by the chat loop and HTTP handlers."""

    sticker_library = None
    set_activity = settings_notices.set_activity
    set_glance = settings_notices.set_glance
    set_quiet_hours = settings_notices.set_quiet_hours
    stop_turn = settings_notices.stop_turn
    request_reply = queue_request_reply

    def __init__(self, name, activity, media_root=None, data_root=None, config_root=None):
        self.name, self.activity = name, activity
        self.data_root, self.config_root = Path(data_root) if data_root else ROOT / 'data', Path(config_root) if config_root else ROOT
        self.life_path = self.data_root / 'life-records.json'
        self.started_at, self.last_interaction, self.next_calendar_poll = time.time(), time.monotonic() - 1200, 0.0
        self.chat = self.memory_tools = self.acceptance_limits = self.pending = self.autonomy = self.glance = None
        self.last_client_seen = self.models_view = self.background_running = self.deferred_outputs = None
        self.events, self.last_event_id, self.submit_errors = [], 0, {}
        self.busy, self.stopping, self.stopped, self.ready, self.models_reload_pending = True, False, False, False, False
        self.input_coordinator = InputCoordinator(is_stopping=lambda: self.stopping or self.stopped, is_user_stop=self._interrupt_input_wait, is_action=lambda item: isinstance(item, ChatAction))
        self.cond = self.input_coordinator.cond
        self.background_state = BackgroundRunState(on_change=self.input_coordinator.notify_all)
        self._approval_answer = _NO_ANSWER
        self.screen_pop_cond, self.screen_pop_shell_seen, self.screen_pop_requests = threading.Condition(), 0.0, OrderedDict()
        self.voice_jobs, self.voice_jobs_lock = {}, threading.Lock()
        self.submissions, self.emitted_error_requests = OrderedDict(), OrderedDict()
        self.capability_record, self.current_capabilities = (lambda: None), (lambda: 'Current capabilities are not available.')
        self.runtime_status = lambda: {'state': 'healthy', 'classification': 'healthy', 'message': '运行正常。'}
        self.activity_transition = lambda enabled: self.activity.set(enabled)
        self.media = MediaFiles(media_root)
        for row in self.media.index.values():
            if digest := row.get('submission_digest'):
                self.submissions[row['request_id']] = bytes.fromhex(digest)
                if len(self.submissions) > MAX_SUBMISSIONS:
                    self.submissions.popitem(last=False)

    autonomy_busy = property(lambda self: self.background_state.busy)
    autonomy_interrupted = property(lambda self: self.background_state.interrupted)
    transcribing_voice = property(lambda self: self.input_coordinator.transcribing_voice, lambda self, v: self.input_coordinator.set_transcribing(v))
    submission_pending = property(lambda self: self.input_coordinator.submission_pending, lambda self, v: setattr(self.input_coordinator, 'submission_pending', bool(v)))

    def request_background_interrupt(self):
        self.background_state.request_interrupt()

    def pending_approvals(self):
        return self.chat.pending_approvals.list()

    def decide_pending(self, body):
        item_id, decision = body.get('id'), body.get('decision')
        if not isinstance(item_id, str) or not item_id:
            raise UserError('缺少请求 id。')
        with self.cond:
            if self.stopping or self.stopped:
                raise UserError('服务正在退出。')
            item = (self.chat.pending_approvals.revoke(item_id) if decision == 'revoked'
                    else self.chat.pending_approvals.decide(item_id, decision, apply=lambda r: settings_notices.approve_setting(self, r)))
            settings_notices.approval_decided(self, item, ChatAction)
        return item

    def transcribe_voice(self, media_id):
        with self.media.lock:
            row = self.media.index.get(media_id)
            if not row or row.get('kind') != 'voice':
                return None, '录音不存在或已损坏。'
            path, mime, name = self.media.root / row['filename'], row['mime'], row['filename']
        try:
            raw = path.read_bytes()
        except OSError:
            err = '录音文件无法读取，录音已保留；可以重试识别。'
            self.media.record_voice_result(media_id, '', err)
            return None, err
        transcript, err = voice_output.transcribe_voice(self.config_root, raw, mime, name)
        self.media.record_voice_result(media_id, transcript or '', err or '')
        return transcript, err

    def start_voice_transcription(self, media_id):
        with self.voice_jobs_lock:
            if current := self.voice_jobs.get(media_id):
                return current
            if (media := self.media.info(media_id)) and media.get('transcript'):
                done = threading.Event()
                done.set()
                return done
            if len(self.voice_jobs) >= MAX_ACTIVE_VOICE_TRANSCRIPTIONS:
                self.media.record_voice_result(media_id, '', '语音识别任务较多，录音已保留；可以稍后重试识别。')
                return None
            done = self.voice_jobs[media_id] = threading.Event()

        def run():
            try:
                self.transcribe_voice(media_id)
            finally:
                done.set()
                with self.voice_jobs_lock:
                    if self.voice_jobs.get(media_id) is done:
                        self.voice_jobs.pop(media_id, None)

        threading.Thread(target=run, name='voice-transcription', daemon=True).start()
        return done

    def retry_voice_transcription(self, media_id, timeout=50, *, interruptible=False):
        if not (finished := self.start_voice_transcription(media_id)):
            return None, (self.media.info(media_id) or {}).get('transcription_error') or '语音识别任务较多，请稍后重试。'
        deadline = time.monotonic() + timeout
        while True:
            if interruptible and (self.stopping or self.stopped):
                raise EOFError
            if interruptible and self.chat is not None and self.chat.user_stop.is_set():
                return None, None
            rem = max(0.0, deadline - time.monotonic())
            if finished.wait(min(rem, 0.2) if interruptible else rem):
                if interruptible and (self.stopping or self.stopped):
                    raise EOFError
                if interruptible and self.chat is not None and self.chat.user_stop.is_set():
                    return None, None
                break
            if not interruptible or time.monotonic() >= deadline:
                return None, '语音识别仍在进行；录音已保留，请稍后再看。'
        if not (media := self.media.info(media_id)):
            return None, '录音不存在或已损坏。'
        transcript = (media.get('transcript') or '').strip()
        return transcript or None, (None if transcript else media.get('transcription_error') or '没有识别出文字，录音已保留；可以重试识别。')

    def _chat_input(self, queued, *, preview=False):
        queued = queued if isinstance(queued, ChatInput) else ChatInput(str(queued), None)
        media, complete = queued.media, queued.complete
        if isinstance(media, dict) and media.get('kind') == 'voice':
            transcript, err = (media.get('transcript') or '').strip(), None
            if not transcript:
                self.transcribing_voice = True
                try:
                    transcript, err = self.retry_voice_transcription(media['id'], interruptible=True)
                except EOFError:
                    if not preview:
                        complete(False)
                    raise
                finally:
                    self.transcribing_voice = False
            if not transcript:
                if preview:
                    return None
                complete(False)
                with self.media.lock:
                    if row := self.media.index.get(media.get('id')):
                        row.pop('delivery_error', None)
                        media = dict(row)
                if err and not media.get('transcript') and not media.get('transcription_error'):
                    media['transcription_error'] = err
                self.push('voice_status', '', media=media)
                with self.cond:
                    self.busy = False
                return None
            with self.media.lock:
                media = dict(self.media.index.get(media['id']) or media)
            queued = ChatInput('[voice message] ' + transcript, media, complete, queued.message_id, persisted=queued.persisted, source=queued.source)
            if not preview:
                self.push('voice_status', '', media=media)
        if media and not preview:
            with self.cond:
                self.deferred_outputs = [] if self.deferred_outputs is None else self.deferred_outputs
        return queued

    def _interrupt_input_wait(self):
        return bool(self.chat is not None and (self.chat.user_stop.is_set() or (self.chat.bg and self.chat.bg.should_yield and self.chat.bg.should_yield())))

    def _wait_for_complete_expression(self, *, interruptible=False):
        return self.input_coordinator.wait_for_complete_expression(interruptible=interruptible)

    def _chat_batch(self, first, *, transcribe=True):
        return first if isinstance(first, ChatAction) else self._assemble_chat_batch(self.input_coordinator.drain_batch(first), transcribe=transcribe)

    def _assemble_chat_batch(self, rows, *, consume=None, transcribe=True):
        converted = []
        for row in rows:
            if external_chat_source(source := getattr(row, 'source', None)):
                channel = self.chat.mcp_services.channel(source)
                if not channel or not channel.active():
                    if consume is not None:
                        return None
                    self.chat.cancel_incoming([row.message_id], reason=f'{source}_disabled')
                    self.push('error', f'{source.upper()} 已关闭，这条排队消息未处理。', request_id=row.message_id)
                    continue
                if InputCoordinator.is_command(row) and not channel.command_binding_matches(row.message_id):
                    self.chat.cancel_incoming([row.message_id], reason=f'{source}_binding_changed')
                    self.push('error', f'{source.upper()} 原绑定已变更，这条排队命令未执行。', request_id=row.message_id)
                    continue
            if not transcribe:
                converted.append(row)
            elif (item := self._chat_input(row, preview=consume is not None)) is not None:
                converted.append(item)
            elif consume is not None:
                return None
        if not converted:
            return None
        events = [{'content': str(r), 'message_id': r.message_id, 'media': r.media, 'persisted': r.persisted, 'source': r.source} for r in converted]

        def complete(committed):
            if consume is not None and committed:
                consume()
            try:
                for row in converted:
                    row.complete(committed)
            finally:
                self._flush_outputs()

        last, single = converted[-1], len(converted) == 1
        return ChatInput('\n'.join(map(str, converted)), last.media if single else None, complete, last.message_id, events, persisted=single and last.persisted, source=last.source if single else None)

    def mark_voice_unsent(self, media, error=identity_text('语音没有交给 {character_name}；录音已保留，可以重试识别。', None)):
        if not isinstance(media, dict) or media.get('kind') != 'voice':
            return
        with self.media.lock:
            if row := self.media.index.get(media.get('id')):
                row['request_id'], row['delivery_error'] = 'voice-' + row['id'], error
                row.pop('submission_digest', None)
                row.pop('delivery_pending', None)
                self.submissions.pop(media.get('request_id'), None)
                self.media.rewrite_index()

    def push(self, kind, text, **extra):
        with self.cond:
            self.last_event_id += 1
            eid = self.last_event_id
            self.events.append({'id': eid, 'kind': kind, 'text': text, 'time': now(), **extra})
            if len(self.events) > MAX_LIVE_EVENTS + EVENT_TRIM_SLACK:
                cut = len(self.events) - MAX_LIVE_EVENTS
                self.events[:cut] = [e for e in self.events[:cut] if e['kind'] == 'approval' and e['id'] == self.pending]
            return eid

    def _publish_output(self, text):
        if isinstance(text, SavedBubble):
            row = text.row
            settings_notices.publish_assistant(
                self, row['content'], is_error=False, **({'source': row['source']} if external_chat_source(row.get('source')) else {}),
                **({'time': row['time']} if row.get('time') else {}), **({'has_heart': True} if row.get('has_heart') else {}), **bubble_fields(self, row))
            return
        mid, rid, trace, receipt, body = getattr(text, 'message_id', None), getattr(text, 'request_id', None), getattr(text, 'trace', None), getattr(text, 'receipt', None), str(text)
        if receipt in ('message_processing', 'message_read') and isinstance(mid, str):
            self.push(receipt, '', message_id=mid)
        elif trace in ('thought', 'tool'):
            el = getattr(text, 'elapsed', None)
            self.push('trace', body, trace=trace, **({'request_id': rid} if isinstance(rid, str) else {}), **({'elapsed': el} if isinstance(el, (int, float)) else {}))
        elif getattr(text, 'reset', False):
            self.push('reset', body)
        elif getattr(text, 'is_error', False):
            with self.cond:
                if rid and rid in self.emitted_error_requests:
                    return
                if rid:
                    self.emitted_error_requests[rid] = None
                    if len(self.emitted_error_requests) > MAX_LIVE_EVENTS:
                        self.emitted_error_requests.popitem(last=False)
            self.push('error', body, **({'request_id': rid} if rid else {}))
        elif not (body.startswith('接上了 ') and '输入 /cost 查花费' in body):
            extra = {k: v for k in ('life_id', 'calendar_undo_id') if isinstance(v := getattr(text, k, None), str)}
            if getattr(text, 'calendar_can_remind', False) is True:
                extra['calendar_can_remind'] = True
            self.push('notice', body, **extra)

    def output(self, text):
        with self.cond:
            if self.deferred_outputs is not None:
                self.deferred_outputs.append(text)
                return
        self._publish_output(text)

    def finish_media_submission(self, committed, text, media, request_id, source=None, received=None):
        outcome = settle_submission(self.chat, request_id, committed, media, source, finish_voice=self.media.finish_voice, mark_unsent=self.mark_voice_unsent)
        with self.cond:
            if not outcome.committed:
                self.submissions.pop(request_id, None)
            if outcome.remove_preview:
                self.push('message_removed', '', message_id=request_id)
            elif outcome.media:
                self.push('user', text, media=outcome.media, request_id=request_id, message_id=request_id, source=source, **({'time': received} if received else {}))

    def _flush_outputs(self):
        with self.cond:
            buffered, self.deferred_outputs = self.deferred_outputs or (), None
        for item in buffered:
            self._publish_output(item)

    def input_fn(self, _prompt=''):
        return self._input_fn()

    def _flush_autonomy_messages(self):
        if (chat := self.chat) is None:
            return
        with autonomy_delivery_lock(chat):
            while True:
                with self.cond:
                    if self.chat is not chat or self.stopping or self.stopped or self.is_user_composing():
                        return
                    item = pop_held_autonomy_message(chat)
                if item is None:
                    return
                deliver_held_autonomy_message(chat, *item)

    def _take_chat_input(self, text):
        composing = not (isinstance(text, ChatAction) or InputCoordinator.is_command(text))
        if not isinstance(text, ChatAction):
            self.last_interaction = time.monotonic()
        if composing:
            self._wait_for_complete_expression(interruptible=True)
        with self.cond:
            if self.stopping or self.stopped:
                raise EOFError
            self.busy = True
            stopped = self.chat is not None and self.chat.user_stop.is_set()
        item = self._chat_batch(text, transcribe=not stopped)
        if composing and item is not None:
            orig = item.complete
            item.complete = lambda committed: (orig(committed), committed and self._flush_autonomy_messages())
        return item

    def _input_fn(self):
        with self.cond:
            self.busy, self.ready = False, True
            if self.chat is not None:
                self.chat.user_stop.clear()
        text = None
        while True:
            if text is None:
                try:
                    text = self.input_coordinator.get_nowait()
                except queue.Empty:
                    pass
            if text is not None:
                item, text = self._take_chat_input(text), None
                if item is not None:
                    return item
                if self.chat is not None:
                    self.chat.user_stop.clear()
                continue
            if self.stopping or self.stopped:
                raise EOFError
            self._flush_autonomy_messages()
            if self.chat is not None and not self.is_user_composing() and time.monotonic() >= self.next_calendar_poll:
                self.next_calendar_poll = time.monotonic() + 5
                calendar = user_notices.claim_calendar_work(self.chat, time.monotonic() - self.last_interaction >= 1200)
                with self.cond:
                    if (scheduled := calendar or user_notices.claim_due_scheduled_work(self.chat)) is not None:
                        self.busy = True
                        return ChatAction(*scheduled)
            with self.cond:
                if self.chat is not None and self.input_coordinator.is_empty() and not self.submission_pending and not self.is_user_composing():
                    notices = getattr(self.chat, 'user_notices', None)
                    try:
                        notice, ids = notices.claim_wake() if notices is not None else ('', ())
                    except UserError:
                        ids = ()
                    if ids:
                        self.busy = True
                        return ChatAction('system_notice', (notice, ids))
            if (wake := self.background_state.claim_due(
                    self.input_coordinator, self.glance, self.autonomy, self.activity,
                    stopping=lambda: self.stopping or self.stopped, on_claim=lambda: setattr(self, 'busy', True))) is not None:
                return wake
            try:
                text = self.input_coordinator.get(timeout=0.5)
            except queue.Empty:
                pass

    def request_stop(self):
        with self.cond:
            if self.stopped or self.stopping:
                return 'stopped' if self.stopped else 'stopping'
            self.stopping, self.pending = True, None
            self.background_state.request_interrupt()
            if self.chat is not None and self.busy and not self.autonomy_busy:
                self.chat.user_stop.set()
            self.cond.notify_all()
            return 'accepted'

    def stop(self):
        with self.cond:
            self.stopping, self.stopped, self.pending = True, True, None
            self.background_state.request_interrupt()
            self.background_state.reset_claim()
            self.cond.notify_all()

    def refresh_models(self, reload=False):
        if self.chat is None:
            self.models_view = None
            return None
        self.models_view, self.background_running = self.chat.sync_models(reload=reload, acceptance_limits=self.acceptance_limits)
        return self.models_view

    def _change_models(self, action):
        models = self.chat.cfg.models
        with models.env_lock, models.lock:
            try:
                action(models)
            except SettingsConflict:
                self.refresh_models(reload=True)
                raise
            return self.refresh_models()

    def save_models(self, payload):
        return self._change_models(lambda m: m.save(payload, busy=self.busy or self.autonomy_busy))

    def use_model(self, role, model_id):
        return self._change_models(lambda m: m.use(role, model_id))

    def _enqueue(self, text, media, request_id, persisted, source, received, digest, mid=None):
        complete = lambda committed: self.finish_media_submission(committed, text, media, request_id, source, received)
        if not media:
            self.push('user', text, request_id=request_id, message_id=mid or request_id, source=source, **({'time': received} if received else {}))
        self.emitted_error_requests.pop(request_id, None)
        self.submissions[request_id] = digest
        if len(self.submissions) > MAX_SUBMISSIONS:
            self.submissions.popitem(last=False)
        self.input_coordinator.enqueue(ChatInput(text, media, complete, request_id, persisted=persisted, source=source))

    def submit(self, text, request_id, media_id=None, *, allow_while_busy=True, source=None, received=None):
        media_ids = media_id if isinstance(media_id, list) else ([media_id] if media_id is not None else [])
        if any(not isinstance(m, str) or not MEDIA_ID_PATTERN.fullmatch(m) for m in media_ids):
            return 'media'
        if media_id is not None and text.lstrip().startswith('/'):
            return 'media_command'
        digest = _submission_digest(text, media_ids)
        with self.cond:
            if request_id in self.submissions:
                return 'duplicate' if self.submissions[request_id] == digest else 'conflict'
            if self.stopping or self.stopped:
                return 'stopped'
            if self.submission_pending or (not allow_while_busy and (self.busy or self.autonomy_busy or not self.input_coordinator.is_empty())):
                return 'busy'
            self.submission_pending = True
        try:
            try:
                media = self.media.commit_uploads(media_id, request_id, digest)
            except OSError:
                with self.cond:
                    self.submit_errors[request_id] = '图片或语音文件没能保存到本机。'
                return 'media_storage'
            if media_id is not None and not media:
                return 'media'
            persisted = False
            if self.chat is not None and (external_chat_source(source) or not text.lstrip().startswith('/')):
                try:
                    self.chat.persist_incoming(text, request_id, media, source, **({'received': received} if received else {}))
                    persisted = True
                except (OSError, ValueError, UserError) as exc:
                    with self.cond:
                        self.submit_errors[request_id] = str(exc) if isinstance(exc, UserError) else '消息没能写入本机记录。'
                        while len(self.submit_errors) > 50:
                            self.submit_errors.pop(next(iter(self.submit_errors)))
                    self.mark_voice_unsent(media)
                    return 'media_storage' if media else 'storage'
            with self.cond:
                stopped = self.stopping or self.stopped
                if not stopped:
                    self._enqueue(text, media, request_id, persisted, source, received, digest)
                    if self.autonomy_busy and text.lstrip().startswith('/'):
                        self.background_state.request_interrupt()
                    elif not self.autonomy_busy:
                        self.busy = True
            if stopped:
                if persisted and self.chat is not None and not external_chat_source(source):
                    try:
                        self.chat.fail_incoming([request_id], reason='stopped')
                    except OSError:
                        return 'media_storage'
                return 'stopped'
            return 'accepted'
        finally:
            with self.cond:
                self.submission_pending = False
                self.cond.notify_all()

    def _remove_unreferenced_media(self, media):
        ids = lambda items: {i['id'] for i in items if isinstance(i, dict) and isinstance(i.get('id'), str)}
        album = lambda item: [item, *(item.get('album') or [])] if isinstance(item, dict) else []
        if not (candidates := ids(media if isinstance(media, list) else album(media))):
            return
        for row in self.chat.store.read_incremental(self.chat.path):
            candidates.difference_update(ids([*album(row.get('media')), *(row.get('attachments') or [])]))
        for mid in candidates:
            self.media.discard(mid)

    def publish_virtual_card(self, message_id, card, content=''):
        self.push('message_updated', content or '', message_id=message_id, virtual_card=card)

    def publish_recalled(self, row):
        self.push('message_recalled', '[Message recalled]', message_id=row['message_id'])
        try:
            self._remove_unreferenced_media([row.get('media'), *(row.get('attachments') or [])])
        except (OSError, UserError):
            pass

    def publish_removed(self, rows):
        for row in rows:
            self.push('message_removed', '', message_id=row['message_id'])
            try:
                self._remove_unreferenced_media([row.get('media'), *(row.get('attachments') or [])])
            except (OSError, UserError):
                pass

    def approval(self, prompt):
        with self.cond:
            self._approval_answer, self.pending = _NO_ANSWER, self.push('approval', prompt)
        settings_notices.publish_approval_request(self)
        deadline = time.monotonic() + APPROVAL_WAIT_SECONDS
        with self.cond:
            while self._approval_answer is _NO_ANSWER:
                if self.stopping or self.stopped:
                    self.pending = None
                    return 'cancel'
                if (rem := deadline - time.monotonic()) <= 0:
                    self.pending = None
                    self.push('notice', '审批等待超时，操作没有执行。')
                    return 'timeout'
                self.cond.wait(min(0.5, rem))
            answer, self._approval_answer, self.pending = self._approval_answer, _NO_ANSWER, None
            self.push('notice', '已同意。' if answer == 'y' else '已取消。' if answer == 'cancel' else '已拒绝。')
            return answer

    def answer(self, approval_id, answer):
        with self.cond:
            if self.stopping or self.stopped or approval_id is None or approval_id != self.pending:
                return False
            self.pending, self._approval_answer = None, answer
            self.cond.notify_all()
            return True

    def _prune_composing(self, current=None):
        return self.input_coordinator.prune_composing(current)

    def set_composing(self, composing, client_id=None, seq=None):
        return self.input_coordinator.set_composing(composing, client_id=client_id, seq=seq)

    def is_user_composing(self, *, include_queued=True):
        return self.input_coordinator.is_composing(include_queued=include_queued)

    def steer_pending(self):
        return self.input_coordinator.steer_pending()

    def claim_steer(self, *, wait=True):
        coord = self.input_coordinator
        if coord._is_barrier(coord.peek_head()):
            return None
        if not wait:
            return coord.preview_steer(assemble=lambda rows, consume: self._assemble_chat_batch(rows, consume=consume), is_input=lambda item: isinstance(item, ChatInput))
        if coord.is_composing():
            self._wait_for_complete_expression(interruptible=True)
            if self._interrupt_input_wait():
                return None
        first = coord.pop_steer_head()
        return None if first is None else self._chat_batch(first)

    # ── Screen-pop bridge ──

    def request_screen_pop(self, command, *, request_id=None, call_id=None, autonomy_run_id=None, desktop_unavailable=None):
        result = ({'state': 'failed', 'reason': desktop_unavailable} if desktop_unavailable
                  else self._show_desktop_pop(command, request_id=request_id, call_id=call_id, autonomy_run_id=autonomy_run_id))
        if result.get('reason') not in {'locked', 'unavailable', 'platform', 'probe_failed'} or not self.chat or self.stopping or self.stopped:
            return result
        if not phone_push.send_screen_notice(self.chat.cfg, command['style'], self.chat.store):
            return result
        label = {'popup': '弹窗', 'danmaku': '弹幕'}[command['style']]
        if row := self.chat.user_notices.record_timeline(f'{label}已发手机通知：{command["text"]}', kind='phone_screen_pop'):
            self.push('system', row['content'], time=row['time'], message_id=row['message_id'])
        return {'state': 'phone'}

    def _show_desktop_pop(self, command, *, request_id, call_id, autonomy_run_id):
        with self.screen_pop_cond:
            shell_deadline = time.monotonic() + 2.0
            while time.monotonic() < shell_deadline and time.monotonic() - self.screen_pop_shell_seen > 2.5:
                if self.stopping or self.stopped:
                    return {'state': 'failed', 'reason': 'unavailable'}
                self.screen_pop_cond.wait(min(0.25, shell_deadline - time.monotonic()))
            if time.monotonic() - self.screen_pop_shell_seen > 2.5:
                return {'state': 'failed', 'reason': 'unavailable'}
            pop_id = secrets.token_hex(16)
            entry = {'id': pop_id, 'command': {**command, 'id': pop_id, 'name': self.name}, 'request_id': request_id, 'call_id': call_id,
                     'autonomy_run_id': autonomy_run_id, 'style': command['style'], 'expected': command['count'] if command['style'] == 'popup' else None,
                     'created': time.monotonic(), 'shown': False, 'failure': None, 'cancelled': False, 'events': set(), 'completed': set()}
            self.screen_pop_requests[pop_id] = entry
            deadline = time.monotonic() + 8.0
            while not entry['failure'] and not entry['shown']:
                if (rem := deadline - time.monotonic()) <= 0 or time.monotonic() - self.screen_pop_shell_seen > 3.0:
                    entry['cancelled'] = True
                    self.screen_pop_cond.notify_all()
                    return {'state': 'failed', 'reason': 'unavailable'}
                self.screen_pop_cond.wait(min(0.25, rem))
            return {'state': 'failed', 'reason': entry['failure']} if entry['failure'] else {'state': 'shown', 'style': entry['style']}

    def next_screen_pop(self):
        with self.screen_pop_cond:
            current = self.screen_pop_shell_seen = time.monotonic()
            for pid, e in list(self.screen_pop_requests.items()):
                if (e.get('terminal_at') is not None and current - e['terminal_at'] > 60) or (e['cancelled'] and current - e['created'] > 60):
                    self.screen_pop_requests.pop(pid, None)
            pending = [e for e in self.screen_pop_requests.values() if not e['shown'] and not e['cancelled'] and not e['failure']]
            if pending:
                from veil.windows.screen_pop import screen_state
                safe, _, reason = screen_state()
                if not safe:
                    for e in pending:
                        e['failure'] = reason
                    pending = []
            self.screen_pop_cond.notify_all()
            return [{'id': e['id']} for e in pending[:16]]

    def claim_screen_pop(self, pop_id):
        with self.screen_pop_cond:
            e = self.screen_pop_requests.get(pop_id)
            if not e or e['shown'] or e['cancelled'] or e['failure'] or time.monotonic() - e['created'] > 8.0 or self.stopping or self.stopped:
                return None
            from veil.windows.screen_pop import screen_state
            safe, fullscreen, reason = screen_state()
            if not safe:
                e['failure'] = reason
                self.screen_pop_cond.notify_all()
                return None
            if fullscreen and e['style'] == 'popup':
                e['style'], e['expected'] = 'danmaku', None
                e['command'].update(style='danmaku', count=1)
            return dict(e['command'])

    def record_screen_pop_event(self, body):
        pop_id, event = body.get('id'), body.get('event')
        if not isinstance(pop_id, str) or not re.fullmatch(r'[0-9a-f]{32}', pop_id) or event not in ('shown', 'dismissed', 'finished'):
            return False
        with self.screen_pop_cond:
            e = self.screen_pop_requests.get(pop_id)
            if not e or e['cancelled'] or e['failure'] or not self.chat:
                return False
            if event == 'shown':
                style, total = body.get('style'), body.get('total')
                maximum = e['command']['count'] if style == 'popup' else 32
                if style != e['style'] or isinstance(total, bool) or not isinstance(total, int) or not 1 <= total <= maximum or (style == 'popup' and total != e['command']['count']):
                    return False
                if e['shown']:
                    return e['expected'] == total
                if time.monotonic() - e['created'] > 8.0:
                    return False
                event_total, item = total, None
            else:
                item = body.get('item')
                if not e['shown'] or event != ('dismissed' if e['style'] == 'popup' else 'finished') or isinstance(item, bool) or not isinstance(item, int) or not 1 <= item <= e['expected']:
                    return False
                if (event, item) in e['events']:
                    return True
                event_total = e['expected']
            row = {'request_id': e['request_id'], 'call_id': e['call_id'], 'tool': 'screen_pop', 'path': e['style'], 'state': '成功',
                   'time': now(), 'screen_pop_event': event, 'screen_pop_style': e['style'], 'screen_pop_total': event_total,
                   **({'screen_pop_item': item} if item is not None else {}), **({'autonomy_run_id': e['autonomy_run_id']} if e['autonomy_run_id'] else {})}
            if event == 'shown':
                from veil.brain.recent_experiences import record_screen_message
                try:
                    record_screen_message(self.chat.store, self.chat.cfg, call_id=e['call_id'] or pop_id, text=e['command']['text'], style=e['style'], stamp=row['time'], run_id=e['autonomy_run_id'])
                except (OSError, UserError):
                    pass
                row.update(call_id=row['call_id'] or pop_id, screen_pop_text=e['command']['text'])
            append_tool_receipt(self.chat.store, self.chat.cfg.id, row)
            self._tool_activity_cache = None
            if event == 'shown':
                e['shown'], e['expected'], cfg, store = True, event_total, self.chat.cfg, self.chat.store
            else:
                e['events'].add((event, item))
                e['completed'].add(item)
                if len(e['completed']) >= e['expected']:
                    e['terminal_at'] = time.monotonic()
            self.screen_pop_cond.notify_all()
        if event == 'shown':
            receipt = visible_tool_timeline([row], '')[0]
            eid = self.push('system', receipt['content'], time=receipt['time'], message_id=receipt['message_id'])
            phone_push.notify(cfg, row['screen_pop_style'], store=store, view=(self, eid))
        return True

    def events_after(self, after):
        with self.cond:
            return self.events[bisect.bisect_right(self.events, after, key=lambda e: e['id']):]

    def snapshot(self, after, *, compact=False, context='full'):
        notices = getattr(self.chat, 'user_notices', None)
        jobs, agents = getattr(notices, 'host_jobs', None), getattr(notices, 'subagents', None)
        with self.cond:
            data = {'events': self.events_after(after), 'busy': self.busy and not self.autonomy_busy,
                    'transcribing_voice': self.transcribing_voice, 'stopping': self.stopping and not self.stopped,
                    'stopped': self.stopped, 'started_at': self.started_at, 'pending': self.pending, 'ready': self.ready,
                    'active_background_jobs': jobs.active_count() if jobs else 0, 'active_subagents': agents.active_count() if agents else 0}
        data['events'] = project_timeline_quotes(self.chat, data['events'])
        if compact:
            return data
        tools = activity_view.tool_activity_snapshot(self)
        lock = getattr(getattr(getattr(self.chat, 'cfg', None), 'models', None), 'lock', None)
        if lock is not None and not lock.acquire(blocking=False):
            caps = getattr(self, '_current_capabilities_cache', None)
        else:
            try:
                caps = self._current_capabilities_cache = self.current_capabilities()
            finally:
                if lock is not None:
                    lock.release()
        data.update(settings_notices.chat_status(self))
        for ctrl in (self.autonomy, self.glance):
            if ctrl:
                data.update(ctrl.status())
        data.update(name=self.name, activity_enabled=self.activity.enabled(), current_capabilities=caps,
                    capability_record=self.capability_record(), tool_activity=tools[0], models=self.models_view,
                    **identity_names(getattr(self.chat, 'cfg', None)))
        if context == 'full':
            data['live_context'] = activity_view.live_context(self, tools)
        elif context == 'voice':
            data['voice_style'] = activity_view.voice_style_view(self.chat)
        return data


def create_local_server(hub, token, port):
    server = Listener(('127.0.0.1', port), LocalRequestHandler)
    server.hub, server.token, server.gateway_token = hub, token, secrets.token_urlsafe(24)
    return server


def start_server(hub, token, port):
    server = create_local_server(hub, token, port)
    hub.game_port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def serve_chat(chat, hub, acceptance=False):
    hub.chat = chat
    hub.activity.bind(chat)
    files = chat.files
    has_lab = getattr(files, 'host_ready', False) and callable(getattr(files, 'read_lab_attachment', None))
    chat.bind_channel_hooks(
        message_receipt_output=hub.output, sticker_library=hub.sticker_library, claim_steer=hub.claim_steer, steer_pending=hub.steer_pending,
        wait_for_composer=lambda: hub._wait_for_complete_expression(interruptible=True), screen_pop_handler=hub.request_screen_pop,
        virtual_card_changed=hub.publish_virtual_card, message_recalled=hub.publish_recalled, message_removed=hub.publish_removed,
        activity_enabled=hub.activity.enabled, attachment_reader=files.read_lab_attachment if has_lab else None,
        attachment_saver=hub.media.save_attachment if has_lab else None, attachment_discarder=hub._remove_unreferenced_media if has_lab else None,
    )
    if getattr(chat.cfg, 'models', None) is not None:
        hub.refresh_models()
    if getattr(files, 'lab', None) is not None:
        from veil.life.lab_games import LabGames
        from veil.tools.tools_agent import attach_game_tool
        hub.game_manager = LabGames(files.workspace, hub.game_port, files.lab.name)
        attach_game_tool(chat.tools, hub.game_manager)
    if hasattr(chat, 'refresh_tool_inventory'):
        chat.refresh_tool_inventory()
    settings_notices.connect_approval_timeline(hub, chat, hub.publish_removed)
    settings_notices.start_maintenance(hub)
    restore_chat_timeline(hub, chat)
    completed_voice = {m['media'].get('id') for m in chat.store.read_incremental(chat.path) if isinstance(m.get('media'), dict) and m['media'].get('kind') == 'voice'}
    hub.media.discard_unsent_voice(completed_voice)
    incoming = chat.recover_uncommitted_incoming() if hasattr(chat, 'recover_uncommitted_incoming') else ()
    tracked_voice = completed_voice | {r['media']['id'] for r in incoming if r.get('media')}
    for media in hub.media.index.values():
        if media.get('kind') == 'voice' and media['id'] not in tracked_voice and media.get('delivery_pending'):
            hub.push('user', media.get('transcript') or '', time=now(), history=True, media=dict(media))
    for row in incoming:
        mid, text, media = row.get('message_id'), row.get('content') or '', row.get('media')
        mids = [i['id'] for i in [media, *((media or {}).get('album') or [])] if isinstance(i, dict) and isinstance(i.get('id'), str)]
        hub._enqueue(text, media, row.get('request_id') or mid, True, row.get('source'), row.get('time'), _submission_digest(text, mids), mid)
        hub.busy = True
    hub.autonomy, hub.glance = (None, None) if acceptance else (AutonomyController(chat, hub), GlanceController(chat, hub))
    if hub.autonomy is not None:
        hub.autonomy.glance = hub.glance
    hub.capability_record = lambda: chat_tools.capability_history_record(chat)
    hub.activity_transition = lambda enabled: chat_tools.set_activity_enabled(chat, hub.activity, enabled)
    chat.bind_channel_hooks(glance_enabled=hub.glance.enabled if hub.glance is not None else (lambda: False))
    hub.current_capabilities = lambda: chat_tools.current_capability_snapshot(chat)
    if chat.runtime_monitor:
        hub.runtime_status = lambda: chat.runtime_monitor.snapshot(chat.long_tasks, chat.files)
    from veil.integrations.qq_adapter import bind_qq
    bind_qq(hub, chat)
    try:
        run_chat(chat, input_fn=hub.input_fn, output=hub.output, drop=lambda: False,
                 activity=hub.activity, autonomy=None if acceptance else hub.autonomy, start_notes=not acceptance)
    finally:
        hub.request_stop()


def save_startup_error(path, message):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(message, encoding='utf-8')
    except OSError:
        pass


def save_crash_traceback(path, tb_text):
    try:
        from veil.system import diagnostics
        if safe := diagnostics.redact_text(tb_text or '')[-4000:].strip():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(safe, encoding='utf-8')
    except Exception as exc:
        logger.warning('Could not save redacted service traceback (%s)', type(exc).__name__)


def main(argv=None):
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    p = argparse.ArgumentParser(description='VEIL 本机聊天服务（桌面版后端）')
    p.add_argument('--character', default='peter')
    p.add_argument('--port', type=int, default=0)
    for flag, kw in (('--no-browser', {'action': 'store_true'}), ('--config-root', {'default': ''}), ('--data-dir', {'default': ''}), ('--acceptance', {'action': 'store_true'})):
        p.add_argument(flag, help=argparse.SUPPRESS, **kw)
    args = p.parse_args(argv)
    if args.acceptance and (not args.config_root or not args.data_dir):
        p.error('--acceptance requires --config-root and --data-dir')
    config_root, data_dir = Path(args.config_root).resolve() if args.config_root else ROOT, Path(args.data_dir).resolve() if args.data_dir else ROOT / 'data'
    if args.acceptance and (config_root == ROOT or data_dir == (ROOT / 'data').resolve()):
        p.error('--acceptance must not use the formal config or data directory')
    hub = token = server = None
    endpoint_path, error_path = data_dir / 'web_service.json', data_dir / 'web_service_error.txt'
    try:
        store = Store(data_dir)
        with store.lock():
            limits = (Decimal('2'), Decimal('20')) if args.acceptance else None
            overrides = dict(memory={}, voice=None, windows_observation=None, windows_interaction=None, screen_pop=None, glance=None) if args.acceptance else {}
            cfg, budget = load_chat_profile(config_root, store, args.character, acceptance_limits=limits, **overrides)
            connect, use_memory = prepare_chat(config_root, cfg, store, budget)
            activity = ActivityState(store.root / cfg.id / 'resident-state.json')
            from veil.chat.stickers import StickerLibrary
            from veil.system.runtime_monitor import RuntimeMonitor
            runtime_monitor = RuntimeMonitor(store, cfg.id, activity.enabled)
            hub = Hub(cfg.name, activity, media_root=store.root / cfg.id / 'media', data_root=data_dir, config_root=config_root)
            if cfg.memory and cfg.memory.get('enabled') and not use_memory:
                hub.push('notice', '模型还没有选择，记忆后台暂未启动；请在设置里选择模型后重启。')
            hub.acceptance_limits, hub.sticker_library, token = limits, StickerLibrary(store.root / 'stickers'), secrets.token_urlsafe(24)
            try:
                server = start_server(hub, token, args.port)
            except OSError:
                raise UserError('网页服务未能启动；请稍后重试。')
            save_endpoint(endpoint_path, server.server_address[1], token, server.gateway_token)
            failed = False
            try:
                with connect(approval=hub.approval, output=hub.output, runtime_monitor=runtime_monitor) as chat:
                    hub.memory_tools = chat.memory_tools
                    serve_chat(chat, hub, acceptance=args.acceptance)
            except UserError as exc:
                hub.push('error', str(exc))
                save_startup_error(error_path, str(exc))
                failed = True
            finally:
                if hub.chat is not None:
                    hub.chat.mcp_services.close()
                hub.stop()
                time.sleep(1.5)
        return 1 if failed else 0
    except UserError as exc:
        if hub:
            hub.push('error', str(exc))
            time.sleep(1.5)
        if token:
            clear_endpoint(endpoint_path, token)
        print(str(exc))
        save_startup_error(error_path, str(exc))
    except ImportError:
        save_startup_error(error_path, msg := '缺少运行依赖，请先按 README 完成安装。')
        print(msg)
    except (OSError, UnicodeError):
        save_startup_error(error_path, msg := '本机文件无法读写，已停止；请检查磁盘空间和文件权限。')
        print(msg)
    except (KeyboardInterrupt, EOFError):
        if hub:
            hub.stop()
        return 0
    except Exception as exc:
        import traceback
        logger.exception('VEIL desktop service stopped unexpectedly')
        save_startup_error(error_path, f'后台异常 {type(exc).__name__}: {str(exc)[:300]}')
        save_crash_traceback(data_dir / 'web_service_traceback.txt', traceback.format_exc())
    finally:
        if server:
            if hub:
                hub.stop()
            server.shutdown()
            server.server_close()
        if token:
            clear_endpoint(endpoint_path, token)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
