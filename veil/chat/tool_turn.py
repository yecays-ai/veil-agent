"""Execute the model and tool steps of a single chat turn."""

import json
import time
from dataclasses import replace

from veil import prompts
from veil.core.facts import autonomy_tool_refs, stable_hash, tool_arguments_hash
from veil.chat.attachment_utils import register_tool_captures
from veil.chat.mcp_turn import PRIVATE_PRINT_TOOLS
from veil.chat.stickers import sticker_write_requested
from veil.chat.bubble_split import _filter_delivered_restatement, join_reply_continuation
from veil.chat.chat_search import (
    LOOP_DEDUP_TOOLS, mcp_tool_fact_metadata, record_tool_activity, tool_activity_metadata, visible_tool_timeline, autonomous_receipt_metadata,
)
from veil.chat.request_context import (
    OMITTED_RESULT, ToolRequestContext, assistant_retry_turn, copy_reasoning,
    empty_memory_notice, estimate_request_tokens, message_field, model_tool_result,
    raw_tool_call_text_format, reasoning_field_for, request_byte_size, schema_top, usage_status_for,
)
from veil.core.agent_types import (identity_text,
    BudgetExceeded, ChatOutput, EmptyReplyError, ModelStopped, RequestFailed, RequestNotSent, TooLong, UserError,
    _ToolExecution, now,
)
from veil.core.model_routing import messages_have_images
from veil.persona.background import append_context_log
from veil.tools.tool_access import current_execution_task, execution_task
from veil.tools.desktop_files import DESKTOP_FILE_READ_TOOL_NAMES
from veil.tools.tool_access import replay_has_side_effect
from veil.tools.tool_aliases import alias_system_messages


LOOP_MESSAGE_TOOLS = frozenset({'send_message', 'stay_silent', 'reply_later'})


class ToolTurn:
    """Own the live tool request context and continuation state for one turn."""

    def __init__(self, chat, messages, request_id, history_count, history_start,
                 autonomy, checkpoint_goal, checkpoint_resuming, snapshot,
                 has_transient_glance, has_user_uploaded_photo, refresh_input, retry_of_request_id):
        self.chat = chat
        self.request_id = request_id
        self.autonomy = autonomy
        self.checkpoint_goal = checkpoint_goal
        self.checkpoint_resuming = checkpoint_resuming
        self.snapshot = snapshot
        self.has_transient_glance = has_transient_glance
        self.has_user_uploaded_photo = has_user_uploaded_photo
        self.refresh_input = refresh_input
        self.retry_of_request_id = retry_of_request_id
        self.summaries = []
        chat.last_tool_summaries = self.summaries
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
        self.pending_autonomy_steer = None
        self.snapshot_step_no = 1
        self.final = ''
        self.checkpoint_interrupted = False
        self.next_reservation = None
        self.autonomy_tool_steps = 0
        chat._tick_expanded_groups(self.autonomy)
        self.output_recovered = False
        self.continuation_prefix = ''
        self.empty_retries = 0
        self.mixed_sent_messages = []
        self.steer_sent_boundary = 0
        self.loop_result_history = {}
        self.loop_failure_history = {}
        self.no_progress_batches = 0
        self.no_progress_nudges = 0
        self.empty_memory_notices_omitted = 0
        self.context = ToolRequestContext(
            messages, history_start, history_count, chat.cfg.provider,
            chat.budget.input_token_ratio(chat.cfg), render_result=model_tool_result,
            degrade_photo=chat._degrade_oldest_history_photo, cfg=chat.cfg,
            log_tool=self.log_tool,
            trim_note=chat.trim_note if chat.trim_noted else '')
        self.loop_messages = self.context.loop_messages
        self.pending_image_messages = self.context.pending_image_messages
        self.result_summaries = self.context.result_summaries
        self.result_call_ids = self.context.result_call_ids
        self.run_cap, self.autonomy_tool_limit, self.run_spend_start, self.max_steps = chat._tool_step_limits(self.autonomy)
        self.force_text_only_reply = False
        self.waiting_for_job = False
        self.active_candidate_id = None
        self.active_cfg = chat.cfg
        self.model_switched = False

    def take_snapshot(self, sent_messages, sent_tools):
        self.snapshot_step_no += 1
        if self.snapshot:
            try:
                self.snapshot(self.snapshot_step_no, sent_messages, sent_tools)
            except Exception:
                pass

    def log_tool(self, name, path, state, call_id=None, detail=None, **metadata):
        chat = self.chat
        observe_runtime = metadata.pop('_observe_runtime', True)
        path = path if isinstance(path, str) else name
        metadata['execution_task_id'] = self.execution_task_id
        row = record_tool_activity(
            chat.store, chat.cfg.id, self.request_id, name, path, state,
            canonical_name=chat._resolve_tool_name(name, self.offered) or name,
            retry_of_request_id=self.retry_of_request_id if not self.autonomy else None,
            regeneration_parent=chat.regeneration_parent_message_id if not self.autonomy else None,
            autonomy_run_id=chat.autonomy_run_id if self.autonomy else None, autonomous=self.autonomy,
            call_id=call_id, detail=detail, stamp=now(), metadata=metadata)
        if row.get('side_effect'):
            self.replay_rows.append(row)
        if row['canonical_name'] == 'mcp__printer__print_note' and (publish := getattr(chat, 'publish_timeline', None)):
            for receipt in visible_tool_timeline([row], ''):
                publish(receipt)
        if observe_runtime and chat.runtime_monitor and state != '进行中':
            monitor_name = chat._resolve_tool_name(name, self.offered) or name
            receipt = f'receipt:{self.request_id}:{call_id}' if self.autonomy and call_id and not self.replay_task_id else None
            chat.runtime_monitor.observe_tool(monitor_name, state, autonomy=self.autonomy, receipt=receipt, **metadata)

    def sync_trim_note(self):
        chat = self.chat
        if self.context.trim_note and not chat.trim_noted:
            chat.trim_noted = True
            chat.trim_note = self.context.trim_note

    def log_context_estimate(self, offered, step, estimated_tokens, *, actual_tokens=None,
                                 actual_bytes=None, last_actual_tokens=None,
                                 last_actual_bytes=None, local_limit_trigger=None,
                                 sent=True, usage_status='reported', completion_tokens=None,
                                 cached_tokens=None, finish_reason='', latency_seconds=None):
        chat = self.chat
        row = {
            'kind': 'tool_step_context', 'request_id': self.request_id, 'step': step, 'time': now(),
            'sent': bool(sent), 'usage_status': usage_status,
            'completion_tokens': completion_tokens, 'cached_tokens': cached_tokens,
            'finish_reason': finish_reason or '', 'latency_seconds': latency_seconds,
            'empty_memory_notices_omitted': self.empty_memory_notices_omitted,
            'model': self.active_cfg.provider['model'],
            'model_input_limit': self.active_cfg.provider['max_input_tokens'],
            'model_output_limit': self.active_cfg.max_output_tokens,
            'estimated_input_tokens': estimated_tokens,
            'estimated_input_bytes': self.context.request_bytes(offered),
            'actual_input_tokens': actual_tokens, 'actual_input_bytes': actual_bytes,
            'last_actual_input_tokens': last_actual_tokens,
            'last_actual_input_bytes': last_actual_bytes,
            'tool_schema_bytes': len(json.dumps(offered or [], ensure_ascii=False).encode('utf-8')),
            'tool_schema_top': schema_top(offered),
            'calibration_ratio': self.context.calibration, 'local_limit_trigger': local_limit_trigger,
        }
        try:
            append_context_log(chat.store, chat.cfg.id, row)
        except (OSError, UserError):
            pass

    def end_turn_here(self):
        chat = self.chat
        # Ticket 138: Peter said done, or Lan pressed stop. The messages he already sent are the reply.
        if self.mixed_sent_messages:
            chat.reply_displayed = True
            return self.mixed_sent_messages[-1]
        raise RequestFailed(identity_text('已停止：{character_name} 这一轮还没有发出消息。', getattr(getattr(self, 'chat', None), 'cfg', None)))

    def lan_wrote_meanwhile(self, step):
        chat = self.chat
        # Ticket 150: Lan sent more while this step was generating. Peter reads it in this
        # same turn instead of ending on older messages and answering her in a separate turn.
        pending = chat.steer_pending
        return bool(not self.autonomy and not chat.user_stop.is_set() and callable(pending)
                    and callable(chat.claim_steer) and step + 1 < self.max_steps and pending())

    def take_steer(self, steered):
        chat = self.chat
        if self.waiting_for_job:
            self.waiting_for_job = self.force_text_only_reply = False
        if getattr(steered, 'action', None) == 'request_reply':
            chat.force_reply = True
            pending_later = chat.pending_reply_later_context(cancel=True)
            self.loop_messages.append({'role': 'system', 'content': '\n\n'.join(x for x in (
                identity_text('{user_name} pressed Request Reply: she wants an actual reply now. reply_later is unavailable.', getattr(getattr(self, 'chat', None), 'cfg', None)),
                pending_later) if x)})
        else:
            if self.autonomy:
                if not chat.reply_later_batch:
                    self.loop_messages.append({'role': 'system', 'content': identity_text(
                        prompts.text('autonomy.incoming_chat'), chat.cfg)})
                chat.reply_later_batch = steered.message_id
                chat.reply_later_called = False
                self.pending_autonomy_steer = steered
            incoming = chat.accept_steer(steered, self.request_id, commit=not self.autonomy)
            self.has_user_uploaded_photo |= chat._message_has_image(incoming)
            if self.loop_messages[-1].get('role') == 'user':
                prior, extra = self.loop_messages[-1]['content'], incoming['content']
                if isinstance(prior, str) and isinstance(extra, str):
                    incoming['content'] = prior + '\n' + extra
                else:
                    incoming['content'] = [
                        *(prior if isinstance(prior, list) else [{'type': 'text', 'text': prior}]),
                        *(extra if isinstance(extra, list) else [{'type': 'text', 'text': extra}])]
                self.loop_messages[-1] = incoming
            else:
                self.loop_messages.append(incoming)
            if self.refresh_input and not self.autonomy:
                self.refresh_input(self.loop_messages, steered)
        # Text written after her new message answers her; it is not a restatement of earlier bubbles.
        chat.reply_displayed = False
        self.steer_sent_boundary = len(self.mixed_sent_messages)

    def prepare_model_step(self, offered):
        chat = self.chat
        sent_bytes = self.context.request_bytes(offered)
        model_messages = alias_system_messages(self.loop_messages, chat.tool_aliases, tuple(chat.tool_groups or ()))
        self.take_snapshot(model_messages, offered)
        return model_messages, sent_bytes

    def report_continuation_failure(self, reason):
        chat = self.chat
        chat.tool_stop_reason = reason
        chat.output(ChatOutput(reason, request_id=self.request_id, is_error=True))
        return self.continuation_prefix

    def reserve_next_step(self, messages, step, *, text_only=False):
        chat = self.chat
        base_cfg = self.active_cfg
        override = getattr(chat.model_router.turn, 'override', None)
        if isinstance(override, dict) and isinstance(override.get('provider'), dict):
            base_cfg = replace(base_cfg, provider=dict(override['provider']),
                               provider_name=override.get('channel') or base_cfg.provider_name)
        tools = None if text_only or step + 1 >= self.max_steps - 1 else chat.tool_schemas()
        cfg = replace(base_cfg, max_output_tokens=base_cfg.tools.get('max_output_tokens', base_cfg.max_output_tokens)) if tools is not None else base_cfg
        role = 'glance' if chat.glance_mode else 'autonomy' if self.autonomy else 'peter'
        plan = chat.model_router.planning_output(cfg, role, tool_turn=True)
        return chat.budget.reserve(plan, messages=messages, tools=tools)[0], plan

    def run(self):
        """Send model steps and execute complete tool batches until the turn ends."""
        with execution_task(self.execution_task_id):
            return self._run_steps()

    def _run_steps(self):
        try:
            for step in range(self.max_steps + 1):
                if not self._begin_step(step):
                    break
                response = self._request_step(step)
                if response is None or not self._handle_response(step, *response):
                    break
            return self._finish_turn()
        finally:
            if restore := getattr(self.pending_autonomy_steer, 'restore', None):
                restore()

    def _begin_step(self, step):
        chat = self.chat
        if step >= self.max_steps and not self.force_text_only_reply:
            return False
        chat.long_tasks.set_tool_step(step)
        if step == 0 and not self.autonomy:
            claim = getattr(chat, 'claim_prepared_input', None)
            while callable(claim) and (prepared := claim()) is not None:
                self.take_steer(prepared)
        if step > 0:
            before = len(self.loop_messages)
            self.loop_messages[:] = [message for message in self.loop_messages if not empty_memory_notice(message)]
            self.empty_memory_notices_omitted += before - len(self.loop_messages)
        if not self.autonomy and chat.user_stop.is_set():
            chat.investigation.interrupt('user_stop', self.request_id, self.checkpoint_resuming)
            self.checkpoint_interrupted = True
            pending_reservation = self.request_id if step == 0 else self.next_reservation
            if pending_reservation:
                chat.budget.settle(pending_reservation, chat.cfg, 0, 0, 0)
            self.final = self.end_turn_here()
            return False
        autonomy_limit_reached = self.autonomy and self.autonomy_tool_steps >= self.autonomy_tool_limit
        if autonomy_limit_reached:
            chat.autonomy_step_limited = True
        elif self.run_cap is not None and not chat.autonomy_cost_limited:
            # The day total restarts at midnight; a wake that crosses it counts from zero on the new day.
            start_day, start_total = self.run_spend_start
            spent = chat.budget.category_totals(chat.cfg.id)[0] - (
                start_total if chat.budget.clock()[:10] == start_day else 0)
            if spent >= self.run_cap:
                chat.autonomy_cost_limited = True
        if self.run_cap is not None and chat.autonomy_cost_limited:
            autonomy_limit_reached = True
        if self.autonomy and chat.autonomy_should_yield and chat.autonomy_should_yield():
            chat.autonomy_interrupted = True
            self.final = 'Autonomous activity stopped before this tool step.'
            pending_reservation = self.request_id if step == 0 else self.next_reservation
            if pending_reservation:
                pending_cfg = chat.cfg if step == self.max_steps - 1 else replace(
                    chat.cfg, max_output_tokens=chat.cfg.tools.get('max_output_tokens', chat.cfg.max_output_tokens))
                chat.budget.settle(pending_reservation, pending_cfg, 0, 0, 0)
            return False
        self.text_only_recovery = self.force_text_only_reply
        self.force_text_only_reply = False
        if (self.autonomy and not autonomy_limit_reached
                and step < self.max_steps - 1 and not self.continuation_prefix and not self.text_only_recovery
                and callable(chat.claim_steer) and (steered := chat.claim_steer(wait=False)) is not None):
            self.take_steer(steered)
        self.offered = (None if step >= self.max_steps - 1 or autonomy_limit_reached or self.continuation_prefix or self.text_only_recovery
                   else chat.tool_schemas())
        return True

    def _request_step(self, step):
        chat = self.chat
        if step and not self.autonomy and not self.waiting_for_job and getattr(chat, 'user_notices', None):
            update = chat.user_notices.chat_context(jobs_only=True)
            if update:
                self.loop_messages.append({'role': 'system', 'content': update})
        chat._refresh_request_capabilities(self.loop_messages, self.offered, include_names=False)
        self.context.fit_old_tool_results(self.offered)
        self.context.fit_history(self.offered)
        self.sync_trim_note()
        from veil.brain.recall.recall_budget import reading_tools, refresh_delivery
        refresh_delivery(chat.memory, self.context, reading_tools(self.offered, chat.tool_aliases))
        estimated_input_tokens = self.context.request_size(self.offered)
        reservation = self.request_id if step == 0 else self.next_reservation
        role = 'glance' if chat.glance_mode else 'autonomy' if self.autonomy else 'peter'
        has_images = self.has_user_uploaded_photo or self.has_transient_glance or messages_have_images(self.loop_messages)
        chat.model_router.turn.tool_request = {'messages': self.loop_messages, 'tools': self.offered, 'has_images': has_images}

        try:
            response, step_cfg, cand_id, reservation, sent_bytes, call_latency = chat.model_router.dispatch_step(
                chat, role=role, messages=self.loop_messages, tools=self.offered,
                initial_reservation=reservation, has_images=has_images, autonomy=self.autonomy,
                request_id=self.request_id, active_candidate_id=getattr(chat.model_router.turn, 'candidate_id', self.active_candidate_id),
                detail=True, message_output=True, tool_turn=True,
                prepare_messages=lambda _cfg: self.prepare_model_step(self.offered),
                precomputed_tokens=estimated_input_tokens,
            )
        except TooLong:
            # The router alone checks what fits each candidate and releases its unsent reservation.
            self.log_context_estimate(
                self.offered, step, estimated_input_tokens,
                last_actual_tokens=self.context.measured_tokens, last_actual_bytes=self.context.measured_bytes,
                local_limit_trigger=('local_preflight_after_tool_step' if step else 'local_preflight_before_first_model_call'),
                sent=False, usage_status='preflight')
            if not step:
                raise
            chat.tool_stop_reason = '本轮上下文达到长度上限，已停止后续步骤。'
            if self.autonomy:
                self.final = chat.tool_stop_reason
            else:
                chat.investigation.interrupt('context_limit', self.request_id, self.checkpoint_resuming)
                self.checkpoint_interrupted = True
                chat.output(ChatOutput(chat.tool_stop_reason, request_id=self.request_id, is_error=True))
                self.final = self.continuation_prefix
                if not self.continuation_prefix:
                    chat.reply_displayed = True
            return None
        except ModelStopped:
            if not self.autonomy:
                chat.investigation.interrupt('user_stop', self.request_id, self.checkpoint_resuming)
                self.checkpoint_interrupted = True
            self.final = (self.report_continuation_failure('回复续接已中断，已保留此前生成的内容。')
                          if self.continuation_prefix and not chat.user_stop.is_set() else self.end_turn_here())
            return None
        except (KeyboardInterrupt, EOFError):
            if self.continuation_prefix:
                self.final = self.report_continuation_failure('回复续接已中断，已保留此前生成的内容。')
                return None
            raise
        except (RequestNotSent, BudgetExceeded, RequestFailed) as exc:
            if self.continuation_prefix:
                msg = '回复续接未发送，已保留此前生成的内容。' if isinstance(exc, RequestNotSent) else str(exc)
                self.final = self.report_continuation_failure(msg)
                return None
            raise
        if self.active_candidate_id is not None and cand_id != self.active_candidate_id:
            self.model_switched = True
        self.active_candidate_id = cand_id
        chat.model_router.turn.candidate_id = cand_id
        self.active_cfg = step_cfg
        self.context.provider = step_cfg.provider
        message, prompt, completion, cached, *finish = response
        usage_status = self.context.observe_usage(prompt, sent_bytes, self.offered)
        cached_value = getattr(cached, 'tokens', None) if not isinstance(cached, int) else cached
        chat.budget.settle(reservation, step_cfg, prompt, completion, cached, input_bytes=sent_bytes,
                           tolerate_over_bound=True, usage_status=usage_status)
        self.log_context_estimate(self.offered, step, estimated_input_tokens,
                             actual_tokens=prompt, actual_bytes=sent_bytes,
                             completion_tokens=completion, cached_tokens=cached_value,
                             finish_reason=finish[0] if finish else '',
                             latency_seconds=call_latency, usage_status=usage_status)
        return message, prompt, completion, finish

    def _check_after_request(self, step, message):
        chat = self.chat
        if not self.autonomy and chat.user_stop.is_set():
            # Lan pressed stop while this step was running: none of its tools run.
            self.final = self.end_turn_here()
            return False
        if not self.autonomy and not self.mixed_sent_messages and callable(chat.steer_pending) and chat.steer_pending():
            # Even the last step must not publish a draft written before a supplement.
            # On that step only claim user input; control actions keep their place.
            can_continue = step + 1 < self.max_steps
            claim = chat.claim_steer if can_continue else getattr(chat, 'claim_prepared_input', None)
            steered = claim() if callable(claim) else None
            if steered is not None:
                self.take_steer(steered)
                if not can_continue:
                    raise RequestFailed('已保留补充，没有发送旧回复。')
                self.next_reservation, self.next_cfg = self.reserve_next_step(self.loop_messages, step)
                self.continuation_prefix = ''
                return True
            if chat.user_stop.is_set():
                self.final = self.end_turn_here()
                return False
        if self.autonomy and chat.autonomy_should_yield and chat.autonomy_should_yield():
            chat.autonomy_interrupted = True
            self.final = 'Autonomous activity yielded after the model request to let chat or a control action proceed.'
            return False

    def _handle_response(self, step, message, prompt, completion, finish):
        from veil.tools.tools_agent import MAX_THOUGHT_CHARS
        chat = self.chat
        disposition = self._check_after_request(step, message)
        if disposition is not None:
            return disposition
        if self.pending_autonomy_steer is not None:
            chat.commit_steer(self.pending_autonomy_steer, self.request_id)
            self.pending_autonomy_steer = None
        reasoning = message_field(message, reasoning_field_for(self.active_cfg.provider))
        thought = (reasoning.strip()[:MAX_THOUGHT_CHARS]
                   if isinstance(reasoning, str) and reasoning.strip() else '')
        # A tagged draft can include private text outside its delimiters, even past the preview cutoff.
        if thought and '<heart' not in reasoning.lower() and '</heart' not in reasoning.lower():
            chat._trace(thought, 'thought')
        if finish and finish[0] == 'length':
            chat.tool_stop_reason = '模型回复达到输出上限，结果不完整。'
        if finish and finish[0] == 'length' and message.tool_calls:
            return self._retry_truncated_tools(step, message, prompt, completion)
        length_without_text = (bool(finish) and finish[0] == 'length' and not message.tool_calls
                               and not (message.content or '').strip()
                               and not self.continuation_prefix and not self.autonomy)
        if finish and finish[0] == 'length' and not message.tool_calls and not length_without_text:
            return self._continue_truncated_text(step, message, prompt, completion)
        if not message.tool_calls:
            return self._handle_text_reply(step, message, prompt, completion, finish)
        message.content = chat.separate_heart(message.content)
        return self._run_tool_batch(step, message)

    def _retry_truncated_tools(self, step, message, prompt, completion):
        chat = self.chat
        self.final = 'The model reached its output limit, so this step did not run; previously confirmed operations were preserved.'
        if not self.output_recovered and step + 1 < self.max_steps:
            try:
                self.next_reservation, self.next_cfg = self.reserve_next_step(self.loop_messages, step)
            except BudgetExceeded as exc:
                chat.autonomy_budget_limited = self.autonomy
                chat.autonomy_budget_reason = str(exc)
            else:
                self.output_recovered = True
                chat.tool_stop_reason = ''
                self.final = ''
                # Never replay or submit the truncated assistant/tool-call JSON.
                # Earlier complete assistant/tool pairs remain in loop_messages.
                self.loop_messages.append({'role': 'system', 'content': (
                    'Your last response hit the output token limit. NONE of the tool calls '
                    'in that response ran, even if their arguments looked complete. Earlier '
                    'confirmed tools remain executed: do not repeat them. This is your only '
                    'recovery attempt. Choose one small next action; keep new written text '
                    'under 1000 characters. Do not regenerate a whole file or inventory. '
                    'If tools are unavailable, explain the confirmed progress and next step.'
                )})
                chat.store.append(f'{chat.cfg.id}/memory/_agent/diagnostics.jsonl', {
                    'code': 'tool_output_recovery', 'attempt': 1,
                    'prompt_tokens': prompt, 'completion_tokens': completion,
                    'tool_count': len(message.tool_calls)})
                chat.output('This step was too long, so no tool ran; the request is being shortened for one retry.')
                return True
        chat.tool_stop_reason = self.final
        chat.output(self.final)
        return False

    def _continue_truncated_text(self, step, message, prompt, completion):
        chat = self.chat
        content = message.content or ''
        if content.strip() and not self.output_recovered and step + 1 < self.max_steps:
            try:
                self.next_reservation, self.next_cfg = self.reserve_next_step(self.loop_messages, step, text_only=True)
            except BudgetExceeded:
                self.next_reservation = None
            if self.next_reservation:
                self.output_recovered = True
                self.continuation_prefix = content
                chat.tool_stop_reason = ''
                self.loop_messages.append(assistant_retry_turn(
                    message, content, reasoning_field_for(chat.cfg.provider)))
                self.loop_messages.append({'role': 'system', 'content': (
                    'Your reply reached the output limit. Continue from the exact end of your previous '
                    'message without repeating its words. Finish the sentence and complete the reply; '
                    'do not call tools in this continuation.')})
                chat.store.append(f'{chat.cfg.id}/memory/_agent/diagnostics.jsonl', {
                    'time': now(), 'code': 'reply_output_continuation', 'attempt': 1,
                    'prompt_tokens': prompt, 'completion_tokens': completion})
                return True
        chat.tool_stop_reason = '模型回复达到输出上限，结果不完整。'
        if not self.autonomy:
            chat.output(ChatOutput(chat.tool_stop_reason, request_id=self.request_id, is_error=True))
        else:
            chat.output(chat.tool_stop_reason)
        self.final = join_reply_continuation(self.continuation_prefix, content) if self.continuation_prefix else content
        if not self.final.strip() and not self.autonomy:
            chat.reply_displayed = True
        return False

    def _finish_job_wait(self):
        self.chat.tool_stop_reason = '后台任务仍在运行。'
        if self.chat.force_reply:
            self.final = self.chat.tool_stop_reason
        else:
            self.chat.reply_displayed = True
        return False

    def _handle_text_reply(self, step, message, prompt, completion, finish):
        chat = self.chat
        content = message.content or ''
        if self.waiting_for_job and not content.strip():
            return self._finish_job_wait()
        if self.continuation_prefix:
            content = join_reply_continuation(self.continuation_prefix, content)
            self.continuation_prefix = ''
            chat.tool_stop_reason = ''
        content = chat.separate_heart(content)
        if (not self.autonomy and chat.force_reply and not content.strip()
                and not self.mixed_sent_messages and step + 1 < self.max_steps):
            try:
                self.next_reservation, self.next_cfg = self.reserve_next_step(self.loop_messages, step)
            except BudgetExceeded:
                self.next_reservation = None
            if self.next_reservation:
                self.loop_messages.append(assistant_retry_turn(
                    message, content, reasoning_field_for(chat.cfg.provider)))
                self.loop_messages.append({'role': 'system', 'content': (
                    identity_text('{user_name} pressed Request Reply. This one request must produce actual message text. '
                    'reply_later is unavailable; write your reply directly before ending.', getattr(getattr(self, 'chat', None), 'cfg', None)))})
                return True
        if (not self.autonomy and not content.strip() and not self.mixed_sent_messages
                and not chat.reply_later_called and not chat.silent_chosen
                and not getattr(chat, 'interaction_reply_ids', ())):
            # Ticket 153: silence is only Peter's when he calls stay_silent. An empty
            # answer with no tool call is a provider failure: ask the same step once more.
            reasoning = getattr(message, 'reasoning_content', None)
            chat.store.append(f'{chat.cfg.id}/memory/_agent/diagnostics.jsonl', {
                'time': now(), 'code': 'empty_reply', 'attempt': self.empty_retries + 1,
                'request_id': self.request_id, 'step': step, 'model': chat.cfg.provider.get('model'),
                'finish_reason': finish[0] if finish else None,
                'prompt_tokens': prompt, 'completion_tokens': completion,
                'reasoning_chars': len(reasoning) if isinstance(reasoning, str) else 0})
            if not self.empty_retries:
                try:
                    self.next_reservation, self.next_cfg = self.reserve_next_step(self.loop_messages, step, text_only=True)
                except BudgetExceeded:
                    self.next_reservation = None
                if self.next_reservation:
                    self.empty_retries += 1
                    self.force_text_only_reply = True
                    chat.tool_stop_reason = ''
                    chat.output(identity_text('The model returned an empty reply ({character_name} did not choose silence); asking once more.', getattr(getattr(self, 'chat', None), 'cfg', None)))
                    return True
            raise RequestFailed(identity_text(f'模型返回了空内容，{{character_name}} 这一轮没有发出消息（不是他选择不回）。'
                                f'模型 {chat.cfg.provider.get("model")}；详情在 '
                                f'data/{chat.cfg.id}/memory/_agent/diagnostics.jsonl', getattr(getattr(self, 'chat', None), 'cfg', None)))
        raw_tool_format = raw_tool_call_text_format(content, chat.tool_aliases)
        if raw_tool_format:
            if self.waiting_for_job:
                return self._finish_job_wait()
            # Never display provider-internal tool syntax as a reply or feed
            # it to another parser. Only structured, allowlisted tool_calls
            # reach the existing permission and budget checks above.
            self.final = '接口返回了无法识别的工具调用文本；这段内容未执行，请重试。'
            chat.tool_stop_reason = self.final
            chat.store.append(f'{chat.cfg.id}/memory/_agent/diagnostics.jsonl', {
                'time': now(), 'code': 'raw_tool_call_text',
                'format': raw_tool_format, 'request_id': self.request_id, 'step': step,
                'model': chat.cfg.provider.get('model'),
                'finish_reason': finish[0] if finish else None,
                'content_chars': len(content)})
            if not self.autonomy:
                if self.mixed_sent_messages:
                    # The messages he already sent this turn are the reply.
                    chat.reply_displayed = True
                    self.final = self.mixed_sent_messages[-1]
                elif self.offered is None:
                    # Ticket 321: the last allowed model step has no tools. A model that
                    # still emits a textual tool call hit the step limit, not a provider
                    # failure; keep the checkpoint resumable for the remaining work.
                    chat.investigation.interrupt('step_limit', self.request_id, self.checkpoint_resuming)
                    self.checkpoint_interrupted = True
                    self.final = 'The tool-step limit for this request has been reached.'
                    chat.tool_stop_reason = self.final
                    chat.output(self.final)
                    return False
                else:
                    # A failure, not a reply: nothing is saved as his words, and a
                    # regeneration keeps the reply it was replacing.
                    raise RequestFailed(self.final)
        else:
            self.final = content
            if not self.autonomy and not self.final.strip() and not chat.force_reply:
                chat.reply_displayed = True
            if not self.autonomy and self.mixed_sent_messages:
                filtered = _filter_delivered_restatement(self.final, self.mixed_sent_messages[self.steer_sent_boundary:])
                if not filtered.strip():
                    # Peter finished after sending his messages; no new text remains beyond
                    # what was already delivered, so do not show or save a duplicate bubble.
                    self.final = self.mixed_sent_messages[-1]
                else:
                    self.final = filtered
            if not self.autonomy and self.final in self.mixed_sent_messages[self.steer_sent_boundary:]:
                # This exact message is already visible from send_message.
                chat.reply_displayed = True
        if (isinstance(content, str) and not raw_tool_format
                and self.lan_wrote_meanwhile(step)):
            try:
                self.next_reservation, self.next_cfg = self.reserve_next_step(self.loop_messages, step)
            except BudgetExceeded:
                self.next_reservation = None
            steered = chat.claim_steer() if self.next_reservation else None
            if steered is not None:
                # Unsent text is an obsolete draft, not a message she has already received.
                self.final = ''
                self.take_steer(steered)
                return True
            if self.next_reservation:
                chat.budget.settle(self.next_reservation, self.next_cfg, 0, 0, 0)
                self.next_reservation = None
            if chat.user_stop.is_set():
                self.final = self.end_turn_here()
                return False
        if self.text_only_recovery and step >= self.max_steps and self.summaries and not self.autonomy:
            chat.investigation.interrupt('step_limit', self.request_id, self.checkpoint_resuming)
            self.checkpoint_interrupted = True
        if step == self.max_steps - 1 and self.summaries:
            if not self.autonomy:
                chat.investigation.interrupt('step_limit', self.request_id, self.checkpoint_resuming)
                self.checkpoint_interrupted = True
            chat.output('The tool-step limit for this request has been reached.')
        return False

    def _run_tool_batch(self, step, message):
        from veil.tools.tools_agent import display_call
        chat = self.chat
        if self.offered is None:
            if self.waiting_for_job:
                return self._finish_job_wait()
            if not self.autonomy:
                chat.investigation.interrupt('step_limit', self.request_id, self.checkpoint_resuming)
                self.checkpoint_interrupted = True
            self.final = 'The tool-step limit for this request has been reached.'
            chat.tool_stop_reason = self.final
            chat.output(self.final)
            return False
        try:
            self.next_reservation, self.next_cfg = self.reserve_next_step(self.loop_messages, step)
        except BudgetExceeded as exc:
            chat.autonomy_budget_reason = str(exc)
            if not self.autonomy:
                chat.investigation.interrupt('budget_limit', self.request_id, self.checkpoint_resuming)
                self.checkpoint_interrupted = True
            if self.autonomy:
                chat.autonomy_budget_limited = True
            for call in message.tool_calls:
                args = {}
                try:
                    args = json.loads(call.function.arguments or '{}') or {}
                    summary = (chat.tools.preview_summary(call.function.name, args)
                               if chat.tools and call.function.name != 'send_message' else call.function.name)
                except (ValueError, TypeError):
                    summary = call.function.name
                chat._trace(display_call(chat.cfg, call.function.name, summary, '被拒绝', 'Continuing would exceed the spending limit.'), 'tool')
                self.log_tool(call.function.name, summary, '被拒绝',
                         call_id=f'{self.request_id}:{step}:{getattr(call, "id", None) or "budget"}',
                         detail='Continuing would exceed the spending limit.')
                if not self.autonomy:
                    checkpoint_name = chat._resolve_tool_name(call.function.name, self.offered) or call.function.name
                    mcp_name = (checkpoint_name if checkpoint_name.startswith('mcp__')
                                else call.function.name if call.function.name.startswith('mcp__') else None)
                    mcp_side_effect = chat.mcp_services.needs_checkpoint(mcp_name) if mcp_name else None
                    chat.investigation.record(self.checkpoint_goal, self.request_id, call.function.name,
                                              args if isinstance(args, dict) else {}, '被拒绝', summary,
                                              'Continuing would exceed the spending limit.', self.checkpoint_resuming,
                                              mcp_side_effect, checkpoint_name)
            chat.output('The tool-step limit for this request has been reached; continuing would exceed the current spending limit.')
            self.final = 'The tool-step limit for this request has been reached.'
            return False
        try:
            assistant_record = message.model_dump(exclude_none=True)
            copy_reasoning(assistant_record, message, reasoning_field_for(chat.cfg.provider))
            self.loop_messages.append(assistant_record)
            next_offered = (None if step + 1 == self.max_steps - 1
                            else chat.tool_schemas())
            placeholders = [{'role': 'tool', 'tool_call_id': call.id, 'content': OMITTED_RESULT}
                            for call in message.tool_calls]
            self.loop_messages.extend(placeholders)
            self.context.fit_old_tool_results(next_offered)
            self.context.fit_history(next_offered)
            self.sync_trim_note()
            can_report_results = self.context.request_size(next_offered) <= chat.cfg.provider['max_input_tokens']
            del self.loop_messages[-len(placeholders):]
            if not can_report_results:
                return self._handle_tool_context_overflow(step, message)
            return self._execute_tool_calls(step, message, next_offered)
        except BaseException:
            chat.budget.settle(self.next_reservation, self.next_cfg, 0, 0, 0)
            raise

    def _handle_tool_context_overflow(self, step, message):
        from veil.tools.tools_agent import display_call
        chat = self.chat
        refusal = '本轮工具结果仍超过输入长度上限；未执行的工具已停止。'
        chat.tool_stop_reason = refusal
        if not self.autonomy:
            chat.investigation.interrupt('context_limit', self.request_id, self.checkpoint_resuming)
            self.checkpoint_interrupted = True
        for call in message.tool_calls:
            canonical_name = chat._resolve_tool_name(call.function.name, self.offered)
            if canonical_name == 'send_message':
                continue
            args = {}
            try:
                args = json.loads(call.function.arguments or '{}')
                summary = chat.tools.preview_summary(call.function.name, args)
            except (ValueError, TypeError, AttributeError):
                summary = None
            summary = summary if isinstance(summary, str) else call.function.name
            detail = '本轮工具结果仍超过输入长度上限；此工具未执行。'
            chat._trace(display_call(chat.cfg, call.function.name, summary, '被拒绝', detail), 'tool')
            self.summaries.append({'tool': call.function.name, 'path': summary, 'state': '被拒绝'})
            self.log_tool(call.function.name, summary, '被拒绝',
                     call_id=f'{self.request_id}:{step}:{getattr(call, "id", None) or "context"}',
                     detail=detail)
            if not self.autonomy:
                checkpoint_name = canonical_name or call.function.name
                mcp_name = (checkpoint_name if checkpoint_name.startswith('mcp__')
                            else call.function.name if call.function.name.startswith('mcp__') else None)
                mcp_side_effect = chat.mcp_services.needs_checkpoint(mcp_name) if mcp_name else None
                chat.investigation.record(self.checkpoint_goal, self.request_id, call.function.name,
                                          args if isinstance(args, dict) else {}, '被拒绝', summary, detail,
                                          self.checkpoint_resuming, mcp_side_effect, checkpoint_name)
        sent_in_this_step = False
        for call_index, call in enumerate(message.tool_calls):
            if chat._resolve_tool_name(call.function.name, self.offered) != 'send_message':
                continue
            sent_before = len(chat.sent_messages)
            call_id = f'{self.request_id}:{step}:{getattr(call, "id", None) or call_index}'
            if self.autonomy and self.autonomy_tool_steps >= self.autonomy_tool_limit:
                chat.autonomy_step_limited = True
                detail = (f'Autonomous activity reached the {self.autonomy_tool_limit}-tool-step '
                          'limit for this run; this message was not sent.')
                chat._trace(display_call(chat.cfg, call.function.name, call.function.name,
                                         '被拒绝', detail), 'tool')
                self.summaries.append({'tool': call.function.name,
                                  'path': call.function.name, 'state': '被拒绝'})
                self.log_tool(call.function.name, call.function.name, '被拒绝',
                         call_id=call_id, detail=detail)
                break
            if self.autonomy:
                self.autonomy_tool_steps += 1
            try:
                args = json.loads(call.function.arguments or '{}')
                summary = call.function.name
            except (ValueError, TypeError):
                args, summary = {}, call.function.name
            checkpoint_name = chat._resolve_tool_name(call.function.name, self.offered) or call.function.name
            mcp_name = (checkpoint_name if checkpoint_name.startswith('mcp__')
                        else call.function.name if call.function.name.startswith('mcp__') else None)
            mcp_side_effect = chat.mcp_services.needs_checkpoint(mcp_name) if mcp_name else None
            side_effect = bool(mcp_side_effect if mcp_side_effect is not None else chat.long_tasks.is_side_effect(checkpoint_name))
            replay_side_effect = replay_has_side_effect(checkpoint_name, mcp_side_effect)
            if self.autonomy and side_effect and chat.tools and isinstance(args, dict) and not mcp_name:
                summary = chat.tools.preview_summary(checkpoint_name, args)
            target = chat.long_tasks.checkpoint_target(checkpoint_name, args, summary)
            replay_block = self.replay_guard(call.function.name, args, checkpoint_name,
                                             replay_side_effect, target)
            if replay_block:
                execution = _ToolExecution(replay_block, '被拒绝', summary)
            else:
                self.log_tool(call.function.name, summary, '进行中', call_id=call_id,
                              arguments_hash=tool_arguments_hash(call.function.arguments), side_effect=side_effect,
                              task_id=self.replay_task_id,
                              target_hash=stable_hash(chat.long_tasks._normalized_target(target)) if self.autonomy and target != checkpoint_name else None)
                if not self.autonomy:
                    chat.investigation.record(self.checkpoint_goal, self.request_id, call.function.name, args,
                                              '结果未知', summary,
                                              'Tool execution started; its outcome was not recorded.',
                                              self.checkpoint_resuming, replay_side_effect, checkpoint_name)
                try:
                    execution = chat._execute_tool_call(
                        call, self.request_id,
                        f'{step}:{getattr(call, "id", None) or call_index}', self.autonomy, self.offered)
                except BaseException as exc:
                    if not self.autonomy:
                        chat.investigation.record(self.checkpoint_goal, self.request_id, call.function.name, args,
                                                  '结果未知', summary,
                                                  chat._internal_note(call.function.name, exc, args),
                                                  self.checkpoint_resuming,
                                                  replay_side_effect, checkpoint_name)
                    raise
                if not self.autonomy:
                    chat.investigation.record(self.checkpoint_goal, self.request_id, call.function.name, args,
                                              execution.state, execution.summary, execution.result,
                                              self.checkpoint_resuming, replay_side_effect, checkpoint_name)
            if execution.state == '成功' and chat.sent_messages:
                self.mixed_sent_messages.extend(chat.sent_messages[sent_before:])
                sent_in_this_step = True
            chat._record_tool_result(
                call, execution, execution.state, execution.result, self.summaries,
                lambda name, path, state, **metadata:
                self.log_tool(name, path, state, call_id=call_id, detail=execution.result,
                         arguments_hash=tool_arguments_hash(call.function.arguments), side_effect=side_effect, **metadata))
        if sent_in_this_step or self.mixed_sent_messages:
            chat.budget.settle(self.next_reservation, self.next_cfg, 0, 0, 0)
            chat.reply_displayed = True
            self.final = self.mixed_sent_messages[-1]
            return False
        raise RequestFailed(refusal)

    def _execute_tool_calls(self, step, message, next_offered):
        from veil.windows.windows_interaction import WINDOWS_DESKTOP_TOOL_NAMES
        chat = self.chat
        batch_new_info = False
        step_all_send_message = True
        step_all_glance_delivery = True
        step_has_screen_delivery = False
        step_explicit_continue = False
        batch_summary_start = len(self.summaries)
        unsent_reply = (not (self.autonomy or chat.glance_mode or self.mixed_sent_messages)
                        and bool((message.content or '').strip())
                        and not any(chat._resolve_tool_name(call.function.name, self.offered) == 'send_message'
                                    for call in message.tool_calls))
        for call_index, call in enumerate(message.tool_calls):
            sent_before = len(chat.sent_messages)
            if self.autonomy and self.autonomy_tool_steps >= self.autonomy_tool_limit:
                chat.autonomy_step_limited = True
                self.final = f'Autonomous activity reached the {self.autonomy_tool_limit}-tool-step limit for this run.'
                chat.budget.settle(self.next_reservation, self.next_cfg, 0, 0, 0)
                break
            if self.autonomy:
                self.autonomy_tool_steps += 1
            call_id = f'{self.request_id}:{step}:{getattr(call, "id", None) or call_index}'
            canonical_name = chat._resolve_tool_name(call.function.name, self.offered)
            if canonical_name != 'send_message':
                step_all_send_message = False
            if canonical_name not in ('send_message', 'screen_pop'):
                step_all_glance_delivery = False
            checkpoint_name = canonical_name or call.function.name
            mcp_name = (checkpoint_name if checkpoint_name.startswith('mcp__')
                        else call.function.name if call.function.name.startswith('mcp__') else None)
            classified_side_effect = chat.mcp_services.needs_checkpoint(mcp_name) if mcp_name else None
            args = {}
            try:
                args = json.loads(call.function.arguments or '{}')
                if canonical_name == 'send_message' and isinstance(args, dict) and args.get('done') is False:
                    step_explicit_continue = True
                preview_name = canonical_name
                summary = (chat.tools.preview_summary(preview_name, args)
                           if chat.tools and preview_name not in (None, 'send_message')
                           else call.function.name)
            except (ValueError, TypeError, AttributeError):
                summary = call.function.name
            if checkpoint_name == 'stickers':
                classified_side_effect = sticker_write_requested(args)
            if checkpoint_name == 'windows_files' and isinstance(args, dict):
                classified_side_effect = bool({'create', 'publish', 'moves', 'undo', 'scan'} & args.keys())
            private_print = checkpoint_name in PRIVATE_PRINT_TOOLS
            lab_job = (checkpoint_name == 'run_lab_python' and isinstance(args, dict) and bool({'code', 'task_id', 'outputs'} & args.keys())
                       or checkpoint_name == 'long_task_status' and isinstance(args, dict) and ('job_id' in args or args.get('action') == 'list'))
            if lab_job and checkpoint_name == 'long_task_status':
                classified_side_effect = args.get('action') == 'stop'
            native_files = checkpoint_name == 'windows_files'
            record_investigation = not (self.autonomy or private_print or lab_job or native_files)
            side_effect = bool(classified_side_effect if classified_side_effect is not None else chat.long_tasks.is_side_effect(checkpoint_name))
            replay_side_effect = replay_has_side_effect(checkpoint_name, classified_side_effect)
            # Sticker saves match by exact arguments, not a shared tool summary.
            target = chat.long_tasks.checkpoint_target(
                checkpoint_name, args, checkpoint_name if checkpoint_name == 'stickers' else summary)
            replay_block = self.replay_guard(call.function.name, args, checkpoint_name,
                                             replay_side_effect, target)
            if replay_block:
                execution = _ToolExecution(replay_block, '被拒绝', summary)
            else:
                self.log_tool(call.function.name, summary, '进行中', call_id=call_id,
                              arguments_hash=tool_arguments_hash(call.function.arguments), side_effect=side_effect,
                              task_id=self.replay_task_id,
                              **autonomous_receipt_metadata(chat.long_tasks, checkpoint_name, args, target, self.autonomy),
                              **mcp_tool_fact_metadata(canonical_name, call.function.name, {} if private_print else args, None, ''))
                if record_investigation:
                    chat.investigation.record(self.checkpoint_goal, self.request_id, call.function.name, args,
                                              '结果未知', summary,
                                              'Tool execution started; its outcome was not recorded.',
                                              self.checkpoint_resuming, replay_side_effect, checkpoint_name)
                try:
                    execution = chat._execute_tool_call(
                        call, self.request_id,
                        f'{step}:{getattr(call, "id", None) or call_index}', self.autonomy, self.offered)
                except BaseException as exc:
                    note = 'Private printer tool.' if private_print else chat._internal_note(call.function.name, exc, args)
                    self.log_tool(call.function.name, summary,
                             '结果未知' if side_effect else '出错',
                             call_id=call_id, detail=note, side_effect=side_effect)
                    if record_investigation:
                        chat.investigation.record(self.checkpoint_goal, self.request_id, call.function.name, args,
                                                  '结果未知', summary, note,
                                                  self.checkpoint_resuming, replay_side_effect, checkpoint_name)
                    raise
            if record_investigation and not replay_block:
                chat.investigation.record(self.checkpoint_goal, self.request_id, call.function.name, args,
                                          execution.state, execution.summary, execution.result,
                                          self.checkpoint_resuming, replay_side_effect, checkpoint_name)
            args_hash = tool_arguments_hash(call.function.arguments)
            result_hash = stable_hash(execution.result)
            result_key = (canonical_name or call.function.name, args_hash)
            previous_results = self.loop_result_history.setdefault(result_key, [])
            previous = next((item for item in previous_results
                             if item.get('hash') == result_hash), None)
            previous_failure = self.loop_failure_history.get(result_key)
            duplicate_result = bool(previous and previous.get('message') in self.loop_messages
                                    and '较早的工具结果已缩短' not in str(
                                        previous['message'].get('content') or ''))
            same_failure = (canonical_name in LOOP_DEDUP_TOOLS
                            and execution.state != '成功'
                            and (duplicate_result or previous_failure == result_hash))
            compact_duplicate = (duplicate_result and execution.state == '成功'
                                 and canonical_name in LOOP_DEDUP_TOOLS)
            compact = compact_duplicate or same_failure
            if canonical_name in LOOP_MESSAGE_TOOLS:
                compact = False
            dedup_metadata = {}
            if compact:
                if compact_duplicate:
                    marker = f'Same result as step {previous["step"]}; no new information.'
                    duplicate_state = '重复结果'
                else:
                    marker = f'Same failure as step {previous["step"]}.' if previous else 'Same failure as before.'
                    duplicate_state = '重复失败'
                dedup_metadata = {'deduplicated': True,
                                  'duplicate_of_step': previous['step'] if previous else None}
                execution = _ToolExecution(
                    marker, execution.state, execution.summary,
                    checkpoint_verified=execution.checkpoint_verified,
                    activity_detail=execution.activity_detail,
                    failure_detail=execution.failure_detail)
            elif execution.state == '成功' and canonical_name in LOOP_MESSAGE_TOOLS:
                batch_new_info = True
            elif canonical_name not in LOOP_DEDUP_TOOLS:
                # Matching text from a dynamic tool is insufficient to trigger a nudge.
                batch_new_info = True
            elif not duplicate_result and not same_failure:
                batch_new_info = True
            state = execution.state
            if canonical_name == 'screen_pop' and state == '成功':
                step_has_screen_delivery = True
            raw_execution_result = execution.result
            if canonical_name == 'send_message' and state == '成功' and chat.sent_messages:
                self.mixed_sent_messages.extend(chat.sent_messages[sent_before:])
            if state == '成功' and not compact and getattr(execution.result, 'capture_payload', None):
                execution = replace(execution, result=register_tool_captures(chat, execution.result))
            reply_note = ''
            if unsent_reply and canonical_name == 'hold' and state == '成功':
                reply_note = identity_text(
                    "\n\nThe reply text you wrote alongside the tool call was not sent to {user_name}. "
                    "In your final reply, answer {user_name}'s original question in full.", chat.cfg)
                unsent_reply = False
            display_detail, result_state = self.context.append_tool_result(
                call, execution, canonical_name or call.function.name, next_offered, reply_note=reply_note)
            self.sync_trim_note()
            if compact:
                result_state = duplicate_state
            elif not duplicate_result and not same_failure:
                if result_state not in ('已截断', '结果过长'):
                    self.loop_result_history.setdefault(result_key, []).append(
                        {'hash': result_hash, 'step': step, 'message': self.loop_messages[-1]})
                    if state == '成功':
                        self.loop_failure_history.pop(result_key, None)
                    else:
                        self.loop_failure_history[result_key] = result_hash
            log_detail = execution.result
            if canonical_name in DESKTOP_FILE_READ_TOOL_NAMES:
                log_detail = f'{canonical_name}: {execution.summary} ({state})'
            if canonical_name in WINDOWS_DESKTOP_TOOL_NAMES or canonical_name == 'browser':
                log_detail = (execution.activity_detail or (
                    'Isolated public browser step.' if canonical_name == 'browser'
                    else 'Windows desktop action completed.'))
            if result_state == '结果过长' and canonical_name not in DESKTOP_FILE_READ_TOOL_NAMES:
                log_detail = display_detail
            if ((canonical_name in WINDOWS_DESKTOP_TOOL_NAMES or canonical_name == 'browser')
                    and state != '成功'):
                # Keep the program's own failure text, so a refusal or error can be diagnosed
                # from the log. Successful results stay out: they can hold page or window text.
                result_text = str(execution.result or '').strip()[:400]
                if result_text and result_text not in str(log_detail or ''):
                    log_detail = f'{log_detail} {result_text}'
            if state != '成功' and execution.failure_detail:
                # Ticket 415: the funnel already wrote the real reason, the
                # arguments received and, only when known, the correction.
                log_detail = execution.failure_detail
            if private_print or lab_job or native_files:
                log_detail = display_detail = 'Private printer tool.' if private_print else execution.summary
            activity_metadata = tool_activity_metadata(
                checkpoint_name, call.function.name, args, raw_execution_result, state,
                private=private_print or lab_job or native_files, lab_outputs=execution.lab_outputs)
            chat._record_tool_result(call, execution, result_state, display_detail,
                                     self.summaries, lambda name, path, state, **metadata:
                                     self.log_tool(name, path, state, call_id=call_id,
                                              detail=log_detail,
                                              arguments_hash=tool_arguments_hash(call.function.arguments),
                                              result_hash=result_hash,
                                              side_effect=side_effect,
                                              **dedup_metadata, **metadata, **activity_metadata))
            self.summaries[-1].update(autonomy_tool_refs(activity_metadata))
            if 'lab_outputs' in activity_metadata:
                self.summaries[-1]['lab_outputs'] = activity_metadata['lab_outputs']
            self.result_summaries[call.id] = self.summaries[-1]
            self.result_call_ids[call.id] = call_id
            if (not self.autonomy and lab_job and state == '成功' and len(message.tool_calls) == 1
                    and 'job_id' in args and args.get('action', 'status') == 'status'
                    and (job := getattr(chat, 'lab_job', None)) and (current := job.snapshot()).get('job_id') == args['job_id']
                    and current['status'] in ('running', 'stopping')):
                # Completion arrives through the job notice; don't buy repeated status checks in this turn.
                self.waiting_for_job = self.force_text_only_reply = True
            if self.autonomy and chat.autonomy_should_yield and chat.autonomy_should_yield():
                chat.autonomy_interrupted = True
                chat.budget.settle(self.next_reservation, self.next_cfg, 0, 0, 0)
                self.final = 'Autonomous activity yielded after this step to let chat or a control action proceed.'
                break
        batch_rows = self.summaries[batch_summary_start:]
        if (self.autonomy and chat.glance_mode and step_all_glance_delivery and batch_rows
                and all(item.get('state') == '成功' for item in batch_rows)
                and (step_has_screen_delivery or self.mixed_sent_messages)
                and not step_explicit_continue and not chat.autonomy_interrupted
                and not chat.autonomy_step_limited and not self.pending_image_messages):
            # Delivery was acknowledged by the tools. Don't buy another inference just to say so.
            chat.budget.release_not_sent(self.next_reservation)
            chat.reply_displayed = True
            self.final = '这次的弹幕或聊天消息已送达。'
            return False
        return self._finish_tool_batch(step, batch_rows, batch_new_info, step_all_send_message, step_explicit_continue)

    def _finish_tool_batch(self, step, batch_rows, batch_new_info, step_all_send_message, step_explicit_continue):
        chat = self.chat
        if (not self.autonomy and not chat.user_stop.is_set() and not chat.autonomy_interrupted
                and not chat.autonomy_step_limited and not chat.reply_later_called
                and not chat.silent_chosen and not chat.turn_done
                and step_all_send_message and batch_rows
                and all(item.get('state') == '成功' for item in batch_rows)
                and not step_explicit_continue and self.mixed_sent_messages):
            # Supplement 3 / Item 7: a send_message-only batch that succeeded cleanly without
            # explicit done=false finishes naturally in this step instead of forcing a second inference.
            chat.turn_done = True
            chat.message_turn_done = True
        if batch_new_info:
            self.no_progress_batches = 0
        else:
            self.no_progress_batches += 1
        if (not self.autonomy and self.no_progress_batches >= 2 and self.no_progress_nudges < 2
                and step + 1 < self.max_steps and not chat.turn_done
                and not chat.user_stop.is_set() and not chat.autonomy_interrupted
                and not chat.autonomy_step_limited):
            self.loop_messages.append({'role': 'system',
                                  'content': prompts.text('chat.loop.no_progress')})
            self.no_progress_batches = 0
            self.no_progress_nudges += 1
        if chat.autonomy_interrupted or chat.autonomy_step_limited:
            self.pending_image_messages.clear()
            return False
        if (not self.autonomy and chat.turn_done and not chat.reply_later_called
                and self.lan_wrote_meanwhile(step)):
            steered = chat.claim_steer()
            if steered is not None:
                # Ticket 150: his done or silence was about her older messages; she has written since.
                chat.turn_done = False
                chat.message_turn_done = False
                chat.silent_chosen = False
                self.loop_messages.extend(self.pending_image_messages)
                self.pending_image_messages.clear()
                self.take_steer(steered)
                return True
        if not self.autonomy and (chat.turn_done or chat.user_stop.is_set()):
            if not self.mixed_sent_messages:
                if (chat.reply_later_called or chat.silent_chosen) and not chat.user_stop.is_set():
                    chat.reply_displayed = True
                    chat.budget.settle(self.next_reservation, self.next_cfg, 0, 0, 0)
                    self.final = ''
                    return False
                self.end_turn_here()  # raises; the handler below releases the reservation
            chat.budget.settle(self.next_reservation, self.next_cfg, 0, 0, 0)
            self.final = self.end_turn_here()
            return False
        self.loop_messages.extend(self.pending_image_messages)
        self.pending_image_messages.clear()
        steered = (chat.claim_steer() if not self.autonomy and callable(chat.claim_steer)
                   and step + 1 < self.max_steps else None)
        if steered is not None:
            self.take_steer(steered)
        return True

    def _finish_turn(self):
        chat = self.chat
        if not self.final and chat.reply_displayed and not self.autonomy:
            if not self.checkpoint_interrupted:
                chat.investigation.complete(self.request_id, self.checkpoint_resuming)
            return '', self.summaries
        if not self.final and not self.autonomy:
            chat.investigation.interrupt('step_limit', self.request_id, self.checkpoint_resuming)
            self.checkpoint_interrupted = True
            self.final = 'The tool-step limit for this request has been reached.'
            chat.output(self.final)
        if not self.autonomy and not self.checkpoint_interrupted:
            chat.investigation.complete(self.request_id, self.checkpoint_resuming)
        return self.final, self.summaries


def request_text_reply(chat, context, snapshots, request_id, *, autonomy, processing_batch):
    """Run a text-only turn and return the reply with unsettled provider usage."""
    messages, user = context.messages, context.user
    tool_schema = context.tool_schema
    calibration, image_tokens = context.calibration, context.image_tokens
    valid_transient = context.valid_transient
    has_user_uploaded_photo = context.has_user_uploaded_photo
    claim = getattr(chat, 'claim_prepared_input', None) if not autonomy else None
    reservation = request_id
    step = sent_bytes = 0

    def append_input(item):
        nonlocal has_user_uploaded_photo
        incoming = chat.accept_steer(item, request_id)
        has_user_uploaded_photo |= chat._message_has_image(incoming)
        prior, extra = user['content'], incoming['content']
        user['content'] = [
            *(prior if isinstance(prior, list) else [{'type': 'text', 'text': prior}]),
            *(extra if isinstance(extra, list) else [{'type': 'text', 'text': extra}])]
        context.refresh_input(messages, item, processing_batch)

    # Without the tool loop, allow one fresh draft before handing the
    # still-unsent expression back to Request Reply.
    for attempt in range(2):
        try:
            while callable(claim) and (prepared := claim()) is not None:
                append_input(prepared)
            if not autonomy and chat.user_stop.is_set():
                raise RequestNotSent('已停止：本轮没有发送模型请求。')
        except RequestNotSent:
            if reservation is not None:
                chat.budget.release_not_sent(reservation)
            raise
        def prepare(_cand_cfg):
            nonlocal step, sent_bytes
            step += 1
            sent_bytes = request_byte_size(messages)
            snapshots.tool_step(step, messages, tool_schema)
            return messages, sent_bytes

        role = 'glance' if chat.glance_mode else 'autonomy' if autonomy else 'peter'
        has_images = has_user_uploaded_photo or bool(valid_transient) or messages_have_images(messages)
        est_tokens = estimate_request_tokens(messages, calibration=calibration, image_tokens=image_tokens)
        response, active_cfg, _, reservation, sent_bytes, _ = chat.model_router.dispatch_step(
            chat, role=role, messages=messages, tools=None, initial_reservation=reservation,
            has_images=has_images, autonomy=autonomy, request_id=request_id,
            detail=False, message_output=False, prepare_messages=prepare, precomputed_tokens=est_tokens,
        )
        reply, prompt, completion, cached = response
        usage_status = usage_status_for(prompt, sent_bytes)
        steered = claim() if callable(claim) and not chat.user_stop.is_set() else None
        stopped = not autonomy and chat.user_stop.is_set()
        if steered is None and not stopped:
            reply = chat.separate_heart(reply)
            if not isinstance(reply, str) or (not reply.strip() and not (autonomy and chat.heart_note is not None)):
                try:
                    chat.budget.settle(
                        reservation, active_cfg, prompt, completion, cached,
                        input_bytes=sent_bytes, tolerate_over_bound=True,
                        usage_status=usage_status,
                    )
                except UserError:
                    raise EmptyReplyError('接口没有返回文字回复；本次保留预留费用。')
                raise EmptyReplyError('接口没有返回文字回复；本次已按实际用量结算。')
            break
        chat.budget.settle(reservation, active_cfg, prompt, completion, cached, input_bytes=sent_bytes,
                           tolerate_over_bound=True, usage_status=usage_status)
        if steered is not None:
            append_input(steered)
        if stopped:
            raise ModelStopped(identity_text('已停止：{character_name} 这一轮还没有发出消息。', chat.cfg))
        if attempt:
            raise RequestFailed('已保留补充，没有发送旧回复。')
        reservation = None
    return reply, (reservation, prompt, completion, cached, sent_bytes, usage_status, active_cfg)
