"""Assemble a chat session and route its turns."""
import json
import logging
import threading
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path

from veil import interaction, prompts
from veil.autonomy import wake_recovery
from veil.chat import delivery as chat_delivery
from veil.chat import followups, message_actions, processing
from veil.chat import reply_cadence as chat_cadence
from veil.chat import tool_schemas as chat_tools
from veil.chat.autonomy_messages import AutonomyOutbox
from veil.chat.message_media import MessageMedia, compact_media
from veil.chat.request_context import (
    autonomy_message_facts,
    model_history_messages,
    prepare_request,
    start_request,
)
from veil.chat.request_context import self_facts as self_facts
from veil.chat.session import pending_deletion_context as pending_deletion_context
from veil.chat.session import run_chat as run_chat
from veil.chat.tool_turn import ToolTurn
from veil.chat.turn import TurnState, background_turn
from veil.core import agent_types
from veil.core.agent_types import (
    AUTONOMY_WAKE as AUTONOMY_WAKE,
)
from veil.core.agent_types import (
    CHAT_MODEL_SLOT,
    BudgetExceeded,
    EmptyReplyError,
    LifeNotice,
    RequestFailed,
    RequestNotSent,
    TooLong,
    UserError,
    character_chat_batch_text,
    external_chat_source,
    identity_text,
    now,
    timeline_time,
)
from veil.core.agent_types import (
    ChatOutput as ChatOutput,
)
from veil.core.budget import ActivityState as ActivityState
from veil.core.budget import Budget as Budget
from veil.core.character_config import Character as Character
from veil.core.character_config import load_character as load_character
from veil.core.facts import (
    estimate_message_tokens as estimate_message_tokens,
)
from veil.core.facts import (
    estimate_request_tokens as estimate_request_tokens,
)
from veil.core.facts import (
    request_byte_size as request_byte_size,
)
from veil.core.facts import tool_fact_rows
from veil.core.model_client import make_model as make_model
from veil.core.model_routing import ModelRouter
from veil.core.model_settings import SettingsError
from veil.paths import atomic_write_bytes
from veil.persona import persona_versions
from veil.persona.background import append_context_log, request_kind
from veil.persona.voice_style import VoiceStyle
from veil.system.ledger_recovery import Store as Store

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
    @property
    def turn_tool_mode(self):
        return self.tool_mode or (self.turn.autonomy and self.task_tools_enabled)

    def __init__(self, cfg, store, budget, model, memory=None, tools=None, approval=input, output=print,
                 voice=None, *, files=None, memory_tools=None,
                 windows=None, windows_interaction=None, display_tool=None, notices=None):
        from veil.autonomy.investigation_checkpoint import InvestigationCheckpoint
        from veil.autonomy.long_tasks import LongTaskStore
        from veil.autonomy.thoughts import ThoughtIndex
        from veil.integrations.mcp_services import MCPServices
        from veil.life.calendar_db import LegacyCalendarError
        from veil.life.life_records import LifeRecords
        from veil.tools.host_turn import HostTurn
        from veil.tools.pending_approvals import PendingApprovals
        from veil.tools.user_notices import UserNotices

        prompts.validate()
        self.cfg, self.store, self.budget, self.model = cfg, store, budget, model
        self.turn, self.bg, self.model_router = TurnState(), None, ModelRouter(store, cfg.id, models=cfg.models)
        self.path, self.session_path = f'{cfg.id}/chat.jsonl', store.root / cfg.id / 'chat-session.json'
        self.outbox = AutonomyOutbox(self)
        self.message_media = MessageMedia(store.root / cfg.id / 'media')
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
        self.last_self = None
        self.memory, self.tools, self.approval, self.output, self.voice = memory, tools, approval, output, voice
        self.mcp_services = MCPServices.for_character(cfg, store.root / cfg.id, files)
        self.host_turn, self.paused_tasks = HostTurn(cfg.id), wake_recovery.PausedTasks(self)
        self.long_tasks = LongTaskStore(store, cfg.id)
        self.investigation = InvestigationCheckpoint(store, cfg.id, self.long_tasks)
        self.life_records = LifeRecords(store, cfg.id, cfg)
        self.life_records.on_lan_record_changed = self._notify_lan_record_changed
        try:
            self.life_records.ensure_checks_started()
        except LegacyCalendarError as exc:
            logging.warning('%s', exc)
        except (OSError, ValueError) as exc:
            logging.warning('Calendar startup failed (%s). Original data retained.', type(exc).__name__)
        self.thoughts, self.autonomy_controller = ThoughtIndex(store, cfg.id), None
        # The configured tool loop also houses private life tools when host tools are off.
        self.task_tools_enabled = bool(cfg.tools)
        self.tool_mode = bool((cfg.tools and (cfg.tools.get('enabled', True) or cfg.tools.get('max_steps', 1) != 1))
                               or (tools and tools.tools))
        self.tool_groups = tuple((cfg.tools or {}).get('tool_groups', ()))
        self.voice_style = VoiceStyle(store, cfg.id, cfg.voice_style, cfg.name, cfg.user_name) if getattr(cfg, 'voice_style', None) else None
        self.activity_enabled = lambda: False
        for hook in (*_CHANNEL_HOOKS - {'activity_enabled', 'glance_enabled'}, 'publish_timeline', 'interaction_updated'):
            setattr(self, hook, None)
        self.user_stop = threading.Event()
        self._attach_memory()

    def _attach_memory(self):
        cfg, store, memory = self.cfg, self.store, self.memory
        self.profile = self.user_persona = self.experience = self.consolidation = None
        if getattr(cfg, 'profile', None):
            from veil.brain.learned_context import LearnedContext
            self.profile = LearnedContext(store.root, cfg.id, cfg.profile, cfg=cfg)
            if self.memory is not None:
                self.memory.reverify_relationship_evidence = self.profile.reverify_relationship_evidence
                if getattr(self.memory, 'recovered_chat_changes', False):
                    message_actions._recheck_evidence(self, (), True)
        if getattr(cfg, 'user_persona', None) and getattr(cfg, 'persona_path', None):
            from veil.persona.user_persona import UserPersona
            self.user_persona = UserPersona(Path(cfg.persona_path).parent, cfg.user_persona, cfg=cfg)
        self.pending_replacements = set()
        if getattr(memory, 'event_memory', None):
            memory.brain_authority.notify_edit = self.notify_edit
            self.pending_replacements.update(mid for row in store.read_incremental(self.path)
                                             for mid in row.get('replaced_message_ids', ()))
        if self.pending_replacements:
            message_actions.retire_changed_sources(self, replaced=self.pending_replacements)
        exp_cfg = (getattr(cfg, 'memory', None) or {}).get('experience')
        if exp_cfg is not None and self.memory is not None and hasattr(self.memory, 'event_memory'):
            from veil.brain.experience_memory import ExperienceMemory, load_settings
            self.experience = ExperienceMemory(cfg, store, self.budget, memory, load_settings(exp_cfg))
        if store is not None and self.budget is not None:
            from veil.brain.cognitive_consolidation import CognitiveConsolidator
            self.consolidation = CognitiveConsolidator(self)

    def start_memory_background_tasks(self):
        if self.consolidation:
            self.consolidation.start()

    def stop_memory_background_tasks(self):
        if self.consolidation:
            self.consolidation.stop()

    @property
    def tool_inventory_snapshot(self):
        from veil.tools.tool_groups import inventory
        return inventory(chat_tools.tool_schemas(self, full=True), self.tool_groups,
                         services=self.mcp_services, selected=self.turn.expanded_groups)

    def claim_due_reply_later(self):
        return chat_cadence.claim_due_reply_later(self)

    def background_turn(self, run_id, **kwargs):
        return background_turn(self, run_id, **kwargs)

    def start_new_conversation(self, *, queued=False):
        self.paused_tasks.cancel_paused_task('new_conversation')
        # A queued /new is a FIFO barrier. Any pending inputs now belong to the new session.
        if not queued and (uncommitted := self.recover_uncommitted_incoming()[0]):
            self.cancel_incoming([r['message_id'] for r in uncommitted if r.get('message_id')], reason='new_conversation')
        payload = json.dumps({'start': len(self.store.read_incremental(self.path)), 'started_at': now()}) + '\n'
        atomic_write_bytes(self.session_path, payload.encode('utf-8'))
        self.history, self.rounds = self.recent()
        self.opening_pending, self.opening_refresh_needed, self.last_self, self.trim_noted = True, True, None, False

    def notify_edit(self, section, changes):
        text = f"{self.cfg.name} 修改了你写的内容（{section}）\n{changes}"
        # The edit is already committed. A failed receipt must not turn it into a rejected write.
        try:
            row = self.user_notices.record_timeline(text, kind='memory_edit')
            if self.publish_timeline:
                self.publish_timeline(row)
        except (OSError, UserError) as exc:
            logging.warning('Edit saved but timeline notice failed (%s)', type(exc).__name__)
            self.output(f'{text}\n修改已保存，时间线通知异常，请在相应页面核对。')

    def _notify_lan_record_changed(self, before, after, undo_id=None):
        label = lambda r: ' '.join(p for p in (str(r.get('date') or '')[5:].replace('-', '/'), r.get('time') or '', str(r.get('title') or '')) if p)
        sink = (self.bg.on_message if self.turn.autonomy and self.bg else None) or self.output
        if not before:
            kind = '截止日' if after['kind'] == 'deadline' else '日程'
            text = identity_text('{character_name} 记下了', self.cfg) + kind + '：' + label(after)
            sink(LifeNotice(text, after['id'], undo_id))
            return
        old, new = label(before), label(after)
        changes = []
        if before.get('state') != after.get('state'):
            changes.append({'completed': '标成已完成', 'paused': '已搁置', 'cancelled': '已取消',
                            'active': '改回未完成' if before.get('state') == 'completed' else '已恢复'}[after['state']])
        if before.get('repeat') != after.get('repeat'):
            changes.append({'daily': '改成每天重复', 'weekly': '改成每周重复', 'none': '改成不重复'}[after['repeat']])
        if (before.get('remind'), before.get('remind_before')) != (after.get('remind'), after.get('remind_before')):
            minutes = after.get('remind_before')
            changes.append('关闭提醒' if not after.get('remind') else f'提前 {minutes} 分钟提醒' if minutes else '准时提醒')
        if before.get('content') != after.get('content'):
            changes.append('改了内容')
        kind = {'event': '日程', 'note': '待办', 'plan': '计划', 'deadline': '截止日'}.get(after.get('kind'), '记录')
        if before.get('kind') != after.get('kind'):
            changes.append('改成' + kind)
        if (old == new and after.get('kind') == 'note' and after.get('repeat') == 'daily' and len(changes) == 1
                and {before.get('state'), after.get('state')} == {'active', 'completed'}):
            return
        change = (new if old == new else old + ' → ' + new) + (f"（{'，'.join(changes)}）" if changes else '')
        whose = '你的' if before.get('created_by') == 'user' else ''
        text = identity_text('{character_name} 改了', self.cfg) + f'{whose}{kind}：{change}'
        sink(LifeNotice(text, after['id'], undo_id, day=after.get('occurrence_day')))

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

    def _capture_work_checkpoint(self):
        if self.turn.autonomy or (self.bg and self.bg.is_glance) or not (self.cfg.context or {}).get('work_checkpoint', True):
            return False
        try:
            self.investigation.capture_work()
            return True
        except UserError:
            return False

    def recent(self, *, reaction_notice=None):
        try:
            try:
                state = json.loads(self.session_path.read_text(encoding='utf-8'))
            except FileNotFoundError:
                state = {'start': 0}
            if type(start := state['start']) is not int or start < 0:
                raise ValueError('invalid session cursor')
        except (OSError, ValueError, UnicodeError, TypeError, KeyError) as exc:
            raise UserError('新对话状态无法读取，已停止；请保留 data 文件夹。') from exc
        try:
            self.session_start = start
            notices = []
            with self.store.mutex:
                ledger, extra = self.store.incremental_state(self.path)
                events = ledger['rows'] + extra if ledger else []
                if start > len(events):
                    raise UserError('新对话状态无法读取，已停止；请保留 data 文件夹。')
                groups = processing.conversation_groups(events, start, notices=notices, ledger=None if extra else ledger)
        except (KeyError, ValueError, TypeError) as exc:
            raise UserError('聊天记录无法读取，已停止；请保留 data 文件夹。') from exc
        total, keep = len(groups), history_keep(len(groups), self.cfg.history_rounds)
        dropped, groups = groups[:max(0, total - keep)], groups[-keep:]
        oldest = next((e.get('time') for g in dropped for e in g if e.get('time')), '')
        cutoff = groups[0][0].get('time', '') if dropped else (state.get('started_at') or (events[start - 1].get('time', '') if start else ''))
        self.history_window = {'session_start': state.get('started_at') or (events[start - 1].get('time') if start else ''),
                               'total_rounds': total, 'kept_rounds': keep, 'dropped_rounds': len(dropped), 'dropped_since': oldest, 'cutoff': cutoff}
        history = [{**m, 'message_id': agent_types.message_id_for(m), 'origin': m.get('origin', 'reply')} for g in groups for m in g]
        history.extend(row for row in notices if not cutoff or timeline_time(row.get('time')) > timeline_time(cutoff))
        tool_rows = self.store.read_incremental(f'{self.cfg.id}/tools.jsonl')
        self.recent_tools = tool_rows[-2000:]
        self.history_events, self.model_history_events = interaction.project_chat_timeline(
            self, history, cutoff, tool_rows, chat_events=events, reaction_notice=reaction_notice)
        model_history = model_history_messages(
            self, self.model_history_events, identity_text('[{user_name} sent a photo]', self.cfg),
            autonomy_facts=autonomy_message_facts(events[start:], id_for=agent_types.message_id_for)
            if any(m.get('autonomy_run_id') for m in self.model_history_events) else {})
        return model_history, sum(any(m['role'] == 'assistant' for m in g) for g in groups)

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
                 **({'media': compact_media(media)} if isinstance(media, dict) else {})}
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

    def _log_context(self, kind, request_id, context, *, sent=False, estimate=None, cfg=None):
        provider = (cfg or context.cfg).provider
        window = self.history_window or {}
        planned = getattr(self.memory, 'last_context_refs', None) if not context.skip_recall else None
        try:
            append_context_log(self.store, self.cfg.id, {
                'time': now(), 'kind': kind, 'request_id': request_id,
                'autonomy_run_id': str((self.bg.run_id if self.bg else None) or '') if kind != 'chat' else '',
                'sent': sent, 'usage_status': 'preflight',
                'model': provider.get('model'), 'model_input_limit': provider.get('max_input_tokens'),
                'history_rounds': sum(m.get('role') == 'user' for m in context.history_slice()),
                'history_total_rounds': window.get('total_rounds'), 'history_dropped_rounds': window.get('dropped_rounds', 0),
                'history_dropped_since': window.get('dropped_since') or '', 'trim_note': context.trim_note or '',
                'memory_ids': planned if isinstance(planned, list) else [], 'recall_basis': 'preflight',
                'background': context.background_details, 'context_modules': context.diagnostic_modules(),
                'estimated_input_tokens': context.bound() if estimate is None else estimate,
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
            self.cfg.max_output_tokens, tools = models.output_for(self.cfg.provider, CHAT_MODEL_SLOT)
            if self.cfg.tools:
                self.cfg.tools['max_output_tokens'] = tools
            self.cfg.model_revision = models.revision

    def sync_models(self, *, reload=False, acceptance_limits=None):
        if (models := getattr(self.cfg, 'models', None)) is None:
            return None
        if reload:
            models.reload()
        if self.budget is not None and getattr(self.budget, 'model_settings', None) is None and hasattr(self.budget, 'bind_model_settings'):
            self.budget.bind_model_settings(models, acceptance_limits=acceptance_limits)
        if models.revision != self.cfg.model_revision:
            with models.env_lock, models.lock:
                if (after := models.startup_choice(CHAT_MODEL_SLOT)) is not None:
                    self.sync_chat_model(after)
        return models.public()

    def send(self, text, *, autonomy=False, **kwargs):
        if self.wait_for_composer and not self.wait_for_composer():
            if autonomy and self.bg is not None:
                self.turn = self.bg.turn = TurnState(autonomy=True, autonomy_interrupted=True)
                return ''
            raise RequestNotSent('本轮已停止，未发送模型请求。')
        with ExitStack() as stack:
            if self.consolidation and not autonomy:
                self.consolidation.chat_active.set()
                stack.callback(self.consolidation.chat_active.clear)
            if (models := self.cfg.models) is not None:
                try:
                    with models.lock:
                        self.sync_chat_model(models.chosen(CHAT_MODEL_SLOT))
                except SettingsError as exc:
                    raise RequestNotSent(str(exc)) from None
            is_glance = bool(self.bg and self.bg.is_glance)
            if is_glance or (not autonomy and not kwargs.get('system_event')):
                stack.enter_context(self.pending_approvals.grant_for_turn(self.budget, 'glance' if is_glance else 'chat'))
            if self.pending_replacements:
                message_actions.retire_changed_sources(self, replaced=self.pending_replacements)
            hidden = self.pending_replacements.union(r['message_id'] for r in kwargs.get('replaced_replies') or ())
            if hidden and (omit := getattr(self.memory, 'without_chat_drafts', None)):
                stack.enter_context(omit(hidden))
            visible_text = character_chat_batch_text(text, kwargs.get('user_events'), kwargs.get('message_id'))
            stack.enter_context(self.host_turn.scope(self, visible_text, autonomy, kwargs))
            reply = ''
            try:
                reply = self._send(text, visible_text, autonomy=autonomy, **kwargs)
                return reply
            finally:
                self.turn.captures.clear()
                self.turn.expanded_groups.clear()
                vars(self.model_router.turn).clear()
                if self.turn.force_reply and self.turn.followup and self.turn.delivered:
                    followups.cancel(self, answered=self.turn.followup)
                if self.memory is not None:
                    used = self.turn.delivered or (autonomy and reply.strip())
                    for name in ('confirm_delivery' if used else 'rollback_recall', 'save_recall_debug'):
                        if cb := getattr(self.memory, name, None):
                            cb(self.turn.request_id)
                if self.turn.regeneration_replaced_ids:
                    self.turn.regeneration_replaced_ids = frozenset()
                    self.history, self.rounds = self.recent()

    def _send(self, text, visible_text, *, autonomy=False, extra_context=None, media=None, message_id=None, persist_user=True,
              regeneration_parent_message_id=None, replaced_replies=(), force_reply=False, reply_later_batch=None, user_events=None,
              memory_query=None, transient_images=None, on_input_committed=None, retry_of_request_id=None,
              system_event=False, event_time=None, paused_task_id=None, reaction_notice=None,
              reply_route=None, reply_origin=None, retry_batch=None, reply_current=None, calendar_ref=None, followup=None):
        self._begin_send(
            autonomy, force_reply, reply_later_batch, user_events,
            regeneration_parent_message_id, replaced_replies, reaction_notice=reaction_notice,
        )
        self.turn.reply_origin = reply_origin or retry_of_request_id
        self.turn.followup = followup
        self.turn.reply_current = reply_current
        self.turn.calendar_ref = calendar_ref
        if retry_batch:
            if retry_batch['state'] != 'replied':
                self.turn.processing_batch = retry_batch['batch_id']
            self.turn.input_message_ids = tuple(retry_batch['message_ids'])
            self.turn.read_message_id = retry_batch.get('read_message_id')
        if autonomy or regeneration_parent_message_id:
            reply_route = [None]
        elif user_events:
            reply_route = self.reply_route_for_user(user_events[-1])
        elif reply_route is None:
            reply_route = self.reply_route_for_request(retry_of_request_id)
        self.set_reply_route(reply_route)
        if not persist_user:
            self.reply_channel()
        if paused_task_id and self.paused_tasks.is_paused_task_cancelled(paused_task_id):
            raise RequestNotSent('已取消，未恢复暂停任务。')
        self.model_router.turn.paused_task_id = paused_task_id
        opening_turn = bool(self.opening_pending and not autonomy and not (self.bg and self.bg.is_glance))
        if self.memory and opening_turn and self.opening_refresh_needed:
            self.memory.refresh_opening()
            self.opening_refresh_needed = False
        context = start_request(self, visible_text, opening_turn=opening_turn, memory_query=memory_query)
        if persist_user and not (autonomy or message_id or user_events or regeneration_parent_message_id or retry_batch):
            message_id = uuid.uuid4().hex
        received, stamp = processing.incoming_times(self, message_id, user_events)
        if autonomy and retry_of_request_id and self.bg and self.bg.run_id:
            rows = self.store.read_incremental(f'{self.cfg.id}/tools.jsonl')
            context.resumed_tools = list(tool_fact_rows(
                r for r in rows if isinstance(r, dict) and r.get('autonomy_run_id') == self.bg.run_id))
        context.tool_steps = max(0, chat_tools.tool_step_limit(self) - len(context.resumed_tools))
        context.tool_schema = chat_tools.current_request_tool_schemas(self, context.tool_steps)
        facts = prepare_request(
            self, context, text, stamp=stamp, persist_user=persist_user, system_event=system_event,
            reaction_notice=reaction_notice, extra_context=extra_context, media=media, message_id=message_id,
            user_events=user_events, transient_images=transient_images, event_time=event_time,
        )
        request_id = self.model_router.reserve_for_turn(
            self, context.role, context.messages, context.tool_schema, tool_turn=context.tool_schema is not None)
        turn = None
        try:
            processing.commit_input(self, context, request_id, received, stamp, persist_user, on_input_committed)
            kind = request_kind(self, autonomy)
            self.last_self = facts
            turn = ToolTurn(self, context, retry_of_request_id=retry_of_request_id, kind=kind)
            if self.turn_tool_mode:
                self._log_context(kind, request_id, context)
            reply = turn.run()
            if self.turn_tool_mode:
                self._capture_work_checkpoint()
        except BaseException as exc:
            if turn is None:
                self.budget.release_not_sent(request_id)
            if not isinstance(exc, (TooLong, RequestFailed, RequestNotSent, BudgetExceeded, EmptyReplyError)):
                raise
            if not autonomy:
                reason = ('user_stop' if self.user_stop.is_set() else 'context_limit' if isinstance(exc, TooLong) else
                          'model_unavailable' if getattr(exc, 'all_candidates_unavailable', False) else 'tool_failure')
                if turn is not None:
                    turn.journal.interrupt(reason)
                else:
                    resuming = bool(retry_of_request_id) and self.investigation.resumes(retry_of_request_id)
                    self.investigation.interrupt(reason, request_id, resuming)
            else:
                wake_recovery.record_paused_task(self, exc, request_id=retry_of_request_id or request_id, text=text)
            if persist_user and not self.turn.persisted and context.mids:
                self.fail_incoming(context.mids, reason=str(exc))
            processing.finish_processing(self, failure=str(exc), request_id=request_id)
            self.history, self.rounds = self.recent()
            raise
        if autonomy and self.bg and self.bg.should_yield and self.bg.should_yield():
            self.turn.autonomy_interrupted = True
        if self.wait_for_composer and not self.wait_for_composer():
            self.turn.autonomy_interrupted |= autonomy
            if not autonomy:
                turn.journal.interrupt('user_stop')
                self.history, self.rounds = self.recent()
                processing.finish_processing(self, failure='已停止，未发送新回复。', request_id=request_id)
            return ''
        return chat_delivery.publish_reply(self, reply, opening_turn)

    def _begin_send(self, autonomy, force_reply, reply_later_batch, user_events, regen_parent, replaced_replies, *, reaction_notice=None):
        self.turn = TurnState(
            autonomy=autonomy, force_reply=bool(force_reply), reply_later_batch=reply_later_batch,
            regeneration_parent_message_id=regen_parent,
            regeneration_replaced_ids=frozenset(r['message_id'] for r in replaced_replies))
        if autonomy and self.bg is not None:
            self.bg.turn = self.turn
        self.history, self.rounds = self.recent(reaction_notice=reaction_notice)
        omitted = self.turn.regeneration_replaced_ids.union(r['message_id'] for r in user_events or [] if r.get('persisted'))
        if omitted:
            kept = [(r, m) for r, m in zip(self.model_history_events, self.history) if r.get('message_id') not in omitted]
            self.model_history_events, self.history = [r for r, _ in kept], [m for _, m in kept]
        if not autonomy and self.wait_for_composer is None:
            self.user_stop.clear()
        if self.tools:
            self.tools.begin_request(autonomy)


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
    voice, use_memory = make_voice(root, cfg, store, budget), memory_available(cfg)

    @contextmanager
    def connect(**options):
        with ExitStack() as stack:
            stack.enter_context(client)
            from veil.integrations.web_tools import WebTools
            from veil.tools.tools_agent import FilesystemTools, open_tool_services
            from veil.tools.user_notices import UserNotices
            files, notices = FilesystemTools(root, cfg, store), UserNotices(store.root, cfg.id, cfg=cfg)
            notices.bind_background_jobs(files.host_execution_enabled)
            memory = native = None
            if use_memory:
                from veil.brain.memory_agent import Memory
                from veil.brain.memory_native import NativeMemoryTools
                memory = stack.enter_context(Memory(cfg, store, budget))
                native = NativeMemoryTools(memory, cfg.tools['max_result_bytes'])
            tools, windows, interaction, display = open_tool_services(
                stack, files, native, lambda path, config: WebTools(path, config, budget=budget),
                lambda: getattr(notices, 'host_jobs', None))
            yield (chat := Chat(cfg, store, budget, model, memory, tools, voice=voice,
                                files=files, memory_tools=native, windows=windows, windows_interaction=interaction,
                                display_tool=display, notices=notices, **options))
            if memory is not None:
                for notice in memory.notices():
                    chat.output(notice)

    return connect, use_memory


def memory_available(cfg):
    missing_provider = (getattr(cfg, 'provider', None) or {}).get('missing')
    return not missing_provider and bool((getattr(cfg, 'memory', None) or {}).get('enabled'))


def make_voice(root, cfg, store, budget):
    from veil.chat.voice_output import MiniMaxVoice, load_voice_config
    if not cfg.voice or cfg.voice.get('provider') != 'minimax':
        return None
    return MiniMaxVoice(config, store, budget, cfg.id, root=root) if (config := load_voice_config(root)) else None
