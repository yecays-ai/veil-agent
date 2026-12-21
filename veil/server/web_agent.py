"""Local browser front end for the same chat loop the terminal uses."""
import argparse
import bisect
from collections import OrderedDict
from decimal import Decimal
import hashlib
import logging
from pathlib import Path
import queue
import secrets
import sys
import threading
import time

from veil.autonomy.autonomy import AutonomyController, GlanceController
from veil.chat import chat_search, tool_schemas as chat_tools, voice_output
from veil.chat.attachment_utils import MEDIA_ID_PATTERN, MediaFiles
from veil.chat.session import run_chat
from veil.core.agent_types import (
    AUTONOMY_WAKE, GLANCE_WAKE, SavedBubble, UserError, external_chat_source, identity_names, identity_text, now,
)
from veil.core.budget import ActivityState
from veil.core.model_settings import SettingsError
from veil.core.veil_agent import load_chat_profile, prepare_chat
from veil.paths import PROJECT_ROOT as ROOT
from veil.server import settings_notices
from veil.server.chat_timeline import (
    ChatAction, bubble_fields, project_timeline_quotes, queue_request_reply, restore_chat_timeline,
)
from veil.server.hub_screen_pop import ScreenPopMixin
from veil.server.local_http import Listener, LocalRequestHandler, clear_endpoint, save_endpoint
from veil.system.ledger_recovery import Store
from veil.tools import user_notices

MAX_ACTIVE_VOICE_TRANSCRIPTIONS = 4
MAX_SUBMISSIONS = 1024
MAX_LIVE_EVENTS = 5000
EVENT_TRIM_SLACK = 500
TYPING_GRACE_SECONDS = 2.0
TYPING_MAX_WAIT_SECONDS = 90.0
TYPING_TOTAL_MAX_WAIT_SECONDS = 240.0
APPROVAL_WAIT_SECONDS = 600
logger = logging.getLogger(__name__)


class ChatInput(str):
    def __new__(cls, text, media, complete=None, message_id=None, user_events=None, persisted=False, source=None):
        value = super().__new__(cls, text)
        value.media, value.complete = media, complete or (lambda _committed: None)
        value.message_id, value.user_events, value.persisted, value.source = message_id, user_events, persisted, source
        return value


class Hub(ScreenPopMixin):
    """Message list shared by the chat loop (main thread) and HTTP handlers."""

    sticker_library = None

    def __init__(self, name, activity, media_root=None, data_root=None, config_root=None):
        self.name, self.activity = name, activity
        self.data_root = Path(data_root) if data_root else ROOT / 'data'
        self.config_root = Path(config_root) if config_root else ROOT
        self.life_path = self.data_root / 'life-records.json'
        self.started_at, self.last_interaction, self.next_calendar_poll = time.time(), time.monotonic() - 1200, 0.0
        self.chat = self.memory_tools = self.acceptance_limits = self.pending = self.autonomy = self.glance = None
        self.last_client_seen = self.models_view = self.background_running = self.deferred_outputs = None
        self.events, self.last_event_id, self.submit_errors = [], 0, {}
        self.busy, self.stopping, self.stopped, self.ready = True, False, False, False
        self.transcribing_voice = self.submission_pending = self.models_reload_pending = self.autonomy_busy = False
        self.cond, self.screen_pop_cond = threading.Condition(), threading.Condition()
        self.inbox, self.answers = queue.Queue(), queue.Queue()
        self.screen_pop_shell_seen, self.screen_pop_requests = 0.0, OrderedDict()
        self.voice_jobs, self.voice_jobs_lock = {}, threading.Lock()
        self.voice_job_slots = threading.BoundedSemaphore(MAX_ACTIVE_VOICE_TRANSCRIPTIONS)
        self.submissions, self.emitted_error_requests = OrderedDict(), OrderedDict()
        self.composing_clients, self.composing_client_seqs = {}, {}
        self.autonomy_interrupted = threading.Event()
        self.capability_record = lambda: None
        self.current_capabilities = lambda: 'Current capabilities are not available.'
        self.runtime_status = lambda: {'state': 'healthy', 'classification': 'healthy', 'message': '运行正常。'}
        self.activity_transition = lambda enabled: self.activity.set(enabled)
        self.media = MediaFiles(media_root)
        for row in self.media.index.values():
            if digest := row.get('submission_digest'):
                self.submissions[row['request_id']] = bytes.fromhex(digest)
                if len(self.submissions) > MAX_SUBMISSIONS:
                    self.submissions.popitem(last=False)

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
                    else self.chat.pending_approvals.decide(item_id, decision, apply=lambda row: settings_notices.approve_setting(self, row)))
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
            error = '录音文件无法读取，录音已保留；可以重试识别。'
            self.media.record_voice_result(media_id, '', error)
            return None, error
        transcript, error = voice_output.transcribe_voice(self.config_root, raw, mime, name)
        self.media.record_voice_result(media_id, transcript or '', error or '')
        return transcript, error

    def start_voice_transcription(self, media_id):
        with self.voice_jobs_lock:
            if current := self.voice_jobs.get(media_id):
                return current
            media = self.media.info(media_id)
            if media and media.get('transcript'):
                done = threading.Event()
                done.set()
                return done
            if not self.voice_job_slots.acquire(blocking=False):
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
                self.voice_job_slots.release()

        threading.Thread(target=run, name='voice-transcription', daemon=True).start()
        return done

    def retry_voice_transcription(self, media_id, timeout=50, *, interruptible=False):
        finished = self.start_voice_transcription(media_id)
        if not finished:
            media = self.media.info(media_id)
            return None, (media or {}).get('transcription_error') or '语音识别任务较多，请稍后重试。'
        deadline = time.monotonic() + timeout
        while True:
            if interruptible and (self.stopping or self.stopped):
                raise EOFError
            if interruptible and self.chat is not None and self.chat.user_stop.is_set():
                return None, None
            remaining = max(0, deadline - time.monotonic())
            done = finished.wait(min(remaining, 0.2) if interruptible else remaining)
            if interruptible and (self.stopping or self.stopped):
                raise EOFError
            if interruptible and self.chat is not None and self.chat.user_stop.is_set():
                return None, None
            if done:
                break
            if not interruptible or time.monotonic() >= deadline:
                return None, '语音识别仍在进行；录音已保留，请稍后再看。'
        media = self.media.info(media_id)
        if not media:
            return None, '录音不存在或已损坏。'
        transcript = (media.get('transcript') or '').strip()
        return transcript or None, (None if transcript else media.get('transcription_error') or '没有识别出文字，录音已保留；可以重试识别。')

    def _chat_input(self, queued, *, preview=False):
        if not isinstance(queued, ChatInput):
            queued = ChatInput(str(queued), None)
        media, complete = queued.media, queued.complete
        if isinstance(media, dict) and media.get('kind') == 'voice':
            transcript = (media.get('transcript') or '').strip()
            error = None
            if not transcript:
                self.transcribing_voice = True
                try:
                    transcript, error = self.retry_voice_transcription(media['id'], interruptible=True)
                except EOFError:
                    if not preview:
                        complete(False)
                    raise
                finally:
                    with self.cond:
                        self.transcribing_voice = False
                        self.cond.notify_all()
            with self.media.lock:
                media = dict(self.media.index.get(media['id']) or media)
            if not transcript:
                if preview:
                    return None
                if complete:
                    complete(False)
                with self.media.lock:
                    if row := self.media.index.get(media.get('id')):
                        row.pop('delivery_error', None)
                        media = dict(row)
                # The waiter only reports a timeout; the worker owns the durable result.
                if error and not media.get('transcript') and not media.get('transcription_error'):
                    media['transcription_error'] = error
                self.push('voice_status', '', media=media)
                with self.cond:
                    self.busy = False
                return None
            queued = ChatInput('[voice message] ' + transcript, media, complete, queued.message_id,
                               persisted=queued.persisted, source=queued.source)
            if not preview:
                self.push('voice_status', '', media=media)
        if media and not preview:
            with self.cond:
                if self.deferred_outputs is None:
                    self.deferred_outputs = []
        return queued

    @staticmethod
    def _is_command(item):
        return isinstance(item, str) and item.lstrip().startswith('/')

    def _wait_for_complete_expression(self, *, interruptible=False):
        started = arrived = time.monotonic()
        queued = None
        with self.cond:
            while not (self.stopping or self.stopped):
                if interruptible and self.chat is not None and self.chat.user_stop.is_set():
                    return
                current = time.monotonic()
                with self.inbox.mutex:
                    if len(self.inbox.queue) != queued:
                        queued, arrived = len(self.inbox.queue), current
                    head = self.inbox.queue[0] if self.inbox.queue else None
                if isinstance(head, ChatAction) or (head is not None and self._is_command(head)):
                    return
                if current - arrived >= TYPING_GRACE_SECONDS and not self._prune_composing(current) and not self.transcribing_voice:
                    return
                if current - started >= TYPING_TOTAL_MAX_WAIT_SECONDS:
                    self.composing_clients.clear()
                    return
                self.cond.wait(0.1)

    def _chat_batch(self, first):
        if isinstance(first, ChatAction):
            return first
        rows = [first]
        while not self._is_command(first):
            with self.inbox.mutex:
                if not self.inbox.queue or isinstance(self.inbox.queue[0], ChatAction) or self._is_command(self.inbox.queue[0]):
                    break
                item = self.inbox.queue.popleft()
                self.inbox.not_full.notify()
            rows.append(item)
        return self._assemble_chat_batch(rows)

    def _assemble_chat_batch(self, rows, *, consume=None):
        allowed = []
        for row in rows:
            source = getattr(row, 'source', None)
            if external_chat_source(source):
                channel = self.chat.mcp_services.channel(source)
                if not channel or not channel.active():
                    if consume is not None:
                        return None
                    self.chat.cancel_incoming([row.message_id], reason=f'{source}_disabled')
                    self.push('error', f'{source.upper()} 已关闭，这条排队消息未处理。', request_id=row.message_id)
                    continue
                if self._is_command(row) and not channel.command_binding_matches(row.message_id):
                    self.chat.cancel_incoming([row.message_id], reason=f'{source}_binding_changed')
                    self.push('error', f'{source.upper()} 原绑定已变更，这条排队命令未执行。', request_id=row.message_id)
                    continue
            allowed.append(row)
        converted = []
        for row in allowed:
            if (item := self._chat_input(row, preview=consume is not None)) is not None:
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
        return ChatInput('\n'.join(map(str, converted)), last.media if single else None, complete,
                         last.message_id, events, persisted=single and last.persisted, source=last.source if single else None)

    def mark_voice_unsent(self, media, error=identity_text('语音没有交给 {character_name}；录音已保留，可以重试识别。', None)):
        if not isinstance(media, dict) or media.get('kind') != 'voice':
            return
        with self.media.lock:
            if row := self.media.index.get(media.get('id')):
                row['request_id'] = 'voice-' + row['id']
                for k in ('submission_digest', 'delivery_pending'):
                    row.pop(k, None)
                row['delivery_error'] = error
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
                self, row['content'], is_error=False,
                **({'source': row['source']} if external_chat_source(row.get('source')) else {}),
                **({'time': row['time']} if row.get('time') else {}),
                **({'has_heart': True} if row.get('has_heart') else {}), **bubble_fields(self, row))
            return
        mid, rid, trace = getattr(text, 'message_id', None), getattr(text, 'request_id', None), getattr(text, 'trace', None)
        receipt, is_error, reset = getattr(text, 'receipt', None), getattr(text, 'is_error', False), getattr(text, 'reset', False)
        elapsed = getattr(text, 'elapsed', None)
        life_id, undo_id, can_remind = getattr(text, 'life_id', None), getattr(text, 'calendar_undo_id', None), getattr(text, 'calendar_can_remind', False)
        body = str(text)
        if receipt in ('message_processing', 'message_read') and isinstance(mid, str):
            self.push(receipt, '', message_id=mid)
        elif trace in ('thought', 'tool'):
            self.push('trace', body, trace=trace, **({'request_id': rid} if isinstance(rid, str) else {}),
                      **({'elapsed': elapsed} if isinstance(elapsed, (int, float)) else {}))
        elif reset:
            self.push('reset', body)
        elif is_error:
            with self.cond:
                if rid and rid in self.emitted_error_requests:
                    return
                if rid:
                    self.emitted_error_requests[rid] = None
                    if len(self.emitted_error_requests) > MAX_LIVE_EVENTS:
                        self.emitted_error_requests.popitem(last=False)
            self.push('error', body, **({'request_id': rid} if rid else {}))
        elif not (body.startswith('接上了 ') and '输入 /cost 查花费' in body):
            self.push('notice', body, **({'life_id': life_id} if isinstance(life_id, str) else {}),
                      **({'calendar_undo_id': undo_id} if isinstance(undo_id, str) else {}),
                      **({'calendar_can_remind': True} if can_remind is True else {}))

    def output(self, text):
        with self.cond:
            if self.deferred_outputs is not None:
                self.deferred_outputs.append(text)
                return
        self._publish_output(text)

    def finish_media_submission(self, committed, text, media, request_id, source=None, received=None):
        local_photo = isinstance(media, dict) and media.get('kind') != 'voice' and not external_chat_source(source)
        if local_photo and not committed and self.chat is not None:
            committed = any(row.get('message_id') == request_id and row.get('role') == 'user'
                            for row in reversed(self.chat.store.read_incremental(self.chat.path)))
        if not committed:
            self.mark_voice_unsent(media)
            if self.chat is not None and request_id:
                self.chat.fail_incoming([request_id], reason='submission_uncommitted')
            with self.cond:
                self.submissions.pop(request_id, None)
                if local_photo:
                    self.push('message_removed', '', message_id=request_id)
        elif isinstance(media, dict) and media.get('kind') == 'voice':
            media = self.media.finish_voice(media)
        with self.cond:
            if committed and media:
                self.push('user', text, media=media, request_id=request_id, message_id=request_id, source=source, **({'time': received} if received else {}))

    def _flush_outputs(self):
        with self.cond:
            buffered, self.deferred_outputs = self.deferred_outputs or (), None
        for item in buffered:
            self._publish_output(item)

    def input_fn(self, _prompt=''):
        return self._input_fn()

    def _flush_autonomy_messages(self):
        with self.cond:
            if self.chat is not None and not (self.stopping or self.stopped or self.is_user_composing()):
                from veil.chat.delivery import flush_autonomy_messages
                flush_autonomy_messages(self.chat)

    def _take_chat_input(self, text):
        composing = not (isinstance(text, ChatAction) or self._is_command(text))
        if not isinstance(text, ChatAction):
            self.last_interaction = time.monotonic()
        if composing:
            self._wait_for_complete_expression()
        with self.cond:
            if self.stopping or self.stopped:
                raise EOFError
            if self.chat is not None:
                self.chat.user_stop.clear()
            self.busy = True
        item = self._chat_batch(text)
        if composing and item is not None:
            def publish_after_input(committed, complete=item.complete):
                complete(committed)
                if committed:
                    self._flush_autonomy_messages()
            item.complete = publish_after_input
        return item

    def _input_fn(self):
        with self.cond:
            self.busy, self.ready = False, True
        text = None
        while True:
            if text is None:
                try:
                    text = self.inbox.get_nowait()
                except queue.Empty:
                    pass
            if text is not None:
                item, text = self._take_chat_input(text), None
                if item is not None:
                    return item
                continue
            if self.stopping or self.stopped:
                raise EOFError
            self._flush_autonomy_messages()
            if self.chat is not None and time.monotonic() >= self.next_calendar_poll:
                self.next_calendar_poll = time.monotonic() + 5
                calendar = user_notices.claim_calendar_work(self.chat, time.monotonic() - self.last_interaction >= 1200)
                with self.cond:
                    if (scheduled := calendar or user_notices.claim_due_scheduled_work(self.chat)) is not None:
                        self.busy = True
                        return ChatAction(*scheduled)
            with self.cond:
                if self.chat is not None and self.inbox.empty() and not self.submission_pending and not self.is_user_composing():
                    notices = getattr(self.chat, 'user_notices', None)
                    try:
                        notice, ids = notices.claim_wake() if notices is not None else ('', ())
                    except UserError:
                        ids = ()
                    if ids:
                        self.busy = True
                        return ChatAction('system_notice', (notice, ids))
            for ctrl, wake, need_act in ((self.glance, GLANCE_WAKE, False), (self.autonomy, AUTONOMY_WAKE, True)):
                if ctrl is None:
                    continue
                composing = self.is_user_composing()
                if (not need_act and composing) or not (ctrl.due(allow_periodic=not composing) if need_act else ctrl.due()):
                    continue
                with self.cond:
                    composing = self.is_user_composing()
                    if (not self.stopping and not self.stopped and self.inbox.empty() and not self.submission_pending
                            and (self.activity.enabled() if need_act else not composing)
                            and (ctrl.claim_due(allow_periodic=not composing) if need_act else ctrl.claim_due())):
                        self.autonomy_busy = self.busy = True
                        self.autonomy_interrupted.clear()
                        return wake
            try:
                text = self.inbox.get(timeout=0.5)
            except queue.Empty:
                pass

    def request_stop(self):
        with self.cond:
            if self.stopped:
                return 'stopped'
            if self.stopping:
                return 'stopping'
            self.stopping, self.pending = True, None
            self.autonomy_interrupted.set()
            if self.chat is not None and self.busy and not self.autonomy_busy:
                self.chat.user_stop.set()
            self.cond.notify_all()
            return 'accepted'

    def stop(self):
        with self.cond:
            self.stopping = self.stopped = True
            self.pending = None
            self.autonomy_interrupted.set()
            self.cond.notify_all()

    set_activity = settings_notices.set_activity
    set_glance = settings_notices.set_glance
    set_quiet_hours = settings_notices.set_quiet_hours
    stop_turn = settings_notices.stop_turn
    request_reply = queue_request_reply

    def _sync_chat_model(self):
        models = getattr(getattr(self.chat, 'cfg', None), 'models', None)
        if models is None or models.revision == self.chat.cfg.model_revision:
            return
        with models.env_lock, models.lock:
            if (after := models.startup_choice('peter')) is not None:
                self.chat.sync_chat_model(after)

    def refresh_models(self, reload=False):
        models = getattr(getattr(self.chat, 'cfg', None), 'models', None)
        if models is None:
            self.models_view = None
            return None
        if reload:
            models.reload()
        budget = getattr(self.chat, 'budget', None)
        if budget is not None and getattr(budget, 'model_settings', None) is None and hasattr(budget, 'bind_model_settings'):
            budget.bind_model_settings(models, acceptance_limits=self.acceptance_limits)
        self._sync_chat_model()
        view = models.public()
        bg = models.startup_choice('background')
        self.background_running = bg[0] if bg else None
        self.chat.cfg.background_provider = bg[2] if bg else None
        view.update(background_running=self.background_running, background_restart=False)
        self.models_view = view
        return view

    def _change_models(self, action):
        models = self.chat.cfg.models
        try:
            with models.env_lock, models.lock:
                action(models)
        except SettingsError as exc:
            if '另一个进程' in str(exc):
                self.refresh_models(reload=True)
            raise
        return self.refresh_models()

    def save_models(self, payload):
        def apply(models):
            out_ch, bi_ch = models.runtime_save_changes(payload)
            if (self.busy or self.autonomy_busy) and (out_ch or bi_ch):
                raise SettingsError('正在运行模型请求，请结束后再修改输出上限。')
            models.save(models.fallback_change(payload) if 'fallback' in payload else payload)
        return self._change_models(apply)

    def use_model(self, role, model_id):
        return self._change_models(lambda models: models.use(role, model_id))

    def _enqueue(self, text, media, request_id, persisted, source, received, digest, mid=None):
        complete = lambda committed: self.finish_media_submission(committed, text, media, request_id, source, received)
        if not media:
            self.push('user', text, request_id=request_id, message_id=mid or request_id, source=source, **({'time': received} if received else {}))
        self.emitted_error_requests.pop(request_id, None)
        self.submissions[request_id] = digest
        if len(self.submissions) > MAX_SUBMISSIONS:
            self.submissions.popitem(last=False)
        self.inbox.put(ChatInput(text, media, complete, request_id, persisted=persisted, source=source))

    def submit(self, text, request_id, media_id=None, *, allow_while_busy=True, source=None, received=None):
        media_ids = media_id if isinstance(media_id, list) else ([media_id] if media_id is not None else [])
        if any(not isinstance(m, str) or not MEDIA_ID_PATTERN.fullmatch(m) for m in media_ids):
            return 'media'
        text_digest = hashlib.sha256(text.encode('utf-8') + b'\0' + ','.join(media_ids).encode()).digest()
        if media_id is not None and text.lstrip().startswith('/'):
            return 'media_command'
        with self.cond:
            if request_id in self.submissions:
                return 'duplicate' if self.submissions[request_id] == text_digest else 'conflict'
            if self.stopping or self.stopped:
                return 'stopped'
            if self.submission_pending or (not allow_while_busy and (self.busy or self.autonomy_busy or not self.inbox.empty())):
                return 'busy'
            self.submission_pending = True
        try:
            try:
                media = self.media.commit_uploads(media_id, request_id, text_digest)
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
                    self._enqueue(text, media, request_id, persisted, source, received, text_digest)
                    if self.autonomy_busy:
                        if text.lstrip().startswith('/'):
                            self.autonomy_interrupted.set()
                    else:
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
        candidates = ids(media if isinstance(media, list) else album(media))
        if not candidates:
            return
        for row in self.chat.store.read(self.chat.path):
            candidates.difference_update(ids([*album(row.get('media')), *(row.get('attachments') or [])]))
        for mid in candidates:
            self.media.discard(mid)

    def _cleanup_row_media(self, row):
        try:
            self._remove_unreferenced_media([row.get('media'), *(row.get('attachments') or [])])
        except (OSError, UserError):
            pass

    def publish_virtual_card(self, message_id, card, content=''):
        self.push('message_updated', content or '', message_id=message_id, virtual_card=card)

    def publish_recalled(self, row):
        self.push('message_recalled', '[Message recalled]', message_id=row['message_id'])
        self._cleanup_row_media(row)

    def publish_removed(self, rows):
        for row in rows:
            self.push('message_removed', '', message_id=row['message_id'])
            self._cleanup_row_media(row)

    def approval(self, prompt):
        with self.cond:
            while not self.answers.empty():
                self.answers.get_nowait()
            self.pending = self.push('approval', prompt)
        settings_notices.publish_approval_request(self)
        deadline = time.monotonic() + APPROVAL_WAIT_SECONDS
        while True:
            try:
                answer = self.answers.get(timeout=0.5)
            except queue.Empty:
                if self.stopping or self.stopped:
                    with self.cond:
                        self.pending = None
                    return 'cancel'
                if time.monotonic() >= deadline:
                    with self.cond:
                        self.pending = None
                        self.push('notice', '审批等待超时，操作没有执行。')
                    return 'timeout'
                continue
            with self.cond:
                self.pending = None
                self.push('notice', '已同意。' if answer == 'y' else '已取消。' if answer == 'cancel' else '已拒绝。')
            return answer

    def answer(self, approval_id, answer):
        with self.cond:
            if self.stopping or self.stopped or approval_id is None or approval_id != self.pending:
                return False
            self.pending = None
            self.answers.put(answer)
            return True

    def _prune_composing(self, current=None):
        current = time.monotonic() if current is None else current
        for cid in [k for k, seen_at in self.composing_clients.items() if current - seen_at >= TYPING_MAX_WAIT_SECONDS]:
            del self.composing_clients[cid]
        return bool(self.composing_clients)

    def set_composing(self, composing, client_id=None, seq=None):
        """Best-effort presence flag: typing, recording, stickers or media picking holds replies."""
        with self.cond:
            if self.stopping or self.stopped:
                return False
            key = str(client_id or 'default')
            if seq is not None:
                previous = self.composing_client_seqs.get(key)
                if previous is not None and seq <= previous:
                    return True
                self.composing_client_seqs[key] = seq
            now_t = time.monotonic()
            if composing:
                self.composing_clients[key] = now_t
            else:
                self.composing_clients.pop(key, None)
            self._prune_composing(now_t)
            self.cond.notify_all()
            return True

    def is_user_composing(self, *, include_queued=True):
        with self.cond:
            return bool(self._prune_composing() or self.transcribing_voice
                        or self.submission_pending or (include_queued and not self.inbox.empty()))

    def steer_pending(self):
        with self.inbox.mutex:
            first = self.inbox.queue[0] if self.inbox.queue else None
        return not self._is_command(first) and self.is_user_composing()

    def claim_steer(self, *, wait=True):
        with self.inbox.mutex:
            first = self.inbox.queue[0] if self.inbox.queue else None
        if isinstance(first, ChatAction) or self._is_command(first):
            return None
        if not wait:
            return self._preview_steer()
        if self.is_user_composing():
            self._wait_for_complete_expression(interruptible=True)
            if self.chat is not None and self.chat.user_stop.is_set():
                return None
        with self.inbox.mutex:
            if not self.inbox.queue or isinstance(self.inbox.queue[0], ChatAction) or self._is_command(self.inbox.queue[0]):
                return None
            first = self.inbox.queue.popleft()
            self.inbox.not_full.notify()
        return self._chat_batch(first)

    def _preview_steer(self):
        """Keep the head queued until the model accepts it and chat stores it."""
        if self.is_user_composing(include_queued=False):
            return None
        with self.inbox.mutex:
            queued = tuple(self.inbox.queue)
        rows = []
        for item in queued:
            if not isinstance(item, ChatInput) or self._is_command(item):
                break
            rows.append(item)
        if not rows:
            return None

        def consume():
            with self.inbox.not_full:
                for _ in rows:
                    self.inbox.queue.popleft()
                self.inbox.not_full.notify_all()

        return self._assemble_chat_batch(rows, consume=consume)

    def events_after(self, after):
        with self.cond:
            return self.events[bisect.bisect_right(self.events, after, key=lambda e: e['id']):]

    def snapshot(self, after, *, compact=False, context='full'):
        notices = getattr(self.chat, 'user_notices', None)
        jobs, agents = getattr(notices, 'host_jobs', None), getattr(notices, 'subagents', None)
        jobs_count, agents_count = jobs.active_count() if jobs else 0, agents.active_count() if agents else 0
        with self.cond:
            data = {
                'events': self.events_after(after), 'busy': self.busy and not self.autonomy_busy,
                'transcribing_voice': self.transcribing_voice, 'stopping': self.stopping and not self.stopped,
                'stopped': self.stopped, 'started_at': self.started_at, 'pending': self.pending, 'ready': self.ready,
                'active_background_jobs': jobs_count, 'active_subagents': agents_count,
            }
        data['events'] = project_timeline_quotes(self.chat, data['events'])
        if compact:
            return data
        tool_activity = chat_search.tool_activity(self)
        lock = getattr(getattr(getattr(self.chat, 'cfg', None), 'models', None), 'lock', None)
        if lock is not None and not lock.acquire(blocking=False):
            current_capabilities = getattr(self, '_current_capabilities_cache', None)
        else:
            try:
                current_capabilities = self._current_capabilities_cache = self.current_capabilities()
            finally:
                if lock is not None:
                    lock.release()
        data.update(settings_notices.chat_status(self))
        if self.autonomy:
            data.update(self.autonomy.status())
        if self.glance:
            data.update(self.glance.status())
        data.update(name=self.name, activity_enabled=self.activity.enabled(),
                    current_capabilities=current_capabilities, capability_record=self.capability_record(),
                    tool_activity=tool_activity, models=self.models_view,
                    **identity_names(getattr(self.chat, 'cfg', None)))
        if context == 'full':
            data['live_context'] = chat_search.live_context(self, tool_activity)
        elif context == 'voice':
            data['voice_style'] = chat_search.voice_style_view(self.chat)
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
    files = (getattr(chat.tools, 'files', None) if chat.tools else None) or chat.tools
    hooks = dict(
        message_receipt_output=hub.output, sticker_library=hub.sticker_library, claim_steer=hub.claim_steer,
        steer_pending=hub.steer_pending, screen_pop_handler=hub.request_screen_pop,
        virtual_card_changed=hub.publish_virtual_card, message_recalled=hub.publish_recalled,
        message_removed=hub.publish_removed, activity_enabled=hub.activity.enabled,
    )
    if getattr(files, 'host_ready', False) and callable(getattr(files, 'read_lab_attachment', None)):
        hooks.update(attachment_reader=files.read_lab_attachment, attachment_saver=hub.media.save_attachment,
                     attachment_discarder=hub._remove_unreferenced_media)
    for k, v in hooks.items():
        setattr(chat, k, v)
    if getattr(chat.cfg, 'models', None) is not None:
        bg = chat.cfg.models.startup_choice('background')
        hub.background_running = bg[0] if bg else None
        hub.refresh_models()
    if getattr(files, 'lab', None) is not None:
        from veil.life.lab_games import LabGames
        hub.game_manager = LabGames(files.workspace, hub.game_port, files.lab.name)
        files.attach_game_manager(hub.game_manager)
    if hasattr(chat, 'refresh_tool_inventory'):
        chat.refresh_tool_inventory()
    settings_notices.connect_approval_timeline(hub, chat, hub.publish_removed)
    settings_notices.start_maintenance(hub)
    restore_chat_timeline(hub, chat)
    completed_voice_ids = {m['media'].get('id') for m in chat.store.read(chat.path)
                           if isinstance(m.get('media'), dict) and m['media'].get('kind') == 'voice'}
    hub.media.discard_unsent_voice(completed_voice_ids)
    incoming = chat.recover_uncommitted_incoming() if hasattr(chat, 'recover_uncommitted_incoming') else ()
    tracked_voice = completed_voice_ids | {r['media']['id'] for r in incoming if r.get('media')}
    for media in hub.media.index.values():
        if media.get('kind') == 'voice' and media['id'] not in tracked_voice and media.get('delivery_pending'):
            hub.push('user', media.get('transcript') or '', time=now(), history=True, media=dict(media))
    for row in incoming:
        mid, text, media = row.get('message_id'), row.get('content') or '', row.get('media')
        mids = [i['id'] for i in [media, *((media or {}).get('album') or [])] if isinstance(i, dict) and isinstance(i.get('id'), str)]
        digest = hashlib.sha256(text.encode('utf-8') + b'\0' + ','.join(mids).encode()).digest()
        hub._enqueue(text, media, row.get('request_id') or mid, True, row.get('source'), row.get('time'), digest, mid)
        hub.busy = True
    if acceptance:
        hub.autonomy = hub.glance = None
    else:
        hub.autonomy, hub.glance = AutonomyController(chat, hub), GlanceController(chat, hub)
        hub.autonomy.glance = hub.glance
    hub.capability_record = lambda: chat_tools.capability_history_record(chat)
    hub.activity_transition = lambda enabled: chat_tools.set_activity_enabled(chat, hub.activity, enabled)
    chat.glance_enabled = hub.glance.enabled if hub.glance is not None else (lambda: False)
    hub.current_capabilities = lambda: chat_tools.current_capability_snapshot(chat)
    if chat.runtime_monitor:
        hub.runtime_status = lambda: chat.runtime_monitor.snapshot(chat.long_tasks, chat.tools)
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
    parser = argparse.ArgumentParser(description='VEIL 本机聊天服务（桌面版后端）')
    parser.add_argument('--character', default='peter')
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--no-browser', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--config-root', default='', help=argparse.SUPPRESS)
    parser.add_argument('--data-dir', default='', help=argparse.SUPPRESS)
    parser.add_argument('--acceptance', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.acceptance and (not args.config_root or not args.data_dir):
        parser.error('--acceptance requires --config-root and --data-dir')
    config_root = Path(args.config_root).resolve() if args.config_root else ROOT
    data_dir = Path(args.data_dir).resolve() if args.data_dir else ROOT / 'data'
    if args.acceptance and (config_root == ROOT or data_dir == (ROOT / 'data').resolve()):
        parser.error('--acceptance must not use the formal config or data directory')
    hub = token = server = None
    endpoint_path, error_path = data_dir / 'web_service.json', data_dir / 'web_service_error.txt'
    try:
        store = Store(data_dir)
        with store.lock():
            acceptance_limits = (Decimal('2'), Decimal('20')) if args.acceptance else None
            overrides = dict(memory={}, voice=None, windows_observation=None, windows_interaction=None, screen_pop=None, glance=None) if args.acceptance else {}
            cfg, budget = load_chat_profile(config_root, store, args.character, acceptance_limits=acceptance_limits, **overrides)
            connect, use_memory = prepare_chat(config_root, cfg, store, budget)
            activity = ActivityState(store.root / cfg.id / 'resident-state.json')
            from veil.system.runtime_monitor import RuntimeMonitor
            runtime_monitor = RuntimeMonitor(store, cfg.id, activity.enabled)
            hub = Hub(cfg.name, activity, media_root=store.root / cfg.id / 'media', data_root=data_dir, config_root=config_root)
            if cfg.memory and cfg.memory.get('enabled') and not use_memory:
                hub.push('notice', '模型还没有选择，记忆后台暂未启动；请在设置里选择模型后重启。')
            if acceptance_limits is not None:
                hub.acceptance_limits = acceptance_limits
            from veil.chat.stickers import StickerLibrary
            hub.sticker_library = StickerLibrary(store.root / 'stickers')
            token = secrets.token_urlsafe(24)
            try:
                server = start_server(hub, token, args.port)
            except OSError:
                raise UserError('网页服务未能启动；请稍后重试。')
            save_endpoint(endpoint_path, server.server_address[1], token, server.gateway_token)
            failed = False
            try:
                with connect(approval=hub.approval, output=hub.output, runtime_monitor=runtime_monitor) as chat:
                    hub.memory_tools = getattr(chat.tools, 'native', None)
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
        print('缺少运行依赖，请先按 README 完成安装。')
        save_startup_error(error_path, '缺少运行依赖，请先按 README 完成安装。')
    except (OSError, UnicodeError):
        print('本机文件无法读写，已停止；请检查磁盘空间和文件权限。')
        save_startup_error(error_path, '本机文件无法读写，已停止；请检查磁盘空间和文件权限。')
    except (KeyboardInterrupt, EOFError):
        if hub:
            hub.stop()
        return 0
    except Exception as exc:
        import traceback
        message = f'后台异常 {type(exc).__name__}: {str(exc)[:300]}'
        logger.exception('VEIL desktop service stopped unexpectedly')
        save_startup_error(error_path, message)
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
