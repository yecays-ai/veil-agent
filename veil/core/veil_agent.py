"""Assemble a chat session and route its turns."""
from contextlib import ExitStack, contextmanager
import base64
import json
import math
from dataclasses import replace
import uuid
import threading
from pathlib import Path
from veil.chat.attachment_utils import MAX_PHOTO_BYTES
from veil.tools.tool_activity import interrupted_tool_action_context, visible_tool_timeline
from veil.chat.request_context import (
    prepare_request, start_request, autonomy_message_facts, model_history_messages, user_message_content,
)
from veil.system.ledger_recovery import Store as Store
from veil.persona import persona_versions
from veil import prompts
from veil.chat.history_compaction import conversation_groups
from veil.chat import interactions as chat_interactions
from veil.chat.interactions import (
    memory_mode, private_interaction_notices, self_facts as self_facts,
)
from veil.chat.session import pending_deletion_context as pending_deletion_context, run_chat as run_chat
from veil.tools import pending_approvals as approval_requests
from veil.persona.voice_style import VoiceStyle
from veil.persona.background import append_context_log, context_chars, request_kind
from veil.autonomy import long_tasks
from veil.chat import delivery as chat_delivery
from veil.core.agent_types import (
    AUTONOMY_WAKE as AUTONOMY_WAKE, BudgetExceeded, ChatOutput as ChatOutput, EmptyReplyError,
    LifeNotice, RequestFailed, RequestNotSent, TooLong, UserError, external_chat_source,
    identity_text, now, timeline_time,
)
from veil.chat.delivery import TurnState, record_processing, saving
from veil.chat import tool_schemas as chat_tools
from veil.chat.tool_turn import start_tool_turn
from veil.tools.tool_aliases import validate_tool_aliases
from veil.core.model_settings import SettingsError
from veil.core.model_client import make_model as make_model
from veil.core.model_routing import ModelRouter, messages_have_images
from veil.paths import atomic_write_bytes
from veil.core.budget import ActivityState as ActivityState, Budget as Budget
from veil.core.character_config import Character as Character, load_character as load_character
from veil.core.facts import (
    estimate_message_tokens as estimate_message_tokens,
    estimate_request_tokens as estimate_request_tokens,
    request_byte_size as request_byte_size,
)

PHOTO_MIME_TYPES = {'image/png', 'image/jpeg', 'image/gif', 'image/webp'}


def history_keep(total, limit):
    """How many recent rounds to send. Once the window is full, dropping one old round per message moves
    the start of every request and the provider's prefix cache never hits. So drop a chunk of rounds at
    once and grow back: the start stays put for several messages. Never more than `limit` rounds."""
    chunk = limit // 4
    if chunk < 2 or total <= limit:
        return min(total, limit)
    return limit - chunk + 1 + (total - limit - 1) % chunk


class Chat:
    def __init__(self, cfg, store, budget, model, memory=None, tools=None, approval=input, output=print,
                 voice=None, runtime_monitor=None, background_model=None, *, files=None, memory_tools=None,
                 windows=None, windows_interaction=None, display_tool=None, notices=None, tool_adapters=None):
        prompts.validate()  # a missing or duplicate instruction entry must fail loudly here
        self.cfg, self.store, self.budget, self.model, self.background_model = cfg, store, budget, model, background_model
        self.budget.cfg = cfg
        self.turn = TurnState()
        self.bg = None
        self.model_router = ModelRouter(store, cfg.id)
        self.path = f'{cfg.id}/chat.jsonl'
        self.session_path = store.root / cfg.id / 'chat-session.json'
        from veil.tools.user_notices import UserNotices
        self.user_notices = notices or UserNotices(store.root, cfg.id, cfg=cfg)
        self.files, self.memory_tools = files, memory_tools
        self.windows, self.windows_interaction, self.display_tool = windows, windows_interaction, display_tool
        if notices is None:
            self.user_notices.bind_background_jobs(getattr(files, 'host_execution_enabled', None))
        from veil.tools.pending_approvals import PendingApprovals
        self.pending_approvals = PendingApprovals(store.root, cfg.id, cfg=cfg)
        self.pending_approvals.recover_model_grants(budget)
        self.history, self.rounds = self.recent()
        self.opening_pending = not any(m.get('role') == 'assistant' and not m.get('autonomy_run_id')
                                       for m in self.history_events)
        self.opening_refresh_needed = self.trim_noted = False
        self.last_self = self.trim_note = None
        self.memory, self.tools, self.approval, self.output, self.voice = memory, tools, approval, output, voice
        self.tool_aliases = validate_tool_aliases(getattr(cfg, 'tool_aliases', None))
        self.active_tool_aliases = {}
        from veil.integrations.mcp_services import MCPServices
        filesystem_tools = files
        legacy_web = getattr(cfg, 'web', None) or {}
        files_on = bool(filesystem_tools and getattr(filesystem_tools, 'enabled', False))
        integrations = {'github': files_on and legacy_web.get('github_readonly') is True,
                        'xiaohongshu': files_on and legacy_web.get('enabled') is True
                                       and legacy_web.get('xiaohongshu_readonly') is True}
        initial_services, managed_env = [], {}
        if cfg.id == 'peter':
            from veil.life.nowhere_integration import service_config, service_environment
            initial_services.append(service_config())
            managed_env['nowhere'] = service_environment(store.root / cfg.id / 'nowhere')
        self.mcp_services = MCPServices(store.root / cfg.id / 'mcp-services.json', integrations,
                                        initial_services=initial_services, managed_env=managed_env, cfg=cfg,
                                        host_execution_allowed=lambda: getattr(filesystem_tools, 'host_execution_enabled', False) is True)
        if (cfg.tools or {}).get('enabled', True):
            self.mcp_services.start_healing()  # dropped MCP services are retried without anyone clicking
        for name, adapter in (tool_adapters or {}).items():
            self.mcp_services.register_adapter(name, adapter)
        from veil.autonomy.long_tasks import LongTaskStore, PausedTasks
        from veil.tools.host_turn import HostTurn
        self.host_turn, self.paused_tasks = HostTurn(cfg.id), PausedTasks(self.model_router, store, cfg.id)
        self.long_tasks = LongTaskStore(store, cfg.id, host_jobs=hasattr(self.user_notices, 'host_jobs'))
        from veil.autonomy.investigation_checkpoint import InvestigationCheckpoint
        self.investigation = InvestigationCheckpoint(store, cfg.id, self.long_tasks)
        from veil.life.life_records import LifeRecords
        self.life_records = LifeRecords(store, cfg.id, cfg)
        # Peter may edit Lan's calendar records; she gets a chat notice (never in his history), versions stay.
        self.life_records.on_lan_record_changed = self._notify_lan_record_changed
        try:
            self.life_records.ensure_checks_started()
        except OSError:
            pass
        # Peter's own index of thoughts that might carry on (one line each).
        from veil.autonomy.thoughts import ThoughtIndex
        self.thoughts = ThoughtIndex(store, cfg.id)
        self.autonomy_controller = None
        self.task_tools_enabled = bool(cfg.tools and cfg.tools.get('max_steps', 1) != 1)
        self.tool_mode = bool((cfg.tools and cfg.tools.get('enabled', True)) or (tools and tools.tools)
                              or self.task_tools_enabled)
        self.tool_groups = tuple((cfg.tools or {}).get('tool_groups', ()))
        self.expanded_groups = {}
        # Lan's rules and sample exchanges for how he talks, the same for every model.
        self.voice_style = (VoiceStyle(store, cfg.id, cfg.voice_style, cfg.name, cfg.user_name)
                            if getattr(cfg, 'voice_style', None) else None)
        self.profile = None
        if getattr(cfg, 'profile', None):
            from veil.brain.learned_context import LearnedContext
            profile_settings = dict(cfg.profile)
            legacy_file = profile_settings.get('file')
            if not profile_settings.get('learned') and str(legacy_file or '').endswith('.md'):
                profile_settings.update(
                    file=Path(legacy_file).with_suffix('.json').name,
                    legacy_file=profile_settings.get('legacy_file', legacy_file),
                    facts_max_bytes=profile_settings.get('facts_max_bytes') or profile_settings.get('max_bytes', 3000))
            self.profile = LearnedContext(store.root, cfg.id, profile_settings, cfg=cfg)
        self.user_persona = None
        if getattr(cfg, 'user_persona', None) and getattr(cfg, 'persona_path', None):
            from veil.persona.user_persona import UserPersona
            self.user_persona = UserPersona(Path(cfg.persona_path).parent, cfg.user_persona, cfg=cfg)
        self.activity_enabled = lambda: False
        self._active_capability_schemas = None
        # Hooks are bound by serve_chat; CLI leaves them unset.
        self.claim_steer = self.steer_pending = self.screen_pop_handler = self.wait_for_composer = None
        self.attachment_reader = self.sticker_library = self.attachment_saver = self.attachment_discarder = None
        self.message_receipt_output = self.virtual_card_changed = self.message_recalled = None
        self.message_removed = self.publish_timeline = self.interaction_updated = None
        # Lan's stop button ends a chat turn between model steps.
        self.user_stop = threading.Event()
        self.runtime_monitor = runtime_monitor
        # Fallback memory written from the visible chat only; present when [memory.experience] is configured.
        self.experience = None
        experience_config = (getattr(cfg, 'memory', None) or {}).get('experience')
        if experience_config is not None and self.memory is not None and hasattr(self.memory, 'event_memory'):
            from veil.brain.experience_memory import ExperienceMemory, load_settings
            self.experience = ExperienceMemory(cfg, store, budget, model, self.path, self.memory,
                                               load_settings(experience_config))
        # P6-S6-3: background cognitive consolidation (default disabled for gray-scale rollout).
        self.consolidation = None
        if store is not None and budget is not None:
            from veil.brain.cognitive_consolidation import CognitiveConsolidator
            # Keep budget pricing/limits strictly aligned with the actually invoked model adapter.
            cons_src = background_model if background_model is not None else model
            self.consolidation = CognitiveConsolidator(
                background_cfg(cfg) if background_model is not None else cfg, store, budget,
                getattr(cons_src, '__dict__', {}).get('raw') or cons_src,
                memory=self.memory, profile=self.profile)

    def start_memory_background_tasks(self):
        for task in (self.experience, self.consolidation):
            if task:
                task.start()

    def stop_memory_background_tasks(self):
        for task in (self.experience, self.consolidation):
            if task:
                task.stop()

    def refresh_tool_inventory(self):
        """Snapshot the tool list for the desktop page's polling thread; never raises."""
        try:
            self.tool_inventory_snapshot = chat_tools.tool_schemas(self, inventory=True)
        except Exception:
            pass

    def claim_due_reply_later(self):
        return chat_delivery.claim_due_reply_later(self)

    def background_turn(self, run_id, **kwargs):
        return chat_delivery.background_turn(self, run_id, **kwargs)

    def start_new_conversation(self):
        self.paused_tasks.cancel_paused_task('new_conversation')
        if uncommitted := self.recover_uncommitted_incoming():
            self.cancel_incoming([r['message_id'] for r in uncommitted if r.get('message_id')], reason='new_conversation')
        # Cursor only: old messages stay on disk.
        start = len(self.store.read(self.path))
        atomic_write_bytes(self.session_path, (json.dumps({'start': start, 'started_at': now()}) + '\n').encode('utf-8'))
        self.history, self.rounds = self.recent()
        self.opening_pending = self.opening_refresh_needed = True
        self.last_self = self.trim_note = None
        self.trim_noted = False

    def _notify_lan_record_changed(self, before, after):
        """one grey line in the chat when Peter changed a calendar record Lan wrote."""
        def label(row):
            when = ' '.join(part for part in (str(row.get('date') or '')[5:].replace('-', '/'), row.get('time') or '') if part)
            return (when + ' ' if when else '') + str(row.get('title') or '')
        old, new = label(before), label(after)
        if (after.get('repeat') == 'daily' and before.get('state') != after.get('state')
                and all(before.get(k) == after.get(k) for k in ('title', 'content', 'date', 'time', 'kind', 'repeat'))):
            return   # ticking a daily to-do is what it is for; Lan asked for no report of that
        kind = {'event': '日程', 'note': '待办'}.get(after.get('kind'), '记录')
        if before.get('state') != after.get('state') and old == new:
            change = new + ('（标成已完成）' if after.get('state') == 'completed' else '（改回未完成）')
        elif old != new:
            change = old + ' → ' + new
        elif before.get('repeat') != after.get('repeat') or before.get('kind') != after.get('kind'):
            change = new + ('（改成每天重复）' if after.get('repeat') == 'daily' else
                            '（改成不重复）' if before.get('repeat') == 'daily' else '（改成' + kind + '）')
        else:
            change = new + '（改了内容）'
        # During autonomy the ordinary output is muted; like send_message, the notice uses the channel kept for it.
        output = self.bg.on_message if self.turn.autonomy and self.bg else None
        (output or self.output)(LifeNotice(identity_text(f'{{character_name}} 改了你的{kind}：{change}', self.cfg), after.get('id')))

    def reload_persona(self):
        """pick up persona edits on the next request instead of requiring a restart."""
        path = getattr(self.cfg, 'persona_path', None)
        if not path:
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
        """Ordinary chat only; autonomous work keeps its own activity record."""
        if autonomy or (self.bg and self.bg.is_glance) or not (self.cfg.context or {}).get('work_checkpoint', True):
            return
        try:
            self.investigation.capture_work()
        except UserError:
            pass

    def _conversation_key(self):
        """Changes only when Lan starts a new conversation; old messages stay on disk."""
        return f'conversation:{self.session_start}'

    def recent(self, *, reaction_notice=None, dropped_groups=None):
        events = self.store.read(self.path)
        try:
            try:
                state = json.loads(self.session_path.read_text(encoding='utf-8'))
            except FileNotFoundError:
                state = {'start': 0}
            start = state['start']
            if type(start) is not int or not 0 <= start <= len(events):
                raise ValueError('invalid session cursor')
        except (OSError, ValueError, UnicodeError, TypeError, KeyError) as exc:
            raise UserError('新对话状态无法读取，已停止；请保留 data 文件夹。') from exc
        try:
            self.session_start = start
            groups = conversation_groups(events, start)
        except (KeyError, ValueError, TypeError) as exc:
            raise UserError('聊天记录无法读取，已停止；请保留 data 文件夹。') from exc
        total_groups = len(groups)
        keep = history_keep(total_groups, self.cfg.history_rounds)
        dropped = groups[:max(0, total_groups - keep)]
        if dropped_groups is not None:
            dropped_groups.extend(dropped)
        groups = groups[-keep:]
        # How much of the conversation this request no longer sends (shown to Lan; may re-offer a work checkpoint).
        oldest = next((event.get('time') for group in dropped for event in group if event.get('time')), '')
        cutoff = groups[0][0].get('time', '') if dropped else (
            state.get('started_at') or (events[start - 1].get('time', '') if start else ''))
        self.history_window = {'total_rounds': total_groups, 'kept_rounds': keep,
                               'dropped_rounds': len(dropped), 'dropped_since': oldest, 'cutoff': cutoff}
        history = [{**m, 'message_id': chat_interactions.message_id_for(m), 'origin': m.get('origin', 'reply')}
                   for group in groups for m in group]
        self.history_events = self.user_notices.with_history(history, after=cutoff)
        self.history_events = sorted([*self.history_events, *self.pending_approvals.timeline(cutoff),
            *visible_tool_timeline(self.store.read_incremental(f'{self.cfg.id}/tools.jsonl'), cutoff)],
            key=lambda row: timeline_time(row.get('time')))
        self.model_history_events = sorted([*(row for row in self.history_events if not row.get('notice_pending')),
                                            *private_interaction_notices(self, after=cutoff, exclude=reaction_notice)],
                                           key=lambda row: timeline_time(row.get('time')))
        model_history = model_history_messages(
            self, self.model_history_events, identity_text('[{user_name} sent a photo]', self.cfg),
            autonomy_facts=autonomy_message_facts(events[start:], id_for=chat_interactions.message_id_for))
        return model_history, sum(any(m['role'] == 'assistant' for m in g) for g in groups)

    def _degrade_oldest_history_photo(self, history):
        """Degrade the oldest history message that still carries an image_url part."""
        placeholder = identity_text('[{user_name} sent a photo]', self.cfg)
        for message in history:
            if not messages_have_images((message,)):
                continue
            parts = []
            for part in message['content']:
                if isinstance(part, dict) and part.get('type') == 'image_url':
                    parts.append(placeholder)
                elif isinstance(part, dict) and part.get('type') == 'text':
                    text = str(part.get('text') or '').strip()
                    if text and text != 'What do you see in this photo?':
                        parts.append(text)
            message['content'] = '\n'.join(parts) if parts else placeholder
            return True
        return False

    @staticmethod
    def _compact_media(media):
        compact = {key: media[key] for key in ('id', 'filename', 'mime', 'name', 'kind', 'transcript')
                   if isinstance(media.get(key), str)}
        if media.get('album'):
            compact['album'] = [Chat._compact_media(pic) for pic in media['album']]
        duration = media.get('duration')
        if isinstance(duration, (int, float)) and not isinstance(duration, bool):
            value = float(duration)
            if math.isfinite(value) and 0 < value <= 1200:
                compact['duration'] = int(value) if value.is_integer() else round(value, 1)
        return compact

    def reply_route_for_user(self, event):
        source = event.get('source')
        channel = self.mcp_services.channel(source) if external_chat_source(source) else None
        return channel.reply_route(event.get('message_id')) if channel else [source]

    def reply_route_for_request(self, request_id):
        if request_id:
            for row in reversed(self.store.read_incremental(self.path)):
                if (row.get('role') == 'user' and not row.get('recalled')
                        and request_id in (row.get('request_id'), row.get('message_id'))):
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
        channel = self.mcp_services.channel(self.reply_source)
        if channel is None:
            raise RequestFailed('原聊天入口未连接，未发送回复。')
        channel.check_reply(self.turn.reply_route, self.turn.reply_origin)
        return channel

    def persist_incoming(self, text, message_id, media=None, source=None, *, received=None):
        event = {'role': 'user', 'content': text, 'request_id': message_id,
                 'message_id': message_id or uuid.uuid4().hex,
                 'time': received or now(), 'state': 'received', 'source': source}
        if isinstance(media, dict):
            event['media'] = self._compact_media(media)
        # HTTP admission runs on a request thread; Store.append is already synchronized and fsynced.
        # The signal-masking saving() context is main-thread-only.
        self.store.append(f'{self.cfg.id}/incoming-submissions.jsonl', event)
        return event['message_id']

    def _write_incoming_state(self, message_ids, state, **detail):
        for mid in dict.fromkeys(mid for mid in message_ids if isinstance(mid, str) and mid):
            self.store.append(f'{self.cfg.id}/incoming-submissions.jsonl',
                              {'message_id': mid, 'state': state, 'time': now(), **detail})

    def mark_incoming_processing(self, message_ids):
        self._write_incoming_state(message_ids, 'processing')

    def commit_incoming(self, message_ids):
        self._write_incoming_state(message_ids, 'committed')

    def fail_incoming(self, message_ids, reason='failed'):
        self._write_incoming_state(message_ids, 'failed', reason=str(reason))

    def cancel_incoming(self, message_ids, reason='cancelled'):
        self._write_incoming_state(message_ids, 'cancelled', reason=str(reason))

    def mark_incoming_uncertain(self, message_ids, reason='uncertain'):
        self._write_incoming_state(message_ids, 'uncertain', reason=str(reason))

    def recover_uncommitted_incoming(self):
        rows = self.store.read_incremental(f'{self.cfg.id}/incoming-submissions.jsonl')
        if not rows:
            return []
        committed = {row.get('message_id') for row in self.store.read(self.path) if row.get('message_id')}
        definitions, states = {}, {}
        for row in rows:
            mid = row.get('message_id')
            if not mid:
                continue
            state = row.get('state')
            if state == 'received' and 'content' in row:
                definitions[mid] = row
            if state == 'failed' and row.get('reason') == 'stopped' and external_chat_source(
                definitions.get(mid, {}).get('source')
            ):
                # Older builds marked a durable QQ submission as stopped before it could enter the queue.
                state = 'received'
            states[mid] = 'committed' if mid in committed else state
        to_recover, uncertain = [], []
        for mid, state in states.items():
            if state == 'processing':
                uncertain.append(mid)
            elif state == 'received' and (definition := definitions.get(mid)):
                media = definition.get('media')
                filename = media.get('filename') if isinstance(media, dict) else None
                if filename and not (self.store.root / self.cfg.id / 'media' / filename).is_file():
                    self.fail_incoming([mid], reason='media_missing')
                elif isinstance(media, dict) and media.get('kind') != 'voice' and not external_chat_source(definition.get('source')):
                    self.fail_incoming([mid], reason='interrupted_image_send')
                else:
                    to_recover.append(definition)
        if uncertain:
            self.mark_incoming_uncertain(uncertain, reason='interrupted_during_processing')
        return to_recover

    def _photo_content(self, text, media):
        if not isinstance(media, dict):
            return text
        if media.get('album'):
            first = {k:v for k,v in media.items() if k != 'album'}
            return self._photo_content(text, first) + [part for pic in media['album']
                for part in self._photo_content('', pic) if part['type'] == 'image_url']
        if media.get('kind') == 'voice':
            body = str(text or '').removeprefix('[voice message]').lstrip()
            secs = self._compact_media(media).get('duration')
            prefix = f'[voice message, {secs:g}s]' if secs is not None else '[voice message]'
            return f'{prefix} {body}' if body else prefix
        filename, mime = media.get('filename'), media.get('mime')
        if not (isinstance(filename, str) and Path(filename).name == filename
                and isinstance(mime, str) and mime in PHOTO_MIME_TYPES):
            raise UserError('图片记录无效，已停止；请保留 data 文件夹。')
        path = self.store.root / self.cfg.id / 'media' / filename
        try:
            with path.open('rb') as handle:
                too_big = path.stat().st_size > MAX_PHOTO_BYTES
                # Bound the read too: the file can grow after the size check.
                raw = b'' if too_big else handle.read(MAX_PHOTO_BYTES + 1)
        except OSError as exc:
            raise UserError('图片文件无法读取，已停止；请保留 data 文件夹。') from exc
        if too_big or len(raw) > MAX_PHOTO_BYTES:
            raise UserError('图片文件超过 5 MB，未发送。')
        if not raw:
            raise UserError('图片文件为空，已停止；请保留 data 文件夹。')
        caption = 'What do you see in this photo?' if text == '[图片]' else text
        return [{'type': 'text', 'text': caption}, {'type': 'image_url',
                'image_url': {'url': f'data:{mime};base64,{base64.b64encode(raw).decode("ascii")}'}}]

    _user_content = user_message_content

    def _log_context(self, kind, request_id, context):
        # preflight stores only the sources and sizes remaining after fitting.
        window = self.history_window or {}
        history, tool_schema = context.history, context.tool_schema
        counts = {}
        for message in context.messages:
            label = context.labels.get(id(message), '')
            counts[label] = counts.get(label, 0) + context_chars([message])
        kept_ids = {id(message) for message in context.messages}
        runtime_context = [m for m in (*context.auxiliary_context, *context.runtime_required) if id(m) in kept_ids]
        planned = getattr(self.memory, 'last_context_refs', None) if not context.skip_recall else None
        row = {
            'time': now(), 'kind': kind, 'request_id': request_id,
            'autonomy_run_id': str((self.bg.run_id if self.bg else None) or '') if kind != 'chat' else '',
            'sent': not self.tool_mode, 'usage_status': 'preflight',
            'model': context.cfg.provider.get('model'),
            'model_input_limit': context.cfg.provider.get('max_input_tokens'),
            'persona_chars': counts.get('identity.persona', 0),
            'user_persona_chars': counts.get('identity.user', 0),
            'voice_style_chars': counts.get('voice.frame', 0),
            'history_rounds': sum(m.get('role') == 'user' for m in history),
            'history_total_rounds': window.get('total_rounds'),
            'history_dropped_rounds': window.get('dropped_rounds', 0),
            'history_dropped_since': window.get('dropped_since') or '',
            'trim_note': self.trim_note or '',
            'memory_ids': planned if isinstance(planned, list) else [],
            'recall_basis': 'preflight',
            'background': context.background_details,
            'experience_chars': counts.get('memory.experience', 0),
            'context_modules': context.diagnostic_modules(runtime_context, counts),
            'tool_schema_bytes': len(json.dumps(tool_schema or [], ensure_ascii=False).encode('utf-8')),
            'estimated_input_tokens': context.bound(),
        }
        try:
            append_context_log(self.store, self.cfg.id, row)
        except (OSError, UserError):
            pass

    def bind_channel_hooks(
        self, *, message_receipt_output=None, sticker_library=None, claim_steer=None,
        steer_pending=None, screen_pop_handler=None, virtual_card_changed=None, wait_for_composer=None,
        message_recalled=None, message_removed=None, activity_enabled=None,
        glance_enabled=None, attachment_reader=None, attachment_saver=None,
        attachment_discarder=None,
    ):
        """Explicit startup channel capability binding; replaces dynamic setattr loops."""
        if message_receipt_output is not None:
            self.message_receipt_output = message_receipt_output
        if sticker_library is not None:
            self.sticker_library = sticker_library
        if claim_steer is not None:
            self.claim_steer = claim_steer
        if steer_pending is not None:
            self.steer_pending = steer_pending
        if screen_pop_handler is not None:
            self.screen_pop_handler = screen_pop_handler
        if wait_for_composer is not None:
            self.wait_for_composer = wait_for_composer
        if virtual_card_changed is not None:
            self.virtual_card_changed = virtual_card_changed
        if message_recalled is not None:
            self.message_recalled = message_recalled
        if message_removed is not None:
            self.message_removed = message_removed
        if activity_enabled is not None:
            self.activity_enabled = activity_enabled
        if glance_enabled is not None:
            self.glance_enabled = glance_enabled
        if attachment_reader is not None:
            self.attachment_reader = attachment_reader
        if attachment_saver is not None:
            self.attachment_saver = attachment_saver
        if attachment_discarder is not None:
            self.attachment_discarder = attachment_discarder

    def sync_chat_model(self, choice):
        models = self.cfg.models
        if self.cfg.model_revision != models.revision:
            _, self.cfg.provider_name, self.cfg.provider = choice
            self.cfg.max_output_tokens, tools = models.output_for(self.cfg.provider, 'peter')
            if self.cfg.tools:
                self.cfg.tools['max_output_tokens'] = tools
            self.cfg.model_revision = models.revision

    def sync_models(self, *, reload=False, acceptance_limits=None):
        """Single owner for syncing model settings, budget bindings, and runtime provider views."""
        models = getattr(self.cfg, 'models', None)
        if models is None:
            return None, None
        if reload:
            models.reload()
        if (self.budget is not None and getattr(self.budget, 'model_settings', None) is None
                and hasattr(self.budget, 'bind_model_settings')):
            self.budget.bind_model_settings(models, acceptance_limits=acceptance_limits)
        if models.revision != self.cfg.model_revision:
            with models.env_lock, models.lock:
                if (after := models.startup_choice('peter')) is not None:
                    self.sync_chat_model(after)
        view = models.public()
        bg = models.startup_choice('background')
        background_running = bg[0] if bg else None
        self.cfg.background_provider = bg[2] if bg else None
        view.update(background_running=background_running, background_restart=False)
        return view, background_running

    def _change_models(self, action, *, acceptance_limits=None):
        models = self.cfg.models
        try:
            with models.env_lock, models.lock:
                action(models)
        except SettingsError as exc:
            if '另一个进程' in str(exc):
                self.sync_models(reload=True, acceptance_limits=acceptance_limits)
            raise
        return self.sync_models(acceptance_limits=acceptance_limits)

    def save_models(self, payload, *, busy=False, acceptance_limits=None):
        return self._change_models(lambda models: models.save(payload, busy=busy), acceptance_limits=acceptance_limits)

    def use_model(self, role, model_id, *, acceptance_limits=None):
        return self._change_models(lambda models: models.use(role, model_id), acceptance_limits=acceptance_limits)

    def _request_approval(self, args):
        return approval_requests.request(self, args)

    def send(self, text, *, autonomy=False, **kwargs):
        if self.wait_for_composer and not self.wait_for_composer():
            if autonomy and self.bg is not None:
                self.turn = self.bg.turn = TurnState(autonomy=True, autonomy_interrupted=True)
                return ''
            raise RequestNotSent('本轮已停止，未发送模型请求。')
        models = self.cfg.models
        with ExitStack() as stack:
            if models is not None:
                try:
                    with models.lock:
                        self.sync_chat_model(models.chosen('peter'))
                except SettingsError as exc:
                    raise RequestNotSent(str(exc)) from None
            is_glance = bool(self.bg and self.bg.is_glance)
            if is_glance or (not autonomy and not kwargs.get('system_event')):
                stack.enter_context(self.pending_approvals.grant_for_turn(
                    self.budget, 'glance' if is_glance else 'chat'))
            stack.enter_context(self.host_turn.scope(self, text, autonomy, kwargs))
            try:
                return self._send(text, autonomy=autonomy, **kwargs)
            finally:
                self._active_capability_schemas = None
                self.turn.captures = {}
                vars(self.model_router.turn).clear()
                if self.turn.requested_reply and self.turn.delivered:
                    chat_delivery.pending_reply_later_context(self, cancel=True)
                if self.memory is not None:
                    for name in ('confirm_delivery' if self.turn.delivered else 'rollback_recall', 'save_recall_debug'):
                        if callback := getattr(self.memory, name, None):
                            callback(self.turn.recall_request_id)

    def _send(self, text, *, autonomy=False, extra_context=None, media=None, message_id=None,
              persist_user=True, regeneration_parent_message_id=None, force_reply=False,
              reply_later_batch=None, user_events=None, memory_query=None,
              transient_images=None, on_input_committed=None, retry_of_request_id=None,
              system_event=False, event_time=None, paused_task_id=None, reaction_notice=None,
              reply_route=None, reply_origin=None, requested_reply=False):
        dropped = self._begin_send(autonomy, force_reply or requested_reply, reply_later_batch, user_events, regeneration_parent_message_id,
                         reaction_notice=reaction_notice)
        self.turn.requested_reply = requested_reply
        route = [None]
        if not autonomy and not regeneration_parent_message_id:
            if user_events:
                route = self.reply_route_for_user(user_events[-1])
            elif reply_route is not None:
                route = reply_route
            elif retry_of_request_id:
                route = self.reply_route_for_request(retry_of_request_id)
        self.set_reply_route(route)
        self.turn.reply_origin = reply_origin or retry_of_request_id
        if not persist_user:
            self.reply_channel()
        if paused_task_id and self.paused_tasks.is_paused_task_cancelled(paused_task_id):
            raise RequestNotSent('已取消，未恢复暂停任务。')
        self.model_router.turn.paused_task_id = paused_task_id
        opening_turn = bool(self.opening_pending and not autonomy and not (self.bg and self.bg.is_glance))
        if self.memory and opening_turn and self.opening_refresh_needed:
            self.memory.refresh_opening()
            self.opening_refresh_needed = False
        if self.memory and self.turn.regeneration_parent_message_id:
            # Regenerating redoes a turn; what that turn was given counts as not shown yet.
            self.memory.release_recall(self.turn.regeneration_release_refs)
        self.turn.regeneration_release_refs = []
        context = start_request(self, text, opening_turn=opening_turn, autonomy=autonomy,
                                 memory_query=memory_query)
        # Per-turn facts and optional context blocks; saved task/life state rides in the changing tail.
        incoming_times = {}
        stamp = self.budget.clock()
        if not autonomy:
            from veil.life.life_state import MAX_FINISHED, _time, state_brief
            regen_parent = self.turn.regeneration_parent_message_id
            current_ids = {item for item in (message_id, regen_parent) if item}
            current_ids.update(row.get('message_id') for row in (user_events or [])
                               if isinstance(row, dict) and row.get('message_id'))
            incoming_times = {row['message_id']: row['time'] for row in self.history_events
                              if row.get('message_id') in current_ids and _time(row.get('time'))}
            incoming_times.update({
                row['message_id']: row['time'] for row in
                self.store.read_incremental(f'{self.cfg.id}/incoming-submissions.jsonl')
                if isinstance(row, dict) and row.get('state') == 'received'
                and row.get('message_id') in current_ids and _time(row.get('time'))})
            if regen_parent:
                parent = next((row for row in self.history_events
                               if row.get('message_id') == regen_parent), None)
                if parent and _time(parent.get('time')):
                    stamp = parent['time']
            elif incoming_times:
                stamp = min(incoming_times.values(), key=_time)
        stable, changing = self_facts(context.cfg, self.budget, memory_mode(self.memory), self.tools,
                                      self.voice is not None and self.tools is not None)
        tool_rows = self.store.read_tail(f'{self.cfg.id}/tools.jsonl', 2000)
        if interrupted_actions := interrupted_tool_action_context(self.store, self.cfg.id, tool_rows[-500:], autonomy=autonomy):
            changing += '\n' + interrupted_actions
        if not autonomy and (wake_fact := approval_requests.wake_quota_fact(self)):
            changing += '\n' + wake_fact
        if not autonomy and not context.skip_recall:
            try:
                life_note = state_brief(self.long_tasks.read(), self.long_tasks.history(MAX_FINISHED),
                                        self.life_records.read(), stamp[:10], moods=self.life_records.moods(),
                                        reference=stamp, cfg=self.cfg)
            except (OSError, ValueError, UnicodeError, UserError, KeyError, TypeError):
                life_note = ''
            if life_note:
                changing += '\n' + life_note
            sources = ((identity_text('{user_name}的设置通知', self.cfg), self.user_notices.chat_context),)
            if not system_event:
                sources += (('待审批记录', self.pending_approvals.context),)
            for label, reader in sources:
                try:
                    block = reader()
                except UserError as exc:
                    chat_delivery.note_context_read_failure(self, label, exc)
                else:
                    chat_delivery.note_context_read_failure(self, label, None)
                    if block:
                        changing += '\n' + block
        tool_schema = chat_tools.current_request_tool_schemas(self)
        capability_snapshot = (chat_tools.current_capability_snapshot(self, tool_schema, include_names=False)
                               if (tool_schema or self.tools is not None or (isinstance(context.cfg.tools, dict) and context.cfg.tools.get('enabled', True)))
                               else None)
        prepare_request(self, context, text, dropped=dropped, stable=stable, changing=changing, stamp=stamp, autonomy=autonomy,
                         extra_context=extra_context, media=media, message_id=message_id,
                         persist_user=persist_user, reply_later_batch=reply_later_batch,
                         user_events=user_events, transient_images=transient_images, system_event=system_event,
                         event_time=event_time, tool_schema=tool_schema, capability_snapshot=capability_snapshot,
                         tool_rows=tool_rows, reaction_notice=reaction_notice)
        self.turn.heart_enabled = context.heart_enabled
        self.turn.projected_heart = context.projected_heart
        self.turn.thought_sources = context.thought_sources
        spend_before = long_tasks.turn_spend_marker(self)
        request_id = self.model_router.reserve_for_turn(self, context)
        self.turn.reply_origin = self.turn.reply_origin or request_id
        processing_batch = turn = None
        try:
            with saving():
                if not autonomy and persist_user:
                    rows = context.rows
                    processing_batch = next((row.get('message_id') for row in rows if row.get('message_id')),
                                            uuid.uuid4().hex)
                    chat_delivery._save_incoming_chat_rows(self, rows, request_id, incoming_times, self.history_events, stamp)
                    record_processing(self, processing_batch, 'pending',
                                      message_ids=[row.get('message_id') for row in rows])
                    self.turn.persisted = True
            self.turn.recall_request_id = context.bind_recall_request(request_id)
            if self.turn.persisted and callable(on_input_committed):
                on_input_committed(True)
            if processing_batch and context.mids:
                chat_delivery.publish_message_receipt(self, 'message_processing', context.mids[-1])
            self.refresh_tool_inventory()
            kind = request_kind(self, autonomy)
            self._log_context(kind, request_id, context)
            self.last_self = stable + '\n' + changing
            turn = start_tool_turn(self, context, request_id, processing_batch, text, retry_of_request_id, kind)
            reply = turn.run()
            if self.tool_mode:
                self._capture_work_checkpoint(autonomy)
        except BaseException as exc:
            if turn is None:
                self.budget.release_not_sent(request_id)
            if not isinstance(exc, (TooLong, RequestFailed, RequestNotSent, BudgetExceeded, EmptyReplyError)):
                raise
            if not autonomy:
                reason = ('user_stop' if self.user_stop.is_set() else
                          'context_limit' if isinstance(exc, TooLong) else
                          'model_unavailable' if getattr(exc, 'all_candidates_unavailable', False) else 'tool_failure')
                if turn is not None:
                    turn.interrupt(reason)
                else:
                    resuming = bool(retry_of_request_id) and self.investigation.resumes(retry_of_request_id)
                    self.investigation.interrupt(reason, request_id, resuming)
            if autonomy:
                long_tasks.record_paused_task(
                    self, exc, request_id=retry_of_request_id or request_id, text=text, spend_before=spend_before)
            if not self.turn.persisted and context.mids:
                self.fail_incoming(context.mids, reason=str(exc))
            if processing_batch:
                record_processing(self, processing_batch, 'failed', request_id=request_id, reason=str(exc))
            # A failed message may already be persisted; reload so this live session matches a reopened one.
            self.history, self.rounds = self.recent()
            raise
        if not autonomy:
            # The request really went out; only now does this offered block count as seen.
            self.investigation.confirm_work_injection()
        if autonomy and self.bg and self.bg.should_yield and self.bg.should_yield():
            self.turn.autonomy_interrupted = True
        if self.wait_for_composer and not self.wait_for_composer():
            self.turn.autonomy_interrupted |= autonomy
            if not autonomy:
                turn.interrupt('user_stop')
                self.history, self.rounds = self.recent()
                if processing_batch:
                    state, read_id, _ = self.turn.resolve_outcome('', message_ids=context.mids, stopped=True, require_delivery=True)
                    record_processing(self, processing_batch, state, request_id=request_id, read_message_id=read_id,
                                      reason='已停止，未发送新回复。' if state == 'failed' else '')
            return ''
        return chat_delivery._publish_send_reply(self, reply, request_id, autonomy, opening_turn, processing_batch, context.mids)

    def _begin_send(self, autonomy, force_reply, reply_later_batch, user_events, regeneration_parent_message_id,
                    *, reaction_notice=None):
        regen_parent = regeneration_parent_message_id if isinstance(regeneration_parent_message_id, str) else None
        self.turn = TurnState(
            autonomy=autonomy, force_reply=bool(force_reply), reply_later_batch=reply_later_batch,
            regeneration_parent_message_id=regen_parent,
            regeneration_replaced_ids=self.turn.regeneration_replaced_ids if regen_parent else frozenset(),
            regeneration_release_refs=list(self.turn.regeneration_release_refs) if regen_parent else [],
        )
        if autonomy and self.bg is not None:
            self.bg.turn = self.turn
        persisted_ids = [row.get('message_id') for row in (user_events or []) if row.get('persisted')]
        dropped = None
        if persisted_ids or not regen_parent:
            dropped = []
            self.history, self.rounds = self.recent(reaction_notice=reaction_notice, dropped_groups=dropped)
        if persisted_ids:
            # The current batched user input below already represents these durable rows.
            kept = [(row, message) for row, message in zip(self.model_history_events, self.history)
                    if row.get('message_id') not in persisted_ids]
            self.model_history_events = [row for row, _ in kept]
            self.history = [message for _, message in kept]
        if not autonomy and self.wait_for_composer is None:
            self.user_stop.clear()
        if self.tools:
            self.tools.begin_request(autonomy)
        return dropped


def load_chat_profile(root, store, character, *, acceptance_limits=None, **overrides):
    budget = Budget(store)
    cfg = load_character(root, character)
    if overrides:
        cfg = replace(cfg, **overrides)
    budget.autonomy_daily = cfg.autonomy['daily_budget_cny']
    if cfg.glance:
        budget.glance_daily = cfg.glance['daily_budget_cny']
    budget.bind_model_settings(cfg.models, acceptance_limits=acceptance_limits)
    return cfg, budget


def prepare_chat(root, cfg, store, budget):
    """Resolve the models before a listener starts; open the chat resources when it is ready."""
    client, model = make_model(root, cfg)
    background_client, background_model = make_model(root, cfg, provider=cfg.background_provider,
                                                     purpose='background')
    voice = make_voice(root, cfg, store, budget)
    use_memory = memory_available(cfg)

    @contextmanager
    def connect(**options):
        with ExitStack() as stack:
            stack.enter_context(client)
            stack.enter_context(background_client)
            from veil.tools.tools_agent import FilesystemTools, open_tool_services
            from veil.tools.user_notices import UserNotices
            from veil.integrations.web_tools import WebTools
            files = FilesystemTools(root, cfg, store)
            notices = UserNotices(store.root, cfg.id, cfg=cfg)
            notices.bind_background_jobs(files.host_execution_enabled)
            memory = native = None
            if use_memory:
                from veil.brain.memory_agent import Memory
                memory = stack.enter_context(Memory(cfg, store, budget, model,
                                                    runtime_monitor=options.get('runtime_monitor')))
                memory.attach_recall_judge(background_cfg(cfg), background_model or model, warm=True)
                from veil.brain.memory_native import NativeMemoryTools
                native = NativeMemoryTools(memory, cfg.tools['max_result_bytes'], model=model)
            tools, windows, interaction, display, adapters = open_tool_services(
                stack, files, native, lambda path, config: WebTools(path, config, budget=budget),
                lambda: getattr(notices, 'host_jobs', None))
            chat = Chat(cfg, store, budget, model, memory, tools, voice=voice, background_model=background_model,
                        files=files, memory_tools=native, windows=windows, windows_interaction=interaction,
                        display_tool=display, notices=notices, tool_adapters=adapters, **options)
            yield chat
            if memory is not None:
                for notice in memory.notices():
                    chat.output(notice)

    return connect, use_memory


def background_cfg(cfg):
    """Resolve the configured background route and its output limit."""
    background = getattr(cfg, 'background_provider', None)
    if not background:
        return cfg
    limit = cfg.models.output_for(background, 'background')[0] if cfg.models else cfg.max_output_tokens
    return replace(cfg, provider=background, max_output_tokens=limit)


def memory_available(cfg):
    """Model-dependent memory must not start while Lan still has to choose an API model."""
    available = not ((getattr(cfg, 'provider', None) or {}).get('missing')
                     or (getattr(cfg, 'background_provider', None) or {}).get('missing'))
    return available and bool((getattr(cfg, 'memory', None) or {}).get('enabled'))


def make_voice(root, cfg, store, budget):
    from veil.chat.voice_output import MiniMaxVoice, load_voice_config
    if not cfg.voice or cfg.voice.get('provider') != 'minimax':
        return None
    config = load_voice_config(root)
    return MiniMaxVoice(config, store, budget, cfg.id, root=root) if config else None
