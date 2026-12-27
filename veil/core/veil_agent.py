"""Assemble a chat session and route its turns."""
import base64
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from dataclasses import replace
import json
import math
from pathlib import Path
import threading
import uuid

from veil import prompts
from veil.autonomy import long_tasks
from veil.chat import (
    delivery as chat_delivery, interactions as chat_interactions,
    reply_cadence as chat_cadence, tool_schemas as chat_tools,
)
from veil.chat.attachment_utils import MAX_PHOTO_BYTES, MEDIA_ID_PATTERN, MEDIA_TYPES, project_media, voice_recording
from veil.chat.delivery import TurnState, record_processing, saving
from veil.chat.history_compaction import conversation_groups
from veil.chat.interactions import memory_mode, private_interaction_notices, self_facts as self_facts
from veil.chat.request_context import (
    autonomy_message_facts, model_history_messages, prepare_request, start_request, user_message_content,
)
from veil.chat.session import pending_deletion_context as pending_deletion_context, run_chat as run_chat
from veil.chat.tool_turn import start_tool_turn
from veil.core.agent_types import (
    AUTONOMY_WAKE as AUTONOMY_WAKE, BudgetExceeded, ChatOutput as ChatOutput, EmptyReplyError,
    LifeNotice, RequestFailed, RequestNotSent, TooLong, UserError, external_chat_source,
    character_can_read_chat, character_chat_batch_text, identity_text, now, timeline_time,
)
from veil.core.budget import ActivityState as ActivityState, Budget as Budget
from veil.core.character_config import Character as Character, load_character as load_character
from veil.core.facts import (
    estimate_message_tokens as estimate_message_tokens,
    estimate_request_tokens as estimate_request_tokens,
    request_byte_size as request_byte_size,
)
from veil.core.model_client import make_model as make_model
from veil.core.model_request import messages_have_images
from veil.core.model_routing import ModelRouter
from veil.core.model_settings import SettingsError
from veil.paths import atomic_write_bytes
from veil.persona import persona_versions
from veil.persona.background import append_context_log, context_chars, request_kind
from veil.persona.voice_style import VoiceStyle
from veil.system.ledger_recovery import Store as Store
from veil.tools import pending_approvals as approval_requests
from veil.tools.tool_activity import interrupted_tool_action_context, visible_tool_timeline

PHOTO_MIME_TYPES = {'image/png', 'image/jpeg', 'image/gif', 'image/webp'}
_CHANNEL_HOOKS = frozenset({
    'message_receipt_output', 'sticker_library', 'claim_steer', 'steer_pending', 'screen_pop_handler',
    'virtual_card_changed', 'wait_for_composer', 'message_recalled', 'message_removed', 'activity_enabled',
    'glance_enabled', 'voice_info', 'attachment_reader', 'attachment_saver', 'attachment_discarder',
})


def history_keep(total, limit):
    """Drop history in quarter-window chunks so prefix caches stay warm."""
    chunk = limit // 4
    return min(total, limit) if chunk < 2 or total <= limit else limit - chunk + 1 + (total - limit - 1) % chunk


class Chat:
    def __init__(self, cfg, store, budget, model, memory=None, tools=None, approval=input, output=print,
                 voice=None, runtime_monitor=None, background_model=None, *, files=None, memory_tools=None,
                 windows=None, windows_interaction=None, display_tool=None, notices=None):
        from veil.autonomy.investigation_checkpoint import InvestigationCheckpoint
        from veil.autonomy.long_tasks import LongTaskStore, PausedTasks
        from veil.autonomy.thoughts import ThoughtIndex
        from veil.integrations.mcp_services import MCPServices
        from veil.life.life_records import LifeRecords
        from veil.tools.host_turn import HostTurn
        from veil.tools.pending_approvals import PendingApprovals
        from veil.tools.user_notices import UserNotices

        prompts.validate()
        self.cfg, self.store, self.budget, self.model, self.background_model = cfg, store, budget, model, background_model
        self.turn, self.bg, self.model_router = TurnState(), None, ModelRouter(store, cfg.id, models=cfg.models)
        self.path, self.session_path = f'{cfg.id}/chat.jsonl', store.root / cfg.id / 'chat-session.json'
        self._photo_cache = OrderedDict()
        self.files, self.memory_tools = files, memory_tools
        self.windows, self.windows_interaction, self.display_tool = windows, windows_interaction, display_tool
        self.user_notices = notices or UserNotices(store.root, cfg.id, cfg=cfg)
        if notices is None:
            self.user_notices.bind_background_jobs(getattr(files, 'host_execution_enabled', None))
        self.pending_approvals = PendingApprovals(store.root, cfg.id, cfg=cfg)
        self.pending_approvals.recover_model_grants(budget)
        self.history, self.rounds = self.recent()
        self.opening_pending = not any(m.get('role') == 'assistant' and not m.get('autonomy_run_id') for m in self.history_events)
        self.opening_refresh_needed = self.trim_noted = False
        self.last_self = self.trim_note = None
        self.memory, self.tools, self.approval, self.output, self.voice = memory, tools, approval, output, voice
        from veil.integrations.mcp_local import default_services
        initial_services, managed_env = default_services(cfg)
        from veil.life.nowhere_integration import service_config, service_environment
        initial_services.append(service_config())
        managed_env['nowhere'] = service_environment(store.root / cfg.id / 'nowhere')
        self.mcp_services = MCPServices(store.root / cfg.id / 'mcp-services.json',
                                        initial_services=initial_services, managed_env=managed_env, cfg=cfg,
                                        host_execution_allowed=lambda: getattr(files, 'host_execution_enabled', False) is True)
        if (cfg.tools or {}).get('enabled', True):
            self.mcp_services.start_healing()
        self.host_turn, self.paused_tasks = HostTurn(cfg.id), PausedTasks(self.model_router, budget, cfg.id)
        self.long_tasks = LongTaskStore(store, cfg.id, host_jobs=hasattr(self.user_notices, 'host_jobs'))
        self.investigation = InvestigationCheckpoint(store, cfg.id, self.long_tasks)
        self.life_records = LifeRecords(store, cfg.id, cfg)
        self.life_records.on_lan_record_changed = self._notify_lan_record_changed
        try:
            self.life_records.ensure_checks_started()
        except OSError:
            pass
        self.thoughts, self.autonomy_controller = ThoughtIndex(store, cfg.id), None
        self.task_tools_enabled = bool(cfg.tools and cfg.tools.get('max_steps', 1) != 1)
        self.tool_mode = bool((cfg.tools and cfg.tools.get('enabled', True)) or (tools and tools.tools) or self.task_tools_enabled)
        self.tool_groups, self.expanded_groups = tuple((cfg.tools or {}).get('tool_groups', ())), {}
        self._saved_chat_expanded_groups = None
        self.voice_style = VoiceStyle(store, cfg.id, cfg.voice_style, cfg.name, cfg.user_name) if getattr(cfg, 'voice_style', None) else None
        self.profile = self.user_persona = self.experience = self.consolidation = None
        if getattr(cfg, 'profile', None):
            from veil.brain.learned_context import LearnedContext
            ps = dict(cfg.profile)
            if not ps.get('learned') and str(ps.get('file') or '').endswith('.md'):
                ps.update(file=Path(ps['file']).with_suffix('.json').name, legacy_file=ps.get('legacy_file', ps['file']),
                          facts_max_bytes=ps.get('facts_max_bytes') or ps.get('max_bytes', 3000))
            self.profile = LearnedContext(store.root, cfg.id, ps, cfg=cfg)
            if self.memory is not None:
                self.memory.reverify_relationship_evidence = self.profile.reverify_relationship_evidence
                if getattr(self.memory, 'recovered_chat_changes', False):
                    chat_interactions._recheck_evidence(self, (), True)
        if getattr(cfg, 'user_persona', None) and getattr(cfg, 'persona_path', None):
            from veil.persona.user_persona import UserPersona
            self.user_persona = UserPersona(Path(cfg.persona_path).parent, cfg.user_persona, cfg=cfg)
        self.pending_replacements = set()
        if getattr(memory, 'event_memory', None):
            self.pending_replacements.update(mid for row in store.read_incremental(self.path)
                                             for mid in row.get('replaced_message_ids', ()))
        if self.pending_replacements:
            chat_interactions.retire_changed_sources(self, replaced=self.pending_replacements)
        self.activity_enabled, self._active_capability_schemas = (lambda: False), None
        for hook in (*_CHANNEL_HOOKS - {'activity_enabled', 'glance_enabled'}, 'publish_timeline', 'interaction_updated'):
            setattr(self, hook, None)
        self.user_stop, self.runtime_monitor = threading.Event(), runtime_monitor
        exp_cfg = (getattr(cfg, 'memory', None) or {}).get('experience')
        if exp_cfg is not None and self.memory is not None and hasattr(self.memory, 'event_memory'):
            from veil.brain.experience_memory import ExperienceMemory, load_settings
            self.experience = ExperienceMemory(cfg, store, budget, model, self.path, self.memory, load_settings(exp_cfg))
        if store is not None and budget is not None:
            from veil.brain.cognitive_consolidation import CognitiveConsolidator
            src = background_model if background_model is not None else model
            self.consolidation = CognitiveConsolidator(
                background_cfg(cfg) if background_model is not None else cfg, store, budget,
                getattr(src, '__dict__', {}).get('raw') or src, memory=self.memory, profile=self.profile)

    def start_memory_background_tasks(self):
        for task in (self.experience, self.consolidation):
            if task:
                task.start()

    def stop_memory_background_tasks(self):
        for task in (self.experience, self.consolidation):
            if task:
                task.stop()

    def refresh_tool_inventory(self):
        try:
            self.tool_inventory_snapshot = chat_tools.tool_schemas(self, inventory=True)
        except Exception:
            pass

    def claim_due_reply_later(self):
        return chat_cadence.claim_due_reply_later(self)

    def background_turn(self, run_id, **kwargs):
        return chat_delivery.background_turn(self, run_id, **kwargs)

    def start_new_conversation(self, *, queued=False):
        self.paused_tasks.cancel_paused_task('new_conversation')
        # A queued /new is a FIFO barrier. Any pending inputs now belong to the new session.
        if not queued and (uncommitted := self.recover_uncommitted_incoming()[0]):
            self.cancel_incoming([r['message_id'] for r in uncommitted if r.get('message_id')], reason='new_conversation')
        payload = json.dumps({'start': len(self.store.read_incremental(self.path)), 'started_at': now()}) + '\n'
        atomic_write_bytes(self.session_path, payload.encode('utf-8'))
        self.history, self.rounds = self.recent()
        self.opening_pending, self.opening_refresh_needed, self.last_self, self.trim_note, self.trim_noted = True, True, None, None, False

    def _notify_lan_record_changed(self, before, after):
        label = lambda r: ' '.join(p for p in (str(r.get('date') or '')[5:].replace('-', '/'), r.get('time') or '', str(r.get('title') or '')) if p)
        old, new = label(before), label(after)
        same_daily = (
            after.get('repeat') == 'daily' and before.get('state') != after.get('state')
            and all(before.get(k) == after.get(k) for k in ('title', 'content', 'date', 'time', 'kind', 'repeat'))
        )
        if same_daily:
            return
        kind = {'event': '日程', 'note': '待办'}.get(after.get('kind'), '记录')
        change = (new + ('（标成已完成）' if after.get('state') == 'completed' else '（改回未完成）') if before.get('state') != after.get('state') and old == new else
                  old + ' → ' + new if old != new else
                  new + ('（改成每天重复）' if after.get('repeat') == 'daily' else '（改成不重复）' if before.get('repeat') == 'daily' else f'（改成{kind}）')
                  if before.get('repeat') != after.get('repeat') or before.get('kind') != after.get('kind') else new + '（改了内容）')
        sink = (self.bg.on_message if self.turn.autonomy and self.bg else None) or self.output
        sink(LifeNotice(identity_text(f'{{character_name}} 改了你的{kind}：{change}', self.cfg), after.get('id')))

    def reload_persona(self):
        if not (path := getattr(self.cfg, 'persona_path', None)):
            raise UserError('这个角色没有本机人设文件。')
        try:
            text = Path(path).read_text(encoding='utf-8-sig').strip()
        except OSError as exc:
            raise UserError(f'读不到人设：{exc}') from exc
        if not text:
            raise UserError('人设文件为空，没有保存。')
        persona_versions.snapshot(Path(path))
        self.cfg.persona = text

    def _capture_work_checkpoint(self, autonomy=False):
        if not autonomy and not (self.bg and self.bg.is_glance) and (self.cfg.context or {}).get('work_checkpoint', True):
            try:
                self.investigation.capture_work()
            except UserError:
                pass

    def _conversation_key(self):
        return f'conversation:{self.session_start}'

    def recent(self, *, reaction_notice=None, dropped_groups=None):
        events = self.store.read_incremental(self.path)
        try:
            try:
                state = json.loads(self.session_path.read_text(encoding='utf-8'))
            except FileNotFoundError:
                state = {'start': 0}
            if type(start := state['start']) is not int or not 0 <= start <= len(events):
                raise ValueError('invalid session cursor')
        except (OSError, ValueError, UnicodeError, TypeError, KeyError) as exc:
            raise UserError('新对话状态无法读取，已停止；请保留 data 文件夹。') from exc
        try:
            self.session_start = start
            groups = conversation_groups(events, start)
        except (KeyError, ValueError, TypeError) as exc:
            raise UserError('聊天记录无法读取，已停止；请保留 data 文件夹。') from exc
        total, keep = len(groups), history_keep(len(groups), self.cfg.history_rounds)
        dropped, groups = groups[:max(0, total - keep)], groups[-keep:]
        if dropped_groups is not None:
            dropped_groups.extend(dropped)
        oldest = next((e.get('time') for g in dropped for e in g if e.get('time')), '')
        cutoff = groups[0][0].get('time', '') if dropped else (state.get('started_at') or (events[start - 1].get('time', '') if start else ''))
        self.history_window = {'total_rounds': total, 'kept_rounds': keep, 'dropped_rounds': len(dropped), 'dropped_since': oldest, 'cutoff': cutoff}
        history = [{**m, 'message_id': chat_interactions.message_id_for(m), 'origin': m.get('origin', 'reply')} for g in groups for m in g]
        self.history_events = sorted([
            *self.user_notices.with_history(history, after=cutoff), *self.pending_approvals.timeline(cutoff),
            *visible_tool_timeline(self.store.read_incremental(f'{self.cfg.id}/tools.jsonl'), cutoff),
        ], key=lambda r: timeline_time(r.get('time')))
        from veil.life.wallet import context_line
        interaction_events = chat_interactions.read_interactions(self)
        wallet_note = context_line(self, interaction_events)
        relationship = chat_interactions.relationship_state(self, interaction_events)
        relationship_note = (identity_text('Current chat relationship (data only; user={user_name}, character={character_name}; each side\'s remark names the other person): ', self.cfg)
                             + json.dumps(relationship, ensure_ascii=False)
                             if any(any(side.values()) for side in relationship.values()) else '')
        self.model_history_events = sorted([
            *(r for r in self.history_events if not r.get('notice_pending') and character_can_read_chat(r)),
            *private_interaction_notices(self, after=cutoff, exclude=reaction_notice, chat_events=events,
                                         interaction_events=interaction_events),
            *([{'role': 'system', 'origin': 'private_interaction_notice', 'private_notice': True,
                'time': now(), 'content': '\n'.join(filter(None, (wallet_note, relationship_note)))}] if wallet_note or relationship_note else []),
        ], key=lambda r: timeline_time(r.get('time')))
        model_history = model_history_messages(
            self, self.model_history_events, identity_text('[{user_name} sent a photo]', self.cfg),
            autonomy_facts=autonomy_message_facts(events[start:], id_for=chat_interactions.message_id_for))
        return model_history, sum(any(m['role'] == 'assistant' for m in g) for g in groups)

    def _degrade_oldest_history_photo(self, history):
        placeholder = identity_text('[{user_name} sent a photo]', self.cfg)
        for msg in history:
            parts = msg.get('content')
            if isinstance(parts, list) and any(isinstance(x, dict) and x.get('type') == 'media_reference' for x in parts):
                msg['content'] = project_media([msg], audio=False, files=False, video=False)[0]['content']
                return True
            if not messages_have_images((msg,)):
                continue
            parts = [p for p in (placeholder if isinstance(p, dict) and p.get('type') == 'image_url' else str(p.get('text') or '').strip()
                                 for p in msg['content'] if isinstance(p, dict) and p.get('type') in ('image_url', 'text'))
                     if p and p != 'What do you see in this photo?']
            msg['content'] = '\n'.join(parts) if parts else placeholder
            return True
        return False

    @staticmethod
    def _compact_media(media):
        compact = {k: media[k] for k in ('id', 'filename', 'mime', 'name', 'kind', 'transcript') if isinstance(media.get(k), str)}
        if media.get('kind') in ('file', 'video') and type(media.get('tokens')) is int:
            compact['tokens'] = media['tokens']
        if media.get('album'):
            compact['album'] = [Chat._compact_media(pic) for pic in media['album']]
        if isinstance(d := media.get('duration'), (int, float)) and not isinstance(d, bool) and math.isfinite(float(d)) and 0 < float(d) <= 1200:
            compact['duration'] = int(d) if float(d).is_integer() else round(float(d), 1)
        return compact

    def reply_route_for_user(self, event):
        source = event.get('source')
        channel = self.mcp_services.channel(source) if external_chat_source(source) else None
        return channel.reply_route(event.get('message_id')) if channel else [source]

    def reply_route_for_request(self, request_id):
        if request_id:
            for row in reversed(self.store.read_incremental(self.path)):
                if row.get('role') == 'user' and not row.get('recalled') and request_id in (row.get('request_id'), row.get('message_id')):
                    return self.reply_route_for_user(row)
        return [None]

    @property
    def reply_source(self):
        return (self.turn.reply_route or [None])[0]

    def set_reply_route(self, route):
        self.turn.reply_route = route

    def reply_channel(self):
        if self.turn.autonomy or not external_chat_source(self.reply_source):
            return None
        if (channel := self.mcp_services.channel(self.reply_source)) is None:
            raise RequestFailed('原聊天入口未连接，未发送回复。')
        channel.check_reply(self.turn.reply_route, self.turn.reply_origin)
        return channel

    def accepts_voice_audio(self, media):
        modalities = self.cfg.provider.get('input_modalities')
        return media.get('mime') == 'audio/wav' and isinstance(modalities, list) and 'audio' in modalities

    def persist_incoming(self, text, message_id, media=None, source=None, *, received=None, stopped=False, after_media=None, reply_to=None):
        event = {'role': 'user', 'content': text, 'request_id': message_id, 'message_id': message_id or uuid.uuid4().hex,
                 'time': received or now(), 'state': 'received', 'source': source,
                 **({'media': self._compact_media(media)} if isinstance(media, dict) else {})}
        if after_media:
            event['after_media'] = after_media
        if reply_to:
            event['reply_to'] = reply_to
        if stopped:
            event['stopped'] = True
        if media and self.accepts_voice_audio(media):
            event['native_audio'] = True
        self.store.append(f'{self.cfg.id}/incoming-submissions.jsonl', event)
        return event['message_id']

    def record_incoming_state(self, message_ids, state, **detail):
        for mid in dict.fromkeys(m for m in message_ids if isinstance(m, str) and m):
            self.store.append(f'{self.cfg.id}/incoming-submissions.jsonl', {'message_id': mid, 'state': state, 'time': now(), **detail})

    def mark_incoming_processing(self, message_ids):
        self.record_incoming_state(message_ids, 'processing')

    def commit_incoming(self, message_ids):
        self.record_incoming_state(message_ids, 'committed')

    def fail_incoming(self, message_ids, reason='failed'):
        self.record_incoming_state(message_ids, 'failed', reason=str(reason))

    def cancel_incoming(self, message_ids, reason='cancelled'):
        self.record_incoming_state(message_ids, 'cancelled', reason=str(reason))

    def recover_uncommitted_incoming(self, history=None):
        """Reconcile the submission journal with saved chat before deciding what can run."""
        entries = {}
        for event in self.store.read_incremental(f'{self.cfg.id}/incoming-submissions.jsonl'):
            mid, state = event.get('message_id'), event.get('state')
            if not mid:
                continue
            if (state == 'received' and 'content' in event) or event.get('submission_digest'):
                entries.pop(mid, None)  # A retry joins the queue at its new position.
                entries[mid] = (event, state)
            elif mid in entries:
                original, previous = entries[mid]
                if state == 'user_stop':
                    entries[mid] = ({**original, 'stopped': True}, previous)
                elif state == 'failed' and event.get('reason') == 'stopped':
                    if external_chat_source(original.get('source')):
                        entries[mid] = (original, 'received')
                    else:
                        del entries[mid]  # Local submission rejected during exit.
                else:
                    entries[mid] = (original, state)

        if history is None:
            history = self.store.read_incremental(self.path)
        for saved in history:
            if saved.get('role') != 'user' or not (mid := saved.get('message_id')):
                continue
            # The original request survives edits. A blocked bubble carries its own receipt.
            original = entries[mid][0] if mid in entries and not saved.get('delivery_rejected') else saved
            entries[mid] = (original, 'committed')

        pending, settled, uncertain = [], [], []
        for mid, (item, state) in entries.items():
            if state == 'processing':
                uncertain.append(mid)
            if state == 'received':
                media = item.get('media') or {}
                local = not external_chat_source(item.get('source'))
                if local and item['content'] == '/quit':
                    state = 'cancelled'
                elif (name := media.get('filename')) and not (self.store.root / self.cfg.id / 'media' / name).is_file():
                    self.fail_incoming([mid], reason='media_missing')
                    state = 'failed'
                elif local and media and media.get('kind') != 'voice' and not item.get('stopped'):
                    self.fail_incoming([mid], reason='interrupted_image_send')
                    state = 'failed'
                else:
                    pending.append(item)
                    continue
            settled.append((item, state))
        if uncertain:
            self.record_incoming_state(uncertain, 'uncertain', reason='interrupted_during_processing')
        return pending, settled

    def _photo_content(self, text, media, *, historical=False):
        if not isinstance(media, dict):
            return text
        if media.get('album'):
            first = {k: v for k, v in media.items() if k != 'album'}
            return self._photo_content(text, first, historical=historical) + [
                p for pic in media['album'] for p in self._photo_content('', pic, historical=historical)
                if isinstance(p, dict) and p.get('type') in ('image_url', 'media_reference')
            ]
        if media.get('kind') == 'voice':
            body, secs = str(text or '').removeprefix('[voice message]').lstrip(), self._compact_media(media).get('duration')
            prefix = f'[voice message, {secs:g}s]' if secs is not None else '[voice message]'
            if lookup := getattr(self, 'voice_info', None):
                body = body or lookup(media.get('id')).get('transcript') or ''
            body = body or media.get('transcript') or ''
            label = f'{prefix} {body}' if body else prefix
            if media.get('mime') != 'audio/wav':
                return label
            try:
                recording = voice_recording(self.store.root / self.cfg.id / 'media', media)
            except UserError:
                if body:
                    return label
                raise
            return [{'type': 'text', 'text': label}, {**recording, 'transcribed': bool(body), 'historical': historical}]
        if media.get('kind') in ('file', 'video'):
            mid, mime = media.get('id'), media.get('mime')
            suffix = MEDIA_TYPES.get(mime, (None, None))[0]
            if not isinstance(mid, str) or not MEDIA_ID_PATTERN.fullmatch(mid) or not suffix or media.get('filename') != mid + suffix:
                raise UserError('附件记录无效，已停止；请保留 data 文件夹。')
            tokens = media.get('tokens')
            if type(tokens) is not int or tokens <= 0:
                tokens = 4096
            label = '[视频]' if media['kind'] == 'video' else '[PDF]'
            return [{'type': 'text', 'text': text or label},
                    {'type': 'media_reference', 'id': mid, 'mime': mime, 'name': media.get('name') or ('video' + suffix),
                     'tokens': tokens, 'historical': historical}]
        filename, mime = media.get('filename'), media.get('mime')
        if not (isinstance(filename, str) and Path(filename).name == filename and isinstance(mime, str) and mime in PHOTO_MIME_TYPES):
            raise UserError('图片记录无效，已停止；请保留 data 文件夹。')
        path = self.store.root / self.cfg.id / 'media' / filename
        try:
            st = path.stat()
            if st.st_size > MAX_PHOTO_BYTES:
                raise UserError('图片文件超过 5 MB，未发送。')
            if st.st_size == 0:
                raise UserError('图片文件为空，已停止；请保留 data 文件夹。')
            mtime = getattr(st, 'st_mtime_ns', None)
            key = (filename, mime, st.st_size, mtime) if mtime is not None else None
            if key is None or (url := self._photo_cache.get(key)) is None:
                with path.open('rb') as handle:
                    raw = handle.read(MAX_PHOTO_BYTES + 1)
                if not 1 <= len(raw) <= MAX_PHOTO_BYTES:
                    raise UserError('图片文件超过 5 MB，未发送。' if len(raw) > MAX_PHOTO_BYTES else '图片文件为空，已停止；请保留 data 文件夹。')
                url = f'data:{mime};base64,{base64.b64encode(raw).decode("ascii")}'
                if key is not None:
                    self._photo_cache[key] = url
                    if len(self._photo_cache) > 32:
                        self._photo_cache.popitem(last=False)
            else:
                self._photo_cache.move_to_end(key)
        except OSError as exc:
            raise UserError('图片文件无法读取，已停止；请保留 data 文件夹。') from exc
        return [{'type': 'text', 'text': 'What do you see in this photo?' if text == '[图片]' else text}, {'type': 'image_url', 'image_url': {'url': url}, **({'historical': True} if historical else {})}]

    _user_content = user_message_content

    def _log_context(self, kind, request_id, context):
        window, counts = self.history_window or {}, {}
        for m in context.messages:
            lbl = context.labels.get(id(m), '')
            counts[lbl] = counts.get(lbl, 0) + context_chars([m])
        kept_ids = {id(m) for m in context.messages}
        rt = [m for m in (*context.auxiliary_context, *context.runtime_required) if id(m) in kept_ids]
        planned = getattr(self.memory, 'last_context_refs', None) if not context.skip_recall else None
        try:
            append_context_log(self.store, self.cfg.id, {
                'time': now(), 'kind': kind, 'request_id': request_id,
                'autonomy_run_id': str((self.bg.run_id if self.bg else None) or '') if kind != 'chat' else '',
                'sent': not self.tool_mode, 'usage_status': 'preflight',
                'model': context.cfg.provider.get('model'), 'model_input_limit': context.cfg.provider.get('max_input_tokens'),
                'persona_chars': counts.get('identity.persona', 0), 'user_persona_chars': counts.get('identity.user', 0),
                'voice_style_chars': counts.get('voice.frame', 0),
                'history_rounds': sum(m.get('role') == 'user' for m in context.history),
                'history_total_rounds': window.get('total_rounds'), 'history_dropped_rounds': window.get('dropped_rounds', 0),
                'history_dropped_since': window.get('dropped_since') or '', 'trim_note': self.trim_note or '',
                'memory_ids': planned if isinstance(planned, list) else [], 'recall_basis': 'preflight',
                'background': context.background_details, 'experience_chars': counts.get('memory.experience', 0),
                'context_modules': context.diagnostic_modules(rt, counts),
                'tool_schema_bytes': len(json.dumps(context.tool_schema or [], ensure_ascii=False).encode('utf-8')),
                'estimated_input_tokens': context.bound(),
            })
        except (OSError, UserError):
            pass

    def bind_channel_hooks(self, **hooks):
        """Explicit startup channel capability binding."""
        if unknown := set(hooks) - _CHANNEL_HOOKS:
            raise TypeError(f'Unknown channel hook(s): {", ".join(sorted(unknown))}')
        for name, value in hooks.items():
            if value is not None:
                setattr(self, name, value)

    def sync_chat_model(self, choice):
        models = self.cfg.models
        if self.cfg.model_revision != models.revision:
            _, self.cfg.provider_name, self.cfg.provider = choice
            self.cfg.max_output_tokens, tools = models.output_for(self.cfg.provider, 'peter')
            if self.cfg.tools:
                self.cfg.tools['max_output_tokens'] = tools
            self.cfg.model_revision = models.revision

    def sync_models(self, *, reload=False, acceptance_limits=None):
        if (models := getattr(self.cfg, 'models', None)) is None:
            return None, None
        if reload:
            models.reload()
        if self.budget is not None and getattr(self.budget, 'model_settings', None) is None and hasattr(self.budget, 'bind_model_settings'):
            self.budget.bind_model_settings(models, acceptance_limits=acceptance_limits)
        if models.revision != self.cfg.model_revision:
            with models.env_lock, models.lock:
                if (after := models.startup_choice('peter')) is not None:
                    self.sync_chat_model(after)
        view, bg = models.public(), models.startup_choice('background')
        bg_running = bg[0] if bg else None
        self.cfg.background_provider = bg[2] if bg else None
        view.update(background_running=bg_running, background_restart=False)
        return view, bg_running

    def _request_approval(self, args):
        return approval_requests.request(self, args)

    def send(self, text, *, autonomy=False, **kwargs):
        if self.wait_for_composer and not self.wait_for_composer():
            if autonomy and self.bg is not None:
                self.turn = self.bg.turn = TurnState(autonomy=True, autonomy_interrupted=True)
                return ''
            raise RequestNotSent('本轮已停止，未发送模型请求。')
        with ExitStack() as stack:
            if (models := self.cfg.models) is not None:
                try:
                    with models.lock:
                        self.sync_chat_model(models.chosen('peter'))
                except SettingsError as exc:
                    raise RequestNotSent(str(exc)) from None
            is_glance = bool(self.bg and self.bg.is_glance)
            if is_glance or (not autonomy and not kwargs.get('system_event')):
                stack.enter_context(self.pending_approvals.grant_for_turn(self.budget, 'glance' if is_glance else 'chat'))
            if self.pending_replacements:
                chat_interactions.retire_changed_sources(self, replaced=self.pending_replacements)
            hidden = self.pending_replacements.union(r['message_id'] for r in kwargs.get('replaced_replies') or ())
            if hidden and (omit := getattr(self.memory, 'without_chat_drafts', None)):
                stack.enter_context(omit(hidden))
            stack.enter_context(self.host_turn.scope(self, text, autonomy, kwargs))
            try:
                return self._send(text, autonomy=autonomy, **kwargs)
            finally:
                self._active_capability_schemas, self.turn.captures = None, {}
                vars(self.model_router.turn).clear()
                if self.turn.requested_reply and self.turn.delivered:
                    chat_cadence.pending_reply_later_context(self, cancel=True)
                if self.memory is not None:
                    for name in ('confirm_delivery' if self.turn.delivered else 'rollback_recall', 'save_recall_debug'):
                        if cb := getattr(self.memory, name, None):
                            cb(self.turn.recall_request_id)
                if self.turn.regeneration_replaced_ids:
                    self.turn.regeneration_replaced_ids = frozenset()
                    self.history, self.rounds = self.recent()

    def _send(self, text, *, autonomy=False, extra_context=None, media=None, message_id=None, persist_user=True,
              regeneration_parent_message_id=None, replaced_replies=(), force_reply=False, reply_later_batch=None, user_events=None,
              memory_query=None, transient_images=None, on_input_committed=None, retry_of_request_id=None,
              system_event=False, event_time=None, paused_task_id=None, reaction_notice=None,
              reply_route=None, reply_origin=None, requested_reply=False, retry_batch=None):
        dropped = self._begin_send(
            autonomy, force_reply or requested_reply, reply_later_batch, user_events,
            regeneration_parent_message_id, replaced_replies, reaction_notice=reaction_notice,
        )
        self.turn.requested_reply, self.turn.reply_origin = requested_reply, reply_origin or retry_of_request_id
        if retry_batch:
            self.turn.processing_batch = retry_batch['batch_id']
            self.turn.input_message_ids = tuple(retry_batch['message_ids'])
        self.set_reply_route([None] if autonomy or regeneration_parent_message_id else self.reply_route_for_user(user_events[-1]) if user_events
                             else reply_route if reply_route is not None
                             else self.reply_route_for_request(retry_of_request_id) if retry_of_request_id else [None])
        if not persist_user:
            self.reply_channel()
        if paused_task_id and self.paused_tasks.is_paused_task_cancelled(paused_task_id):
            raise RequestNotSent('已取消，未恢复暂停任务。')
        self.model_router.turn.paused_task_id = paused_task_id
        opening_turn = bool(self.opening_pending and not autonomy and not (self.bg and self.bg.is_glance))
        if self.memory and opening_turn and self.opening_refresh_needed:
            self.memory.refresh_opening()
            self.opening_refresh_needed = False
        if self.memory and replaced_replies:
            self.memory.release_recall([ref for r in replaced_replies for ref in r.get('memory_refs') or [] if isinstance(ref, str)])
        visible_text = character_chat_batch_text(text, user_events, message_id)
        context = start_request(self, visible_text, opening_turn=opening_turn, autonomy=autonomy, memory_query=memory_query)
        incoming_times, stamp = {}, self.budget.clock()
        if not autonomy:
            from veil.life.life_state import MAX_FINISHED, _time, state_brief
            regen_parent = self.turn.regeneration_parent_message_id
            cids = (
                {i for i in (message_id, regen_parent) if i}
                | {r.get('message_id') for r in (user_events or []) if isinstance(r, dict) and r.get('message_id')}
            )
            incoming_times = {r['message_id']: r['time'] for r in self.history_events if r.get('message_id') in cids and _time(r.get('time'))}
            incoming_times.update({r['message_id']: r['time'] for r in self.store.read_incremental(f'{self.cfg.id}/incoming-submissions.jsonl')
                                   if isinstance(r, dict) and r.get('state') == 'received' and r.get('message_id') in cids and _time(r.get('time'))})
            parent = next((r for r in self.history_events if r.get('message_id') == regen_parent), None) if regen_parent else None
            if parent and _time(parent.get('time')):
                stamp = parent['time']
            elif incoming_times:
                stamp = min(incoming_times.values(), key=_time)
        stable, changing = self_facts(context.cfg, self.budget, memory_mode(self.memory), self.tools, self.voice is not None and self.tools is not None)
        tool_rows = self.store.read_tail(f'{self.cfg.id}/tools.jsonl', 2000)
        if interrupted := interrupted_tool_action_context(self.store, self.cfg.id, tool_rows[-500:], autonomy=autonomy):
            changing += '\n' + interrupted
        if not autonomy and (wake_fact := approval_requests.wake_quota_fact(self)):
            changing += '\n' + wake_fact
        if not autonomy and not context.skip_recall:
            try:
                life_note = state_brief(
                    self.long_tasks.read(), self.long_tasks.history(MAX_FINISHED), self.life_records.read(),
                    stamp[:10], moods=self.life_records.moods(), reference=stamp, cfg=self.cfg,
                    checks=self.life_records.daily_checks(),
                )
                if life_note:
                    changing += '\n' + life_note
            except (OSError, ValueError, UnicodeError, UserError, KeyError, TypeError):
                pass
            for label, reader in ((identity_text('{user_name}的设置通知', self.cfg), lambda: self.user_notices.chat_context(self)),
                                  *(() if system_event else (('待审批记录', self.pending_approvals.context),))):
                try:
                    block = reader()
                except UserError as exc:
                    chat_delivery.note_context_read_failure(self, label, exc)
                else:
                    chat_delivery.note_context_read_failure(self, label, None)
                    if block:
                        changing += '\n' + block
        previous_groups = self.expanded_groups, self._saved_chat_expanded_groups
        try:
            if self.tool_mode:
                chat_tools._tick_expanded_groups(self, autonomy)
            tool_schema = chat_tools.current_request_tool_schemas(self)
            cap_snap = chat_tools.current_capability_snapshot(self, tool_schema, include_names=False) if (
                tool_schema or self.tools is not None or (isinstance(context.cfg.tools, dict) and context.cfg.tools.get('enabled', True))) else None
            prepare_request(self, context, text, dropped=dropped, stable=stable, changing=changing, stamp=stamp, autonomy=autonomy,
                            extra_context=extra_context, media=media, message_id=message_id, persist_user=persist_user,
                            reply_later_batch=reply_later_batch, user_events=user_events, transient_images=transient_images,
                            system_event=system_event, event_time=event_time, tool_schema=tool_schema, capability_snapshot=cap_snap,
                            tool_rows=tool_rows, reaction_notice=reaction_notice)
            self.turn.heart_enabled = context.heart_enabled
            self.turn.projected_heart = context.projected_heart
            self.turn.thought_sources = context.thought_sources
            request_id = self.model_router.reserve_for_turn(
                self, context.role, context.messages, context.tool_schema, tool_turn=context.tool_schema is not None)
        except BaseException:
            self.expanded_groups, self._saved_chat_expanded_groups = previous_groups
            raise
        self.turn.reply_origin = self.turn.reply_origin or request_id
        self.turn.input_message_ids = context.mids
        turn = None
        try:
            with saving():
                if not autonomy and persist_user:
                    rows = context.rows
                    ids = self.turn.input_message_ids
                    self.turn.processing_batch = ids[0] if ids else uuid.uuid4().hex
                    chat_delivery._save_incoming_chat_rows(self, rows, request_id, incoming_times, self.history_events, stamp)
                    record_processing(self, self.turn.processing_batch, 'pending', message_ids=ids, request_id=request_id)
                    self.turn.persisted = True
            self.turn.recall_request_id = context.bind_recall_request(request_id)
            if self.turn.persisted and callable(on_input_committed):
                on_input_committed(True)
            if self.turn.persisted and self.turn.input_message_ids:
                chat_delivery.publish_message_receipt(self, 'message_processing', self.turn.input_message_ids[-1])
            if not hasattr(self, 'tool_inventory_snapshot'):
                self.refresh_tool_inventory()
            kind = request_kind(self, autonomy)
            self._log_context(kind, request_id, context)
            self.last_self = stable + '\n' + changing
            turn = start_tool_turn(self, context, request_id, visible_text, retry_of_request_id, kind)
            reply = turn.run()
            if self.tool_mode:
                self._capture_work_checkpoint(autonomy)
        except BaseException as exc:
            if turn is None:
                self.budget.release_not_sent(request_id)
            if not isinstance(exc, (TooLong, RequestFailed, RequestNotSent, BudgetExceeded, EmptyReplyError)):
                raise
            if not autonomy:
                reason = ('user_stop' if self.user_stop.is_set() else 'context_limit' if isinstance(exc, TooLong) else
                          'model_unavailable' if getattr(exc, 'all_candidates_unavailable', False) else 'tool_failure')
                if turn is not None:
                    turn.interrupt(reason)
                else:
                    resuming = bool(retry_of_request_id) and self.investigation.resumes(retry_of_request_id)
                    self.investigation.interrupt(reason, request_id, resuming)
            else:
                long_tasks.record_paused_task(self, exc, request_id=retry_of_request_id or request_id, text=text)
            if persist_user and not self.turn.persisted and context.mids:
                self.fail_incoming(context.mids, reason=str(exc))
            if self.turn.processing_batch:
                record_processing(self, self.turn.processing_batch, 'failed', request_id=request_id, reason=str(exc))
            self.history, self.rounds = self.recent()
            raise
        if not autonomy:
            self.investigation.confirm_work_injection()
        if autonomy and self.bg and self.bg.should_yield and self.bg.should_yield():
            self.turn.autonomy_interrupted = True
        if self.wait_for_composer and not self.wait_for_composer():
            self.turn.autonomy_interrupted |= autonomy
            if not autonomy:
                turn.interrupt('user_stop')
                self.history, self.rounds = self.recent()
                if self.turn.processing_batch:
                    state, read_id, _ = self.turn.resolve_outcome('', message_ids=self.turn.input_message_ids, stopped=True, require_delivery=True)
                    record_processing(
                        self, self.turn.processing_batch, state, request_id=request_id, read_message_id=read_id,
                        reason='已停止，未发送新回复。' if state == 'failed' else '',
                    )
            return ''
        return chat_delivery._publish_send_reply(self, reply, request_id, autonomy, opening_turn)

    def _begin_send(self, autonomy, force_reply, reply_later_batch, user_events, regen_parent, replaced_replies, *, reaction_notice=None):
        self.turn = TurnState(
            autonomy=autonomy, force_reply=bool(force_reply), reply_later_batch=reply_later_batch,
            regeneration_parent_message_id=regen_parent,
            regeneration_replaced_ids=frozenset(r['message_id'] for r in replaced_replies))
        if autonomy and self.bg is not None:
            self.bg.turn = self.turn
        dropped = []
        self.history, self.rounds = self.recent(reaction_notice=reaction_notice, dropped_groups=dropped)
        omitted = self.turn.regeneration_replaced_ids.union(r['message_id'] for r in user_events or [] if r.get('persisted'))
        if omitted:
            kept = [(r, m) for r, m in zip(self.model_history_events, self.history) if r.get('message_id') not in omitted]
            self.model_history_events, self.history = [r for r, _ in kept], [m for _, m in kept]
        if not autonomy and self.wait_for_composer is None:
            self.user_stop.clear()
        if self.tools:
            self.tools.begin_request(autonomy)
        return dropped


def load_chat_profile(root, store, character, *, acceptance_limits=None, **overrides):
    from veil.brain.cognitive_consolidation import COST_CATEGORY
    cfg = load_character(root, character)
    # The active Dream owns its unfinished request, including a known not-sent outcome.
    budget = Budget(store, recovery_matches=lambda row: not (
        row.get('character') == cfg.id and row.get('accounting') == COST_CATEGORY))
    cfg = replace(cfg, **overrides) if overrides else cfg
    budget.autonomy_daily = cfg.autonomy['daily_budget_cny']
    if cfg.glance:
        budget.glance_daily = cfg.glance['daily_budget_cny']
    budget.bind_model_settings(cfg.models, acceptance_limits=acceptance_limits)
    return cfg, budget


def prepare_chat(root, cfg, store, budget):
    client, model = make_model(root, cfg)
    bg_client, bg_model = make_model(root, cfg, provider=cfg.background_provider, purpose='background')
    voice, use_memory = make_voice(root, cfg, store, budget), memory_available(cfg)

    @contextmanager
    def connect(**options):
        with ExitStack() as stack:
            stack.enter_context(client)
            stack.enter_context(bg_client)
            from veil.integrations.web_tools import WebTools
            from veil.tools.tools_agent import FilesystemTools, open_tool_services
            from veil.tools.user_notices import UserNotices
            files, notices = FilesystemTools(root, cfg, store), UserNotices(store.root, cfg.id, cfg=cfg)
            notices.bind_background_jobs(files.host_execution_enabled)
            memory = native = None
            if use_memory:
                from veil.brain.memory_agent import Memory
                from veil.brain.memory_native import NativeMemoryTools
                memory = stack.enter_context(Memory(cfg, store, budget, model, runtime_monitor=options.get('runtime_monitor')))
                memory.attach_recall_judge(background_cfg(cfg), bg_model or model, warm=True)
                native = NativeMemoryTools(memory, cfg.tools['max_result_bytes'], model=model)
            tools, windows, interaction, display = open_tool_services(
                stack, files, native, lambda path, config: WebTools(path, config, budget=budget),
                lambda: getattr(notices, 'host_jobs', None), budget=budget)
            yield (chat := Chat(cfg, store, budget, model, memory, tools, voice=voice, background_model=bg_model,
                                files=files, memory_tools=native, windows=windows, windows_interaction=interaction,
                                display_tool=display, notices=notices, **options))
            if memory is not None:
                for notice in memory.notices():
                    chat.output(notice)

    return connect, use_memory


def background_cfg(cfg):
    if not (bg := getattr(cfg, 'background_provider', None)):
        return cfg
    return replace(cfg, provider=bg, max_output_tokens=cfg.models.output_for(bg, 'background')[0] if cfg.models else cfg.max_output_tokens)


def memory_available(cfg):
    missing_provider = (getattr(cfg, 'provider', None) or {}).get('missing')
    missing_bg = (getattr(cfg, 'background_provider', None) or {}).get('missing')
    return not (missing_provider or missing_bg) and bool((getattr(cfg, 'memory', None) or {}).get('enabled'))


def make_voice(root, cfg, store, budget):
    from veil.chat.voice_output import MiniMaxVoice, load_voice_config
    if not cfg.voice or cfg.voice.get('provider') != 'minimax':
        return None
    return MiniMaxVoice(config, store, budget, cfg.id, root=root) if (config := load_voice_config(root)) else None
