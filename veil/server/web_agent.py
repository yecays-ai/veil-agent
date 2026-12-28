"""Local browser front end for the same chat loop the terminal uses."""
from concurrent.futures import Future
from contextlib import nullcontext
import argparse
import bisect
from collections import OrderedDict
from decimal import Decimal
import logging
from pathlib import Path
import secrets
import sys
import threading
import time

from veil.autonomy import phone_push
from veil.autonomy.autonomy import AutonomyController, BackgroundRunState
from veil.autonomy.glance import GlanceController
from veil.chat import interactions as chat_interactions, tool_schemas as chat_tools
from veil.chat.attachment_utils import MEDIA_ID_PATTERN, MediaFiles, media_ids as _media_ids
from veil.chat.message_media import compact_media
from veil.chat.delivery import flush_autonomy_messages, latest_read_message_id
from veil.chat.session import is_chat_command, run_chat
from veil.core.agent_types import RequestNotSent, SavedBubble, UserError, external_chat_source, identity_names, now
from veil.core.budget import ActivityState
from veil.core.model_settings import SettingsConflict
from veil.core.veil_agent import load_chat_profile, prepare_chat
from veil.paths import PROJECT_ROOT as ROOT
from veil.server import activity_view, settings_notices
from veil.server.chat_timeline import (
    MEDIA_WARNING, ChatAction, bubble_fields, project_timeline_quotes, queue_request_reply, restore_chat_timeline,
)
from veil.server.input_coordinator import (
    ChatInput as ChatInput,
    InputCoordinator as InputCoordinator,
    SubmissionReceipt,
)
from veil.server.http_transport import Listener
from veil.server.local_http import LocalRequestHandler, clear_endpoint, save_endpoint
from veil.system.ledger_recovery import Store
from veil.tools import user_notices
from veil.tools.tool_activity import visible_tool_timeline
from veil.tools.tool_facts import append_tool_receipt
from veil.windows.screen_pop import ScreenPop

MAX_LIVE_EVENTS, EVENT_TRIM_SLACK, APPROVAL_WAIT_SECONDS = 5000, 500, 600
logger = logging.getLogger(__name__)


class Hub:
    """Message list, single-lock input queue, and screen-pop bridge shared by the chat loop and HTTP handlers."""

    sticker_library = None
    set_activity = settings_notices.set_activity
    set_glance = settings_notices.set_glance
    set_quiet_hours = settings_notices.set_quiet_hours
    stop_turn = settings_notices.stop_turn
    request_reply = queue_request_reply

    def __init__(self, name, activity, media_root=None, data_root=None, config_root=None, *, starting=False):
        self.name, self.activity = name, activity
        self.data_root, self.config_root = Path(data_root) if data_root else ROOT / 'data', Path(config_root) if config_root else ROOT
        self.life_path = self.data_root / 'life-records.json'
        self.started_at, self.last_interaction, self.next_calendar_poll = time.time(), time.monotonic() - 1200, 0.0
        self.chat = self.memory_tools = self.acceptance_limits = self.pending = self.autonomy = self.glance = None
        self.last_client_seen = self.models_view = self.background_running = self.deferred_outputs = None
        self.events, self.last_event_id = [], 0
        self.busy, self.stopping, self.stopped, self.ready, self.models_reload_pending = True, False, False, False, False
        self.message_action_busy = False
        self.input_coordinator = InputCoordinator(
            is_stopping=lambda: self.stopping or self.stopped,
            is_user_stop=self._interrupt_input_wait, starting=starting,
        )
        self.cond = self.input_coordinator.cond
        self.background_state = BackgroundRunState(on_change=self.input_coordinator.notify_all)
        self._approval_answer = None
        self.screen_pop = ScreenPop(lambda: self.stopping or self.stopped)
        self.emitted_error_requests = OrderedDict()
        self.capability_record, self.current_capabilities = (lambda: None), (lambda: 'Current capabilities are not available.')
        self.runtime_status = lambda: {'state': 'healthy', 'classification': 'healthy', 'message': '运行正常。'}
        self.activity_transition = lambda enabled: self.activity.set(enabled)
        self.media = MediaFiles(media_root)

    autonomy_busy = property(lambda self: self.background_state.busy)
    autonomy_interrupted = property(lambda self: self.background_state.interrupted)

    @property
    def chat_occupied(self):
        return self.busy or self.message_action_busy

    def pending_approvals(self):
        return self.chat.pending_approvals.list()

    def decide_pending(self, body, *, shared_screen=False):
        item_id, decision = body.get('id'), body.get('decision')
        if not isinstance(item_id, str) or not item_id:
            raise UserError('缺少请求 id。')
        with self.cond:
            if self.stopping or self.stopped:
                raise UserError('服务正在退出。')
            item = (self.chat.pending_approvals.revoke(item_id) if decision == 'revoked'
                    else self.chat.pending_approvals.decide(item_id, decision, shared_screen=shared_screen,
                                                           apply=lambda r: settings_notices.approve_setting(self, r)))
            settings_notices.approval_decided(self, item, ChatAction)
        return item

    def voice_transcribed(self, media_id):
        # Early results travel with the user event. Deleted recordings have no live owner.
        with self.cond:
            if any(e['kind'] == 'user' and (e.get('media') or {}).get('id') == media_id and not e.get('delivery_rejected')
                   for e in reversed(self.events)):
                if media := self.media.info(media_id):
                    self.push('voice_status', '', media=media)

    def retry_voice_transcription(self, media_id, timeout=50, *, interruptible=False):
        if not (finished := self.media.start_voice_transcription(self.config_root, media_id)):
            return None, (self.media.info(media_id) or {}).get('transcription_error') or '语音识别任务较多，请稍后重试。'
        deadline = time.monotonic() + timeout
        done = False
        while True:
            if interruptible and (self.stopping or self.stopped):
                raise EOFError
            if interruptible and self.chat is not None and self.chat.user_stop.is_set():
                return None, None
            if done:
                break
            remaining = max(0.0, deadline - time.monotonic())
            done = finished.wait(min(remaining, 0.2) if interruptible else remaining)
            if not done and (not interruptible or time.monotonic() >= deadline):
                return None, '语音识别仍在进行；录音已保留，请稍后再看。'
        if not (media := self.media.info(media_id)):
            return None, '录音不存在或已损坏。'
        transcript = (media.get('transcript') or '').strip()
        return transcript or None, (None if transcript else media.get('transcription_error') or '没有识别出文字，录音已保留；可以重试识别。')

    def _wait_voice_input(self, media, *, preview=False):
        if not preview:
            self.push('voice_status', '', media={**media, 'transcription_pending': True})
        self.input_coordinator.set_transcribing(True)
        try:
            return self.retry_voice_transcription(media['id'], interruptible=True)
        finally:
            self.input_coordinator.set_transcribing(False)

    def _chat_input(self, queued, *, preview=False):
        media, complete = queued.media, queued.complete
        if queued.after_media in self.input_coordinator.retryable:
            if not preview:
                complete(False)
            return None
        if isinstance(media, dict) and media.get('kind') == 'voice':
            media = self.media.info(media.get('id')) or media
            transcript, err = (media.get('transcript') or '').strip(), media.get('transcription_error')
            native = not queued.stopped and self.chat is not None and self.chat.accepts_voice_audio(media)
            if not native and not transcript and not err and not queued.stopped:
                try:
                    transcript, err = self._wait_voice_input(media, preview=preview)
                except EOFError:
                    if not preview:
                        complete(False)
                    raise
            if not native and not transcript:
                if preview:
                    return None
                complete(False)
                return None
            media = self.media.info(media['id']) or dict(media)
            voice = ChatInput(('[voice message] ' + transcript).rstrip(), media, complete, queued.message_id,
                              persisted=queued.persisted, source=queued.source, reply_to=queued.reply_to)
            voice.received_at = queued.received_at
            queued = voice
            if not preview:
                self.push('voice_status', '', media={**media, 'transcription_pending': False})
        if media and not preview:
            with self.cond:
                self.deferred_outputs = [] if self.deferred_outputs is None else self.deferred_outputs
        return queued

    def voice_info(self, media_id, *, transcribe=False):
        media = self.media.info(media_id) or {}
        if transcribe and not media.get('transcript'):
            if not media:
                raise RequestNotSent('找不到原录音；未发送给模型。')
            transcript, err = self._wait_voice_input(media)
            media = self.media.info(media_id) or {}
            self.push('voice_status', '', media={**media, 'transcription_pending': False})
            if not transcript:
                raise RequestNotSent(err or '录音未转成文字；未发送给模型。')
        return media

    def _interrupt_input_wait(self):
        bg_yield = bool(self.chat and self.chat.bg and self.chat.bg.should_yield and self.chat.bg.should_yield())
        return bool(self.chat is not None and (self.chat.user_stop.is_set() or bg_yield))

    def _chat_batch(self, first):
        if self.input_coordinator.is_barrier(first):
            return first
        return self._assemble_chat_batch(self.input_coordinator.drain_batch(first))

    def _assemble_chat_batch(self, rows, *, consume=None):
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
            if (item := self._chat_input(row, preview=consume is not None)) is not None:
                converted.append(item)
            elif consume is not None:
                return None
        if not converted:
            return None
        events = [{'content': str(r), 'message_id': r.message_id, 'media': r.media, 'persisted': r.persisted,
                   'source': r.source, 'reply_to': r.reply_to, 'received_at': r.received_at} for r in converted]

        def complete(committed):
            try:
                if consume is not None and committed:
                    consume()
                for row in converted:
                    row.complete(committed)
            finally:
                self._flush_outputs()

        last, single = converted[-1], len(converted) == 1
        return ChatInput(
            '\n'.join(map(str, converted)), last.media if single else None, complete, last.message_id,
            events, persisted=single and last.persisted, source=last.source if single else None,
        )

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
        mid, rid = getattr(text, 'message_id', None), getattr(text, 'request_id', None)
        trace, receipt, body = getattr(text, 'trace', None), getattr(text, 'receipt', None), str(text)
        if receipt in ('message_processing', 'message_read') and isinstance(mid, str):
            self.push(receipt, '', message_id=mid)
        elif trace in ('thought', 'tool'):
            el = getattr(text, 'elapsed', None)
            extra = {
                **({'request_id': rid} if isinstance(rid, str) else {}),
                **({'elapsed': el} if isinstance(el, (int, float)) else {}),
            }
            self.push('trace', body, trace=trace, **extra)
        elif getattr(text, 'reset', False):
            with self.cond:
                self.push('reset', body, queued_ids=self.input_coordinator.queued_message_ids())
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

    def discard_voice(self, media_id, request_id=None):
        result = '录音已删除。'
        try:
            with self.media.lock:
                row = self.media.info(media_id)
                if not row or row.get('kind') != 'voice' or row.get('request_id') != (request_id or 'voice-' + media_id):
                    return None
                if bool(row.get('delivery_pending')) != bool(request_id):
                    return None
                try:
                    if self.chat:
                        with self.chat.store.mutex:
                            chat_interactions.retire_submissions(self.chat, voice_draft=media_id)
                finally:
                    self.media.discard(media_id)
        except (OSError, UserError):
            if not request_id and self.media.info(media_id):
                raise
            result = MEDIA_WARNING
            self.push('error', result)
        self.publish_removed([], draft_id=media_id)
        return result

    def _saved_user_row(self, request_id):
        if self.chat is not None:
            return next((r for r in reversed(self.chat.store.read_incremental(self.chat.path))
                         if r.get('message_id') == request_id and r.get('role') == 'user'), None)

    def finish_media_submission(self, committed, text, media, request_id, source=None, received=None, reply_to=None):
        local = not external_chat_source(source)
        voice = media and media.get('kind') == 'voice'
        if not committed and local:
            committed = self._saved_user_row(request_id) is not None
        if committed:
            if media:
                with self.cond:
                    self.push('user', text, media=self.media.finish_voice(media) if voice else media,
                              request_id=request_id, message_id=request_id, source=source,
                              **({'time': received} if received else {}), **({'reply_to': reply_to} if reply_to else {}))
            return
        if voice and local:
            self.discard_voice(media['id'], request_id)
            self.push('error', '语音未发送，请重新录制。', request_id=request_id)
            return
        if self.chat is not None and request_id:
            self.chat.fail_incoming([request_id], reason='submission_uncommitted')
        with self.cond:
            if self.input_coordinator.fail_submission(request_id) and local:
                if media:
                    self.push('message_removed', '', message_id=request_id)
                else:
                    self.push('message_updated', '', message_id=request_id, delivery_rejected='unsent')

    def _flush_outputs(self):
        with self.cond:
            buffered, self.deferred_outputs = self.deferred_outputs or (), None
        for item in buffered:
            self._publish_output(item)

    def _flush_autonomy_messages(self):
        if (chat := self.chat) is not None:
            flush_autonomy_messages(chat, self.cond, lambda: (
                self.chat is chat and not self.stopping and not self.stopped and not self.is_user_composing()
            ))

    def _take_chat_input(self, text):
        composing = not self.input_coordinator.is_barrier(text)
        if not isinstance(text, ChatAction):
            self.last_interaction = time.monotonic()
        if composing:
            if text.stopped and self.chat is not None:
                self.chat.user_stop.set()
            self.input_coordinator.wait_for_complete_expression(interruptible=True)
        with self.cond:
            if self.stopping or self.stopped:
                raise EOFError
            self.busy = True
        item = self._chat_batch(text)
        if composing and item is not None:
            orig = item.complete
            item.complete = lambda committed: (orig(committed), committed and self._flush_autonomy_messages())
        return item

    def input_fn(self, _prompt=''):
        timeout = 0
        while True:
            with self.cond:
                text = self.input_coordinator.take(timeout)
                timeout = 0
                self.busy, self.ready = text is not None, True
                if self.chat is not None:
                    self.chat.user_stop.clear()
            if text is None:
                if self.stopping or self.stopped:
                    raise EOFError
                self._flush_autonomy_messages()
                if self.chat is not None and not self.is_user_composing() and time.monotonic() >= self.next_calendar_poll:
                    self.next_calendar_poll = time.monotonic() + 5
                    from veil.life import life_care
                    try:
                        life_care.poll(self)
                    except (ValueError, OSError, UserError) as exc:
                        logging.warning('生活约定暂时无法核对，将在下一轮重试 (%s)', type(exc).__name__)
                    calendar = user_notices.claim_calendar_work(self.chat, time.monotonic() - self.last_interaction >= 1200)
                    with self.cond:
                        if (scheduled := calendar or user_notices.claim_due_scheduled_work(self.chat)) is not None:
                            self.busy = True
                            return ChatAction(*scheduled)
                with self.cond:
                    if self.chat is not None and not self.is_user_composing():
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
                timeout = 0.5
                continue
            if (item := self._take_chat_input(text)) is not None:
                return item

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
        return self._change_models(lambda m: m.save(payload, busy=self.chat_occupied or self.autonomy_busy))

    def use_model(self, role, model_id):
        return self._change_models(lambda m: m.use(role, model_id))

    def _enqueue(self, item, media, received, digest):
        text, request_id, source = str(item), item.message_id, item.source
        item.media = media
        stamp = received or now()
        if item.persisted:
            item.received_at = stamp
        restored = item.stopped and media and media.get('kind') != 'voice'
        if not restored:
            item.complete = lambda committed: self.finish_media_submission(committed, text, media, request_id, source, stamp, item.reply_to)
        kind = 'media_pending' if media and not restored else 'user'
        self.push(kind, text, request_id=request_id, message_id=request_id, source=source, time=stamp,
                  **({'reply_to': item.reply_to} if item.reply_to else {}),
                  **({'media': media} if media else {}))
        self.emitted_error_requests.pop(request_id, None)
        self.input_coordinator.accept(request_id, digest)
        self.input_coordinator.enqueue(item)

    def submit(self, text, request_id, media_id=None, *, source=None, received=None, after_media=None, reply_to=None):
        media_ids = media_id if isinstance(media_id, list) else [media_id] if media_id is not None else []
        if any(not isinstance(m, str) or not MEDIA_ID_PATTERN.fullmatch(m) for m in media_ids):
            return SubmissionReceipt('media')
        command = is_chat_command(text)
        if command and (media_id is not None or after_media is not None):
            return SubmissionReceipt('media_command')
        inputs = self.input_coordinator
        digest = chat_interactions.submission_digest(text, media_ids, reply_to)
        item = ChatInput(text, None, message_id=request_id, persisted=self.chat is not None, source=source,
                         after_media=after_media, reply_to=reply_to)
        with inputs.admission(item, digest) as rejected:
            if rejected:
                return SubmissionReceipt(rejected)
            chat, external = self.chat, external_chat_source(source)
            received = received or now()
            if reply_to and (command or not chat or not chat_interactions.quote_sources(chat, [{'reply_to': reply_to}])):
                return SubmissionReceipt('quote')
            media, blocked = None, False
            try:
                media = self.media.commit_uploads(media_id, request_id, digest)
                if media_id is not None and not media:
                    return SubmissionReceipt('media')
                local = item.persisted and not external
                with chat.store.mutex if local else nullcontext():
                    blocked = local and not command and chat_interactions.relationship_state(chat)['character']['blocked']
                    if blocked:
                        row = {'role': 'user', 'content': text, 'message_id': request_id, 'request_id': request_id,
                               'source': source, 'time': received, 'delivery_rejected': 'blocked', 'submission_digest': digest.hex(),
                               **({'reply_to': reply_to} if reply_to else {}),
                               **({'media': compact_media(media)} if media else {})}
                        chat.store.append(chat.path, row)
                    elif item.persisted:
                        chat.persist_incoming(text, request_id, media, source, received=received,
                                              stopped=item.stopped, after_media=after_media, reply_to=reply_to)
            except (OSError, ValueError, UserError) as exc:
                failure = SubmissionReceipt('media_storage' if media_id else 'storage', str(exc) if isinstance(exc, UserError) else '消息没能写入本机记录。')
                if not (media and media.get('kind') == 'voice' and not external):
                    return failure
                try:
                    row = self._saved_user_row(request_id) if blocked else None
                except (OSError, UserError):
                    return failure  # The recording may already belong to a saved chat row.
                if row is None:
                    self.discard_voice(media['id'], request_id)
                    return failure
            if blocked:
                if isinstance(media, dict) and media.get('kind') == 'voice':
                    self.media.finish_voice(media)
                with self.cond:
                    inputs.accept(request_id, digest)
                self.push('user', text, time=row['time'], source=source, **bubble_fields(self, row))
                return SubmissionReceipt('blocked')

            with self.cond:
                if not self.stopping and not self.stopped:
                    self._enqueue(item, media, received, digest)
                    if not self.autonomy_busy:
                        self.busy = True
                    elif command:
                        self.background_state.request_interrupt()
                    return SubmissionReceipt('accepted')
            if local:
                try:
                    if media and media.get('kind') == 'voice':
                        self.discard_voice(media['id'], request_id)
                    else:
                        chat.fail_incoming([request_id], reason='stopped')
                except OSError:
                    return SubmissionReceipt('media_storage')
            return SubmissionReceipt('stopped')

    def _remove_unreferenced_media(self, media):
        if not (candidates := set(_media_ids(*(media if isinstance(media, list) else [media])))):
            return
        for row in self.chat.store.read_incremental(self.chat.path):
            candidates.difference_update(_media_ids(row.get('media'), *(row.get('attachments') or [])))
        if candidates:
            self.media.discard(*candidates)

    def publish_virtual_card(self, message_id, card, content=''):
        self.push('message_updated', content or '', message_id=message_id, virtual_card=card)

    def publish_recalled(self, row):
        return self.publish_removed([row], recalled=True)

    def publish_edit(self, row):
        mid, text = row['message_id'], row['content']
        with self.cond:
            for event in self.events:
                if event.get('message_id') == mid and (event.get('edited') or event['kind'] in ('user', 'assistant')):
                    event['text'] = text
                    event.pop('activity_texts', None)
            self.push('message_updated', text, message_id=mid, edited=True, favorite=row.get('favorite', False),
                      **self._refresh_activities(mid, row))

    def _refresh_activities(self, mid, row):
        # Match the live notice to the same interaction used by timeline restoration.
        notices = {e['time']: e for e in self.events if e['kind'] == 'interaction_activity' and e.get('message_id') == mid}
        if not notices:
            return {}
        changes = {}
        for item in chat_interactions.read_interactions(self.chat):
            if item.get('message_id') == mid and (notice := notices.get(item['at'])):
                if activity := chat_interactions.interaction_activity(self.chat, item, row):
                    changes[notice['id']] = notice['text'] = activity['text']
        return {'activity_texts': changes}

    def publish_removed(self, rows, *, recalled=False, draft_id=None):
        ids = {r['message_id'] for r in rows}
        media = [item for r in rows for item in (r.get('media'), *(r.get('attachments') or []))]
        media_ids = set(_media_ids(*media))
        if draft_id:
            media_ids.add(draft_id)
        with self.cond:
            # Replay must not expose retired payloads, even before the client applies the removal.
            kept = []
            for event in self.events:
                if event.get('message_id') in ids and event['kind'] != 'interaction_activity':
                    if recalled and event['kind'] in ('user', 'assistant'):
                        stub = {k: event[k] for k in ('id', 'kind', 'time', 'message_id', 'request_id', 'input_message_ids') if k in event}
                        kept.append({**stub, 'text': '[Message recalled]', 'recalled': True})
                elif event['kind'] not in ('voice_status', 'media_pending') or event['media'].get('id') not in media_ids:
                    kept.append(event)
            self.events = kept
            if draft_id:
                self.push('message_removed', '', media_id=draft_id)
            for row in rows:
                self.push('message_recalled' if recalled else 'message_removed',
                          '[Message recalled]' if recalled else '', message_id=row['message_id'],
                          **self._refresh_activities(row['message_id'], None))
            if any(r.get('role') == 'user' for r in rows) and (mid := latest_read_message_id(self.chat)):
                if not any(e['kind'] == 'message_read' and e.get('message_id') == mid for e in kept):
                    self.push('message_read', '', message_id=mid)
        try:
            self._remove_unreferenced_media(media)
        except (OSError, UserError):
            self.push('error', MEDIA_WARNING)
            return MEDIA_WARNING

    def approval(self, prompt, *, should_stop=None):
        with self.cond:
            if self.stopping or self.stopped or (should_stop and (should_stop() or self.pending is not None)):
                return 'cancel'
            result = self._approval_answer = Future()
            event_id = self.pending = self.push('approval', prompt)
            self.cond.notify_all()
        settings_notices.publish_approval_request(self, live_id=event_id)
        deadline = time.monotonic() + APPROVAL_WAIT_SECONDS
        with self.cond:
            while not result.done():
                if self.pending != event_id:
                    return 'cancel'  # superseded; never consume another card's answer
                if self.stopping or self.stopped or (should_stop and should_stop()):
                    self.pending = None
                    self.push('notice', '已取消。')
                    return 'cancel'
                if (rem := deadline - time.monotonic()) <= 0:
                    self.pending = None
                    self.push('notice', '审批等待超时，操作没有执行。')
                    return 'timeout'
                self.cond.wait(min(0.5, rem))
            answer = 'cancel' if should_stop and should_stop() else result.result()
            self.push('notice', '已同意。' if answer == 'y' else '已取消。' if answer == 'cancel' else '已拒绝。')
            return answer

    def answer(self, approval_id, answer):
        with self.cond:
            if self.stopping or self.stopped or approval_id is None or approval_id != self.pending:
                return False
            self.pending = None
            self._approval_answer.set_result(answer)
            self.cond.notify_all()
            return True

    def is_user_composing(self, *, include_queued=True):
        return self.input_coordinator.is_composing(include_queued=include_queued)

    def claim_steer(self, *, wait=True):
        coord = self.input_coordinator
        if not coord.steer_pending():
            return None
        if not wait:
            return coord.preview_steer(assemble=self._assemble_chat_batch)
        if not coord.wait_for_complete_expression(interruptible=True):
            return None
        first = coord.take(steer=True)
        return None if first is None else self._chat_batch(first)

    # ── Screen-pop bridge ──

    def request_screen_pop(self, command, *, request_id=None, call_id=None, autonomy_run_id=None, desktop_unavailable=None):
        result = ({'state': 'failed', 'reason': desktop_unavailable} if desktop_unavailable
                  else self.screen_pop.show({**command, 'name': self.name}, (request_id, call_id, autonomy_run_id)))
        if result.get('reason') not in {'locked', 'unavailable', 'platform', 'probe_failed'} or not self.chat or self.stopping or self.stopped:
            return result
        if not phone_push.send_screen_notice(self.chat.cfg, command['style'], self.chat.store):
            return result
        label = {'popup': '弹窗', 'danmaku': '弹幕'}[command['style']]
        if row := self.chat.user_notices.record_timeline(f'{label}已发手机通知：{command["text"]}', kind='phone_screen_pop'):
            self.push('system', row['content'], time=row['time'], message_id=row['message_id'])
        return {'state': 'phone'}

    def record_screen_pop_event(self, body):
        if (chat := self.chat) is None:
            return False

        def save(command, context, event, total, item):
            request_id, call_id, run_id = context
            style, stamp = command['style'], now()
            row = {'request_id': request_id, 'call_id': call_id, 'tool': 'ambush_screen',
                   'path': style, 'state': '成功', 'time': stamp, 'screen_pop_event': event,
                   'screen_pop_style': style, 'screen_pop_total': total}
            if run_id:
                row['autonomy_run_id'] = run_id
            if item is not None:
                row['screen_pop_item'] = item
            else:
                from veil.brain.recent_experiences import record_screen_message
                call_id = call_id or command['id']
                try:
                    record_screen_message(chat.store, chat.cfg, call_id=call_id, text=command['text'],
                                          style=style, stamp=stamp, run_id=run_id)
                except (OSError, UserError):
                    pass
                row.update(call_id=call_id, screen_pop_text=command['text'])
            append_tool_receipt(chat.store, chat.cfg.id, row)
            self._tool_activity_cache = None
            return row

        accepted, row = self.screen_pop.record_event(body, save)
        if row:
            receipt = visible_tool_timeline([row], '')[0]
            eid = self.push('system', receipt['content'], time=receipt['time'], message_id=receipt['message_id'])
            phone_push.notify(chat.cfg, row['screen_pop_style'], store=chat.store, view=(self, eid))
        return accepted

    def events_after(self, after):
        with self.cond:
            return self.events[bisect.bisect_right(self.events, after, key=lambda e: e['id']):]

    def snapshot(self, after, *, compact=False, context='full'):
        notices = getattr(self.chat, 'user_notices', None)
        jobs, agents = getattr(notices, 'host_jobs', None), getattr(notices, 'subagents', None)
        with self.cond:
            busy = isinstance(self.input_coordinator.peek_head(), ChatInput) if self.autonomy_busy else self.busy
            data = {'events': self.events_after(after), 'busy': busy,
                    'message_action_busy': self.message_action_busy, 'supports_reply_to': True,
                    'transcribing_voice': self.input_coordinator.transcribing_voice, 'stopping': self.stopping and not self.stopped,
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


def _restore_chat(chat, hub):
    history = chat.store.read_incremental(chat.path)
    inputs = hub.input_coordinator
    incoming, settled = chat.recover_uncommitted_incoming(history)
    inputs.restore_receipts(settled, hub.media.info)
    unsent = [{**row, 'delivery_rejected': 'unsent'} for row, state in settled
              if state == 'failed' and chat_interactions.local_text_submission(row)
              and not is_chat_command(row['content']) and row.get('time', '') >= chat.history_window['cutoff']]
    restore_chat_timeline(hub, chat, unsent=unsent)
    tracked_voice = {m['id'] for row in history if isinstance(m := row.get('media'), dict) and m.get('kind') == 'voice'}
    for row in incoming:
        mid, media, source = row['message_id'], row.get('media'), row.get('source')
        if media and media.get('kind') == 'voice':
            info = hub.media.info(media['id']) or {}
            native = row.get('native_audio') and not row.get('stopped') and chat.accepts_voice_audio(media)
            if not external_chat_source(source) and (info.get('delivery_error') or not (native or (info.get('transcript') or '').strip())):
                hub.finish_media_submission(False, row['content'], media, mid, source)
                inputs.accept(mid, chat_interactions.receipt_digest(row))
                continue
            tracked_voice.add(media['id'])
        item = ChatInput(row.get('content') or '', media, message_id=mid, persisted=True, source=source,
                         after_media=row.get('after_media'), reply_to=row.get('reply_to'))
        item.stopped = row.get('stopped', False)
        hub._enqueue(item, media, row.get('time'), chat_interactions.receipt_digest(row))
    hub.media.discard_unsent_voice(tracked_voice)


def serve_chat(chat, hub, acceptance=False):
    hub.chat = chat
    hub.activity.bind(chat)
    files = chat.files
    has_lab = getattr(files, 'host_ready', False) and callable(getattr(files, 'read_lab_attachment', None))
    chat.bind_channel_hooks(
        message_receipt_output=hub.output, sticker_library=hub.sticker_library, claim_steer=hub.claim_steer, steer_pending=hub.input_coordinator.steer_pending,
        wait_for_composer=lambda: hub.input_coordinator.wait_for_complete_expression(interruptible=True), screen_pop_handler=hub.request_screen_pop,
        virtual_card_changed=hub.publish_virtual_card, message_recalled=hub.publish_recalled, message_removed=hub.publish_removed,
        activity_enabled=hub.activity.enabled, glance_enabled=lambda: hub.glance is not None and hub.glance.enabled(),
        voice_info=hub.voice_info, attachment_reader=files.read_lab_attachment if has_lab else None,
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
    _restore_chat(chat, hub)
    hub.autonomy, hub.glance = (None, None) if acceptance else (AutonomyController(chat, hub), GlanceController(chat, hub))
    if hub.autonomy is not None:
        hub.autonomy.glance = hub.glance
    hub.capability_record = lambda: chat_tools.capability_history_record(chat)
    hub.activity_transition = lambda enabled: chat_tools.set_activity_enabled(chat, hub.activity, enabled)
    hub.current_capabilities = lambda: chat_tools.current_capability_snapshot(chat)
    if chat.runtime_monitor:
        hub.runtime_status = lambda: chat.runtime_monitor.snapshot(chat.long_tasks, chat.files)
    from veil.integrations.qq_adapter import bind_qq
    hub.input_coordinator.release_admission()
    bind_qq(hub, chat)
    try:
        run_chat(chat, input_fn=hub.input_fn, output=hub.output, drop=lambda: False,
                 activity=hub.activity, autonomy=hub.autonomy, start_notes=not acceptance)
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
    for flag, kw in (
        ('--no-browser', {'action': 'store_true'}), ('--config-root', {'default': ''}),
        ('--data-dir', {'default': ''}), ('--acceptance', {'action': 'store_true'}),
    ):
        p.add_argument(flag, help=argparse.SUPPRESS, **kw)
    args = p.parse_args(argv)
    if args.acceptance and (not args.config_root or not args.data_dir):
        p.error('--acceptance requires --config-root and --data-dir')
    config_root = Path(args.config_root).resolve() if args.config_root else ROOT
    data_dir = Path(args.data_dir).resolve() if args.data_dir else ROOT / 'data'
    if args.acceptance and (config_root == ROOT or data_dir == (ROOT / 'data').resolve()):
        p.error('--acceptance must not use the formal config or data directory')
    hub = token = server = None
    endpoint_path, error_path = data_dir / 'web_service.json', data_dir / 'web_service_error.txt'
    try:
        store = Store(data_dir)
        with store.lock():
            limits = (Decimal('2'), Decimal('20')) if args.acceptance else None
            overrides = (
                dict(memory={}, voice=None, windows_observation=None,
                     windows_interaction=None, screen_pop=None, glance=None)
                if args.acceptance else {}
            )
            cfg, budget = load_chat_profile(config_root, store, args.character, acceptance_limits=limits, **overrides)
            connect, use_memory = prepare_chat(config_root, cfg, store, budget)
            activity = ActivityState(store.root / cfg.id / 'resident-state.json')
            from veil.chat.stickers import StickerLibrary
            from veil.system.runtime_monitor import RuntimeMonitor
            runtime_monitor = RuntimeMonitor(store, cfg.id, activity.enabled)
            hub = Hub(cfg.name, activity, media_root=store.root / cfg.id / 'media', data_root=data_dir, config_root=config_root, starting=True)
            if cfg.memory and cfg.memory.get('enabled') and not use_memory:
                hub.push('notice', '模型还没有选择，记忆后台暂未启动；请在设置里选择模型后重启。')
            hub.acceptance_limits, hub.sticker_library, token = limits, StickerLibrary(store.root / 'stickers'), secrets.token_urlsafe(24)
            try:
                server = start_server(hub, token, args.port)
            except OSError:
                raise UserError('网页服务未能启动；请稍后重试。') from None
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
