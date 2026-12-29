"""Model requests and tool execution for one chat turn."""
import json
import sys
import time
from contextlib import nullcontext, suppress
from copy import copy
from functools import partial
from itertools import count

from veil import prompts
from veil.brain.content_safety import (
    contains_secret,
    redact_text,
    safe_tool_activity_detail,
)
from veil.chat import interactions as chat_interactions
from veil.chat import processing, reply_text
from veil.chat import tool_schemas as chat_tools
from veil.chat.attachment_utils import voice_recording
from veil.chat.request_context import (
    OMITTED_RESULT,
    TurnContext,
    accept_steer,
    assistant_retry_turn,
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
    RequestNotSent,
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

MAX_THOUGHT_CHARS = 8000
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
        chat.cfg, chat.host_turn, chat.expanded_groups = cfg, HostTurn(cfg.id), {}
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
        context.dream_read_receipts, context.dream_activity_reads, context.dream_chat_reads = {}, {}, {}
        context.dream_offsets = {}
        return cls(chat, context, retry_of_request_id=None, kind='dream')

    def __init__(self, chat, context, *, retry_of_request_id, kind):
        self.chat, self.context = chat, context
        self.turn = context.turn
        self.tools_enabled = chat.tool_mode
        self.background = chat.bg if self.turn.autonomy else None
        self.snapshots = TurnSnapshots(chat, context, self.turn.request_id, kind)
        self.journal = TurnJournal(chat, context.current_text, retry_of_request_id)
        context.bind_tool_loop(self.journal)
        self.messages = context.messages
        _bind_voice_delivery(self.messages, context.rows)
        self.autonomy_tool_limit, self.max_steps = (
            chat_tools._tool_step_limits(chat, self.turn.autonomy) if self.tools_enabled else (0, float('inf'))
        )
        self.offered = self.pending_steer = None
        self.final = self.continuation_prefix = ''
        self.output_recovered = self.short_receipt = False
        self.snapshot_step_no, self.autonomy_tool_steps = int(self.tools_enabled), self.journal.resumed_steps
        self.no_progress_batches = self.no_progress_nudges = 0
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
        if not self.tools_enabled:
            self.context.refit_plain_input()

    def _prepare_model_step(self, messages, model_messages, cfg):
        if callable(stage := getattr(self.context.memory, 'stage_recall_attempt', None)):
            stage(messages, self.turn.request_id)
        self.snapshot_step_no += 1
        steered_ids = self.pending_steer[2] if self.pending_steer else self.turn.steered_message_ids
        self.snapshots.tool_step(self.snapshot_step_no, model_messages, self.offered, cfg, message_ids=steered_ids or None)
        processing.mark_input_read(self.chat)
        return request_byte_size(model_messages, self.offered)

    def _confirm_delivery(self, model_messages):
        chat = self.chat
        if chat.turn is not self.turn:
            return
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
        if self.context.thought_offer:
            channel, content, ideas = self.context.thought_offer
            if any(m.get('role') == 'system' and m.get('content') == content for m in self.messages):
                with suppress(OSError, UserError):
                    chat.thoughts.confirm_shown(channel, ideas)
                self.context.thought_offer = None

    def _yielded(self, reason):
        if self.background and self.background.should_yield and self.background.should_yield():
            self.turn.autonomy_interrupted, self.final = True, reason
            return True
        return False

    def _report_continuation_failure(self, reason):
        self.journal.interrupt('output_limit')
        self.turn.record_stop_reason(self.turn.request_id, reason)
        self.journal.output(ChatOutput(reason, request_id=self.turn.request_id, is_error=True))
        return reply_text.separate_heart(self.turn, self.continuation_prefix)

    def _next_step_tools(self, step):
        return chat_tools.tool_schemas(self.chat) if self.tools_enabled and step + 1 < self.max_steps - 1 else None

    def _reserve_next_step(self, tools):
        self.turn.next_reservation = self.chat.model_router.reserve_for_turn(
            self.chat, self.context.role, self.messages, tools, tool_turn=self.tools_enabled,
        )

    def _try_reserve(self, step, *, text_only=False):
        try:
            self._reserve_next_step(None if text_only else self._next_step_tools(step))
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
            if self.tools_enabled and self.turn.autonomy and self.autonomy_tool_steps >= self.autonomy_tool_limit:
                self.turn.autonomy_limit = 'steps'
            if self._yielded('Autonomous activity stopped before this tool step.'):
                break
            offer_tools = (
                self.tools_enabled and step < self.max_steps - 1 and not self.turn.autonomy_limit
                and not self.continuation_prefix
                and not self.short_receipt
            )
            if offer_tools and self.turn.autonomy and (steered := self._claim_steer(wait=False)) is not None:
                self._take_steer(steered)
            self.offered = chat_tools.tool_schemas(self.chat) if offer_tools else None
            yield step

    def run(self):
        try:
            if self.tools_enabled:
                self.snapshots.step(1, self.context.messages, self.context.tool_schema, sent=False)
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
            if self.tools_enabled:
                self.snapshots.save_relationship()
            processing.finish_steer(self.chat, failed=sys.exc_info()[0] is not None or self.turn.autonomy_interrupted)

    def _request_step(self, step):
        if step:
            self.context.sync_response_directive(self.chat)
        if step and not self.turn.autonomy and (update := self.chat.user_notices.chat_context(jobs_only=True)):
            self.messages.append({'role': 'system', 'content': update})
        self.context.fit_decoration(self.offered)
        chat_tools._refresh_request_capabilities(self.chat, self.messages, self.offered, include_names=False)
        estimated = self.context.fit_old_tool_results(self.offered) if self.tools_enabled else self.context.request_size(self.offered)
        if self.offered and self.context.role == 'autonomy' and not self.chat.model_router.wake_tool_route_fits(
            self.chat, self.context.cfg, self.messages, self.offered,
        ):
            self.turn.autonomy_limit, self.offered = 'cost', None
            chat_tools._refresh_request_capabilities(self.chat, self.messages, None, include_names=False)
            estimated = self.context.request_size(None)
        try:
            hold, self.turn.next_reservation = self.turn.next_reservation, None
            response, step_cfg, sent_bytes, latency, model_messages, switched = self.chat.model_router.dispatch_step(
                self.chat, role=self.context.role, messages=self.messages, tools=self.offered, request_id=self.turn.request_id,
                autonomy=self.turn.autonomy, tool_turn=self.tools_enabled, precomputed_tokens=estimated, reservation=hold,
                previous_usage=(self.context.measured_tokens, self.context.measured_bytes),
                short_receipt=self.short_receipt, prepare_step=self._prepare_model_step,
                voice_listener=partial(chat_interactions.record_character_voice_listen, self.chat))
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
                if self.continuation_prefix and not self.chat.user_stop.is_set():
                    self.final = self._report_continuation_failure('回复续接已中断，已保留此前生成的内容。')
                else:
                    self.final = self._end_turn_here()
            return None
        except (KeyboardInterrupt, EOFError, RequestNotSent, BudgetExceeded, RequestFailed) as exc:
            if not self.continuation_prefix:
                raise
            self.final = self._report_continuation_failure('回复续接已中断，已保留此前生成的内容。' if isinstance(exc, (KeyboardInterrupt, EOFError))
                                                           else '回复续接未发送，已保留此前生成的内容。' if isinstance(exc, RequestNotSent) else str(exc))
            return None
        if switched:
            self.journal.route_changed()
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
                    self._reserve_next_step(self._next_step_tools(step))
                return True
            if self._stopped_by_user():
                return False
        if finish == 'length' and self.turn.regeneration_parent_message_id:
            if self.turn.regeneration_replaced_ids:
                raise RequestFailed('重新生成达到输出上限，旧回复已保留。')
            raise RequestFailed('重新生成达到输出上限，只发出了部分新回复。')
        if not self.tools_enabled:
            self.final = reply_text.separate_heart(self.turn, message)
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
                failed = '模型输出达到长度上限，本步工具没有执行，已完成的操作保留。'
                if self.turn.autonomy and not self.output_recovered and step + 1 < self.max_steps:
                    try:
                        self._reserve_next_step(self._next_step_tools(step))
                    except BudgetExceeded as exc:
                        self.turn.autonomy_budget_reason = str(exc)
                    else:
                        self.output_recovered, self.turn.tool_stop_reason = True, ''
                        self.messages.append({'role': 'system', 'content': prompts.text('chat.loop.output_recovery')})
                        self._diagnostic(
                            'tool_output_recovery', attempt=1, prompt_tokens=prompt,
                            completion_tokens=completion, tool_count=len(message.tool_calls),
                        )
                        self.journal.output('This step was too long, so no tool ran; the request is being shortened for one retry.')
                        return True
                return self._stop_tools('output_limit', failed)
            message.content = reply_text.separate_heart(self.turn, message.content)
            return self.execute_tool_calls(step, message)
        return self._handle_text(step, message, prompt, completion, finish, field)

    def _handle_text(self, step, message, prompt, completion, finish, field):
        content = message.content or ''
        if finish == 'length':
            self.turn.tool_stop_reason = LENGTH_STOP_MESSAGE
            if content.strip() or self.continuation_prefix or self.turn.autonomy:
                short_wake = self.turn.autonomy and self.context.role != 'glance' and bool(message_field(message, field))
                if (
                    self.turn.autonomy and (content.strip() or short_wake) and not self.output_recovered
                    and step + 1 < self.max_steps and self._try_reserve(step, text_only=True)
                ):
                    self.output_recovered, self.turn.tool_stop_reason = True, ''
                    if content.strip():
                        self.continuation_prefix = content
                        self.messages.append(assistant_retry_turn(message, content, field))
                        inst = (
                            'Your reply reached the output limit. Continue from the exact end of your previous '
                            'message without repeating its words. Finish the sentence and complete the reply; '
                            'do not call tools in this continuation.'
                        )
                    else:
                        self.short_receipt = True
                        inst = 'Finish briefly from the confirmed tool results. Do not use tools or claim unfinished work.'
                    self.messages.append({'role': 'system', 'content': inst})
                    self._diagnostic('reply_output_continuation', attempt=1, prompt_tokens=prompt, completion_tokens=completion)
                    return True
                self.journal.interrupt('output_limit')
                self.journal.output(LENGTH_STOP_MESSAGE if self.turn.autonomy else ChatOutput(LENGTH_STOP_MESSAGE, request_id=self.turn.request_id, is_error=True))
        if self.continuation_prefix:
            content = reply_text.join_reply_continuation(self.continuation_prefix, content)
            self.continuation_prefix = ''
            if finish != 'length':
                self.turn.tool_stop_reason = ''
        content = reply_text.separate_heart(self.turn, content)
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
        if finish != 'length' and step == self.max_steps - 1 and self.turn.tool_summaries:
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
            return {'kind': 'dream', 'run_id': self.turn.request_id,
                    'chat_versions': self.turn.dream_pending.get('dig_back_versions', {})}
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

    def _run_batch_call(self, attempt, refusal, overflow, next_offered, unsent_reply):
        attempt.prepare(self.chat)
        if refusal and not overflow:
            attempt.refuse(refusal)
            return False, unsent_reply

        source_read = self.turn.dream and attempt.name in ('recall', 'read_memory', 'memory_timeline')
        revisions = {} if source_read else self.context.dream_surfaced if self.turn.dream else {}
        reads = (self.chat.memory.isolated_reads(revisions)
                 if self.turn.dream and self.chat.memory else nullcontext({}))
        from veil.brain.memory_tool_protocol import turn_provenance
        from veil.brain.storage.brain_authority import dream_writes
        writes = {} if self.turn.dream and attempt.name in ('hold', 'trace_mem') else None
        prov = self._live_memory_provenance() if attempt.name in ('hold', 'trace_mem') else None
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
            note = ''
            if unsent_reply and attempt.name == 'hold' and execution.state == '成功':
                note = identity_text(
                    "\n\nThe reply text you wrote alongside the tool call was not sent to {user_name}. "
                    "In your final reply, answer {user_name}'s original question in full.", self.context.cfg,
                )
                unsent_reply = False
            result_state = self.context.append_tool_result(
                attempt.call.id, execution, attempt.name, next_offered, reply_note=note, private_browser=attempt.private_browser)
            message = self.messages[-1]
            if self.turn.dream and execution.state == '成功':
                if writes:
                    self.context.dream_edited_memories.update(writes)
                self._record_dream_change(attempt, execution)
                if (source_read and revisions or attempt.name in ('my_log', 'dig_back')) and result_state not in ('已截断', '结果过长'):
                    self.context.dream_read_receipts[attempt.call.id] = (
                        message['content'], attempt.name, execution.result, revisions if source_read else {})
            if execution.state == '成功' and (replay := getattr(execution.result, 'voice_replay', None)):
                self._append_voice_replay(replay)
        advances = attempt.finish(execution, result_state, message, bounded=self.max_steps != float('inf'))
        # A queued final bubble ends the conversation segment before delivery.
        if self.turn.steered_message_ids and (execution.state == '成功' or
                                              (execution.state == '已暂缓' and execution.queued_ids)):
            if attempt.name in ('stay_silent', 'reply_later') or (attempt.name == 'bubble_up' and attempt.args.get('done') is True):
                processing.finish_steer(self.chat)
        return advances, unsent_reply

    def accept_dream_reads(self, outbound):
        """Only consecutive pages of one version actually sent to the model count as a full read."""
        ctx = self.context
        for row in outbound:
            if row.get('role') != 'tool':
                continue
            receipt = ctx.dream_read_receipts.get(row.get('tool_call_id'))
            if not receipt or receipt[0] != row.get('content'):
                continue
            _, name, result, revisions = receipt
            ctx.dream_surfaced.update(revisions)
            if name in ('read_memory', 'my_log', 'dig_back') and result.startswith('{'):
                try:
                    page = json.loads(result)
                except ValueError:
                    continue
                if 'next_offset' in page:
                    key = (name, page['version'])
                    if page['offset'] > ctx.dream_offsets.get(key, 0):
                        continue
                    if page['next_offset'] is not None:
                        ctx.dream_offsets[key] = max(ctx.dream_offsets.get(key, 0), page['next_offset'])
                        continue
                    ctx.dream_offsets.pop(key, None)
                    if name == 'my_log':
                        ctx.dream_activity_reads[page['activity_id'].removeprefix('autonomy:')] = page['version']
            if name == 'dig_back':
                ctx.dream_chat_reads.update(getattr(result, 'dream_chat_reads', None) or {})
            elif revisions:
                complete = getattr(result, 'completed_ids', None)
                if complete is not None:
                    ctx.dream_completed_reads.update((k, v) for k, v in revisions.items() if k in complete)
                elif getattr(result, 'complete_read', True):
                    ctx.dream_completed_reads.update(revisions)
        ctx.dream_read_receipts.clear()

    def _record_dream_change(self, attempt, execution):
        name, args = attempt.name, attempt.args if isinstance(attempt.args, dict) else {}
        if name not in ('hold', 'trace_mem', 'jot_about_lan', 'ongoing', 'thought'):
            return
        if name in ('ongoing', 'thought') and args.get('action') == 'list':
            return
        self.context.dream_changes.append({
            'tool': name,
            'summary': str(execution.summary or name)[:120],
            'result': redact_text(str(execution.result or ''))[:240],
        })

    def _stage_tool_batch(self, step, message, next_offered):
        assistant_record = assistant_tool_turn(message, self.context.cfg.provider)
        if not self.turn.autonomy and step + 1 == self.max_steps - 1:
            self.messages.append({
                'role': 'system',
                'content': 'Tool steps are finished. Reply with confirmed results and say what is unfinished. No more tools.',
            })
        if self.turn.dream:
            # Only earlier complete tool exchanges may leave the window; keep system + source packet.
            base = self.context.dream_base
            self.context.history_start, self.context.history_count = base, len(self.messages) - base
        self.messages.append(assistant_record)
        placeholders = [{'role': 'tool', 'tool_call_id': c.id, 'content': OMITTED_RESULT} for c in message.tool_calls]
        self.messages.extend(placeholders)
        can_report = self.context.fit_old_tool_results(next_offered) <= self.context.limit
        del self.messages[-len(placeholders):]
        return placeholders if can_report else None

    def execute_tool_calls(self, step, message):
        if self.offered is None:
            return self._stop_tools('step_limit', LIMIT_MESSAGE)
        if not valid_call_ids(message.tool_calls):
            return self._stop_tools('tool_failure', '本步工具调用 ID 重复或缺失，本步没有执行。')
        overflow = budget_refusal = None
        offered = {schema['function']['name'] for schema in self.offered}
        attempts = [ToolAttempt(self.journal, step, call, offered) for call in message.tool_calls]
        final_bubbles = not self.turn.autonomy and all(
            a.offered_name == 'bubble_up' and isinstance(a.args, dict) and a.args.get('done') is not False for a in attempts)
        text_only = final_bubbles and all(
            not a.args.get('voice') and a.args.keys() <= {'text', 'done', 'reply_to', 'voice'} for a in attempts)
        first = attempts[0]
        route_change = (len(attempts) == 1 and first.offered_name == 'swap_brain' and isinstance(first.args, dict)
                        and first.args.get('action') in ('select', 'reset'))
        next_offered = self._next_step_tools(step)
        try:
            if not self.turn.dream and not text_only and not route_change:
                self._reserve_next_step(next_offered)
        except BudgetExceeded as exc:
            if self.turn.autonomy:
                self.turn.autonomy_budget_reason = str(exc)
            budget_refusal = BUDGET_REFUSAL
        else:
            placeholders = self._stage_tool_batch(step, message, next_offered)
            if placeholders is None:
                overflow = '本轮工具结果仍超过输入长度上限；未执行的工具已停止。'
                next_offered = None
        batch_new_info = False
        batch_start = len(self.turn.tool_summaries)
        unsent_reply = (
            not (self.turn.autonomy or self.context.role == 'glance' or self.turn.sent_since_input)
            and bool((message.content or '').strip()) and not any(a.offered_name == 'bubble_up' for a in attempts)
        )
        for idx, attempt in enumerate(attempts):
            if idx and not budget_refusal and self._lan_wrote_meanwhile(step):
                if overflow or self.turn.reply_later_called:
                    break
                if (steered := self._claim_steer()) is not None:
                    self.messages.extend({**slot, 'content': 'Not run: a new user message arrived.'}
                                         for slot in placeholders[idx:])
                    self._take_steer(steered)
                    return True
            if self._stopped_by_user() or self._yielded('Stopped before dispatching the next tool.'):
                return False
            blocked = budget_refusal or (overflow if attempt.offered_name != 'bubble_up' else None)
            if self.turn.autonomy and not blocked:
                if self.autonomy_tool_steps >= self.autonomy_tool_limit:
                    self.turn.autonomy_limit = 'steps'
                    self.final = f'Autonomous activity reached the {self.autonomy_tool_limit}-tool-step limit for this run.'
                    break
                self.autonomy_tool_steps += 1
            adv, unsent_reply = self._run_batch_call(attempt, blocked, overflow, next_offered, unsent_reply)
            batch_new_info |= adv
            if self._yielded('Autonomous activity yielded after this step to let chat or a control action proceed.'):
                break
        if budget_refusal:
            return self._stop_tools('budget_limit', BUDGET_STOP)
        if overflow:
            return self._stop_tools('context_limit', overflow)
        if self._stopped_by_user():
            return False
        return self._finish_tool_batch(step, final_bubbles, batch_start, batch_new_info)

    def _batch_stalled(self, step, advanced):
        self.no_progress_batches = 0 if advanced else self.no_progress_batches + 1
        if self.no_progress_batches < 2 or self.turn.turn_done or self.turn.autonomy_interrupted or self.chat.user_stop.is_set():
            return False
        if not self.turn.autonomy and self.no_progress_nudges < 2 and step + 1 < self.max_steps:
            self.messages.append({'role': 'system', 'content': prompts.text('chat.loop.no_progress')})
            self.no_progress_batches = 0
            self.no_progress_nudges += 1
            return False
        return self.max_steps == float('inf') and (self.turn.autonomy or self.no_progress_nudges >= 2)

    def _finish_tool_batch(self, step, final_bubbles, batch_start, batch_new_info):
        if not self.turn.dream and self._batch_stalled(step, batch_new_info):
            return self._stop_tools('tool_failure', '工具结果反复没有变化，已暂停；已有进度保留。')
        if self.turn.autonomy_interrupted or self.turn.autonomy_limit == 'steps':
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
