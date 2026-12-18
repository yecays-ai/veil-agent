"""Assemble a chat session and route its turns."""
from contextlib import ExitStack
import base64
import json
import logging
import math
import os
from dataclasses import replace
import uuid
import threading
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from veil.chat.attachment_utils import MAX_PHOTO_BYTES
from veil.chat.chat_search import visible_tool_timeline
from veil.chat.request_context import (
    InitialRequest,
    autonomy_message_facts, model_history_messages,
    schema_top, user_message_content,
)
from veil.system.ledger_recovery import Store as Store
from veil.persona import persona_versions
from veil import prompts
from veil.chat.interactions import (
    MessageInteractions, private_interaction_notices,
)
from veil.tools import approval_requests
from veil.persona.voice_style import VoiceStyle
from veil.persona.background import append_context_log, context_chars, request_kind

from veil.autonomy import long_tasks
from veil.chat import delivery as chat_delivery
from veil.core.agent_types import (identity_text, BudgetExceeded, EmptyReplyError,
                         LifeNotice, ModelStopped, RequestFailed, RequestNotSent,
                         TooLong, UserError, now, timeline_time)
from veil.chat.chat_search import (
    interrupted_tool_action_context,
)
from veil.chat.delivery import MessageDelivery, saving
from veil.chat.tool_schemas import ChatToolsMixin, capability_record as capability_record
from veil.chat.tool_turn import ToolTurn
from veil.tools.tool_aliases import validate_tool_aliases
from veil.core.model_settings import SettingsError
from veil.core.model_client import make_model as make_model
from veil.core.model_routing import ModelRouter, is_image_input_rejection
from veil.core.budget import Budget as Budget
from veil.core.character_config import (
    load_character as load_character,
)

logger = logging.getLogger(__name__)
PHOTO_MIME_TYPES = {'image/png', 'image/jpeg', 'image/gif', 'image/webp'}
# Official DeepSeek vision docs cap each image at 1,024 tokens; other models keep a
# conservative 4,096-token preflight reserve unless explicitly configured on the provider.
fill = prompts.fill


_UNSET_TOOL_SCHEMAS = object()
def memory_mode(memory):
    return 'native' if memory else False


def self_facts(cfg, budget, memory=False, capabilities=None, voice=False):
    """(stable, changing): the stable part is identical every request so the provider can cache it;
    the changing part (time, spending ledger) is sent after the chat history."""
    stamp = budget.clock()
    local_time = datetime.fromisoformat(stamp)
    weekday = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')[local_time.weekday()]
    memory_line = (identity_text('Long-term memory: you decide what to save and call the hold tool yourself (the user need not say '
                   '"remember"); relevant memories are also recalled automatically each turn; '
                   '{user_name} can read, edit and delete them on the memory page. ', cfg)
                   if memory else 'You have no long-term memory; after restart you know only restored recent rounds. ')
    # The live inventory belongs in the per-request tail. Keeping it here made every
    # expand/collapse rewrite the otherwise stable system prefix.
    tools_enabled = bool(cfg.tools and cfg.tools.get('enabled', True))
    tools_line = ('Current tool availability is described by the runtime capability block. '
                  if capabilities else
                  ('Tools are enabled for this role, but the tool runtime is not available in this request; '
                   'no tools can be called. ' if tools_enabled else
                   'You have no tools (cannot open files/folders or run scripts). '))
    voice_line = ('You can speak in voice messages with send_message voice: true. '
                  if voice and capabilities else 'You have no voice. ')
    capability_line = ('Your callable tools are the ones defined for this request; capability_history has the dated '
                       'record of changes. ' if capabilities else '')
    # the wording lives in prompts/defaults/system.facts.md; only the values are filled here.
    stable = fill(identity_text(prompts.text('system.facts'), cfg), {
        'name': json.dumps(cfg.name, ensure_ascii=False),
        'provider': json.dumps(cfg.provider_name, ensure_ascii=False),
        'model': json.dumps(cfg.provider['model'], ensure_ascii=False),
        'rounds': str(cfg.history_rounds),
        'memory': memory_line,
        'tools': tools_line,
        'voice': voice_line,
        'capabilities': capability_line,
        'maintenance': '',  # Retired placeholder in saved system.facts overrides.
    })
    changing = (f'Local time: {stamp} ({weekday}).\n'
                + budget.context_line(stamp, cfg.id))
    return stable, changing


def build_self_description(cfg, budget, memory=False, capabilities=None, voice=False):
    stable, changing = self_facts(cfg, budget, memory, capabilities, voice)
    live = ((getattr(capabilities, 'description', '') or '').strip() if capabilities else '')
    return stable + '\n' + ((live + '\n') if live else '') + changing


def history_keep(total, limit):
    """How many recent rounds to send. Once the window is full, dropping one old round per message moves
    the start of every request and the provider's prefix cache never hits. So drop a chunk of rounds at
    once and grow back: the start stays put for several messages. Never more than `limit` rounds."""
    chunk = limit // 4
    if chunk < 2 or total <= limit:
        return min(total, limit)
    return limit - chunk + 1 + (total - limit - 1) % chunk



class Chat(ChatToolsMixin, MessageInteractions, MessageDelivery):
    def __init__(self, cfg, store, budget, model, memory=None, tools=None, approval=input, output=print,
                 voice=None, runtime_monitor=None, background_model=None):
        prompts.validate()  # a missing or duplicate instruction entry must fail loudly here
        self.cfg, self.store, self.budget, self.model, self.background_model = cfg, store, budget, model, background_model
        self.budget.cfg = cfg
        self.pending_model, self._model_revision = None, getattr(getattr(cfg, 'models', None), 'revision', None)
        self.model_lock = threading.Lock()
        self.model_router, self.last_actual_model = ModelRouter(store, cfg.id), None
        self.path = f'{cfg.id}/chat.jsonl'
        self.session_path = store.root / cfg.id / 'chat-session.json'
        from veil.tools.user_notices import UserNotices
        self.user_notices = UserNotices(store.root, cfg.id, cfg=cfg)
        self.user_notices.bind_background_jobs(tools)
        from veil.tools.pending_approvals import PendingApprovals
        self.pending_approvals = PendingApprovals(store.root, cfg.id, cfg=cfg)
        self.pending_approvals.recover_model_grants(budget)
        self.history, self.rounds = self.recent()
        self.opening_pending = not any(m.get('role') == 'assistant' and not m.get('autonomy_run_id')
                                       for m in self.history_events)
        self.opening_refresh_needed = False
        self.last_transient_image_rejected = False
        self.last_self = None
        self.trim_note = None
        self.trim_noted = False
        self.memory, self.tools, self.approval, self.output, self.voice = memory, tools, approval, output, voice
        self.tool_aliases = validate_tool_aliases(getattr(cfg, 'tool_aliases', None))
        self.active_tool_aliases = {}
        from veil.integrations.mcp_services import MCPServices
        integrations = {}
        filesystem_tools = getattr(tools, 'files', tools)
        legacy_web = getattr(cfg, 'web', None) or {}
        tools_enabled = bool(filesystem_tools and getattr(filesystem_tools, 'enabled', False))
        integrations['github'] = bool(tools_enabled and legacy_web.get('github_readonly') is True)
        integrations['xiaohongshu'] = bool(tools_enabled and legacy_web.get('enabled') is True
                                           and legacy_web.get('xiaohongshu_readonly') is True)
        initial_services = []
        managed_env = {}
        if cfg.id == 'peter':
            from veil.life.nowhere_integration import service_config, service_environment
            initial_services.append(service_config())
            managed_env['nowhere'] = service_environment(store.root / cfg.id / 'nowhere')
        self.mcp_services = MCPServices(store.root / cfg.id / 'mcp-services.json', integrations,
                                        initial_services=initial_services, managed_env=managed_env, cfg=cfg,
                                        host_execution_allowed=lambda: getattr(filesystem_tools, 'host_execution_enabled', False) is True)
        if (cfg.tools or {}).get('enabled', True):
            self.mcp_services.start_healing()  # dropped MCP services are retried without anyone clicking
        if filesystem_tools:
            if getattr(filesystem_tools, 'github_tools', None):
                self.mcp_services.register_adapter('github', filesystem_tools.github_tools)
            if getattr(filesystem_tools, 'xiaohongshu_tools', None):
                self.mcp_services.register_adapter('xiaohongshu', filesystem_tools.xiaohongshu_tools)
        from veil.autonomy.long_tasks import LongTaskStore, PausedTasks
        from veil.tools.tool_access import HostTurn
        self.host_turn, self.paused_tasks = HostTurn(cfg.id), PausedTasks(self.model_router, store, cfg.id)
        self.long_tasks = LongTaskStore(store, cfg.id, host_jobs=hasattr(self.user_notices, 'host_jobs'))
        from veil.autonomy.investigation_checkpoint import InvestigationCheckpoint
        self.investigation = InvestigationCheckpoint(store, cfg.id, self.long_tasks)
        from veil.life.life_records import LifeRecords
        self.life_records = LifeRecords(store, cfg.id, cfg)
        # Peter may edit what Lan wrote in the shared calendar; she is told in the chat (a notice line that
        # never enters his history), and the record keeps every earlier version.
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
            if not profile_settings.get('learned') and str(profile_settings.get('file') or '').endswith('.md'):
                legacy_file = profile_settings['file']
                profile_settings = {
                    **profile_settings,
                    'file': Path(legacy_file).with_suffix('.json').name,
                    'legacy_file': profile_settings.get('legacy_file', legacy_file),
                    'facts_max_bytes': profile_settings.get('facts_max_bytes') or profile_settings.get('max_bytes', 3000),
                }
            self.profile = LearnedContext(store.root, cfg.id, profile_settings, cfg=cfg)
        self.user_persona = None
        if getattr(cfg, 'user_persona', None) and getattr(cfg, 'persona_path', None):
            from veil.persona.user_persona import UserPersona
            self.user_persona = UserPersona(Path(cfg.persona_path).parent, cfg.user_persona, cfg=cfg)
        self.persona_lock = threading.RLock()
        self.sent_messages = []
        self.sent_message_ids = []
        self.reply_displayed = False
        self.force_reply = False
        self.reply_later_batch = None
        self.reply_later_called = False
        self.silent_chosen, self.interaction_reply_ids = False, set()
        self._turn_captures = {}
        self.last_reply_message_id = None
        self.last_reply_request_id = None
        self.last_reply_bubbles = []
        self.autonomy_composing_active = None
        self.autonomy_mode = False
        self.activity_enabled = lambda: False
        self.glance_enabled = lambda: False
        self._capability_request_active = False
        self._active_capability_schemas = None
        self.autonomy_should_yield = None
        self.claim_steer = None
        self.steer_pending = None
        self.autonomy_run_id = None
        self.glance_mode = False
        self.glance_tool_limit = 4
        self.screen_pop_handler = None
        self.autonomy_message_output = None
        self.autonomy_message_lock = None
        self.autonomy_step_limited = False
        self.autonomy_cost_limited = False
        self.autonomy_budget_limited = False
        self.autonomy_budget_reason = ''
        self.tool_stop_reason = ''
        self.last_tool_summaries = []
        self.autonomy_interrupted = False
        self.turn_done = False
        self.message_turn_done = False
        # Lan's stop button ends a chat turn between model steps.
        self.user_stop = threading.Event()
        self.runtime_monitor = runtime_monitor
        self.attachment_reader = None
        self.sticker_library = None  # ticket 222
        self.attachment_saver = None
        self.attachment_discarder = None
        # the program's fallback memory of what Peter and Lan went through, written by the
        # chat model itself from the visible chat only. Present only when [memory.experience] is configured.
        self.experience = None
        experience_config = (getattr(cfg, 'memory', None) or {}).get('experience')
        if experience_config is not None and self.memory is not None and hasattr(self.memory, 'begin_write'):
            from veil.brain.experience_memory import ExperienceMemory, load_settings
            self.experience = ExperienceMemory(cfg, store, budget, model, self.path, self.memory,
                                               load_settings(experience_config))
        # P6-S6-3: background cognitive consolidation (default disabled for gray-scale rollout).
        self.consolidation = None
        if store is not None and budget is not None:
            from veil.brain.cognitive_consolidation import CognitiveConsolidator
            # Keep budget pricing/limits strictly aligned with the actually invoked model adapter.
            cons_cfg = background_cfg(cfg) if background_model is not None else cfg
            cons_src = background_model if background_model is not None else model
            cons_request = getattr(cons_src, '__dict__', {}).get('raw') or cons_src
            self.consolidation = CognitiveConsolidator(
                cons_cfg, store, budget, cons_request,
                memory=self.memory, profile=self.profile,
            )

    def start_memory_background_tasks(self):
        if self.experience:
            self.experience.start()
        if self.consolidation:
            self.consolidation.start()

    def stop_memory_background_tasks(self):
        if self.experience:
            self.experience.stop()
        if self.consolidation:
            self.consolidation.stop()

    def refresh_tool_inventory(self):
        """keep a finished copy of the tool list for the desktop page. Called on the chat's own
        thread; the page's polling thread only reads the copy. Never raises."""
        try:
            self.tool_inventory_snapshot = self.tool_schemas(inventory=True)
        except Exception:
            pass

    def claim_due_reply_later(self):
        return chat_delivery.claim_due_reply_later(self)

    def start_new_conversation(self):
        self.paused_tasks.cancel_paused_task('new_conversation')
        uncommitted = self.recover_uncommitted_incoming()
        if uncommitted:
            self.cancel_incoming([r['message_id'] for r in uncommitted if r.get('message_id')],
                                 reason='new_conversation')
        # Cursor only: old messages stay on disk.
        start = len(self.store.read(self.path))
        path = self.session_path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.tmp')
        try:
            with tmp.open('w', encoding='utf-8', newline='\n') as handle:
                json.dump({'start': start, 'started_at': now()}, handle)
                handle.write('\n')
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        self.history, self.rounds = self.recent()
        self.opening_pending = True
        self.opening_refresh_needed = True
        self.last_self = None
        self.trim_note = None
        self.trim_noted = False
        return False


    def life_state_context(self, stamp=None):
        """the current task/life state for ordinary chat; time lives on the timeline."""
        from veil.life.life_state import MAX_FINISHED, state_brief
        stamp = stamp or self.budget.clock()
        parts = []
        # plans live in the shared calendar now (kind "plan"), so life_state reads them from
        # life_records directly. Ombre's plan buckets were migrated and their tool is gone.
        try:
            parts.append(state_brief(self.long_tasks.read(),
                                    self.long_tasks.history(MAX_FINISHED),
                                    self.life_records.read(), stamp[:10], moods=self.life_records.moods(),
                                    reference=stamp, cfg=self.cfg))
        except (OSError, ValueError, UnicodeError, UserError, KeyError, TypeError):
            pass
        return '\n'.join(part for part in parts if part)

    def _notify_lan_record_changed(self, before, after):
        """one grey line in the chat when Peter changed a calendar record Lan wrote."""
        def label(row):
            when = ' '.join(part for part in (str(row.get('date') or '')[5:].replace('-', '/'), row.get('time') or '') if part)
            return (when + ' ' if when else '') + str(row.get('title') or '')
        if (after.get('repeat') == 'daily' and before.get('state') != after.get('state')
                and all(before.get(k) == after.get(k) for k in ('title', 'content', 'date', 'time', 'kind', 'repeat'))):
            return   # ticking a daily to-do is what it is for; Lan asked for no report of that
        kind = {'event': '日程', 'note': '待办'}.get(after.get('kind'), '记录')
        if before.get('state') != after.get('state') and label(before) == label(after):
            change = label(after) + ('（标成已完成）' if after.get('state') == 'completed' else '（改回未完成）')
        elif label(before) != label(after):
            change = label(before) + ' → ' + label(after)
        elif before.get('repeat') != after.get('repeat') or before.get('kind') != after.get('kind'):
            change = label(after) + ('（改成每天重复）' if after.get('repeat') == 'daily' else
                                     '（改成不重复）' if before.get('repeat') == 'daily' else '（改成' + kind + '）')
        else:
            change = label(after) + '（改了内容）'
        # During autonomy the ordinary output is muted; like send_message, the notice uses the channel kept for it.
        output = self.autonomy_message_output if self.autonomy_mode else None
        (output or self.output)(LifeNotice(identity_text(f'{{character_name}} 改了你的{kind}：{change}', self.cfg), after.get('id')))

    def reload_persona(self):
        """pick up persona edits on the next request instead of requiring a restart."""
        path = getattr(self.cfg, 'persona_path', None)
        if not path:
            raise UserError('这个角色没有本机人设文件。')
        with self.persona_lock:
            try:
                text = Path(path).read_text(encoding='utf-8-sig').strip()
            except OSError as exc:
                raise UserError(f'读不到人设：{exc}') from exc
            if not text:
                raise UserError('人设文件为空，没有保存。')
            persona_versions.snapshot(Path(path))
            self.cfg.persona = text
            return len(text)

    def _capture_work_checkpoint(self, autonomy=False):
        """Ordinary chat only; autonomous work keeps its own activity record."""
        if autonomy or self.glance_mode:
            return
        if not (self.cfg.context or {}).get('work_checkpoint', True):
            return
        try:
            self.investigation.capture_work()
        except UserError:
            pass

    def _conversation_key(self):
        """Changes only when Lan starts a new conversation; old messages stay on disk."""
        try:
            state = json.loads(self.session_path.read_text(encoding='utf-8'))
            start = state.get('start')
        except (OSError, ValueError, TypeError):
            start = 0
        return f'conversation:{start if type(start) is int else 0}'

    def recent(self, *, reaction_notice=None):
        groups = []
        events = self.store.read(self.path)
        try:
            try:
                state = json.loads(self.session_path.read_text(encoding='utf-8'))
            except FileNotFoundError:
                state = {'start': 0}
            start = state['start']
            # Files written before ticket 089 also carry a retired "language" field.
            if (type(start) is not int or not 0 <= start <= len(events)
                    or state.get('language', 'auto') not in ('auto', 'en')):
                raise ValueError('invalid session cursor')
        except (OSError, ValueError, UnicodeError, TypeError, KeyError) as exc:
            raise UserError('新对话状态无法读取，已停止；请保留 data 文件夹。') from exc
        try:
            self.session_start = start
            for event in events[self.session_start:]:
                role, content = event['role'], event['content']
                if role not in ('user', 'assistant') or not isinstance(content, str):
                    raise ValueError('invalid chat record')
                # A user message starts a group; a leading proactive reply can stand alone.
                if role == 'user':
                    groups.append([])
                if not groups:
                    groups.append([])
                groups[-1].append(event)
        except (KeyError, ValueError, TypeError) as exc:
            raise UserError('聊天记录无法读取，已停止；请保留 data 文件夹。') from exc
        total_groups = len(groups)
        keep = history_keep(total_groups, self.cfg.history_rounds)
        dropped = groups[:max(0, total_groups - keep)]
        groups = groups[-keep:]
        # how much of the conversation this request no longer sends, so it can be shown to Lan and
        # used as the moment to re-offer an unfinished work checkpoint.
        oldest = next((event.get('time') for group in dropped for event in group if event.get('time')), '')
        self.history_window = {'total_rounds': total_groups, 'kept_rounds': keep,
                               'dropped_rounds': len(dropped), 'dropped_messages': sum(len(g) for g in dropped),
                               'dropped_since': oldest}
        cutoff = groups[0][0].get('time', '') if dropped else state.get('started_at') or (events[start - 1].get('time', '') if start else '')
        self.history_window['cutoff'] = cutoff
        self.history_events = self.user_notices.with_history([
            {**m, 'message_id': self._message_id(m), 'origin': m.get('origin', 'reply')}
            for group in groups for m in group], after=cutoff)
        self.history_events = sorted([*self.history_events, *self.pending_approvals.timeline(cutoff),
            *visible_tool_timeline(self.store.read_incremental(f'{self.cfg.id}/tools.jsonl'), cutoff)],
            key=lambda row: timeline_time(row.get('time')))
        self.model_history_events = sorted([*(row for row in self.history_events if not row.get('notice_pending')),
                                            *private_interaction_notices(self, after=cutoff, exclude=reaction_notice)],
                                           key=lambda row: timeline_time(row.get('time')))
        model_history = model_history_messages(
            self, self.model_history_events, identity_text('[{user_name} sent a photo]', self.cfg),
            autonomy_facts=autonomy_message_facts(events[self.session_start:], id_for=self._message_id))
        return model_history, sum(any(m['role'] == 'assistant' for m in g) for g in groups)

    @staticmethod
    def _message_has_image(message):
        content = message.get('content') if isinstance(message, dict) else None
        return isinstance(content, list) and any(
            isinstance(part, dict) and part.get('type') == 'image_url' for part in content)

    def _degrade_message_images(self, message, placeholder=None):
        """Replace image_url parts in a message with text placeholder while preserving original text."""
        placeholder = placeholder or identity_text('[{user_name} sent a photo]', self.cfg)
        content = message.get('content') if isinstance(message, dict) else None
        if not isinstance(content, list):
            return False
        changed = False
        text_parts = []
        for part in content:
            if isinstance(part, dict) and part.get('type') == 'image_url':
                text_parts.append(placeholder)
                changed = True
            elif isinstance(part, dict) and part.get('type') == 'text':
                t = str(part.get('text') or '').strip()
                if t and t != 'What do you see in this photo?':
                    text_parts.append(t)
        if changed:
            message['content'] = '\n'.join(text_parts) if text_parts else placeholder
        return changed

    def _degrade_oldest_history_photo(self, history):
        """Degrade the oldest history message that still carries an image_url part."""
        for message in history:
            if self._message_has_image(message):
                return self._degrade_message_images(message)
        return False

    @staticmethod
    def _compact_media(media):
        compact = {key: media[key] for key in ('id', 'filename', 'mime', 'name', 'kind', 'transcript')
                   if isinstance(media.get(key), str)}
        duration = media.get('duration')
        if isinstance(duration, (int, float)) and not isinstance(duration, bool):
            val = float(duration)
            if math.isfinite(val) and 0 < val <= 1200:
                compact['duration'] = int(val) if val.is_integer() else round(val, 1)
        return compact

    @staticmethod
    def _format_voice_text(text, media):
        body = str(text or '')
        if body.startswith('[voice message]'):
            body = body[len('[voice message]'):].lstrip()
        duration = media.get('duration') if isinstance(media, dict) else None
        if isinstance(duration, (int, float)) and not isinstance(duration, bool):
            val = float(duration)
            if math.isfinite(val) and 0 < val <= 1200:
                secs = int(val) if val.is_integer() else round(val, 1)
                prefix = f'[voice message, {secs:g}s]'
            else:
                prefix = '[voice message]'
        else:
            prefix = '[voice message]'
        return f'{prefix} {body}' if body else prefix

    def persist_incoming(self, text, message_id, media=None, source=None):
        event = {'role': 'user', 'content': text, 'request_id': message_id,
                 'message_id': message_id or uuid.uuid4().hex,
                 'time': now(), 'state': 'received', 'source': source}
        if isinstance(media, dict):
            event['media'] = self._compact_media(media)
        # HTTP admission runs on a request thread; Store.append is already synchronized and fsynced.
        # The signal-masking saving() context is main-thread-only.
        self.store.append(f'{self.cfg.id}/incoming-submissions.jsonl', event)
        return event['message_id']

    def _write_incoming_state(self, message_ids, state, **detail):
        for mid in dict.fromkeys(mid for mid in message_ids if isinstance(mid, str) and mid):
            self.store.append(f'{self.cfg.id}/incoming-submissions.jsonl', {
                'message_id': mid, 'state': state, 'time': now(), **detail,
            })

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
        rows = self.store.read(f'{self.cfg.id}/incoming-submissions.jsonl')
        if not rows:
            return []
        committed_in_chat = {row.get('message_id') for row in self.store.read(self.path) if row.get('message_id')}
        definitions = {}
        states = {}
        for row in rows:
            mid = row.get('message_id')
            if not mid:
                continue
            if row.get('state') == 'received' and 'content' in row:
                definitions[mid] = row
            states[mid] = row.get('state')

        for mid in committed_in_chat:
            states[mid] = 'committed'

        terminal_states = {'committed', 'failed', 'cancelled', 'uncertain'}
        to_recover = []
        uncertain_to_record = []

        for mid, state in states.items():
            if state in terminal_states:
                continue
            if state == 'processing':
                uncertain_to_record.append(mid)
            elif state == 'received':
                defn = definitions.get(mid)
                if defn:
                    media = defn.get('media')
                    if isinstance(media, dict):
                        filename = media.get('filename')
                        if filename:
                            media_path = self.store.root / self.cfg.id / 'media' / filename
                            if not media_path.is_file():
                                self.fail_incoming([mid], reason='media_missing')
                                continue
                    to_recover.append(defn)

        if uncertain_to_record:
            self.mark_incoming_uncertain(uncertain_to_record, reason='interrupted_during_processing')

        return to_recover

    def _photo_content(self, text, media):
        if not isinstance(media, dict):
            return text
        if media.get('kind') == 'voice':
            return self._format_voice_text(text, media)
        filename, mime = media.get('filename'), media.get('mime')
        if (not isinstance(filename, str) or Path(filename).name != filename
                or not isinstance(mime, str) or mime not in PHOTO_MIME_TYPES):
            raise UserError('图片记录无效，已停止；请保留 data 文件夹。')
        path = self.store.root / self.cfg.id / 'media' / filename
        try:
            with path.open('rb') as handle:
                if path.stat().st_size > MAX_PHOTO_BYTES:
                    raise UserError('图片文件超过 5 MB，未发送。')
                # Bound the read too: the file can grow after the size check.
                raw = handle.read(MAX_PHOTO_BYTES + 1)
        except OSError as exc:
            raise UserError('图片文件无法读取，已停止；请保留 data 文件夹。') from exc
        if len(raw) > MAX_PHOTO_BYTES:
            raise UserError('图片文件超过 5 MB，未发送。')
        if not raw:
            raise UserError('图片文件为空，已停止；请保留 data 文件夹。')
        caption = text if text != '[图片]' else 'What do you see in this photo?'
        return [
            {'type': 'text', 'text': caption},
            {'type': 'image_url', 'image_url': {
                'url': f'data:{mime};base64,{base64.b64encode(raw).decode("ascii")}'
            }},
        ]

    _user_content = user_message_content

    def _log_context(self, kind, request_id, context, stable):
        # preflight stores only the sources and sizes remaining after fitting.
        window = self.history_window or {}
        history, tool_schema = context.history, context.tool_schema
        counts = {}
        for message in context.messages:
            label = context.labels.get(id(message), '')
            counts[label] = counts.get(label, 0) + context_chars([message])
        runtime_context = [m for m in (*context.auxiliary_context, *context.runtime_required)
                           if any(m is kept for kept in context.messages)]
        row = {
            'time': now(), 'kind': kind, 'request_id': request_id,
            'autonomy_run_id': str(self.autonomy_run_id or '') if kind != 'chat' else '',
            'sent': not self.tool_mode, 'usage_status': 'preflight',
            'model': self.cfg.provider.get('model'),
            'model_input_limit': self.cfg.provider.get('max_input_tokens'),
            'persona_chars': counts.get('identity.persona', 0), 'about_lan_chars': counts.get('memory.learned', 0),
            'user_persona_chars': counts.get('identity.user', 0),
            'voice_style_chars': counts.get('voice.frame', 0),
            'stable_chars': len(stable), 'history_rounds': sum(m.get('role') == 'user' for m in history),
            'history_total_rounds': window.get('total_rounds'),
            'history_dropped_rounds': window.get('dropped_rounds', 0),
            'history_dropped_messages': window.get('dropped_messages', 0),
            'history_dropped_since': window.get('dropped_since') or '',
            'trim_note': self.trim_note or '',
            'history_chars': context_chars(history), 'memory_ids': list(self.turn_memory_refs),
            'memory_chars': context_chars(context.recalled_memories), 'background': context.background_details,
            'experience_chars': counts.get('memory.experience', 0),
            'runtime_chars': context_chars(runtime_context),
            'context_modules': [{'label': context.labels.get(id(m), ''), 'chars': context_chars([m])}
                                for m in runtime_context],
            'tool_schema_bytes': len(json.dumps(tool_schema or [], ensure_ascii=False).encode('utf-8')),
            'tool_schema_top': schema_top(tool_schema),
            'user_chars': context_chars([context.user]), 'estimated_input_tokens': context.bound(),
        }
        try:
            append_context_log(self.store, self.cfg.id, row)
        except (OSError, UserError):
            pass

    def _model_call(self, *args, _candidate_provider=None, _candidate_max_tokens=None, **kwargs):
        """Call the model, but give up waiting as soon as Lan presses stop (ticket: stop during a slow relay).

        The helper call is abandoned on stop if still pending, keeping its dispatched reservation.
        A completed response reaches the caller to settle usage before discarding the draft. The turn holds
        the model-settings locks, so the helper calls the lock-free request function directly."""
        raw = getattr(self.model, '__dict__', {}).get('raw')
        fn = raw or self.model
        if raw is not None:
            kwargs['_purpose'] = ('glance' if self.glance_mode else
                                  'autonomy' if self.autonomy_mode else 'peter')
            kwargs['_provider'] = dict(self.cfg.provider if _candidate_provider is None else _candidate_provider)
            if _candidate_max_tokens is not None:
                kwargs.setdefault('max_tokens', _candidate_max_tokens)
        if self.autonomy_mode:
            response = fn(*args, **kwargs)
            if self.autonomy_run_id and not self.glance_mode:
                self._confirm_turn_receipts(args, kwargs)
            return response
        box, done = {}, threading.Event()

        def run():
            try:
                box['result'] = fn(*args, **kwargs)
            except BaseException as exc:  # handed back to the waiting thread
                box['error'] = exc
            finally:
                done.set()

        threading.Thread(target=run, name='veil-model-call', daemon=True).start()
        while not done.wait(0.25):
            if self.user_stop.is_set():
                raise ModelStopped(identity_text('已停止：{character_name} 这一轮还没有发出消息。', self.cfg))
        if 'error' in box:
            raise box['error']
        self._confirm_turn_receipts(args, kwargs)
        return box['result']

    def _confirm_turn_receipts(self, args, kwargs):
        """Mark one-shot context blocks told only after this request actually went out."""
        messages = args[0] if args else kwargs.get('messages', ())
        self.pending_approvals.confirm_delivery(messages)
        notices = getattr(self, 'user_notices', None)
        if notices is not None:
            try:
                notices.confirm_delivery(messages)
            except UserError:
                pass

    _is_image_input_rejection = staticmethod(is_image_input_rejection)

    def switch_model(self, name, provider):
        """Lan picked another model for Peter; it answers from his next request on."""
        with self.model_lock:
            self.pending_model = (name, dict(provider))

    def _apply_pending_model(self, fallback=None):
        with self.model_lock:
            pending, self.pending_model = self.pending_model, None
        if (target := fallback or pending):
            name, provider = target
            if pending or self.cfg.provider != provider or self.cfg.provider_name != name:
                self.cfg.provider.clear(); self.cfg.provider.update(provider); self.cfg.provider_name = name
            self._apply_model_output_limits()
            if fallback is not None: self._model_revision = getattr(getattr(self.cfg, 'models', None), 'revision', self._model_revision)

    def _apply_model_output_limits(self, role='peter'):
        if self.cfg.models is None:
            return
        self.cfg.max_output_tokens, tools = self.cfg.models.output_for(self.cfg.provider, role)
        if self.cfg.tools:
            self.cfg.tools['max_output_tokens'] = tools

    def _finalize_recall_delivery(self, autonomy: bool):
        """Finalize recall delivery or rollback while still inside the serialized send lock."""
        self._recall_delivery_finalized = True
        delivered = bool(
            self.sent_messages
            or getattr(self, 'reply_row_saved', False)
            or (autonomy and getattr(self, 'autonomy_reply_delivered', False))
        )
        req_id = getattr(self, '_turn_recall_request_id', '') or ''
        if self.memory is not None:
            if delivered:
                confirm = getattr(self.memory, 'confirm_delivery', None)
                if callable(confirm):
                    confirm(req_id)
            elif getattr(self.memory, 'last_recall_marks', None):
                self.memory.rollback_recall(req_id)
            save_debug = getattr(self.memory, 'save_recall_debug', None)
            if callable(save_debug):
                save_debug(req_id)
    def _capture_autonomy_snapshot(self):
        """Capture per-run tool summaries and recall diagnostics before releasing the send lock."""
        run_id = getattr(self, 'autonomy_run_id', None)
        if not run_id:
            return
        snaps = getattr(self, '_autonomy_snapshots', None)
        if not isinstance(snaps, dict):
            snaps = {}
            self._autonomy_snapshots = snaps
        snaps[run_id] = {
            'run_budget_cny': str(getattr(self, 'autonomy_run_budget', Decimal(0))),
            'tools': [dict(item) for item in (getattr(self, 'last_tool_summaries', None) or ())
                      if isinstance(item, dict)],
        }
        while len(snaps) > 8:
            snaps.pop(next(iter(snaps)))

    def _request_approval(self, args):
        return approval_requests.request(self, args)

    def send(self, text, *, autonomy=False, **kwargs):
        # a turn that delivers nothing gives recall marks back.
        # The inner path finalizes while it still holds the model lock (P6-S6-2), so a
        # concurrent send cannot clobber this turn. This outer finally only covers a
        # replaced _send_under_model_lock; it does not finalize a second time.
        self._recall_delivery_finalized = False
        try:
            return self._send_under_model_lock(text, autonomy=autonomy, **kwargs)
        finally:
            if not self._recall_delivery_finalized:
                self._finalize_recall_delivery(autonomy)

    def _send_under_model_lock(self, text, *, autonomy=False, **kwargs):
        models = getattr(self.cfg, 'models', None)
        self._turn_recall_request_id = ''
        if self.memory is not None:
            self.memory.last_recall_marks = None
        with ExitStack() as stack:
            try:
                choice = None
                if models is not None:
                    stack.enter_context(models.env_lock)
                    stack.enter_context(models.lock)
                    try:
                        _, name, provider = models.chosen('peter')
                    except SettingsError as exc:
                        raise RequestNotSent(str(exc)) from None
                    if models.revision != getattr(self, '_model_revision', None):
                        choice = name, provider
                if self.glance_mode or (not autonomy and not kwargs.get('system_event')):
                    activity = 'glance' if self.glance_mode else 'chat'
                    stack.enter_context(self.pending_approvals.grant_for_turn(self.budget, activity))
                return self._send_with_stable_model(text, autonomy=autonomy, _peter_choice=choice, **kwargs)
            finally:
                self._finalize_recall_delivery(autonomy)
                if autonomy:
                    self._capture_autonomy_snapshot()

    def _activity_model(self, role):
        """(provider name, provider) when an activity has a separate model from chat."""
        models = getattr(self.cfg, 'models', None)
        if models is None:
            return None
        try:
            model_id, name, provider = models.chosen(role)
            if model_id == models.chosen('peter')[0]:
                return None
        except SettingsError as exc:
            raise UserError(str(exc)) from None
        return name, provider

    def _send_with_stable_model(self, text, *, autonomy=False, _peter_choice=None, **kwargs):
        self._apply_pending_model(fallback=_peter_choice)
        # activities following chat may use a larger input window; a separately
        # selected provider still caps its own requests at that provider's context limit.
        role = 'glance' if self.glance_mode else 'autonomy' if autonomy else None
        activity_model = self._activity_model(role) if role else None
        if activity_model is None:
            return self.model_router.send_with_input_limit(self, text, autonomy=autonomy, **kwargs)
        # send() holds the model lock for the whole request, so no chat request can run while the
        # provider is swapped; it is always put back.
        name, provider = activity_model
        saved, saved_name = dict(self.cfg.provider), self.cfg.provider_name
        saved_max_output = self.cfg.max_output_tokens
        saved_tools_output = self.cfg.tools.get('max_output_tokens') if self.cfg.tools else None
        self.cfg.provider.clear()
        self.cfg.provider.update(provider)
        self.cfg.provider_name = name
        self._apply_model_output_limits(role)
        try:
            ceiling = provider['max_input_tokens'] if role == 'autonomy' else None
            return self.model_router.send_with_input_limit(self, text, autonomy=autonomy, input_ceiling=ceiling, **kwargs)
        finally:
            self.cfg.provider.clear()
            self.cfg.provider.update(saved)
            self.cfg.provider_name = saved_name
            self.cfg.max_output_tokens = saved_max_output
            if self.cfg.tools and saved_tools_output is not None:
                self.cfg.tools['max_output_tokens'] = saved_tools_output

    def _send(self, text, *, autonomy=False, extra_context=None, media=None, message_id=None,
              persist_user=True, regeneration_parent_message_id=None, force_reply=False,
              reply_later_batch=None, user_events=None, memory_query=None,
              transient_images=None, on_input_committed=None, retry_of_request_id=None,
              system_event=False, event_time=None, paused_task_id=None, reaction_notice=None,
              allow_auto_resume=True):
        self._begin_send(autonomy, force_reply, reply_later_batch, user_events, regeneration_parent_message_id,
                         reaction_notice=reaction_notice)
        if paused_task_id and self.paused_tasks.is_paused_task_cancelled(paused_task_id):
            raise RequestNotSent('已取消，未恢复暂停任务。')
        self.model_router.turn.paused_task_id = paused_task_id
        opening_turn = bool(self.opening_pending and not autonomy and not self.glance_mode)
        if self.memory and opening_turn and self.opening_refresh_needed:
            self.memory.refresh_opening()
            self.opening_refresh_needed = False
        context = InitialRequest(self, text, opening_turn=opening_turn, autonomy=autonomy,
                                 memory_query=memory_query)
        stable, changing, stamp, incoming_times = self._turn_life_facts(
            autonomy, context.skip_recall, message_id, user_events)
        context.assemble(text, stable=stable, changing=changing, stamp=stamp, autonomy=autonomy,
                         extra_context=extra_context, media=media, message_id=message_id,
                         persist_user=persist_user, reply_later_batch=reply_later_batch,
                         user_events=user_events, transient_images=transient_images, system_event=system_event,
                         event_time=event_time)
        context.fit(autonomy=autonomy, persist_user=persist_user, reaction_notice=reaction_notice)
        spend_before = long_tasks.turn_spend_marker(self)
        tool_cfg = replace(self.cfg, max_output_tokens=(self.cfg.tools or {}).get(
            'max_output_tokens', self.cfg.max_output_tokens)) if self.tool_mode else self.cfg
        request_id = self.model_router.reserve_for_turn(self, tool_cfg, context, autonomy=autonomy)
        processing_batch = None
        try:
            processing_batch = self._commit_send_input(request_id, context, incoming_times, stamp, autonomy, persist_user)
            self._turn_recall_request_id = context.bind_recall_request(request_id)
            if self.last_send_persisted and callable(on_input_committed):
                on_input_committed(True)
            if processing_batch and context.mids:
                self.publish_message_receipt('message_processing', context.mids[-1])
            self.refresh_tool_inventory()
            kind = request_kind(self, autonomy)
            self._log_context(kind, request_id, context, stable)
            from veil.system.request_snapshots import TurnSnapshots
            snapshots = TurnSnapshots(self, context, request_id, kind)
            if self.tool_mode:
                snapshots.step(1, context.messages, context.tool_schema, sent=False)
            self._capability_request_active = True
            self.last_self = stable + '\n' + changing
            def refresh_input(messages, item):
                context.refresh_input(messages, item, processing_batch)
                if not self.tool_mode:
                    context.refit_plain_input(messages)

            try:
                reply, tool_summaries = self._tool_chat(
                    context.messages, request_id, len(context.history), len(context.head),
                    snapshot=snapshots.tool_step, autonomy=autonomy,
                    checkpoint_goal=text,
                    checkpoint_resuming=False,
                    has_transient_glance=bool(context.valid_transient),
                    has_user_uploaded_photo=context.has_user_uploaded_photo,
                    refresh_input=refresh_input, retry_of_request_id=retry_of_request_id)
            finally:
                if self.tool_mode:
                    snapshots.save_relationship()
            if self.tool_mode:
                self._capture_work_checkpoint(autonomy)
        except (KeyboardInterrupt, EOFError):
            self.budget.settle_interrupted(request_id)
            raise
        except (TooLong, RequestFailed, RequestNotSent, BudgetExceeded, EmptyReplyError) as exc:
            self.budget.settle_interrupted(request_id)
            if not autonomy:
                reason = ('user_stop' if self.user_stop.is_set() else 'context_limit' if isinstance(exc, TooLong) else 'model_unavailable' if getattr(exc, 'all_candidates_unavailable', False) else 'tool_failure')
                resuming = bool(retry_of_request_id) and self.investigation.resumes(retry_of_request_id)
                self.investigation.interrupt(reason, request_id, resuming)
            if allow_auto_resume:
                long_tasks.record_paused_task(
                    self, exc, request_id=request_id, text=text, autonomy=autonomy,
                    retry_of_request_id=retry_of_request_id, spend_before=spend_before)
            if not self.last_send_persisted and context.mids:
                self.fail_incoming(context.mids, reason=str(exc))
            if processing_batch:
                self.store.append(f'{self.cfg.id}/message-processing.jsonl', {
                    'batch_id': processing_batch, 'state': 'failed', 'at': now(),
                    'request_id': request_id, 'reason': str(exc)})
            # The failed message may already be persisted (provider failure or a
            # tool-mode length failure). Keep this live session aligned with a
            # reopened one; recent() also fails closed on corrupt chat records.
            self.history, self.rounds = self.recent()
            raise
        except BaseException:
            self.budget.settle_interrupted(request_id)
            raise
        finally:
            self._turn_captures = {}
            vars(self.model_router.turn).clear()
        self._capability_request_active = False
        if not autonomy:
            # The request really went out; only now does this offered block count as seen.
            self.investigation.confirm_work_injection()
        if autonomy and self.autonomy_should_yield and self.autonomy_should_yield():
            self.autonomy_interrupted = True
        return self._publish_send_reply(reply, request_id, tool_summaries, autonomy,
                                        opening_turn, processing_batch, context.mids)

    def _begin_send(self, autonomy, force_reply, reply_later_batch, user_events, regeneration_parent_message_id,
                    *, reaction_notice=None):
        self.heart_note = self.heart_note_time = self.delivered_heart = None
        # Per-call durability fact used by UI adapters when failures can occur
        # both before and after the user row is appended.
        self.last_send_persisted, self.last_actual_model = False, None
        self.last_transient_image_rejected = False
        self.sent_messages = []
        self.sent_message_ids = []
        self.reply_displayed = False
        self.turn_done = False
        self.message_turn_done = False
        self.force_reply = bool(force_reply)
        self.reply_later_batch = reply_later_batch
        self.reply_later_called = False
        self.silent_chosen, self.interaction_reply_ids = False, set()
        self._turn_captures = {}
        persisted_ids = [row.get('message_id') for row in (user_events or []) if row.get('persisted')]
        if persisted_ids or not regeneration_parent_message_id:
            self.history, self.rounds = self.recent(reaction_notice=reaction_notice)
        if persisted_ids:
            # The current batched user input below already represents these durable rows.
            kept = [(row, message) for row, message in zip(self.model_history_events, self.history)
                    if row.get('message_id') not in persisted_ids]
            self.model_history_events = [row for row, _ in kept]
            self.history = [message for _, message in kept]
        if not autonomy:
            self.user_stop.clear()
        self.autonomy_mode = autonomy
        if self.tools and hasattr(self.tools, 'begin_request'):
            self.tools.begin_request()
        if self.tools and hasattr(self.tools, 'set_autonomy'):
            self.tools.set_autonomy(autonomy)
        self.autonomy_interrupted = False
        self.autonomy_step_limited = False
        self.autonomy_cost_limited = False
        self.autonomy_budget_limited = False
        self.autonomy_budget_reason = ''
        self.tool_stop_reason = ''
        self.last_tool_summaries = []
        self.last_reply_message_id = None
        self.last_reply_request_id = None
        self.last_reply_bubbles = []
        self.reply_row_saved = False
        self.autonomy_reply_delivered = False
        self.regeneration_parent_message_id = (regeneration_parent_message_id
                                               if isinstance(regeneration_parent_message_id, str)
                                               else None)
        if not self.regeneration_parent_message_id:
            self.regeneration_replaced_ids = frozenset()

    def _turn_life_facts(self, autonomy, skip_recall, message_id, user_events):
        incoming_times = {}
        stamp = self.budget.clock()
        if not autonomy:
            from veil.life.life_state import _time
            current_ids = {item for item in (message_id, self.regeneration_parent_message_id) if item}
            current_ids.update(row.get('message_id') for row in (user_events or [])
                               if isinstance(row, dict) and row.get('message_id'))
            for row in self.store.read(f'{self.cfg.id}/incoming-submissions.jsonl'):
                if (isinstance(row, dict) and row.get('state') == 'received' and row.get('message_id') in current_ids
                        and _time(row.get('time'))):
                    incoming_times[row['message_id']] = row['time']
            for row in self.history_events:
                if row.get('message_id') in current_ids and _time(row.get('time')):
                    incoming_times.setdefault(row['message_id'], row['time'])
            if self.regeneration_parent_message_id:
                parent = next((r for r in self.history_events if r.get('message_id') == self.regeneration_parent_message_id), None)
                if parent and _time(parent.get('time')):
                    stamp = parent['time']
            elif incoming_times:
                stamp = min(incoming_times.values(), key=_time)
        stable, changing = self_facts(self.cfg, self.budget, memory_mode(self.memory), self.tools,
                                      self.voice is not None and self.tools is not None)
        if interrupted_actions := interrupted_tool_action_context(self.store, self.cfg.id, autonomy=autonomy):
            changing += '\n' + interrupted_actions
        if not autonomy and (wake_fact := approval_requests.wake_quota_fact(self)):
            changing += '\n' + wake_fact
        if not autonomy and not skip_recall:
            # the saved task/life state sits in the per-turn tail; time and silence are on
            # the timeline now, so no gap narration is recomputed here (ticket 597).
            life_note = self.life_state_context(stamp)
            if life_note:
                changing += '\n' + life_note
            notice_text = ''
            notices = getattr(self, 'user_notices', None)
            if notices is not None:
                label = identity_text('{user_name}的设置通知', self.cfg)
                try: notice_text = notices.chat_context()
                except UserError as exc: self.note_context_read_failure(label, exc)
                else: self.note_context_read_failure(label, None)
            if notice_text: changing += '\n' + notice_text
            approvals_text = ''
            try: approvals_text = self.pending_approvals.context()
            except UserError as exc: self.note_context_read_failure('待审批记录', exc)
            else: self.note_context_read_failure('待审批记录', None)
            if approvals_text:
                changing += '\n' + approvals_text
        return stable, changing, stamp, incoming_times

    def _commit_send_input(self, request_id, context, incoming_times, stamp, autonomy, persist_user):
        processing_batch = None
        with saving():
            if not autonomy and persist_user:
                rows = context.rows
                processing_batch = next((row.get('message_id') for row in rows if row.get('message_id')), uuid.uuid4().hex)
                self._save_incoming_chat_rows(rows, request_id, incoming_times, self.history_events, stamp)
                self.store.append(f'{self.cfg.id}/message-processing.jsonl', {
                    'batch_id': processing_batch, 'message_ids': [row.get('message_id') for row in rows],
                    'state': 'pending', 'at': now()})
                self.last_send_persisted = True
        return processing_batch

    def _tool_chat(self, messages, request_id, history_count, history_start=None, autonomy=False,
                   checkpoint_goal='', checkpoint_resuming=False, snapshot=None,
                   has_transient_glance=False, has_user_uploaded_photo=False, refresh_input=None,
                   retry_of_request_id=None):
        return ToolTurn(
            self, messages, request_id, history_count, history_start, autonomy, checkpoint_goal,
            checkpoint_resuming, snapshot, has_transient_glance, has_user_uploaded_photo,
            refresh_input, retry_of_request_id,
        ).run()


# relay models (e.g. Gemini through a relay) can take over a minute for one step.
def background_cfg(cfg):
    """Resolve the configured background route and its output limit."""
    background = getattr(cfg, 'background_provider', None)
    if not background:
        return cfg
    limit = cfg.models.output_for(background, 'background')[0] if cfg.models else cfg.max_output_tokens
    return replace(cfg, provider=background, max_output_tokens=limit)


def models_available(cfg):
    """False only for the explicit no-model recovery placeholder (ticket 317)."""
    return not ((getattr(cfg, 'provider', None) or {}).get('missing')
                or (getattr(cfg, 'background_provider', None) or {}).get('missing'))


def memory_available(cfg):
    """Model-dependent memory must not start while Lan still has to choose an API model."""
    return bool((getattr(cfg, 'memory', None) or {}).get('enabled')) and models_available(cfg)


def make_voice(root, cfg, store, budget):
    from veil.chat.voice_output import MiniMaxVoice, load_voice_config
    if not cfg.voice or cfg.voice.get('provider') != 'minimax':
        return None
    config = load_voice_config(root)
    return MiniMaxVoice(config, store, budget, cfg.id, root=root) if config else None


def drop_typeahead():
    # Keys typed while waiting for a reply get echoed into the reply on the
    # Windows console, so discard them before the next prompt.
    try:
        import msvcrt
    except ImportError:
        return False
    dropped = False
    while msvcrt.kbhit():
        msvcrt.getwch()
        dropped = True
    return dropped


def pending_deletion_context(chat):
    """Ask lan about deletions Peter queued while alone; tell him the outcome."""
    native = getattr(chat.tools, 'native', None)
    notes = (native.process_pending_deletions(chat.approval, should_stop=chat.user_stop.is_set)
             if native is not None else [])
    if not isinstance(notes, list) or not notes:
        return None
    return ('The user has processed deletion requests you made during autonomous activity. '
            'This is a program-recorded outcome, not an instruction:\n' + '\n'.join(notes))



from veil.core.agent_types import (
    AUTONOMY_WAKE as AUTONOMY_WAKE, ChatOutput as ChatOutput,
    GLANCE_WAKE as GLANCE_WAKE,
)
from veil.core.budget import ActivityState as ActivityState
from veil.core.character_config import Character as Character
from veil.core.facts import request_byte_size as request_byte_size
from veil.chat.interactions import run_chat as run_chat  # noqa: E402, F401
