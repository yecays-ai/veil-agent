"""Execute the model and tool steps of a single chat turn."""

import json
import time
from contextlib import suppress
from dataclasses import replace
from itertools import count

from veil import prompts
from veil.core.facts import (
    UNCONFIRMED_STATES, autonomy_tool_refs, decode_tool_arguments, request_byte_size, stable_hash, tool_arguments_hash,
)
from veil.chat.attachment_utils import register_tool_captures
from veil.chat.bubble_split import _filter_delivered_restatement, join_reply_continuation
from veil.chat.chat_search import (
    autonomous_receipt_metadata, mcp_tool_fact_metadata, record_tool_activity, tool_activity_metadata,
    visible_tool_timeline,
)
from veil.chat.mcp_turn import PRIVATE_PRINT_TOOLS
from veil.chat.request_context import (
    OMITTED_RESULT, ToolRequestContext, assistant_retry_turn, copy_reasoning, empty_memory_notice,
    message_field, raw_tool_call_text_format, reasoning_field_for,
)
from veil.chat.stickers import sticker_write_requested
from veil.chat.chat_search import LOOP_DEDUP_TOOLS
from veil.tools.tool_access import is_live_job_poll
from veil.core.agent_types import (
    BudgetExceeded, ChatOutput, EmptyReplyError, ModelStopped, RequestFailed, RequestNotSent, TooLong,
    UserError, _ToolExecution, identity_text, now,
)
from veil.persona.background import append_context_log
from veil.system.request_snapshots import TurnSnapshots
from veil.tools.tool_access import WINDOWS_WRITES, current_execution_task, execution_task, replay_has_side_effect
from veil.tools.tool_aliases import alias_system_messages

LIMIT_MESSAGE = 'The tool-step limit for this request has been reached.'
LENGTH_STOP_MESSAGE = '模型回复达到输出上限，结果不完整。'
BUDGET_REFUSAL = 'Continuing would exceed the spending limit.'
BUDGET_STOP = 'The spending limit for this request has been reached; no further tools ran.'
INDIVIDUAL_RECEIPT = frozenset({'stickers', 'life_record', 'thought', 'set_next_wake', 'set_wake_rhythm'})


class ToolTurn:
    """Own the live tool request context and continuation state for one turn."""

    def __init__(self, initial, request_id, processing_batch, checkpoint_goal, retry_of_request_id, kind):
        self.initial, self.processing_batch = initial, processing_batch
        self.chat = chat = initial.chat
        self.request_id, self.retry_of_request_id = request_id, retry_of_request_id
        self.autonomy, self.tools_enabled = chat.autonomy_mode, chat.tool_mode
        self.checkpoint_goal = checkpoint_goal
        self.checkpoint_resuming = (not self.autonomy and bool(retry_of_request_id)
                                    and chat.investigation.resumes(retry_of_request_id))
        self.snapshots = TurnSnapshots(chat, initial, request_id, kind)
        self.summaries = chat.last_tool_summaries
        self.replay_rows = []
        task = chat.long_tasks.read() if self.autonomy else None
        self.replay_task_id = task['task_id'] if task and task.get('status') == 'active' else None
        self.execution_task_id = current_execution_task() or self.replay_task_id or retry_of_request_id or request_id
        self.replay_guard = chat.investigation.tool_replay_guard(
            autonomy=self.autonomy, checkpoint_resuming=self.checkpoint_resuming,
            history_events=chat.history_events,
            regeneration_parent_message_id=None if self.autonomy else chat.regeneration_parent_message_id,
            retry_of_request_id=self.retry_of_request_id, task_id=self.replay_task_id,
            current_rows=self.replay_rows, model_switched=lambda: self.model_switched)
        chat._trace_request_id, chat._trace_started = self.request_id, time.monotonic()
        self.context = ToolRequestContext(
            initial.messages, len(initial.head), len(initial.history), initial.cfg.provider,
            initial.observed_ratio, degrade_photo=chat._degrade_oldest_history_photo, cfg=chat.cfg,
            log_tool=self.log_tool, trim_note=chat.trim_note if chat.trim_noted else '')
        self.loop_messages = self.context.loop_messages
        self.run_cap, self.autonomy_tool_limit, self.max_steps = (
            chat._tool_step_limits(self.autonomy) if self.tools_enabled else (None, 0, float('inf')))
        self.active_cfg = initial.cfg
        self.final = self.continuation_prefix = ''
        self.shown_thoughts = self.pending_autonomy_steer = None
        self.checkpoint_interrupted = self.output_recovered = self.force_text_only_reply = False
        self.model_switched = False
        self.snapshot_step_no = int(self.tools_enabled)
        self.autonomy_tool_steps = self.empty_retries = self.steer_sent_boundary = 0
        self.no_progress_batches = self.no_progress_nudges = self.empty_memory_notices_omitted = 0
        self.mixed_sent_messages, self.loop_progress_seen = [], set()
        self.next_reservation = request_id
        if self.tools_enabled:
            chat._tick_expanded_groups(self.autonomy)

    def log_tool(self, name, path, state, call_id=None, detail=None, **metadata):
        chat = self.chat
        observe_runtime = metadata.pop('_observe_runtime', True)
        path = path if isinstance(path, str) else name
        metadata['execution_task_id'] = self.execution_task_id
        canonical = chat._resolve_tool_name(name, self.offered) or name
        if not self.autonomy and call_id and metadata.get('side_effect') is True and state in (
                '出错', '部分完成', *UNCONFIRMED_STATES):
            metadata['foreground_unknown'] = True
        row = record_tool_activity(
            chat.store, chat.cfg.id, self.request_id, name, path, state, canonical_name=canonical,
            retry_of_request_id=self.retry_of_request_id if not self.autonomy else None,
            regeneration_parent=chat.regeneration_parent_message_id if not self.autonomy else None,
            autonomy_run_id=chat.autonomy_run_id if self.autonomy else None, autonomous=self.autonomy,
            call_id=call_id, detail=detail, stamp=now(), metadata=metadata,
            result_limit=(chat.cfg.tools or {}).get('max_result_bytes', 8192))
        if row.get('side_effect'):
            self.replay_rows.append(row)
        if row['canonical_name'] == 'mcp__printer__print_note' and (publish := getattr(chat, 'publish_timeline', None)):
            for receipt in visible_tool_timeline([row], ''):
                publish(receipt)
        if observe_runtime and chat.runtime_monitor and state != '进行中':
            receipt = (f'{"receipt" if self.autonomy else "foreground"}:{self.request_id}:{call_id}'
                       if call_id and not self.replay_task_id and (self.autonomy or metadata.get('foreground_unknown')) else None)
            chat.runtime_monitor.observe_tool(canonical, state, receipt=receipt, **metadata)

    def _fit_context(self, offered):
        size = self.context.fit_old_tool_results(offered)
        if size is None:
            self.context.fit_history(offered)
            size = self.context.request_size(offered)
        if self.context.trim_note and not self.chat.trim_noted:
            self.chat.trim_noted, self.chat.trim_note = True, self.context.trim_note
        return size

    def _call_preview(self, call, canonical_name):
        chat = self.chat
        checkpoint_name = canonical_name or call.function.name
        mcp_name = next((name for name in (checkpoint_name, call.function.name) if name.startswith('mcp__')), None)
        args = {}
        try:
            args = decode_tool_arguments(call.function.arguments) or {}
            summary = chat.tools.preview_summary(canonical_name, args) if (
                chat.tools and canonical_name not in (None, 'send_message')) else call.function.name
        except (ValueError, TypeError, AttributeError):
            summary = call.function.name
        mcp_side_effect = chat.mcp_services.needs_checkpoint(mcp_name, args) if mcp_name else None
        return args, summary if isinstance(summary, str) else call.function.name, checkpoint_name, mcp_side_effect

    def log_context_estimate(self, offered, step, estimated_tokens, *, actual_tokens=None, actual_bytes=None,
                             last_actual_tokens=None, last_actual_bytes=None, local_limit_trigger=None,
                             sent=True, usage_status='reported', completion_tokens=None, cached_tokens=None,
                             finish_reason='', latency_seconds=None):
        row = {
            'kind': 'tool_step_context', 'request_id': self.request_id, 'step': step, 'time': now(),
            'sent': bool(sent), 'usage_status': usage_status, 'finish_reason': finish_reason or '',
            'completion_tokens': completion_tokens, 'cached_tokens': cached_tokens, 'latency_seconds': latency_seconds,
            'empty_memory_notices_omitted': self.empty_memory_notices_omitted,
            'model': self.active_cfg.provider['model'],
            'model_input_limit': self.active_cfg.provider['max_input_tokens'],
            'estimated_input_tokens': estimated_tokens,
            'actual_input_tokens': actual_tokens, 'actual_input_bytes': actual_bytes,
            'last_actual_input_tokens': last_actual_tokens, 'last_actual_input_bytes': last_actual_bytes,
            'tool_schema_bytes': len(json.dumps(offered or [], ensure_ascii=False).encode('utf-8')),
            'local_limit_trigger': local_limit_trigger,
        }
        with suppress(OSError, UserError):
            append_context_log(self.chat.store, self.chat.cfg.id, row)

    def _diagnostic(self, code, **fields):
        self.chat.store.append(f'{self.chat.cfg.id}/memory/_agent/diagnostics.jsonl',
                               {'time': now(), 'code': code, **fields})

    def _record_checkpoint(self, name, args, state, summary, result, side_effect, checkpoint_name, call_id):
        self.chat.investigation.record(
            self.checkpoint_goal, self.request_id, name, args, state, summary, result,
            self.checkpoint_resuming, side_effect, checkpoint_name, call_id=call_id)

    def end_turn_here(self):
        chat = self.chat
        # Peter said done, or Lan pressed stop. The messages he already sent are the reply.
        if self.mixed_sent_messages:
            chat.reply_displayed = True
            return self.mixed_sent_messages[-1]
        raise RequestFailed(identity_text('已停止：{character_name} 这一轮还没有发出消息。', chat.cfg))

    def lan_wrote_meanwhile(self, step):
        chat = self.chat
        # Lan sent more while this step was generating: Peter reads it in this same
        # turn instead of ending on older messages and answering her separately.
        pending = chat.steer_pending
        return bool(not self.autonomy and not chat.user_stop.is_set() and callable(pending)
                    and callable(chat.claim_steer) and step + 1 < self.max_steps and pending())

    def take_steer(self, steered):
        chat = self.chat
        if getattr(steered, 'action', None) == 'request_reply':
            chat.force_reply = True
            instruction = '\n\n'.join(x for x in (
                identity_text('{user_name} pressed Request Reply: she wants an actual reply now. reply_later is unavailable.', chat.cfg),
                chat.pending_reply_later_context(cancel=True)) if x)
            self.loop_messages.append({'role': 'system', 'content': instruction})
        else:
            if self.autonomy:
                if not chat.reply_later_batch:
                    self.loop_messages.append({'role': 'system', 'content': identity_text(
                        prompts.text('autonomy.incoming_chat'), chat.cfg)})
                chat.reply_later_batch, chat.reply_later_called = steered.message_id, False
                self.pending_autonomy_steer = steered
            incoming = chat.accept_steer(steered, self.request_id, commit=not self.autonomy)
            if self.loop_messages[-1].get('role') == 'user':
                prior, extra = self.loop_messages[-1]['content'], incoming['content']
                incoming['content'] = (prior + '\n' + extra if self.tools_enabled
                                       and isinstance(prior, str) and isinstance(extra, str) else [
                        *(prior if isinstance(prior, list) else [{'type': 'text', 'text': prior}]),
                        *(extra if isinstance(extra, list) else [{'type': 'text', 'text': extra}])])
                self.loop_messages[-1] = incoming
            else:
                self.loop_messages.append(incoming)
            if not self.autonomy:
                self.initial.refresh_input(self.loop_messages, steered, self.processing_batch)
                if not self.tools_enabled:
                    self.initial.refit_plain_input(self.loop_messages)
        # Text written after her new message answers her; it is not a restatement of earlier bubbles.
        chat.reply_displayed = False
        self.steer_sent_boundary = len(self.mixed_sent_messages)

    def prepare_model_step(self, messages, model_messages, cfg):
        stage = getattr(self.chat.memory, 'stage_recall_attempt', None)
        if callable(stage):
            stage(messages, self.request_id)
        if self.initial.thought_offer:
            channel, content, ideas = self.initial.thought_offer
            # Aliasing rewrites tool names without dropping the private block.
            sent = any(msg.get('role') == 'system' and msg.get('content') == content for msg in messages)
            self.shown_thoughts = (channel, ideas) if sent else None
        self.snapshot_step_no += 1
        self.snapshots.tool_step(self.snapshot_step_no, model_messages, self.offered, cfg)
        return request_byte_size(model_messages, self.offered)

    def _yielded(self, reason):
        chat = self.chat
        if self.autonomy and chat.autonomy_should_yield and chat.autonomy_should_yield():
            chat.autonomy_interrupted = True
            self.final = reason
            return True
        return False

    def interrupt(self, reason):
        if not self.autonomy and not self.checkpoint_interrupted:
            self.chat.investigation.interrupt(reason, self.request_id, self.checkpoint_resuming)
            self.checkpoint_interrupted = True

    def report_continuation_failure(self, reason):
        chat = self.chat
        self.interrupt('output_limit')
        chat.tool_stop_reason = reason
        chat.output(ChatOutput(reason, request_id=self.request_id, is_error=True))
        return self.continuation_prefix

    def reserve_next_step(self, step, *, text_only=False):
        chat = self.chat
        base_cfg = self.active_cfg
        override = getattr(chat.model_router.turn, 'override', None)
        if isinstance(override, dict) and isinstance(override.get('provider'), dict):
            base_cfg = replace(base_cfg, provider=dict(override['provider']),
                               provider_name=override.get('channel') or base_cfg.provider_name)
        tools = None if not self.tools_enabled or text_only or step + 1 >= self.max_steps - 1 else chat.tool_schemas()
        cfg = (replace(base_cfg, max_output_tokens=base_cfg.tools.get('max_output_tokens', base_cfg.max_output_tokens))
               if tools is not None else base_cfg)
        plan = chat.model_router.planning_output(cfg, self.initial.role, tool_turn=self.tools_enabled)
        return chat.budget.reserve(plan, messages=self.loop_messages, tools=tools)[0]

    def try_reserve(self, step, *, text_only=False):
        try:
            self.next_reservation = self.reserve_next_step(step, text_only=text_only)
            return True
        except BudgetExceeded:
            return False

    def run(self):
        """Send model steps and execute complete tool batches until the turn ends."""
        chat = self.chat
        try:
            if self.tools_enabled:
                self.snapshots.step(1, self.initial.messages, self.initial.tool_schema, sent=False)
            with execution_task(self.execution_task_id):
                for step in count():
                    if step > self.max_steps or (step == self.max_steps and not self.force_text_only_reply):
                        break
                    if step == 0 and not self.autonomy:
                        while callable(chat.claim_steer) and (prepared := chat.claim_steer()) is not None:
                            self.take_steer(prepared)
                    if step > 0:
                        before = len(self.loop_messages)
                        self.loop_messages[:] = [message for message in self.loop_messages if not empty_memory_notice(message)]
                        self.empty_memory_notices_omitted += before - len(self.loop_messages)
                    if not self.autonomy and chat.user_stop.is_set():
                        self.interrupt('user_stop')
                        self.final = self.end_turn_here()
                        break
                    tool_limit_hit = (self.tools_enabled and self.autonomy
                                      and self.autonomy_tool_steps >= self.autonomy_tool_limit)
                    chat.autonomy_step_limited |= tool_limit_hit
                    if self._yielded('Autonomous activity stopped before this tool step.'):
                        break
                    self.text_only_recovery = self.force_text_only_reply
                    self.force_text_only_reply = False
                    offer_tools = (self.tools_enabled and step < self.max_steps - 1 and not tool_limit_hit
                                   and not chat.autonomy_cost_limited and not self.continuation_prefix
                                   and not self.text_only_recovery)
                    if offer_tools and self.autonomy and callable(chat.claim_steer) and (
                            steered := chat.claim_steer(wait=False)) is not None:
                        self.take_steer(steered)
                    self.offered = chat.tool_schemas() if offer_tools else None
                    response = self._request_step(step)
                    if response is None or not self._handle_response(step, *response):
                        break
                if not self.final and not chat.reply_displayed and not self.autonomy and self.tools_enabled:
                    self.interrupt('step_limit')
                    self.final = LIMIT_MESSAGE
                    chat.output(self.final)
                if not self.autonomy and not self.checkpoint_interrupted:
                    chat.investigation.complete(self.request_id, self.checkpoint_resuming)
                return self.final
        finally:
            if self.next_reservation:
                chat.budget.release_not_sent(self.next_reservation)
            if restore := getattr(self.pending_autonomy_steer, 'restore', None):
                restore()
            if self.tools_enabled:
                self.snapshots.save_relationship()

    def _request_step(self, step):
        chat = self.chat
        transform = (lambda messages: alias_system_messages(
            messages, chat.tool_aliases, tuple(chat.tool_groups or ())) if self.tools_enabled else messages)
        if step and not self.autonomy and (update := chat.user_notices.chat_context(jobs_only=True)):
            self.loop_messages.append({'role': 'system', 'content': update})
        chat._refresh_request_capabilities(self.loop_messages, self.offered, include_names=False)
        estimated = self._fit_context(self.offered) if self.tools_enabled else self.context.request_size(self.offered)
        if self.offered and self.run_cap is not None and chat.autonomy_run_id:
            room = self.run_cap - chat.budget.wake_cost(chat.cfg.id, chat.autonomy_run_id)
            minimum = chat.budget.estimate_reserve_amount(replace(self.active_cfg, max_output_tokens=1),
                                                          estimated_input_tokens=estimated)
            other_fits = 0 < room < minimum and chat.model_router.wake_tool_route_fits(
                chat, transform(self.loop_messages), self.offered, room)
            if room <= 0 or (room < minimum and not other_fits):
                chat.autonomy_cost_limited = True
                self.offered = None
                chat._refresh_request_capabilities(self.loop_messages, None, include_names=False)
                estimated = self.context.request_size(None)
        try:
            hold, self.next_reservation = self.next_reservation, None
            response, step_cfg, sent_bytes, latency, model_messages, switched = chat.model_router.dispatch_step(
                chat, role=self.initial.role, messages=self.loop_messages, tools=self.offered, request_id=self.request_id,
                autonomy=self.autonomy, tool_turn=self.tools_enabled, precomputed_tokens=estimated, reservation=hold,
                previous_usage=(self.context.measured_tokens, self.context.measured_bytes),
                short_receipt=self.autonomy and self.text_only_recovery,
                transform_messages=transform, prepare_step=self.prepare_model_step)
        except TooLong:
            self.log_context_estimate(
                self.offered, step, estimated, last_actual_tokens=self.context.measured_tokens,
                last_actual_bytes=self.context.measured_bytes,
                local_limit_trigger=('local_preflight_after_tool_step' if step else 'local_preflight_before_first_model_call'),
                sent=False, usage_status='preflight')
            if not self.tools_enabled or not step:
                raise
            chat.tool_stop_reason = '本轮上下文达到长度上限，已停止后续步骤。'
            if self.autonomy:
                self.final = chat.tool_stop_reason
            else:
                self.interrupt('context_limit')
                chat.output(ChatOutput(chat.tool_stop_reason, request_id=self.request_id, is_error=True))
                self.final = self.continuation_prefix
                if not self.continuation_prefix:
                    chat.reply_displayed = True
            return None
        except ModelStopped:
            self.interrupt('user_stop')
            self.final = (self.report_continuation_failure('回复续接已中断，已保留此前生成的内容。')
                          if self.continuation_prefix and not chat.user_stop.is_set() else self.end_turn_here())
            return None
        except (KeyboardInterrupt, EOFError, RequestNotSent, BudgetExceeded, RequestFailed) as exc:
            if not self.continuation_prefix:
                raise
            self.final = self.report_continuation_failure(
                '回复续接已中断，已保留此前生成的内容。' if isinstance(exc, (KeyboardInterrupt, EOFError))
                else '回复续接未发送，已保留此前生成的内容。' if isinstance(exc, RequestNotSent) else str(exc))
            return None
        self.model_switched = self.model_switched or switched
        if not self.autonomy or (chat.autonomy_run_id and not chat.glance_mode):
            chat.pending_approvals.confirm_delivery(model_messages)
            with suppress(UserError):
                chat.user_notices.confirm_delivery(model_messages)
        receive = getattr(chat.memory, 'receive_recall', None)
        if isinstance(received := receive(self.request_id) if callable(receive) else None, dict):
            chat.turn_memory_refs, chat.turn_memory_kinds = list(received), received
        if self.shown_thoughts:
            # An index write failure cannot invalidate a paid response.
            with suppress(OSError, UserError):
                chat.thoughts.confirm_shown(*self.shown_thoughts)
            self.initial.thought_offer = self.shown_thoughts = None
        if step_cfg.provider != self.context.provider:
            self.context.set_provider(step_cfg.provider, chat.budget.input_token_ratio(step_cfg))
        self.active_cfg = step_cfg
        message, prompt, completion, cached, *tail = response
        finish = tail[0] if tail else None
        if not self.tools_enabled:
            return message, prompt, completion, finish
        usage_status = self.context.observe_usage(prompt, sent_bytes, self.offered)
        cached_value = cached if isinstance(cached, int) else getattr(cached, 'tokens', None)
        self.log_context_estimate(
            self.offered, step, estimated, actual_tokens=prompt, actual_bytes=sent_bytes, completion_tokens=completion,
            cached_tokens=cached_value, finish_reason=finish or '', latency_seconds=latency, usage_status=usage_status)
        return message, prompt, completion, finish

    def _handle_response(self, step, message, prompt, completion, finish):
        from veil.tools.tools_agent import MAX_THOUGHT_CHARS
        chat = self.chat
        if not self.autonomy:
            if chat.user_stop.is_set():
                self.final = self.end_turn_here()
                return False
            if not self.mixed_sent_messages and callable(chat.claim_steer) and (
                    not self.tools_enabled or (callable(chat.steer_pending) and chat.steer_pending())):
                # Even the last step must not publish a draft written before a supplement.
                can_continue = step + 1 < self.max_steps
                if (steered := chat.claim_steer()) is not None:
                    self.take_steer(steered)
                    if not can_continue:
                        raise RequestFailed('已保留补充，没有发送旧回复。')
                    self.next_reservation = self.reserve_next_step(step) if self.tools_enabled else None
                    self.continuation_prefix = ''
                    return True
                if chat.user_stop.is_set():
                    self.final = self.end_turn_here()
                    return False
        if self._yielded('Autonomous activity yielded after the model request to let chat or a control action proceed.'):
            return False
        if not self.tools_enabled:
            self.final = chat.separate_heart(message)
            if not (isinstance(self.final, str) and (self.final.strip() or (self.autonomy and chat.has_private_update))):
                raise EmptyReplyError('接口没有返回文字回复。')
            return False
        if self.pending_autonomy_steer is not None:
            chat.commit_steer(self.pending_autonomy_steer, self.request_id)
            self.pending_autonomy_steer = None
        field = reasoning_field_for(self.active_cfg.provider)
        reasoning = message_field(message, field)
        thought = reasoning.strip()[:MAX_THOUGHT_CHARS] if isinstance(reasoning, str) and reasoning.strip() else ''
        # A tagged draft can include private text outside its delimiters, even past the preview cutoff.
        if thought and '<heart' not in reasoning.lower() and '</heart' not in reasoning.lower():
            chat._trace(thought, 'thought')
        if message.tool_calls:
            if finish == 'length':
                failed = 'The model reached its output limit, so this step did not run; previously confirmed operations were preserved.'
                if not self.output_recovered and step + 1 < self.max_steps:
                    try:
                        self.next_reservation = self.reserve_next_step(step)
                    except BudgetExceeded as exc:
                        chat.autonomy_budget_limited = self.autonomy
                        chat.autonomy_budget_reason = str(exc)
                    else:
                        self.output_recovered = True
                        chat.tool_stop_reason = ''
                        self.final = ''
                        # Never replay or submit the truncated assistant/tool-call JSON.
                        self.loop_messages.append({'role': 'system', 'content': prompts.text('chat.loop.output_recovery')})
                        self._diagnostic('tool_output_recovery', attempt=1, prompt_tokens=prompt,
                                         completion_tokens=completion, tool_count=len(message.tool_calls))
                        chat.output('This step was too long, so no tool ran; the request is being shortened for one retry.')
                        return True
                self.final = failed
                self.interrupt('output_limit')
                chat.tool_stop_reason = failed
                chat.output(failed)
                return False
            message.content = chat.separate_heart(message.content)
            return self._execute_tool_calls(step, message)
        return self._handle_text(step, message, prompt, completion, finish, field)

    def _handle_text(self, step, message, prompt, completion, finish, field):
        chat = self.chat
        content = message.content or ''
        if finish == 'length':
            chat.tool_stop_reason = LENGTH_STOP_MESSAGE
        if finish == 'length' and (content.strip() or self.continuation_prefix or self.autonomy):
            short_wake = self.autonomy and not chat.glance_mode and bool(message_field(message, field))
            if ((content.strip() or short_wake) and not self.output_recovered
                    and step + 1 < self.max_steps and self.try_reserve(step, text_only=True)):
                self.output_recovered = True
                chat.tool_stop_reason = ''
                if content.strip():
                    self.continuation_prefix = content
                    self.loop_messages.append(assistant_retry_turn(message, content, field))
                    instruction = ('Your reply reached the output limit. Continue from the exact end of your previous '
                                   'message without repeating its words. Finish the sentence and complete the reply; '
                                   'do not call tools in this continuation.')
                else:
                    self.force_text_only_reply = True
                    instruction = 'Finish briefly from the confirmed tool results. Do not use tools or claim unfinished work.'
                self.loop_messages.append({'role': 'system', 'content': instruction})
                self._diagnostic('reply_output_continuation', attempt=1, prompt_tokens=prompt, completion_tokens=completion)
                return True
            self.interrupt('output_limit')
            chat.output(LENGTH_STOP_MESSAGE if self.autonomy else ChatOutput(
                LENGTH_STOP_MESSAGE, request_id=self.request_id, is_error=True))
            self.final = join_reply_continuation(self.continuation_prefix, content) if self.continuation_prefix else content
            if not self.final.strip() and not self.autonomy:
                chat.reply_displayed = True
            return False
        if self.continuation_prefix:
            content = join_reply_continuation(self.continuation_prefix, content)
            self.continuation_prefix = ''
            chat.tool_stop_reason = ''
        content = chat.separate_heart(content)
        empty = not self.autonomy and not content.strip() and not self.mixed_sent_messages
        flags_ok = not chat.reply_later_called and not chat.silent_chosen and not getattr(chat, 'interaction_reply_ids', ())
        if empty and (chat.force_reply or flags_ok):
            if chat.force_reply and step + 1 < self.max_steps and self.try_reserve(step):
                self.loop_messages.append(assistant_retry_turn(message, content, field))
                self.loop_messages.append({'role': 'system', 'content': identity_text(
                    '{user_name} pressed Request Reply. This one request must produce actual message text. '
                    'reply_later is unavailable; write your reply directly before ending.', chat.cfg)})
                return True
            if not chat.force_reply or flags_ok:
                # silence is only Peter's when he calls stay_silent. An empty answer with no tool call
                # is a provider failure: ask the same step once more.
                reasoning = message_field(message, field)
                self._diagnostic('empty_reply', attempt=self.empty_retries + 1, request_id=self.request_id,
                                 step=step, model=self.active_cfg.provider.get('model'), finish_reason=finish,
                                 prompt_tokens=prompt, completion_tokens=completion,
                                 reasoning_chars=len(reasoning) if isinstance(reasoning, str) else 0)
                if not self.empty_retries and self.try_reserve(step, text_only=True):
                    self.empty_retries = 1
                    self.force_text_only_reply = True
                    chat.tool_stop_reason = ''
                    chat.output(identity_text(
                        'The model returned an empty reply ({character_name} did not choose silence); asking once more.', chat.cfg))
                    return True
                raise RequestFailed(identity_text(f'模型返回了空内容，{{character_name}} 这一轮没有发出消息（不是他选择不回）。'
                                                  f'模型 {self.active_cfg.provider.get("model")}；详情在 '
                                                  f'data/{chat.cfg.id}/memory/_agent/diagnostics.jsonl', chat.cfg))
        raw_format = raw_tool_call_text_format(content, chat.tool_aliases)
        if raw_format:
            # Never display provider-internal tool syntax as a reply or feed it to another parser.
            self.final = '接口返回了无法识别的工具调用文本；这段内容未执行，请重试。'
            chat.tool_stop_reason = self.final
            self._diagnostic('raw_tool_call_text', format=raw_format, request_id=self.request_id, step=step,
                             model=self.active_cfg.provider.get('model'), finish_reason=finish, content_chars=len(content))
            if not self.autonomy:
                if self.mixed_sent_messages:
                    chat.reply_displayed = True
                    self.final = self.mixed_sent_messages[-1]
                elif self.offered is None:
                    # Last allowed step has no tools: keep the checkpoint resumable for remaining work.
                    return self._stop_at_step_limit()
                else:
                    raise RequestFailed(self.final)
        else:
            self.final = content
            if not self.autonomy and not self.final.strip() and not chat.force_reply:
                chat.reply_displayed = True
            if not self.autonomy and self.mixed_sent_messages:
                sent_after = self.mixed_sent_messages[self.steer_sent_boundary:]
                filtered = _filter_delivered_restatement(self.final, sent_after)
                self.final = self.mixed_sent_messages[-1] if not filtered.strip() else filtered
                if self.final in sent_after:
                    chat.reply_displayed = True
        if not raw_format and self.lan_wrote_meanwhile(step):
            steered = chat.claim_steer() if self.try_reserve(step) else None
            if steered is not None:
                # Unsent text is an obsolete draft, not a message she has already received.
                self.final = ''
                self.take_steer(steered)
                return True
            if chat.user_stop.is_set():
                self.final = self.end_turn_here()
                return False
        if step == self.max_steps - 1 and self.summaries:
            self.interrupt('step_limit')
            chat.output(LIMIT_MESSAGE)
        elif self.text_only_recovery and step >= self.max_steps and self.summaries and not self.autonomy:
            self.interrupt('step_limit')
        return False

    def _stop_at_step_limit(self):
        self.interrupt('step_limit')
        self.final = LIMIT_MESSAGE
        self.chat.tool_stop_reason = self.final
        self.chat.output(self.final)
        return False

    def _execute_tool_calls(self, step, message):
        from veil.tools.tools_agent import display_call
        from veil.windows.windows_interaction import WINDOWS_DESKTOP_TOOL_NAMES
        chat = self.chat
        if self.offered is None:
            return self._stop_at_step_limit()
        overflow = refusal = next_offered = None
        try:
            self.next_reservation = self.reserve_next_step(step)
        except BudgetExceeded as exc:
            chat.autonomy_budget_reason = str(exc)
            self.interrupt('budget_limit')
            chat.autonomy_budget_limited = self.autonomy
            refusal = BUDGET_REFUSAL
            self.final = BUDGET_STOP
        else:
            assistant_record = message.model_dump(exclude_none=True)
            copy_reasoning(assistant_record, message, reasoning_field_for(self.active_cfg.provider))
            if not self.autonomy and step + 1 == self.max_steps - 1:
                self.loop_messages.append({'role': 'system', 'content':
                    'Tool steps are finished. Reply with confirmed results and say what is unfinished. No more tools.'})
            self.loop_messages.append(assistant_record)
            next_offered = None if step + 1 == self.max_steps - 1 else chat.tool_schemas()
            placeholders = [{'role': 'tool', 'tool_call_id': call.id, 'content': OMITTED_RESULT}
                            for call in message.tool_calls]
            self.loop_messages.extend(placeholders)
            can_report = self._fit_context(next_offered) <= self.context.limit
            del self.loop_messages[-len(placeholders):]
            if not can_report:
                overflow = '本轮工具结果仍超过输入长度上限；未执行的工具已停止。'
                chat.tool_stop_reason = overflow
                self.interrupt('context_limit')
                next_offered = None
        batch_new_info = step_explicit_continue = False
        batch_summary_start = len(self.summaries)
        names = [chat._resolve_tool_name(call.function.name, self.offered) for call in message.tool_calls]
        step_all_send_message = all(name == 'send_message' for name in names)
        unsent_reply = (not (self.autonomy or chat.glance_mode or self.mixed_sent_messages)
                        and bool((message.content or '').strip()) and 'send_message' not in names)
        for call_index, (call, canonical_name) in enumerate(zip(message.tool_calls, names)):
            sent_before = len(chat.sent_messages)
            refused = bool(refusal or (overflow and canonical_name != 'send_message'))
            if self.autonomy and not refused and self.autonomy_tool_steps >= self.autonomy_tool_limit:
                chat.autonomy_step_limited = True
                self.final = f'Autonomous activity reached the {self.autonomy_tool_limit}-tool-step limit for this run.'
                break
            if self.autonomy and not refused:
                self.autonomy_tool_steps += 1
            call_id = f'{self.request_id}:{step}:{getattr(call, "id", None) or ("budget" if refusal else call_index)}'
            args, summary, checkpoint_name, classified = self._call_preview(call, canonical_name)
            if refusal:
                chat._trace(display_call(chat.cfg, call.function.name, summary, '被拒绝', refusal), 'tool')
                self.log_tool(call.function.name, summary, '被拒绝', call_id=call_id, detail=refusal)
                if not self.autonomy:
                    self._record_checkpoint(call.function.name, args if isinstance(args, dict) else {},
                                            '被拒绝', summary, refusal, classified, checkpoint_name, call_id)
                continue
            if canonical_name == 'send_message' and isinstance(args, dict) and args.get('done') is False:
                step_explicit_continue = True
            if checkpoint_name in ('set_next_wake', 'set_wake_rhythm'):
                classified = True
            elif checkpoint_name == 'stickers':
                classified = sticker_write_requested(args)
            elif checkpoint_name in ('life_record', 'thought'):
                classified = isinstance(args, dict) and args.get('action') != 'list'
            private_print, private_thought = checkpoint_name in PRIVATE_PRINT_TOOLS, checkpoint_name == 'thought'
            background_job = ((checkpoint_name == 'long_task_status' and isinstance(args, dict)
                               and ('job_id' in args or args.get('action') == 'list'))
                              or (checkpoint_name == 'subagent' and isinstance(args, dict)))
            if background_job:
                classified = args.get('action') in ('start', 'stop')
            record_investigation = not (self.autonomy or private_print or private_thought or background_job)
            side_effect = bool(classified if classified is not None else chat.long_tasks.is_side_effect(checkpoint_name))
            replay_side_effect = replay_has_side_effect(checkpoint_name, classified)
            # These calls may target different records despite having the same generic summary.
            target = chat.long_tasks.checkpoint_target(
                checkpoint_name, args, checkpoint_name if checkpoint_name in INDIVIDUAL_RECEIPT else summary)
            replay_block = overflow if refused else self.replay_guard(call.function.name, args, checkpoint_name,
                                                                      replay_side_effect, target)
            args_hash = tool_arguments_hash(call.function.arguments)
            if replay_block:
                execution = _ToolExecution(replay_block, '被拒绝', summary)
            else:
                self.log_tool(call.function.name, summary, '进行中', call_id=call_id, arguments_hash=args_hash,
                              side_effect=side_effect, task_id=self.replay_task_id,
                              **autonomous_receipt_metadata(chat.long_tasks, checkpoint_name, target, self.autonomy),
                              **mcp_tool_fact_metadata(canonical_name, call.function.name, {} if private_print else args, None, ''))
                if record_investigation:
                    self._record_checkpoint(call.function.name, args, '结果未知', summary,
                                            'Tool execution started; its outcome was not recorded.',
                                            replay_side_effect, checkpoint_name, call_id)
                try:
                    execution = chat._execute_tool_call(
                        call, self.request_id, f'{step}:{getattr(call, "id", None) or call_index}',
                        self.autonomy, self.offered, messages=self.loop_messages, canonical_name=canonical_name)
                except BaseException as exc:
                    note = 'Private printer tool.' if private_print else chat._internal_note(call.function.name, exc, args)
                    self.log_tool(call.function.name, summary, '结果未知' if side_effect else '出错',
                                  call_id=call_id, detail=note, side_effect=side_effect)
                    if record_investigation:
                        self._record_checkpoint(call.function.name, args, '结果未知', summary, note,
                                                replay_side_effect, checkpoint_name, call_id)
                    raise
            # Non-Windows writes that return a generic failure have not proved no mutation.
            # Preserve only this call in the existing receipt/replay guard, not the scheduler switch.
            if (self.autonomy and side_effect and execution.state == '出错'
                    and checkpoint_name not in WINDOWS_WRITES | {'hold', 'trace'}):
                execution = replace(execution, state='结果未确认')
            if record_investigation and (not replay_block or refused):
                self._record_checkpoint(call.function.name, args, execution.state, execution.summary,
                                        execution.result, replay_side_effect, checkpoint_name, call_id)
            result_hash = stable_hash(execution.result)
            batch_new_info |= tool_result_advances(
                self.loop_progress_seen, (canonical_name or call.function.name, args_hash), result_hash,
                execution, canonical_name, args, replay_side_effect, bounded=self.max_steps != float('inf'))
            state, raw_result = execution.state, execution.result
            if canonical_name == 'send_message' and state == '成功' and chat.sent_messages:
                self.mixed_sent_messages.extend(chat.sent_messages[sent_before:])
            if state == '成功' and getattr(execution.result, 'capture_payload', None):
                execution = replace(execution, result=register_tool_captures(chat, execution.result))
            reply_note = ''
            if unsent_reply and canonical_name == 'hold' and state == '成功':
                reply_note = identity_text(
                    "\n\nThe reply text you wrote alongside the tool call was not sent to {user_name}. "
                    "In your final reply, answer {user_name}'s original question in full.", chat.cfg)
                unsent_reply = False
            if overflow:
                display_detail, result_state = execution.result, execution.state
            else:
                display_detail, result_state = self.context.append_tool_result(
                    call, execution, canonical_name or call.function.name, next_offered, reply_note=reply_note)
                if self.context.trim_note and not chat.trim_noted:
                    chat.trim_noted, chat.trim_note = True, self.context.trim_note
            if private_print or background_job:
                log_detail = display_detail = 'Private printer tool.' if private_print else execution.summary
            elif private_thought and state == '成功':
                log_detail = display_detail = 'Private thought updated or read.'
            else:
                desktop = canonical_name in WINDOWS_DESKTOP_TOOL_NAMES or canonical_name == 'browser'
                log_detail = (execution.activity_detail or (
                    'Isolated public browser step.' if canonical_name == 'browser'
                    else 'Windows desktop action completed.')) if desktop else execution.result
                if result_state == '结果过长':
                    log_detail = display_detail
                if desktop and state != '成功':
                    result_text = str(execution.result or '').strip()[:400]
                    if result_text and result_text not in str(log_detail or ''):
                        log_detail = f'{log_detail} {result_text}'
                if state != '成功' and execution.failure_detail:
                    log_detail = execution.failure_detail
            activity_metadata = tool_activity_metadata(
                checkpoint_name, call.function.name, args, raw_result, state,
                private=private_print or private_thought or background_job)
            chat._record_tool_result(call, execution, result_state, display_detail, self.summaries,
                                     lambda name, path, state, **metadata: self.log_tool(
                                         name, path, state, call_id=call_id, detail=log_detail, arguments_hash=args_hash,
                                         result_hash=result_hash, side_effect=side_effect, **metadata, **activity_metadata),
                                     canonical_name=canonical_name)
            self.summaries[-1].update(autonomy_tool_refs(activity_metadata))
            self.context.results[call.id] = self.summaries[-1], call_id
            if self._yielded('Autonomous activity yielded after this step to let chat or a control action proceed.'):
                break
        if refusal:
            chat.output(self.final)
            return False
        if overflow:
            if not self.mixed_sent_messages:
                raise RequestFailed(overflow)
            chat.reply_displayed = True
            self.final = self.mixed_sent_messages[-1]
            return False
        mixed = self.mixed_sent_messages
        if not self.autonomy and chat.user_stop.is_set():
            self.final = self.end_turn_here()
            return False
        batch_rows = self.summaries[batch_summary_start:]
        if (not self.autonomy and not chat.reply_later_called and not chat.silent_chosen
                and not chat.turn_done and step_all_send_message and batch_rows
                and all(item.get('state') == '成功' for item in batch_rows)
                and not step_explicit_continue and mixed):
            # A successful message-only batch ends unless the model asked to continue.
            chat.turn_done = chat.message_turn_done = True
        self.no_progress_batches = 0 if batch_new_info else self.no_progress_batches + 1
        stop_reason = '工具结果反复没有变化，已暂停；已有进度保留。'
        if (self.no_progress_batches >= 2 and not chat.turn_done and not chat.autonomy_interrupted
                and not chat.user_stop.is_set()):
            if not self.autonomy and self.no_progress_nudges < 2 and step + 1 < self.max_steps:
                self.loop_messages.append({'role': 'system', 'content': prompts.text('chat.loop.no_progress')})
                self.no_progress_batches = 0
                self.no_progress_nudges += 1
            elif self.max_steps == float('inf') and (self.autonomy or self.no_progress_nudges >= 2):
                chat.tool_stop_reason = stop_reason
                self.final = mixed[-1] if mixed else stop_reason
                self.interrupt('tool_failure')
                if mixed:
                    chat.reply_displayed = True
                    chat.output(ChatOutput(stop_reason, request_id=self.request_id, is_error=True))
                return False
        if chat.autonomy_interrupted or chat.autonomy_step_limited:
            self.context.pending_image_messages.clear()
            return False
        if self.autonomy and chat.glance_mode and chat.turn_done and mixed:
            self.final = self.end_turn_here()
            return False
        if not self.autonomy and chat.turn_done and not chat.reply_later_called and self.lan_wrote_meanwhile(step):
            if (steered := chat.claim_steer()) is not None:
                chat.turn_done = chat.message_turn_done = chat.silent_chosen = False
                self.loop_messages.extend(self.context.pending_image_messages)
                self.context.pending_image_messages.clear()
                self.take_steer(steered)
                return True
        if not self.autonomy and chat.turn_done:
            if not mixed and (chat.reply_later_called or chat.silent_chosen):
                chat.reply_displayed = True
                self.final = ''
                return False
            self.final = self.end_turn_here()
            return False
        self.loop_messages.extend(self.context.pending_image_messages)
        self.context.pending_image_messages.clear()
        steered = (chat.claim_steer() if not self.autonomy and callable(chat.claim_steer)
                   and step + 1 < self.max_steps else None)
        if steered is not None:
            self.take_steer(steered)
        return True


LOOP_MESSAGE_TOOLS = frozenset({'send_message', 'stay_silent', 'reply_later'})


def tool_result_advances(seen, key, result_hash, execution, name, args, side_effect, *, bounded):
    delivered = execution.state == '成功' and name in LOOP_MESSAGE_TOOLS
    fingerprint = (key, result_hash, execution.state)
    fresh = fingerprint not in seen
    seen.add(fingerprint)
    # Repeated reads can stop an unproductive loop, but their real results still reach the model.
    return (fresh or delivered or (bounded and name not in LOOP_DEDUP_TOOLS)
            or (execution.state == '成功' and side_effect) or is_live_job_poll(name, args, execution.result))
