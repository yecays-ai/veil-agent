"""Local browser front end for the same chat loop the terminal uses.

The chat loop itself (run_chat) is unchanged and runs on the main thread; this
file only supplies its input/output/approval functions and a small HTTP server
bound to 127.0.0.1.
"""
import argparse
import bisect
import hashlib
import logging
import queue
import secrets
import sys
import threading
import time
from collections import OrderedDict
from decimal import Decimal
from http.server import ThreadingHTTPServer
from pathlib import Path

from veil.chat.attachment_utils import MediaFiles, MEDIA_ID_PATTERN
from veil.core.model_settings import SettingsError
from veil.chat import chat_search, voice_output
from veil.server.chat_timeline import ChatAction, project_timeline_quotes, queue_request_reply, restore_chat_timeline, timeline_attachments
from veil.core.agent_types import identity_text, identity_names, AUTONOMY_WAKE, GLANCE_WAKE, UserError, now, external_chat_source
from veil.core.budget import ActivityState, Budget
from veil.core.character_config import load_character
from veil.core.model_client import make_model
from veil.chat.session import run_chat
from veil.core.veil_agent import Chat, background_cfg, make_voice, memory_available
from veil.paths import PROJECT_ROOT as ROOT
from veil.tools import user_notices
from veil.server import settings_notices
from veil.system.ledger_recovery import Store
from veil.autonomy.autonomy import AutonomyController, GlanceController
from veil.server.local_http import (
    LocalRequestHandler, clear_endpoint, save_endpoint,
)
from veil.server.hub_screen_pop import ScreenPopMixin

MAX_ACTIVE_VOICE_TRANSCRIPTIONS = 4
MAX_SUBMISSIONS = 1024
MAX_LIVE_EVENTS = 5000   # live replay window for page reloads; older chat comes from the durable chat log
EVENT_TRIM_SLACK = 500
TYPING_GRACE_SECONDS = 2.0
TYPING_MAX_WAIT_SECONDS = 90.0
TYPING_TOTAL_MAX_WAIT_SECONDS = 240.0
logger = logging.getLogger(__name__)
APPROVAL_WAIT_SECONDS = 600


class ChatInput(str):
    def __new__(cls, text, media, complete=None, message_id=None, user_events=None,
                persisted=False, source=None):
        value = super().__new__(cls, text)
        value.media = media
        value.complete = complete or (lambda _committed: None)
        value.message_id = message_id
        value.user_events = user_events
        value.persisted, value.source = persisted, source
        return value


class Hub(ScreenPopMixin):
    """Message list shared by the chat loop (main thread) and HTTP handlers."""

    def __init__(self, name, activity, media_root=None, data_root=None, config_root=None):
        self.name = name
        self.data_root = Path(data_root) if data_root else ROOT / 'data'
        self.started_at = time.time()          # the diagnostics page shows real uptime
        self.life_path = self.data_root / 'life-records.json'
        self.config_root = Path(config_root) if config_root else ROOT
        self.acceptance_limits = None
        self.chat = None
        self.activity = activity
        self.memory_tools = None
        self.events = []          # newest MAX_LIVE_EVENTS or so; ids keep counting, see push()
        self.last_event_id = 0
        self.submit_errors = {}
        self.busy = True          # true until the loop is waiting for input
        self.stopping = False
        self.stopped = False
        self.ready = False        # true once the chat loop first waits for input
        self.cond = threading.Condition()
        self.inbox = queue.Queue()
        self.answers = queue.Queue()
        self.pending = None       # event id of the approval being asked, else None
        self.screen_pop_cond = threading.Condition()
        self.screen_pop_shell_seen = 0.0
        self.screen_pop_requests = OrderedDict()
        self.voice_jobs = {}
        self.voice_jobs_lock = threading.Lock()
        self.voice_job_slots = threading.BoundedSemaphore(MAX_ACTIVE_VOICE_TRANSCRIPTIONS)
        self.transcribing_voice = False
        self.submissions = OrderedDict()  # recent request ids -> normalized text digest
        self.submission_pending = False  # admission reserved while media storage runs
        self.composing_clients = {}
        self.composing_client_seqs = {}
        self.composing = False
        self.composing_at = None
        self.emitted_error_requests = OrderedDict()
        self.autonomy = None
        self.glance = None
        self.last_client_seen = None
        self.models_view = None       # what the 模型 settings card shows
        self.models_reload_pending = False
        self.background_running = None
        self.capability_record = lambda: None
        self.defer_outputs = False
        self.deferred_outputs = []
        # P2-1: while one batch commits several user rows, their bubbles must all appear before his reply.
        self.batch_flush_hold = False
        self.current_capabilities = lambda: 'Current capabilities are not available.'
        self.runtime_status = lambda: {
            'state': 'healthy', 'classification': 'healthy', 'message': '运行正常。'}
        self.activity_transition = lambda enabled: self.activity.set(enabled)
        self.autonomy_busy = False
        self.last_interaction = time.monotonic() - 1200
        self.next_calendar_poll = 0.0
        self.autonomy_interrupted = threading.Event()
        self.media = MediaFiles(media_root)
        for row in self.media.index.values():
            digest = row.get('submission_digest')
            if digest:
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

    sticker_library = None  # ticket 222; set at startup

    def transcribe_voice(self, media_id):
        with self.media.lock:
            row = self.media.index.get(media_id)
            if not row or row.get('kind') != 'voice':
                return None, '录音不存在或已损坏。'
            path = self.media.root / row['filename']
            mime, name = row['mime'], row['filename']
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
        """Start one background transcription and return its completion event."""
        with self.voice_jobs_lock:
            current = self.voice_jobs.get(media_id)
            if current:
                return current
            media = self.media.info(media_id)
            if media and media.get('transcript'):
                finished = threading.Event()
                finished.set()
                return finished
            if not self.voice_job_slots.acquire(blocking=False):
                self.media.record_voice_result(media_id, '', '语音识别任务较多，录音已保留；可以稍后重试识别。')
                return None
            finished = threading.Event()
            self.voice_jobs[media_id] = finished
        def run():
            try:
                self.transcribe_voice(media_id)
            finally:
                finished.set()
                with self.voice_jobs_lock:
                    if self.voice_jobs.get(media_id) is finished:
                        self.voice_jobs.pop(media_id, None)
                self.voice_job_slots.release()
        threading.Thread(target=run, name='voice-transcription', daemon=True).start()
        return finished

    def retry_voice_transcription(self, media_id, timeout=50):
        """Reuse an active job, or start one retry, and return its durable result."""
        finished = self.start_voice_transcription(media_id)
        if not finished:
            media = self.media.info(media_id)
            return None, (media or {}).get('transcription_error') or '语音识别任务较多，请稍后重试。'
        if not finished.wait(timeout):
            return None, '语音识别仍在进行；录音已保留，请稍后再看。'
        media = self.media.info(media_id)
        if not media:
            return None, '录音不存在或已损坏。'
        transcript = (media.get('transcript') or '').strip()
        return transcript or None, (None if transcript else media.get('transcription_error') or '没有识别出文字，录音已保留；可以重试识别。')

    def _chat_input(self, queued):
        if not isinstance(queued, tuple):
            return ChatInput(str(queued), None)
        text, media, complete = queued[0], queued[1], queued[2] if len(queued) > 2 else None
        message_id = queued[3] if len(queued) > 3 else None
        persisted = queued[4] if len(queued) > 4 else False
        if isinstance(media, dict) and media.get('kind') == 'voice':
            transcript = (media.get('transcript') or '').strip()
            if not transcript:
                with self.voice_jobs_lock:
                    finished = self.voice_jobs.get(media.get('id'))
                if not finished:
                    finished = self.start_voice_transcription(media.get('id'))
                if finished:
                    with self.cond:
                        self.transcribing_voice = True
                    deadline = time.monotonic() + 55
                    while not finished.wait(min(0.2, max(0, deadline - time.monotonic()))):
                        if self.stopping or self.stopped:
                            with self.cond:
                                self.transcribing_voice = False
                            if callable(complete):
                                complete(False)
                            raise EOFError
                        if time.monotonic() >= deadline:
                            with self.cond:
                                self.transcribing_voice = False
                            media = self.media.info(media.get('id')) or media
                            media['transcription_error'] = '语音识别耗时较长，录音已保留；可以重试识别。'
                            self.push('voice_status', '', media=media)
                            if callable(complete):
                                complete(False)
                            with self.cond:
                                self.busy = False
                            return None
                    with self.cond:
                        self.transcribing_voice = False
                        self.cond.notify_all()
                media = self.media.info(media.get('id')) or media
                transcript = (media.get('transcript') or '').strip()
            if not transcript:
                if callable(complete):
                    complete(False)
                with self.media.lock:
                    row = self.media.index.get(media.get('id'))
                    if row:
                        row.pop('delivery_error', None)
                        media = dict(row)
                self.push('voice_status', '', media=media)
                with self.cond:
                    self.busy = False
                return None
            text = '[voice message] ' + transcript
            self.push('voice_status', '', media=media)
        if media:
            with self.cond:
                self.defer_outputs = True
                self.deferred_outputs = []
        return ChatInput(text, media, complete, message_id, persisted=persisted, source=queued[5] if len(queued) > 5 else None)

    @staticmethod
    def _is_command(item):
        text = item[0] if isinstance(item, tuple) else item
        return isinstance(text, str) and text.lstrip().startswith('/')

    def _wait_for_complete_expression(self, *, interruptible=False):
        # Peter starts only once Lan has finished one expression. Typing follows her
        # keystrokes; a sticker panel, a recording, or attaching and uploading a photo holds him too.
        # No composing signal means he starts right away, and the ceiling only guards a stuck signal.
        started = time.monotonic()
        arrived = started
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
                composing = self._prune_composing(current)
                if (current - arrived >= TYPING_GRACE_SECONDS
                        and not composing and not self.transcribing_voice):
                    return
                if current - started >= TYPING_TOTAL_MAX_WAIT_SECONDS:
                    self.composing_clients.clear()
                    self.composing = False
                    self.composing_at = None
                    return
                self.cond.wait(0.1)

    def _chat_batch(self, first, *, provisional=False):
        if isinstance(first, ChatAction):
            return first
        rows = [first]
        while not self._is_command(first):
            with self.inbox.mutex:
                if (not self.inbox.queue or isinstance(self.inbox.queue[0], ChatAction)
                        or self._is_command(self.inbox.queue[0])):
                    break
                item = self.inbox.queue.popleft()
                self.inbox.not_full.notify()
            rows.append(item)
        allowed = []
        for row in rows:
            source = row[5] if isinstance(row, tuple) and len(row) > 5 else None
            if external_chat_source(source):
                channel = self.chat.mcp_services.channel(source)
                if not channel or not channel.active():
                    self.chat.cancel_incoming([row[3]], reason=f'{source}_disabled')
                    self.push('error', f'{source.upper()} 已关闭，这条排队消息未处理。', request_id=row[3])
                    continue
                if self._is_command(row) and not channel.command_binding_matches(row[3]):
                    self.chat.cancel_incoming([row[3]], reason=f'{source}_binding_changed')
                    self.push('error', f'{source.upper()} 原绑定已变更，这条排队命令未执行。', request_id=row[3])
                    continue
            allowed.append(row)
        rows = allowed
        converted = [self._chat_input(row) for row in rows]
        converted = [row for row in converted if row is not None]
        if not converted:
            return None
        events = [{'content': str(row), 'message_id': row.message_id, 'media': row.media,
                   'persisted': row.persisted, 'source': row.source} for row in converted]
        def complete(committed):
            # Every row of one expression commits in order; his reply is published once, after the last one.
            with self.cond:
                self.batch_flush_hold = True
            try:
                for row in converted:
                    row.complete(committed)
            finally:
                with self.cond:
                    self.batch_flush_hold = False
                    buffered = self.deferred_outputs
                    self.deferred_outputs = []
                    self.defer_outputs = False
                for output in buffered:
                    self._publish_output(output)

        result = (converted[0] if len(converted) == 1 else
                  ChatInput('\n'.join(map(str, converted)), None, complete, converted[-1].message_id))
        result.user_events = events
        if provisional:
            def restore():
                with self.inbox.not_empty:
                    self.inbox.queue.extendleft(reversed(rows))
                    self.inbox.not_empty.notify()
            result.restore = restore
        result.runtime_context = None
        return result

    def mark_voice_unsent(self, media, error=identity_text('语音没有交给 {character_name}；录音已保留，可以重试识别。', None)):
        if not isinstance(media, dict) or media.get('kind') != 'voice':
            return
        with self.media.lock:
            row = self.media.index.get(media.get('id'))
            if not row:
                return
            row['request_id'] = 'voice-' + row['id']
            row.pop('submission_digest', None)
            row.pop('delivery_pending', None)
            row['delivery_error'] = error
            self.submissions.pop(media.get('request_id'), None)
            self.media.rewrite_index()

    def push(self, kind, text, **metadata):
        with self.cond:
            self.last_event_id += 1
            event_id = self.last_event_id
            self.events.append({'id': event_id, 'kind': kind, 'text': text,
                                'time': now(), **metadata})
            if len(self.events) > MAX_LIVE_EVENTS + EVENT_TRIM_SLACK:
                # Old chat stays in the durable chat log; only the live replay window is bounded.
                cut = len(self.events) - MAX_LIVE_EVENTS
                # A card still waiting for an answer must survive a reload, so it is never trimmed.
                waiting = [event for event in self.events[:cut]
                           if event['kind'] == 'approval' and event['id'] == self.pending]
                self.events[:cut] = waiting
            return event_id

    def _publish_output(self, text):
        media, source = getattr(text, 'media', None), getattr(text, 'source', None)
        attachments, reply_to = getattr(text, 'attachments', None), getattr(text, 'reply_to', None)
        message_id = getattr(text, 'message_id', None)
        request_id = getattr(text, 'request_id', None)
        memory_refs = getattr(text, 'memory_refs', None)
        is_error = getattr(text, 'is_error', False)
        has_heart = getattr(text, 'has_heart', False)
        virtual_card = getattr(text, 'virtual_card', None)
        virtual_card_event = getattr(text, 'virtual_card_event', None)
        trace = getattr(text, 'trace', None)
        elapsed = getattr(text, 'elapsed', None)
        life_id = getattr(text, 'life_id', None)   # a notice about a calendar record
        calendar_undo_id = getattr(text, 'calendar_undo_id', None)
        calendar_can_remind = getattr(text, 'calendar_can_remind', False)
        receipt = getattr(text, 'receipt', None)
        reset = getattr(text, 'reset', False)
        text = str(text)
        prefix = f'{self.name}: '
        if receipt in ('message_processing', 'message_read') and isinstance(message_id, str):
            self.push(receipt, '', message_id=message_id)
        elif trace in ('thought', 'tool'):
            # tool lines and the model's reasoning are folded under the reply they belong to.
            self.push('trace', text, trace=trace,
                      **({'request_id': request_id} if isinstance(request_id, str) else {}),
                      **({'elapsed': elapsed} if isinstance(elapsed, (int, float)) else {}))
        elif reset:
            self.push('reset', text)
        elif text.startswith(prefix):
            voice = self.media.register_voice_media(media)
            safe_attachments = timeline_attachments(self, attachments)
            settings_notices.publish_assistant(self, text[len(prefix):], is_error=is_error,
                      **({'source': source} if external_chat_source(source) else {}),
                      **({'has_heart': True} if has_heart else {}),
                      **({'media': voice} if voice else {}),
                      **({'attachments': safe_attachments} if safe_attachments else {}),
                      **({'reply_to': reply_to} if reply_to else {}),
                      **({'message_id': message_id} if isinstance(message_id, str) else {}),
                      **({'request_id': request_id} if isinstance(request_id, str) else {}),
                      **({'memory_refs': memory_refs} if isinstance(memory_refs, list) and memory_refs else {}),
                      **({'virtual_card': virtual_card} if isinstance(virtual_card, dict) else {}),
                      **({'virtual_card_event': virtual_card_event} if isinstance(virtual_card_event, dict) else {}))
        elif is_error:
            with self.cond:
                if request_id and request_id in self.emitted_error_requests:
                    return
                if request_id:
                    self.emitted_error_requests[request_id] = None
                    if len(self.emitted_error_requests) > MAX_LIVE_EVENTS:
                        self.emitted_error_requests.popitem(last=False)
            self.push('error', text,
                      **({'request_id': request_id} if request_id else {}))
        elif not (text.startswith('接上了 ') and '输入 /cost 查花费' in text):
            self.push('notice', text, **({'life_id': life_id} if isinstance(life_id, str) else {}),
                      **({'calendar_undo_id': calendar_undo_id} if isinstance(calendar_undo_id, str) else {}),
                      **({'calendar_can_remind': True} if calendar_can_remind is True else {}))

    def output(self, text):
        with self.cond:
            if self.defer_outputs:
                self.deferred_outputs.append(text)
                return
        self._publish_output(text)

    def finish_media_submission(self, committed, text, media, request_id, source=None, received=None):
        if not committed:
            self.mark_voice_unsent(media)
            if self.chat is not None and request_id:
                self.chat.fail_incoming([request_id], reason='submission_uncommitted')
            with self.cond:
                self.submissions.pop(request_id, None)
        elif isinstance(media, dict) and media.get('kind') == 'voice':
            media = self.media.finish_voice(media)
        with self.cond:
            if committed and media:
                self.push('user', text, media=media, request_id=request_id, message_id=request_id, source=source, **({'time':received} if received else {}))
            if self.batch_flush_hold:
                return
            buffered = self.deferred_outputs
            self.deferred_outputs = []
            self.defer_outputs = False
        for output in buffered:
            self._publish_output(output)

    def input_fn(self, _prompt=''):
        return self._input_fn()

    def _flush_autonomy_messages(self):
        flush = getattr(self.chat, 'flush_autonomy_messages', None)
        with self.cond:
            if flush and not (self.stopping or self.stopped or self.is_user_composing()):
                flush()

    def _take_chat_input(self, text):
        composing = not (isinstance(text, ChatAction) or self._is_command(text))
        if not isinstance(text, ChatAction):
            self.last_interaction = time.monotonic()
        if composing:
            self._wait_for_complete_expression()
        with self.cond:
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
            self.busy = False
            self.ready = True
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
                    scheduled = calendar or user_notices.claim_due_scheduled_work(self.chat)
                    if scheduled is not None:
                        self.busy = True
                        return ChatAction(*scheduled)
            with self.cond:
                if (self.chat is not None and self.inbox.empty() and not self.submission_pending
                        and not self.is_user_composing()):
                    notices = getattr(self.chat, 'user_notices', None)
                    try:
                        notice, ids = notices.claim_wake() if notices is not None else ('', ())
                    except UserError:
                        ids = ()
                    if ids:
                        self.busy = True
                        return ChatAction('system_notice', (notice, ids))
            if self.glance is not None and not self.is_user_composing() and self.glance.due():
                with self.cond:
                    if (not self.stopping and not self.stopped and self.inbox.empty()
                            and not self.submission_pending and not self.is_user_composing()
                            and self.glance.claim_due()):
                        self.autonomy_busy = True
                        self.busy = True
                        self.autonomy_interrupted.clear()
                        return GLANCE_WAKE
            if self.autonomy is not None and self.autonomy.due(allow_periodic=not self.is_user_composing()):
                with self.cond:
                    if (not self.stopping and not self.stopped and self.activity.enabled()
                            and self.inbox.empty() and not self.submission_pending
                            and self.autonomy.claim_due(allow_periodic=not self.is_user_composing())):
                        self.autonomy_busy = True
                        self.busy = True
                        self.autonomy_interrupted.clear()
                        return AUTONOMY_WAKE
            try:
                text = self.inbox.get(timeout=0.5)
            except queue.Empty:
                pass

    def request_stop(self):
        """Reject new work and ask the chat loop to finish its current step."""
        with self.cond:
            if self.stopped:
                return 'stopped'
            if self.stopping:
                return 'stopping'
            self.stopping = True
            self.pending = None
            self.autonomy_interrupted.set()
            if self.chat is not None and self.busy and not self.autonomy_busy:
                # Exit also abandons a model request Peter is still waiting on.
                self.chat.user_stop.set()
            self.cond.notify_all()
            return 'accepted'

    def stop(self):
        """Publish completed service shutdown after chat resources have closed."""
        with self.cond:
            self.stopping = True
            self.stopped = True
            self.pending = None
            self.autonomy_interrupted.set()
            self.cond.notify_all()

    def _notify_user_action(self, text):
        return settings_notices.notify_user_action(self, text)

    def set_activity(self, enabled):
        return settings_notices.set_activity(self, enabled)

    def set_glance(self, enabled):
        return settings_notices.set_glance(self, enabled)

    def set_quiet_hours(self, enabled):
        return settings_notices.set_quiet_hours(self, enabled)

    def _sync_chat_model(self):
        models = getattr(getattr(self.chat, 'cfg', None), 'models', None)
        if models is None or models.revision == getattr(self.chat, '_model_revision', None):
            return
        with models.env_lock, models.lock:
            after = models.startup_choice('peter')
            if after is not None:
                self.chat._apply_pending_model(fallback=after[1:])

    def refresh_models(self, reload=False):
        """rebuild the 模型 card's data; called at start and after every change."""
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
        background = models.startup_choice('background')
        self.background_running = background[0] if background else None
        self.chat.cfg.background_provider = background[2] if background else None
        view['background_running'] = self.background_running
        view['background_restart'] = False
        self.models_view = view
        return view

    def save_models(self, payload):
        models = self.chat.cfg.models
        try:
            with models.env_lock, models.lock:
                output_change, builtin_change = models.runtime_save_changes(payload)
                if (self.busy or self.autonomy_busy) and (output_change or builtin_change):
                    raise SettingsError('正在运行模型请求，请结束后再修改输出上限。')
                models.save(models.fallback_change(payload) if 'fallback' in payload else payload)
        except SettingsError as exc:
            if '另一个进程' in str(exc):
                self.refresh_models(reload=True)
            raise
        return self.refresh_models()

    def use_model(self, role, model_id):
        models = self.chat.cfg.models
        try:
            with models.env_lock, models.lock:
                models.use(role, model_id)
        except SettingsError as exc:
            if '另一个进程' in str(exc):
                self.refresh_models(reload=True)
            raise
        return self.refresh_models()

    def submit(self, text, request_id, media_id=None, *, allow_while_busy=True, source=None, received=None):
        ids = media_id if isinstance(media_id, list) else [media_id] if media_id is not None else []
        if any(not isinstance(mid, str) or not MEDIA_ID_PATTERN.fullmatch(mid) for mid in ids):
            return 'media'
        digest_input = text.encode('utf-8') + b'\0' + ','.join(ids).encode()
        text_digest = hashlib.sha256(digest_input).digest()
        if media_id is not None and text.lstrip().startswith('/'):
            return 'media_command'
        # Check busy and register the accepted request atomically for all handlers.
        with self.cond:
            if request_id in self.submissions:
                return 'duplicate' if self.submissions[request_id] == text_digest else 'conflict'
            if self.stopping or self.stopped:
                return 'stopped'
            if self.submission_pending:
                return 'busy'
            if not allow_while_busy and (self.busy or self.autonomy_busy or not self.inbox.empty()):
                return 'busy'
            self.submission_pending = True
        # Disk writes must not hold the event/approval condition. The reservation
        # excludes concurrent submissions and new autonomy work until publication.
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
                    self.chat.persist_incoming(text, request_id, media, source, **({'received':received} if received else {}))
                    persisted = True
                except (OSError, ValueError, UserError) as exc:
                    # The real reason (for example a damaged ledger) must reach Lan; it is not a media fault.
                    with self.cond:
                        self.submit_errors[request_id] = (
                            str(exc) if isinstance(exc, UserError) else '消息没能写入本机记录。')
                        while len(self.submit_errors) > 50:
                            self.submit_errors.pop(next(iter(self.submit_errors)))
                    self.mark_voice_unsent(media)
                    return 'media_storage' if media else 'storage'
            with self.cond:
                stopped = self.stopping or self.stopped
                if not stopped:
                    def complete(committed):
                        self.finish_media_submission(committed, text, media, request_id, source, received)
                    if not media:
                        self.push('user', text, request_id=request_id, message_id=request_id, source=source, **({'time':received} if received else {}))
                    self.emitted_error_requests.pop(request_id, None)
                    self.submissions[request_id] = text_digest
                    if len(self.submissions) > MAX_SUBMISSIONS:
                        self.submissions.popitem(last=False)
                    self.inbox.put((text, media, complete, request_id, persisted, source))
                    if self.autonomy_busy:
                        if text.lstrip().startswith('/'):
                            self.autonomy_interrupted.set()
                    else:
                        self.busy = True
            if stopped:
                # A durable external submission is recovered by the next service process.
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
        def ids(items):
            return {item['id'] for item in items if isinstance(item, dict) and isinstance(item.get('id'), str)}

        def album(item):
            return [item, *(item.get('album') or [])] if isinstance(item, dict) else []

        candidates = ids(media if isinstance(media, list) else album(media))
        if not candidates:
            return
        for row in self.chat.store.read(self.chat.path):
            candidates.difference_update(ids([*album(row.get('media')), *(row.get('attachments') or [])]))
        for media_id in candidates:
            self.media.discard(media_id)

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

    def stop_turn(self):
        return settings_notices.stop_turn(self)

    def _prune_composing(self, current=None):
        if current is None:
            current = time.monotonic()
        expired = [cid for cid, ts in self.composing_clients.items()
                   if ts is None or current - ts >= TYPING_MAX_WAIT_SECONDS]
        for cid in expired:
            del self.composing_clients[cid]
        if self.composing_clients:
            self.composing = True
            self.composing_at = max(self.composing_clients.values())
        else:
            self.composing = False
            self.composing_at = None
        return self.composing

    def set_composing(self, composing, client_id=None, seq=None):
        """P2-1: sticker panel, recording, photo picker and upload count as composing."""
        with self.cond:
            if self.stopping or self.stopped:
                return False
            key = str(client_id or 'default')
            if isinstance(seq, int) and not isinstance(seq, bool):
                last_seq = self.composing_client_seqs.get(key)
                if last_seq is not None and seq <= last_seq:
                    return True
                self.composing_client_seqs[key] = seq
            now = time.monotonic()
            if composing:
                self.composing_clients[key] = now
            else:
                self.composing_clients.pop(key, None)
            self._prune_composing(now)
            self.cond.notify_all()
            return True

    def is_user_composing(self, *, include_queued=True):
        """Return True while Lan is typing, recording, transcribing, or composing media/stickers."""
        with self.cond:
            current = time.monotonic()
            composing = self._prune_composing(current)
            return bool(composing or  self.transcribing_voice
                        or self.submission_pending or (include_queued and not self.inbox.empty()))

    def request_reply(self):
        return queue_request_reply(self)

    def steer_pending(self):
        # a cheap look, without taking anything, at whether Lan's words are waiting.
        with self.inbox.mutex:
            first = self.inbox.queue[0] if self.inbox.queue else None
        return not self._is_command(first) and self.is_user_composing()

    def claim_steer(self, *, wait=True):
        with self.inbox.mutex:
            first = self.inbox.queue[0] if self.inbox.queue else None
        if isinstance(first, ChatAction) or self._is_command(first):
            return None
        if not wait and self.is_user_composing(include_queued=False):
            return None
        if wait and self.is_user_composing():
            self._wait_for_complete_expression(interruptible=True)
            if self.chat is not None and self.chat.user_stop.is_set():
                return None
        with self.inbox.mutex:
            if not self.inbox.queue:
                return None
            if isinstance(self.inbox.queue[0], ChatAction) or self._is_command(self.inbox.queue[0]):
                return None
            first = self.inbox.queue.popleft()
            self.inbox.not_full.notify()
        return self._chat_batch(first, provisional=not wait)

    def events_after(self, after):
        """Events with id greater than `after`; a cursor older than the kept window gets the whole window."""
        with self.cond:
            return self.events[bisect.bisect_right(self.events, after, key=lambda event: event['id']):]

    def snapshot(self, after, *, compact=False, context='full'):
        notices = getattr(self.chat, 'user_notices', None)
        jobs = getattr(notices, 'host_jobs', None)
        agents = getattr(notices, 'subagents', None)
        jobs_count = jobs.active_count() if jobs else 0
        agents_count = agents.active_count() if agents else 0
        with self.cond:
            data = {'events': self.events_after(after), 'busy': self.busy and not self.autonomy_busy,
                    'transcribing_voice': self.transcribing_voice,
                    'stopping': self.stopping and not self.stopped, 'stopped': self.stopped,
                    'started_at': self.started_at, 'pending': self.pending, 'ready': self.ready,
                    'active_background_jobs': jobs_count, 'active_subagents': agents_count}
        data['events'] = project_timeline_quotes(self.chat, data['events'])
        if compact:
            return data
        tool_activity = chat_search.tool_activity(self)
        models = getattr(getattr(self.chat, 'cfg', None), 'models', None)
        lock = getattr(models, 'lock', None)
        if lock is not None and not lock.acquire(blocking=False):
            current_capabilities = getattr(self, '_current_capabilities_cache', None)
        else:
            try:
                current_capabilities = self.current_capabilities()
                self._current_capabilities_cache = current_capabilities
            finally:
                if lock is not None:
                    lock.release()
        capability_record = self.capability_record()
        autonomy = self.autonomy.status() if self.autonomy else {}
        glance = self.glance.status() if self.glance else {}
        activity_enabled = self.activity.enabled()
        status = settings_notices.chat_status(self)
        data.update(status)
        data.update(autonomy)
        data.update(glance)
        data.update(name=self.name, activity_enabled=activity_enabled,
                    current_capabilities=current_capabilities, capability_record=capability_record,
                    tool_activity=tool_activity,
                    models=self.models_view,
                    **identity_names(getattr(self.chat, 'cfg', None)))
        if context == 'full':
            data['live_context'] = chat_search.live_context(self, tool_activity)
        elif context == 'voice':
            data['voice_style'] = chat_search.voice_style_view(self.chat)
        return data


def make_handler(hub, token):
    """Bind a request-handler class to a single loopback listener."""
    class Handler(LocalRequestHandler):
        project_root = ROOT

    Handler.hub = hub
    Handler.token, Handler.gateway_token = token, secrets.token_urlsafe(24)
    return Handler


def start_server(hub, token, port):
    server = ThreadingHTTPServer(('127.0.0.1', port), make_handler(hub, token))
    hub.game_port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def serve_chat(chat, hub, acceptance=False):
    hub.chat = chat
    chat.message_receipt_output = hub.output
    hub.activity.bind(chat)
    chat.sticker_library = hub.sticker_library
    chat.claim_steer = hub.claim_steer
    chat.steer_pending = hub.steer_pending
    if getattr(chat.cfg, 'models', None) is not None:
        background = chat.cfg.models.startup_choice('background')
        hub.background_running = background[0] if background else None
        hub.refresh_models()
    chat.screen_pop_handler = hub.request_screen_pop
    files = getattr(chat.tools, 'files', None) if chat.tools else None
    files = files or chat.tools

    def publish_virtual_card(message_id, card, content=''):
        hub.push('message_updated', content or '', message_id=message_id, virtual_card=card)

    chat.virtual_card_changed = publish_virtual_card
    if getattr(files, 'lab', None) is not None:
        from veil.life.lab_games import LabGames
        hub.game_manager = LabGames(files.workspace, hub.game_port, files.lab.name)
        files.attach_game_manager(hub.game_manager)
    if getattr(files, 'host_ready', False) and callable(getattr(files, 'read_lab_attachment', None)):
        chat.attachment_reader = files.read_lab_attachment
        chat.attachment_saver = hub.media.save_attachment
        chat.attachment_discarder = hub._remove_unreferenced_media
    if hasattr(chat, 'refresh_tool_inventory'):
        chat.refresh_tool_inventory()  # advertise tools after the delivery hooks are bound

    def publish_recalled(row):
        hub.push('message_recalled', '[Message recalled]', message_id=row['message_id'])
        try:
            hub._remove_unreferenced_media([row.get('media'), *(row.get('attachments') or [])])
        except (OSError, UserError):
            pass
    chat.message_recalled = publish_recalled
    def publish_removed(rows):
        for row in rows:
            hub.push('message_removed', '', message_id=row['message_id'])
            try:
                hub._remove_unreferenced_media([row.get('media'), *(row.get('attachments') or [])])
            except (OSError, UserError):
                pass
    settings_notices.connect_approval_timeline(hub, chat, publish_removed)
    settings_notices.start_maintenance(hub)
    restore_chat_timeline(hub, chat)
    # The UI history is a bounded window; replay decisions must use the durable
    # full chat log or an older successful voice send looks pending on restart.
    completed_voice_ids = {
        message.get('media', {}).get('id') for message in chat.store.read(chat.path)
        if isinstance(message.get('media'), dict) and message['media'].get('kind') == 'voice'
    }
    hub.media.discard_unsent_voice(completed_voice_ids)
    incoming = chat.recover_uncommitted_incoming() if hasattr(chat, 'recover_uncommitted_incoming') else ()
    tracked_voice_ids = completed_voice_ids | {row['media']['id'] for row in incoming if row.get('media')}
    for media in hub.media.index.values():
        if (media.get('kind') == 'voice' and media['id'] not in tracked_voice_ids
                and media.get('delivery_pending')):
            hub.push('user', media.get('transcript') or '', time=now(), history=True, media=dict(media))
    for row in incoming:
        mid = row.get('message_id')
        req_id = row.get('request_id') or mid
        text = row.get('content') or ''
        media = row.get('media')
        def complete(committed, r_text=text, r_media=media, r_id=req_id, source=row.get('source'), stamp=row.get('time')):
            hub.finish_media_submission(committed, r_text, r_media, r_id, source, stamp)
        if not media:
            hub.push('user', text, request_id=req_id, message_id=mid, source=row.get('source'), time=row.get('time'))
        media_ids = [item['id'] for item in [media, *((media or {}).get('album') or [])]
                     if isinstance(item, dict) and isinstance(item.get('id'), str)]
        digest_input = text.encode('utf-8') + b'\0' + ','.join(media_ids).encode()
        hub.submissions[req_id] = hashlib.sha256(digest_input).digest()
        hub.inbox.put((text, media, complete, req_id, True, row.get('source')))
        hub.busy = True
    if acceptance:
        hub.autonomy = hub.glance = None
    else:
        hub.autonomy = AutonomyController(chat, hub)
        hub.glance = GlanceController(chat, hub)
        hub.autonomy.glance = hub.glance
    hub.capability_record = lambda: chat.capability_history_record
    hub.activity_transition = lambda enabled: chat.set_activity_enabled(hub.activity, enabled)
    chat.activity_enabled = hub.activity.enabled
    chat.glance_enabled = hub.glance.enabled if hub.glance is not None else (lambda: False)
    hub.current_capabilities = chat.current_capability_snapshot
    if chat.runtime_monitor:
        hub.runtime_status = lambda: chat.runtime_monitor.snapshot(chat.long_tasks, chat.tools)
    from veil.integrations.qq_adapter import bind_qq
    bind_qq(hub, chat)
    try:
        run_chat(chat, input_fn=hub.input_fn, output=hub.output, drop=lambda: False,
                 activity=hub.activity, autonomy=None if acceptance else hub.autonomy,
                 start_notes=not acceptance)
    finally:
        hub.request_stop()


def save_startup_error(path, message):
    # The detached service has no console; the launcher shows this text instead.
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(message, encoding='utf-8')
    except OSError:
        pass


def save_crash_traceback(path, tb_text):
    """Save a redacted crash traceback alongside web_service_error.txt for diagnostics."""
    try:
        from veil.system import diagnostics
        safe = diagnostics.redact_text(tb_text or '')[-4000:]
        if not safe.strip():
            return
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
    parser.add_argument('--no-browser', action='store_true', help=argparse.SUPPRESS)  # kept for older desktop builds
    parser.add_argument('--config-root', default='',
                        help=argparse.SUPPRESS)  # independent test instance: characters, persona and .env
    parser.add_argument('--data-dir', default='',
                        help=argparse.SUPPRESS)  # independent test instance: chat, memory, budget, endpoint
    parser.add_argument('--acceptance', action='store_true',
                        help=argparse.SUPPRESS)  # no autonomy or memory side effects
    args = parser.parse_args(argv)
    if args.acceptance and (not args.config_root or not args.data_dir):
        parser.error('--acceptance requires --config-root and --data-dir')
    hub = None
    token = None
    server = None
    config_root = Path(args.config_root).resolve() if args.config_root else ROOT
    data_dir = Path(args.data_dir).resolve() if args.data_dir else ROOT / 'data'
    if args.acceptance and (config_root == ROOT or data_dir == (ROOT / 'data').resolve()):
        parser.error('--acceptance must not use the formal config or data directory')
    endpoint_path = data_dir / 'web_service.json'
    error_path = data_dir / 'web_service_error.txt'
    try:
        store = Store(data_dir)
        with store.lock():
            budget = Budget(store)
            cfg = load_character(config_root, args.character)
            if args.acceptance:
                from dataclasses import replace
                cfg = replace(cfg, memory={}, voice=None,
                              windows_observation=None, windows_interaction=None,
                              screen_pop=None, glance=None)
            budget.autonomy_daily = cfg.autonomy['daily_budget_cny']
            if cfg.glance:
                budget.glance_daily = cfg.glance['daily_budget_cny']
            acceptance_limits = (Decimal('2'), Decimal('20')) if args.acceptance else None
            budget.bind_model_settings(cfg.models, acceptance_limits=acceptance_limits)
            client, model = make_model(config_root, cfg)
            background_client, background_model = make_model(config_root, cfg, provider=cfg.background_provider,
                                                             purpose='background')
            voice = make_voice(config_root, cfg, store, budget)
            activity = ActivityState(store.root / cfg.id / 'resident-state.json')
            from veil.system.runtime_monitor import RuntimeMonitor
            runtime_monitor = RuntimeMonitor(store, cfg.id, activity.enabled)
            use_memory = memory_available(cfg)
            hub = Hub(cfg.name, activity, media_root=store.root / cfg.id / 'media',
                      data_root=data_dir, config_root=config_root)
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
            port = server.server_address[1]
            save_endpoint(endpoint_path, port, token, server.RequestHandlerClass.gateway_token)
            failed = False
            try:
                with client, background_client:
                    from veil.tools.tools_agent import FilesystemTools
                    from veil.integrations.web_tools import WebTools
                    with FilesystemTools(config_root, cfg, store, web_factory=lambda root, config: WebTools(
                            root, config, budget=budget)) as tools:
                        if use_memory:
                            from veil.brain.memory_agent import Memory
                            with Memory(cfg, store, budget, model,
                                        runtime_monitor=runtime_monitor) as memory:
                                # Peter's background model judges which memories fit what she just said.
                                memory.attach_recall_judge(background_cfg(cfg), background_model or model, warm=True)
                                from veil.brain.memory_native import NativeMemoryTools, ToolSet
                                tools = ToolSet(tools, NativeMemoryTools(
                                    memory, cfg.tools['max_result_bytes'], model=model))
                                hub.memory_tools = tools.native
                                serve_chat(Chat(cfg, store, budget, model, memory, tools,
                                                approval=hub.approval, output=hub.output,
                                                voice=voice, runtime_monitor=runtime_monitor,
                                                background_model=background_model), hub,
                                           acceptance=args.acceptance)
                                for notice in memory.notices():
                                    hub.output(notice)
                        else:
                            serve_chat(Chat(cfg, store, budget, model, tools=tools,
                                            approval=hub.approval, output=hub.output,
                                            voice=voice, runtime_monitor=runtime_monitor,
                                            background_model=background_model), hub,
                                       acceptance=args.acceptance)
            except UserError as exc:
                hub.push('error', str(exc))
                save_startup_error(error_path, str(exc))
                failed = True
            finally:
                if hub.chat is not None:
                    hub.chat.mcp_services.close()
                hub.stop()
                time.sleep(1.5)   # let an open page read the final state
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


