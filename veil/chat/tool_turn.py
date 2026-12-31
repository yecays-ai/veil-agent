"""Model requests and tool execution for one chat turn."""
import json
import sys
import time
from contextlib import nullcontext, suppress
from copy import copy
from functools import partial
from itertools import count
from os.path import commonprefix

from veil import interaction, prompts
from veil.brain.content_safety import (
    contains_secret,
    redact_text,
    safe_tool_activity_detail,
)
from veil.chat import processing, reply_text
from veil.chat import tool_schemas as chat_tools
from veil.chat.attachment_utils import voice_recording
from veil.chat.request_context import (
    OMITTED_SUCCESS,
    TurnContext,
    accept_steer,
    assistant_tool_turn,
    content_parts,
    message_field,
    raw_tool_call_text_format,
    reasoning_field_for,
)
from veil.chat.tool_receipts import ToolAttempt, TurnJournal
from veil.chat.turn import BackgroundContext, TurnState
from veil.core.agent_types import (
    BudgetExceeded,
    ChatOutput,
    EmptyReplyError,
    ModelStopped,
    RequestFailed,
    TooLong,
    UserError,
    _ToolExecution,
    identity_text,
    now,
)
from veil.core.facts import request_byte_size
from veil.persona.background import append_context_log
from veil.system.request_snapshots import TurnSnapshots
from veil.tools.host_turn import execution_task
from veil.tools.tool_access import valid_call_ids
from veil.tools.tool_groups import EXPAND_TOOL_NAME

MAX_THOUGHT_CHARS = 8000
TOOL_CLOSING = {'role': 'system', 'content': 'Tool steps are finished. No more tools are available this turn.'}
LIMIT_MESSAGE = '本轮工具调用已达到步数上限。'
LENGTH_STOP_MESSAGE = '模型回复达到输出上限，结果不完整。'
BUDGET_REFUSAL = 'Continuing would exceed the spending limit.'
BUDGET_STOP = '剩余预算不足，未执行本步工具。'


def _bind_voice_delivery(messages, rows):
    voices = {media['id']: row['message_id'] for row in rows
              if row.get('message_id') and isinstance(media := row.get('media'), dict)
              and media.get('kind') == 'voice' and media.get('id')}
    if not voices:
        return
    for message in messages:
        if message.get('role') == 'user' and isinstance(content := message.get('content'), list):
            delivered = [(voices[mid], mid) for part in content if isinstance(part, dict)
                         and (mid := part.get('id') if part.get('type') == 'media_reference' else part.get('voice_id')) in voices]
            if delivered:
                message['_voice_delivery'] = delivered


class ToolTurn:
    @classmethod
    def dream(cls, owner, cfg, run_id, stopped, cancel):
        from veil.tools.approvals import capture_deferred_action
        from veil.tools.host_turn import HostTurn

        # Share the role's live services, never a foreground turn, host grant or outbox.
        chat = copy(owner)
        chat.cfg, chat.host_turn = cfg, HostTurn(cfg.id)
        chat.turn = TurnState(request_id=run_id, autonomy=True, dream=True)
        chat.bg = BackgroundContext(run_id=run_id, should_yield=stopped, output=lambda *_: None,
                                    approval=lambda prompt: capture_deferred_action(chat.pending_approvals, prompt, run_id))
        chat.claim_steer = chat.outbox = None
        chat.user_stop = cancel
        context = TurnContext('', role='dream', cfg=cfg, memory=None, history=[], opening_turn=False,
                              observed_ratio=chat.budget.input_token_ratio(cfg), turn=chat.turn, memory_query=None)
        context.rows = []
        context.dream_surfaced, context.dream_completed_reads = {}, {}
        context.dream_changes, context.dream_edited_memories, context.dream_base = [], {}, 2
        context.dream_activity_reads, context.dream_chat_reads = {}, {}
        return cls(chat, context, retry_of_request_id=None, kind='dream')

    def __init__(self, chat, context, *, retry_of_request_id, kind):
        self.chat, self.context = chat, context
        self.turn = context.turn
        self.tools_enabled = chat.turn_tool_mode
        self.background = chat.bg if self.turn.autonomy else None
        self.snapshots = TurnSnapshots(chat, context, self.turn.request_id, kind)
        self.journal = TurnJournal(chat, context.current_text, retry_of_request_id)
        context.bind_tool_loop(self.journal)
        self.messages = context.messages
        self.read_receipts, self.profile_versions, self.chat_versions = {}, {}, {}
        self.read_offsets = {}
        _bind_voice_delivery(self.messages, context.rows)
        self.autonomy_tool_limit, self.max_steps = (
            chat_tools._tool_step_limits(chat, self.turn.autonomy) if self.tools_enabled else (0, float('inf'))
        )
        self.offered = self.pending_steer = None
        self.final = ''
        self.snapshot_step_no, self.autonomy_tool_steps = 0, self.journal.resumed_steps
        self.seen_results, self.repeats = set(), 0
        if not self.turn.dream:
            self.turn.next_reservation = self.turn.request_id

    def _log_step_context(self, offered, step, estimated_tokens, **extra):
        defaults = dict.fromkeys(('completion_tokens', 'cached_tokens', 'latency_seconds', 'actual_input_tokens', 'actual_input_bytes',
                                  'last_actual_input_tokens', 'last_actual_input_bytes', 'local_limit_trigger'))
        with suppress(OSError, UserError):
            append_context_log(self.chat.store, self.context.cfg.id, {
                'kind': 'tool_step_context', 'request_id': self.turn.request_id, 'step': step, 'time': now(), 'sent': True,
                'usage_status': 'reported', 'finish_reason': '',
                'model': self.context.cfg.provider['model'], 'model_input_limit': self.context.cfg.provider['max_input_tokens'],
                'estimated_input_tokens': estimated_tokens, 'tool_schema_bytes': len(json.dumps(offered or [], ensure_ascii=False).encode('utf-8')),
                **defaults, **extra,
            })

    def _diagnostic(self, code, **fields):
        self.chat.store.append(f'{self.context.cfg.id}/memory/_agent/diagnostics.jsonl', {'time': now(), 'code': code, **fields})

    def _end_turn_here(self):
        if self.turn.sent_since_input or self.turn.delivery_rejected:
            return ''
        if self.turn.sent_before_input:
            raise RequestFailed('已停止，补充的消息尚未回复。')
        raise RequestFailed(identity_text('已停止：{character_name} 这一轮还没有发出消息。', self.context.cfg))

    def _stopped_by_user(self):
        if self.turn.autonomy or not self.chat.user_stop.is_set():
            return False
        self.journal.interrupt('user_stop')
        self.final = self._end_turn_here()
        return True

    def _steer_pending(self):
        return bool(self.chat.claim_steer and self.chat.steer_pending and self.chat.steer_pending())

    def _claim_steer(self, *, wait=True):
        if claim := self.chat.claim_steer:
            return claim() if wait else claim(wait=False)

    def _lan_wrote_meanwhile(self, step):
        return bool(not self.turn.autonomy and not self.chat.user_stop.is_set() and step + 1 < self.max_steps and self._steer_pending())

    def _take_steer(self, steered):
        if self.turn.autonomy:
            processing.finish_steer(self.chat)
            self.journal.trace_started = time.monotonic()
            if not self.turn.reply_later_batch:
                self.messages.append({'role': 'system', 'content': identity_text(prompts.text('autonomy.incoming_chat'), self.context.cfg)})
            self.turn.reply_later_batch, self.turn.reply_later_called = steered.message_id, False
        else:
            self.messages.extend(self.context.pending_image_messages)
            self.context.pending_image_messages.clear()
        self.seen_results.clear()
        self.repeats = 0
        incoming, rows = accept_steer(self.chat, steered, self.turn.request_id)
        if self.messages[-1].get('role') == 'user':
            prior, extra = self.messages[-1]['content'], incoming['content']
            if self.tools_enabled and isinstance(prior, str) and isinstance(extra, str):
                incoming['content'] = prior + '\n' + extra
            else:
                incoming['content'] = content_parts(prior) + content_parts(extra)
            self.messages[-1] = incoming
        else:
            self.messages.append(incoming)
        if self.turn.autonomy:
            ids = () if self.context.role == 'glance' else tuple(r['message_id'] for r in rows if r.get('message_id'))
            self.pending_steer = rows, steered.complete, ids
            if ids:
                processing.publish_message_receipt(self.chat, 'message_processing', ids[-1])
                self.context.refresh_quote_targets(rows)
        else:
            known = set(self.context.mids)
            added = [r for r in rows if r.get('message_id') not in known]
            processing.extend_processing(self.chat, tuple(r['message_id'] for r in added if r.get('message_id')))
            self.context.refresh_input(str(steered), added, self.chat.history)
            rows = self.context.rows
        self.context.sync_response_directive(self.chat, incoming)
        _bind_voice_delivery([incoming], rows)

    def _prepare_model_step(self, messages, model_messages, provider):
        if callable(stage := getattr(self.context.memory, 'stage_recall_attempt', None)):
            stage(messages, self.turn.request_id, getattr(self.context, 'experience_message', None),
                  getattr(self.context, 'experience_entries', ()))
        self.snapshot_step_no += 1
        return request_byte_size(model_messages, self.offered, provider=provider)

    def _record_attempt(self, model_messages, cfg, sent, estimate):
        steered_ids = self.pending_steer[2] if self.pending_steer else self.turn.steered_message_ids
        self.snapshots.step(self.snapshot_step_no, model_messages, self.offered, cfg=cfg, sent=sent,
                            estimated_tokens=estimate, message_ids=steered_ids or None)
        if not self.tools_enabled:
            self.chat._log_context(self.snapshots.kind, self.turn.request_id, self.context, sent=sent, estimate=estimate, cfg=cfg)

    def _confirm_delivery(self, model_messages):
        chat = self.chat
        if chat.turn is not self.turn:
            return
        processing.mark_input_read(chat)
        self.turn.model_received_input = True
        self.accept_read_receipts(model_messages)
        if (not self.turn.autonomy and self.context.work_checkpoint and chat.investigation.pending_work_injection
                and any(m.get('role') == 'system' and m.get('content') == self.context.work_checkpoint for m in model_messages)):
            chat.investigation.confirm_work_injection()
        if not self.turn.autonomy or (self.background and self.background.run_id and not self.background.is_glance):
            if self.turn.autonomy and (offer := getattr(self.background, 'sleep_offer', None)):
                from veil.life.life_care import confirm_sleep_update
                with suppress(OSError):
                    confirm_sleep_update(chat.store.root / chat.cfg.id, offer, model_messages)
                self.background.sleep_offer = None
            chat.pending_approvals.confirm_delivery(model_messages)
            with suppress(UserError):
                chat.user_notices.confirm_delivery(model_messages)
        if callable(recv := getattr(chat.memory, 'receive_recall', None)):
            if isinstance(received := recv(self.turn.request_id), dict):
                self.turn.record_memory_receipt(self.turn.request_id, received)

    def _yielded(self, reason):
        if self.background and self.background.should_yield and self.background.should_yield():
            self.turn.autonomy_interrupted, self.final = True, reason
            return True
        return False

    def _step_tools(self, step, pending=0):
        remaining = self.max_steps - step - 1
        if self.turn.autonomy:
            remaining = min(remaining, self.autonomy_tool_limit - self.autonomy_tool_steps - pending)
        if not self.tools_enabled or remaining <= 0:
            return None
        return chat_tools.tool_schemas(self.chat, can_expand=remaining > 1)

    def _reserve_next_step(self, tools):
        self.turn.next_reservation = self.chat.model_router.reserve_for_turn(
            self.chat, self.context.role, [*self.messages, *self.context.pending_receipts], tools, tool_turn=self.tools_enabled,
        )

    def _try_reserve(self, step):
        try:
            self._reserve_next_step(self._step_tools(step + 1))
            return True
        except BudgetExceeded:
            return False

    def steps(self):
        for step in count():
            if step >= self.max_steps:
                if not self.turn.autonomy and self.tools_enabled:
                    self._stop_tools('step_limit', LIMIT_MESSAGE)
                break
            if step == 0 and not self.turn.autonomy:
                while (prepared := self._claim_steer()) is not None:
                    self._take_steer(prepared)
            if self._stopped_by_user():
                break
            if self._yielded('Autonomous activity stopped before this tool step.'):
                break
            if self.turn.autonomy and self.tools_enabled and self.autonomy_tool_steps >= self.autonomy_tool_limit:
                self.turn.autonomy_limit = 'steps'
                if not step:
                    break
            closing = self.turn.closing_wake
            if (self.turn.autonomy and self.tools_enabled and not closing and step < self.max_steps - 1
                    and (steered := self._claim_steer(wait=False)) is not None):
                self._take_steer(steered)
            self.offered = None if closing else self._step_tools(step)
            yield step
            if closing:
                break

    def run(self):
        try:
            with execution_task(self.turn.execution_task_id):
                for step in self.steps():
                    if (response := self._request_step(step)) is None or not self._handle_response(step, *response):
                        break
                if self.turn.autonomy and not self.final.strip() and not self.turn.allows_empty_reply:
                    raise EmptyReplyError('接口没有返回文字回复；本次保留预留费用。')
                self.journal.complete()
                return self.final
        finally:
            if self.context.trim_note:
                self.chat.trim_noted = True
            if self.turn.next_reservation:
                self.chat.budget.release_not_sent(self.turn.next_reservation)
            if not self.snapshot_step_no:
                self.snapshots.step(1, self.messages, self.offered, sent=False,
                                    estimated_tokens=self.context.request_size(self.offered))
            processing.finish_steer(self.chat, failed=sys.exc_info()[0] is not None or self.turn.autonomy_interrupted)

    def _request_step(self, step):
        if step:
            self.context.sync_response_directive(self.chat)
        if not self.turn.autonomy and step and step == self.max_steps - 1 and self.offered is None:
            self.messages.append(TOOL_CLOSING)
        if step and not self.turn.autonomy and (update := self.chat.user_notices.chat_context(jobs_only=True)):
            self.messages.append({'role': 'system', 'content': update})
        self.context.fit_decoration(self.offered)
        estimated = self.context.fit_step(self.offered)
        if (self.context.role == 'autonomy' and (self.offered or self.turn.closing_wake)
                and not self.chat.model_router.wake_tool_route_fits(
                    self.chat, self.context.cfg, self.messages, self.offered)):
            self.turn.autonomy_limit = 'cost'
            return None
        try:
            hold, self.turn.next_reservation = self.turn.next_reservation, None
            response, step_cfg, sent_bytes, latency, model_messages, switched, estimated = self.chat.model_router.dispatch_step(
                self.chat, role=self.context.role, messages=self.messages, tools=self.offered, request_id=self.turn.request_id,
                autonomy=self.turn.autonomy, tool_turn=self.tools_enabled, precomputed_tokens=estimated, reservation=hold,
                previous_usage=(self.context.measured_tokens, self.context.measured_bytes),
                prepare_step=self._prepare_model_step, record_attempt=self._record_attempt,
                voice_listener=partial(interaction.record_character_voice_listen, self.chat))
        except TooLong:
            self._log_step_context(self.offered, step, estimated, sent=False, usage_status='preflight',
                                   last_actual_input_tokens=self.context.measured_tokens, last_actual_input_bytes=self.context.measured_bytes,
                                   local_limit_trigger='local_preflight_after_tool_step' if step else 'local_preflight_before_first_model_call')
            if not self.tools_enabled or not step:
                raise
            self._stop_tools('context_limit', '本轮上下文达到长度上限，已停止后续步骤。')
            return None
        except ModelStopped:
            if not self._yielded('Autonomous activity yielded before the next model request.'):
                self.journal.interrupt('user_stop')
                self.final = self._end_turn_here()
            return None
        if switched:
            self.journal.route_changed()
        if response is not None:
            self._confirm_delivery(model_messages)
        if step_cfg.provider != self.context.cfg.provider:
            self.context.set_provider(step_cfg, self.chat.budget.input_token_ratio(step_cfg))
        else:
            self.context.cfg = step_cfg
        message, prompt, completion, cached, *tail = response
        finish = tail[0] if tail else None
        if self.tools_enabled:
            self._log_step_context(self.offered, step, estimated, usage_status=self.context.observe_usage(prompt, sent_bytes, self.offered),
                                   actual_input_tokens=prompt, actual_input_bytes=sent_bytes, completion_tokens=completion,
                                   cached_tokens=cached if isinstance(cached, int) else getattr(cached, 'tokens', None),
                                   finish_reason=finish or '', latency_seconds=latency)
        return message, prompt, completion, finish

    def _handle_response(self, step, message, prompt, completion, finish):
        ready = not self.chat.wait_for_composer or self.chat.wait_for_composer()
        if self._yielded('Autonomous activity yielded after the model request to let chat or a control action proceed.'):
            return False
        if not ready:
            self.journal.interrupt('user_stop')
            self.final = self._end_turn_here()
            return False
        if self._stopped_by_user():
            return False
        if not self.turn.autonomy and (not self.tools_enabled or self._steer_pending()):
            if (steered := self._claim_steer()) is not None:
                self._take_steer(steered)
                if step + 1 >= self.max_steps:
                    raise RequestFailed('已保留补充，没有发送旧回复。')
                if self.tools_enabled:
                    self._reserve_next_step(self._step_tools(step + 1))
                return True
            if self._stopped_by_user():
                return False
        if finish == 'length' and self.turn.regeneration_parent_message_id:
            if self.turn.regeneration_replaced_ids:
                raise RequestFailed('重新生成达到输出上限，旧回复已保留。')
            raise RequestFailed('重新生成达到输出上限，只发出了部分新回复。')
        if not self.tools_enabled:
            self.final = reply_text.model_reply_text(self.turn, message)
            if not isinstance(self.final, str) or (not self.turn.autonomy and not self.final.strip()):
                raise EmptyReplyError('接口没有返回文字回复。')
            return False
        if self.pending_steer is not None:
            rows, complete, ids = self.pending_steer
            processing.commit_steer(self.chat, rows, self.turn.request_id, complete, read_ids=ids)
            self.pending_steer = None
        field = reasoning_field_for(self.context.cfg.provider)
        reasoning = message_field(message, field)
        thought = reasoning.strip()[:MAX_THOUGHT_CHARS] if isinstance(reasoning, str) and reasoning.strip() else ''
        if thought and '<heart' not in reasoning.lower() and '</heart' not in reasoning.lower():
            self.journal.trace(thought, 'thought')
        if message.tool_calls:
            if finish == 'length':
                return self._stop_tools('output_limit', '模型输出达到长度上限，本步工具没有执行，已完成的操作保留。')
            if parts := getattr(message, 'response_parts', None):
                message.response_parts = reply_text.separate_heart_parts(self.turn, parts)
                message.content = ''.join(message.response_parts)
            else:
                message.content = reply_text.separate_heart(self.turn, message.content)
            return self.execute_tool_calls(step, message)
        return self._handle_text(step, message, prompt, completion, finish, field)

    def _handle_text(self, step, message, prompt, completion, finish, field):
        if finish == 'length':
            self.turn.tool_stop_reason = LENGTH_STOP_MESSAGE
            self.journal.interrupt('output_limit')
            self.journal.output(LENGTH_STOP_MESSAGE if self.turn.autonomy else ChatOutput(
                LENGTH_STOP_MESSAGE, request_id=self.turn.request_id, is_error=True))
        content = reply_text.model_reply_text(self.turn, message) or ''
        if not self.turn.autonomy and not content.strip() and not self.turn.allows_empty_reply:
            reasoning = message_field(message, field)
            self._diagnostic('empty_reply', attempt=1, request_id=self.turn.request_id, step=step, model=self.context.cfg.provider.get('model'),
                             finish_reason=finish, prompt_tokens=prompt, completion_tokens=completion,
                             reasoning_chars=len(reasoning) if isinstance(reasoning, str) else 0)
            raise RequestFailed('模型返回了空内容，这次没发出新回复。没有自动重试。')
        if raw_format := raw_tool_call_text_format(content):
            self.final = self.turn.tool_stop_reason = '接口返回了无法识别的工具调用文本；这段内容未执行，请重试。'
            self._diagnostic(
                'raw_tool_call_text', format=raw_format, request_id=self.turn.request_id, step=step,
                model=self.context.cfg.provider.get('model'), finish_reason=finish, content_chars=len(content),
            )
            if not self.turn.autonomy:
                if self.turn.sent_since_input:
                    self.final = ''
                elif self.offered is None:
                    return self._stop_tools('step_limit', LIMIT_MESSAGE)
                else:
                    raise RequestFailed(self.final)
        else:
            self.final = content
        if not raw_format and self._lan_wrote_meanwhile(step):
            if (steered := self._claim_steer() if self._try_reserve(step) else None) is not None:
                self.final = ''
                self._take_steer(steered)
                return True
            if self._stopped_by_user():
                return False
        if not self.turn.autonomy and finish != 'length' and step == self.max_steps - 1 and self.turn.tool_summaries:
            self.journal.interrupt('step_limit')
            self.journal.output(LIMIT_MESSAGE)
        return False

    def _stop_tools(self, reason, message):
        self.journal.interrupt(reason)
        self.turn.tool_stop_reason = reason if self.turn.dream else message
        if self.turn.autonomy:
            self.final = message
            self.journal.output(message)
        elif self.turn.sent_since_input:
            self.journal.output(ChatOutput(message, request_id=self.turn.request_id, is_error=True))
            self.final = ''
        else:
            raise RequestFailed(message)
        return False

    def _append_voice_replay(self, replay):
        try:
            recording = voice_recording(self.chat.store.root / self.context.cfg.id / 'media', replay)
        except UserError:
            return
        if recording is None:
            return
        self.context.pending_image_messages.append({
            'role': 'user', 'content': [
                {'type': 'text', 'text': 'Saved original recording requested via chat search.'},
                {**recording, 'historical': True, 'transcribed': bool(replay.get('transcript')),
                 'transcript': replay.get('transcript', '')},
            ],
            '_voice_replay_id': replay['id'], '_voice_replay_message_id': replay['message_id'],
            '_voice_replay_call_id': replay['tool_call_id'],
        })

    def _live_memory_provenance(self):
        if self.turn.dream:
            return {'kind': 'dream', 'run_id': self.turn.request_id}
        if self.turn.autonomy:
            from veil.brain.memory_tool_protocol import is_memory_tool_record
            run_id = (self.background.run_id if self.background and self.background.run_id else self.turn.request_id) or ''
            completed = [
                {'tool': item.get('tool') or '', 'state': item.get('state') or '',
                 'detail': safe_tool_activity_detail(' '.join(filter(None, (
                     item.get('tool_target') or item.get('path'),
                     item.get('result_id') if item.get('state') == '成功' else None))), limit=300)}
                for item in (self.turn.tool_summaries or ())
                if isinstance(item, dict) and item.get('tool') and not is_memory_tool_record(item)
            ]
            return {'kind': 'autonomy', 'activity_id': f'autonomy:{run_id}', 'run_id': run_id,
                    'completed_tools': completed}
        mids = [r['message_id'] for r in (self.context.rows or ()) if isinstance(r, dict) and r.get('message_id')]
        if not mids:
            mids = [m for m in (getattr(self.context, 'mids', None) or ()) if isinstance(m, str) and m]
        mids = list(dict.fromkeys(mids))
        if len(mids) == 1:
            return {'kind': 'chat', 'message_ids': mids}
        return {'kind': 'chat', 'run_id': self.turn.request_id} if mids else None

    def _run_batch_call(self, attempt, refusal, overflow, next_offered):
        if refusal and not overflow:
            attempt.refuse(refusal)
            return None

        if not refusal and attempt.offered_name == EXPAND_TOOL_NAME and next_offered is None:
            refusal = 'No tool step remains to use an expanded group this turn.'

        source_read = attempt.name in ('recall', 'read_memory', 'memory_timeline') and callable(getattr(self.chat.memory, 'isolated_reads', None))
        sheet = attempt.name == 'profile_sheet'
        revisions = {} if source_read or sheet else self.context.dream_surfaced if self.turn.dream else {}
        reads = (self.chat.memory.isolated_reads(revisions)
                 if (source_read or self.turn.dream) and self.chat.memory else nullcontext())
        from veil.brain.memory_tool_protocol import turn_provenance
        from veil.brain.storage.brain_authority import dream_writes
        writes = {} if self.turn.dream and attempt.name in ('hold', 'trace_mem') else None
        prov = self._live_memory_provenance() if attempt.name in ('hold', 'trace_mem', 'profile_sheet', 'jot_about_lan', 'ongoing') else None
        if sheet or attempt.name in ('jot_about_lan', 'ongoing'):
            prov = {**(prov or {}), 'profile_versions': revisions if sheet else self.profile_versions}
        if prov is not None:
            prov['chat_versions'] = self.chat_versions
        token = dream_writes.set(writes)
        prov_token = turn_provenance.set(prov)
        try:
            with reads:
                execution = attempt.execute(self.chat, self.offered, self.messages, refusal)
        finally:
            turn_provenance.reset(prov_token)
            dream_writes.reset(token)
        if self.turn.dream and contains_secret(execution.result):
            execution = _ToolExecution('Sensitive material omitted.', '被拒绝', attempt.name)
        message = result_state = None
        if not overflow:
            result_state = self.context.append_tool_result(
                attempt.call.id, execution, attempt.name, next_offered, private_browser=attempt.private_browser,
                args=attempt.args)
            message = self.messages[-1]
            if self.turn.dream and execution.state == '成功':
                if writes:
                    self.context.dream_edited_memories.update(writes)
                self._record_dream_change(attempt, execution)
            if execution.state == '成功' and (source_read or sheet) and revisions:
                self.read_receipts[attempt.call.id] = (execution.result, attempt.name, execution.result, revisions)
            elif (execution.state == '成功' and result_state not in ('已截断', '结果过长')
                  and (attempt.name == 'dig_back' or self.turn.dream and attempt.name == 'my_log')):
                self.read_receipts[attempt.call.id] = (message['content'], attempt.name, execution.result, {})
            if execution.state == '成功' and (replay := getattr(execution.result, 'voice_replay', None)):
                self._append_voice_replay(replay)
        receipt = attempt.finish(execution, result_state, message)
        # A queued final bubble ends the conversation segment before delivery.
        if self.turn.steered_message_ids and (execution.state == '成功' or
                                              (execution.state == '已暂缓' and execution.queued_ids)):
            if attempt.name in ('stay_silent', 'reply_later') or (attempt.name == 'bubble_up' and attempt.args.get('done') is True):
                processing.finish_steer(self.chat)
        return receipt

    def accept_read_receipts(self, outbound):
        """Credit only what survived the final request fit and reached the model."""
        if not self.read_receipts:
            return
        ctx = self.context
        for row in outbound:
            if row.get('role') != 'tool' or not (receipt := self.read_receipts.get(row.get('tool_call_id'))):
                continue
            expected, name, result, revisions = receipt
            shown = row.get('content')
            if name == 'profile_sheet':
                prefix = commonprefix((expected, shown or ''))
                self.profile_versions.update({k: v for k, v in revisions.items() if f'"{k}":{{' in prefix})
                continue
            if name == 'read_memory' and (proof := getattr(shown, 'proof', None)):
                revisions = {shown.page['memory_id']: proof} if shown.page['text'] else {}
            elif shown != expected:
                if not isinstance(shown, str) or not (bounds := getattr(result, 'read_bounds', None)):
                    continue
                end = len(commonprefix((result, shown)))
                revisions = {k: revisions[k] if end >= stop else '' for k, (start, stop) in bounds.items() if end > start}
            if revisions:
                memory = self.chat.memory
                with memory.isolated_reads(ctx.dream_surfaced) if self.turn.dream else nullcontext():
                    memory.mark_surfaced(revisions)
                    if self.turn.dream:
                        for k, proof in revisions.items():
                            rev = getattr(proof, 'revision', proof)
                            if rev and memory.surfaced_versions.get(k) == rev:
                                ctx.dream_completed_reads[k] = rev
            if shown == result and (mid := getattr(result, 'whisper_id', None)):
                interaction.record_whisper_opened(self.chat, mid)
            if name in ('dig_back', 'my_log') and result.startswith('{'):
                try:
                    page = json.loads(result)
                except ValueError:
                    continue
                if 'next_offset' in page:
                    key = (name, page['version'])
                    if page['offset'] > self.read_offsets.get(key, 0):
                        continue
                    if page['next_offset'] is not None:
                        self.read_offsets[key] = max(self.read_offsets.get(key, 0), page['next_offset'])
                        continue
                    self.read_offsets.pop(key, None)
                    if name == 'my_log':
                        ctx.dream_activity_reads[page['activity_id'].removeprefix('autonomy:')] = page['version']
            if name == 'dig_back' and shown == result:
                self.chat_versions.update(getattr(result, 'chat_source_versions', None) or {})
                if self.turn.dream:
                    ctx.dream_chat_reads.update(getattr(result, 'dream_chat_reads', None) or {})
        self.read_receipts.clear()

    def _record_dream_change(self, attempt, execution):
        name, args = attempt.name, attempt.args if isinstance(attempt.args, dict) else {}
        if name not in ('hold', 'trace_mem', 'jot_about_lan', 'ongoing', 'thought'):
            return
        if name in ('ongoing', 'thought') and args.get('action') in ('list', 'list_closed', 'detail'):
            return
        self.context.dream_changes.append({
            'tool': name,
            'summary': str(execution.summary or name)[:120],
            'result': redact_text(str(execution.result or ''))[:240],
        })

    def _stage_tool_batch(self, message, next_offered, *, reserve):
        assistant_record = assistant_tool_turn(message, self.context.cfg.provider)
        if self.turn.dream:
            # Only earlier complete tool exchanges may leave the window; keep system + source packet.
            base = self.context.dream_base
            self.context.history_start, self.context.history_count = base, len(self.messages) - base
        self.messages.append(assistant_record)
        placeholders = [{'role': 'tool', 'tool_call_id': c.id, 'content': OMITTED_SUCCESS} for c in message.tool_calls]
        # Leave room for every remaining receipt and the closing instruction while fitting real results.
        self.context.pending_receipts = placeholders.copy()
        if not self.turn.autonomy and next_offered is None:
            self.context.pending_receipts.append(TOOL_CLOSING)
        if self.context.fit_step(next_offered) > self.context.limit:
            return None
        if reserve:
            self._reserve_next_step(next_offered)
        return placeholders

    def execute_tool_calls(self, step, message):
        if self.offered is None:
            return self._stop_tools('step_limit', LIMIT_MESSAGE)
        if not valid_call_ids(message.tool_calls):
            return self._stop_tools('tool_failure', '本步工具调用 ID 重复或缺失，本步没有执行。')
        overflow = budget_refusal = placeholders = None
        offered = {schema['function']['name'] for schema in self.offered}
        attempts = [ToolAttempt(self.journal, step, call, offered) for call in message.tool_calls]
        final_bubbles = not self.turn.autonomy and all(
            a.offered_name == 'bubble_up' and isinstance(a.args, dict) and a.args.get('done') is not False for a in attempts)
        text_only = final_bubbles and all(
            not a.args.get('voice') and a.args.keys() <= {'text', 'done', 'reply_to', 'voice'} for a in attempts)
        first = attempts[0]
        route_change = (len(attempts) == 1 and first.offered_name == 'swap_brain' and isinstance(first.args, dict)
                        and first.args.get('action') in ('select', 'reset'))
        next_offered = self._step_tools(step + 1, pending=len(attempts))
        try:
            placeholders = self._stage_tool_batch(
                message, next_offered, reserve=not (self.turn.dream or text_only or route_change))
        except BudgetExceeded as exc:
            if self.turn.autonomy:
                self.turn.autonomy_budget_reason = str(exc)
            budget_refusal = BUDGET_REFUSAL
        else:
            if placeholders is None:
                overflow = '本轮工具结果仍超过输入长度上限；未执行的工具已停止。'
                next_offered = None
        batch = []
        batch_start = len(self.turn.tool_summaries)
        for idx, attempt in enumerate(attempts):
            self.context.pending_receipts.pop(0)
            if idx and not budget_refusal and self._lan_wrote_meanwhile(step):
                if overflow or self.turn.reply_later_called:
                    break
                if (steered := self._claim_steer()) is not None:
                    self.messages.extend({**slot, 'content': 'Not run: a new user message arrived.'}
                                         for slot in placeholders[idx:])
                    self.context.pending_receipts.clear()
                    self._take_steer(steered)
                    return True
            if self._stopped_by_user():
                return False
            if self.turn.ending == 'bubble' and attempt.offered_name != 'bubble_up':
                if placeholders:
                    self.messages.append({**placeholders[idx], 'content': 'Not run: final message sent.'})
                continue
            blocked = budget_refusal or (overflow if attempt.offered_name != 'bubble_up' else None)
            if self.turn.autonomy and not blocked:
                if self.autonomy_tool_steps >= self.autonomy_tool_limit:
                    if placeholders:
                        self.messages.extend({**slot, 'content': 'Not run: tool limit reached.'}
                                             for slot in placeholders[idx:])
                    break
                self.autonomy_tool_steps += 1
            attempt.prepare(self.chat)
            # A pause during an unassigned wake must stop pending writes, not private reflection.
            if self.background and attempt.replay_effect and attempt.name != 'thought':
                target = attempt.args.get('task_id') if attempt.name == 'quest_update' and isinstance(attempt.args, dict) else None
                self.background.write_goal = target if isinstance(target, str) else ''
            try:
                if self._yielded('Stopped before dispatching the next tool.'):
                    return False
                batch.append(self._run_batch_call(attempt, blocked, overflow, next_offered))
            finally:
                if self.background:
                    self.background.write_goal = None
            if self._yielded('Autonomous activity yielded after this step to let chat or a control action proceed.'):
                break
        self.context.pending_receipts.clear()
        if budget_refusal:
            return self._stop_tools('budget_limit', BUDGET_STOP)
        if overflow:
            return self._stop_tools('context_limit', overflow)
        if self._stopped_by_user():
            return False
        # Only uncapped loops need a brake. A fresh result, a write or a live job resets it.
        if self.max_steps == float('inf') and not self.turn.dream and not self.turn.turn_done:
            if None in batch:
                self.seen_results.clear()
                self.repeats = 0
            else:
                self.repeats = self.repeats + 1 if self.seen_results.issuperset(batch) else 0
                self.seen_results.update(batch)
            if self.repeats >= (2 if self.turn.autonomy else 6):
                return self._stop_tools('tool_failure', '工具结果反复没有变化，已暂停；已有进度保留。')
        return self._finish_tool_batch(step, final_bubbles, batch_start)

    def _finish_tool_batch(self, step, final_bubbles, batch_start):
        if self.turn.autonomy_interrupted:
            self.context.pending_image_messages.clear()
            return False
        if (not self.turn.autonomy and not self.turn.reply_later_called and step + 1 < self.max_steps
                and (steered := self._claim_steer()) is not None):
            self._take_steer(steered)
            return True
        # A successful batch of only bubbles implicitly ends a foreground reply.
        if final_bubbles and self.turn.sent_since_input:
            results = self.turn.tool_summaries[batch_start:]
            if results and all(r['state'] == '成功' for r in results):
                return False
        if self.turn.turn_done:
            if not self.turn.autonomy:
                return False
            if self.context.role == 'glance' and (sent := self.turn.bubbles_since_input):
                self.final = sent[-1]
                return False
        self.messages.extend(self.context.pending_image_messages)
        self.context.pending_image_messages.clear()
        return True
