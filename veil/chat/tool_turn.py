"""Execute the model and tool steps of a single chat turn."""
from contextlib import suppress
from dataclasses import replace
from functools import partial
from itertools import count
import json
import time

from veil import prompts
from veil.chat import delivery as chat_delivery, tool_schemas as chat_tools
from veil.chat.attachment_utils import register_tool_captures
from veil.chat.bubble_split import _filter_delivered_restatement, join_reply_continuation
from veil.tools.tool_facts import LOOP_DEDUP_TOOLS, autonomous_receipt_metadata, record_tool_activity
from veil.tools.tool_activity import mcp_tool_fact_metadata, tool_activity_metadata, visible_tool_timeline
from veil.chat.mcp_turn import PRIVATE_PRINT_TOOLS
from veil.chat.request_context import (
    OMITTED_RESULT, ToolRequestContext, assistant_retry_turn, copy_reasoning, empty_memory_notice,
    message_field, raw_tool_call_text_format, reasoning_field_for,
)
from veil.chat.stickers import sticker_write_requested
from veil.core.agent_types import (
    BudgetExceeded, ChatOutput, EmptyReplyError, ModelStopped, RequestFailed, RequestNotSent, TooLong,
    UserError, _ToolExecution, identity_text, now,
)
from veil.core.facts import (
    autonomy_tool_refs, decode_tool_arguments, request_byte_size, stable_hash, tool_arguments_hash,
)
from veil.persona.background import append_context_log
from veil.system.request_snapshots import TurnSnapshots, record_turn_step, record_relationship_selection
from veil.tools.tool_access import WINDOWS_WRITES, replay_has_side_effect
from veil.tools.host_turn import current_execution_task, execution_task
from veil.tools.job_control import is_live_job_poll
from veil.tools.tool_aliases import alias_system_messages

LIMIT_MESSAGE = 'The tool-step limit for this request has been reached.'
LENGTH_STOP_MESSAGE = '模型回复达到输出上限，结果不完整。'
BUDGET_REFUSAL = 'Continuing would exceed the spending limit.'
BUDGET_STOP = 'The spending limit for this request has been reached; no further tools ran.'
INDIVIDUAL_RECEIPT = frozenset({'stickers', 'life_record', 'thought', 'set_next_wake', 'set_wake_rhythm'})
LOOP_MESSAGE_TOOLS = frozenset({'send_message', 'stay_silent', 'reply_later'})


def _confirm_delivery(chat, turn, request_id, model_messages, shown_thoughts):
    if chat.turn is not turn:
        return
    if not turn.autonomy or (chat.bg and chat.bg.run_id and not chat.bg.is_glance):
        chat.pending_approvals.confirm_delivery(model_messages)
        with suppress(UserError):
            chat.user_notices.confirm_delivery(model_messages)
    receive = getattr(chat.memory, 'receive_recall', None)
    if callable(receive) and isinstance(received := receive(request_id), dict):
        turn.record_memory_receipt(request_id, received)
    if shown_thoughts:
        with suppress(OSError, UserError):
            chat.thoughts.confirm_shown(*shown_thoughts)


def _refresh_input(chat, initial, processing_batch, messages, steered):
    record = partial(chat_delivery.record_processing, chat, processing_batch, 'pending') if processing_batch else None
    initial.refresh_input(messages, steered, history=chat.history, background=chat.cfg.background,
                          recall_id=initial.recall_id, record_pending=record)


def _remember_trim(chat, note):
    if note and not chat.trim_noted:
        chat.trim_noted, chat.trim_note = True, note


class TurnInput:
    """Merge a follow-up into the active request and commit previews only after acceptance."""

    def __init__(self, chat, initial, request_id, processing_batch):
        self.initial, self.request_id, self.turn = initial, request_id, chat.turn
        self.cfg, self.tools_enabled = chat.cfg, chat.tool_mode
        self.stopped = chat.user_stop.is_set
        self.should_yield = chat.bg.should_yield if self.turn.autonomy and chat.bg else None
        self._claim, self._pending = chat.claim_steer, chat.steer_pending
        self.accept = partial(chat_delivery.accept_steer, chat)
        self.commit = partial(chat_delivery.commit_steer, chat)
        self.cancel_later = partial(chat_delivery.pending_reply_later_context, chat, cancel=True)
        self.refresh_input = partial(_refresh_input, chat, initial, processing_batch)
        self.degrade_photo = chat._degrade_oldest_history_photo
        self.pending_steer = None

    def pending(self):
        return bool(self._claim and self._pending and self._pending())

    def claim(self, *, wait=True):
        if self._claim:
            return self._claim() if wait else self._claim(wait=False)

    def commit_preview(self):
        if self.pending_steer is not None:
            self.commit(self.pending_steer, self.request_id)
            self.pending_steer = None

    def merge(self, messages, steered):
        if getattr(steered, 'action', None) == 'request_reply':
            self.turn.force_reply = True
            text = '\n\n'.join(filter(None, (
                identity_text('{user_name} pressed Request Reply: she wants an actual reply now. reply_later is unavailable.', self.cfg),
                self.cancel_later())))
            messages.append({'role': 'system', 'content': text})
        else:
            if self.turn.autonomy:
                if not self.turn.reply_later_batch:
                    notice = identity_text(prompts.text('autonomy.incoming_chat'), self.cfg)
                    messages.append({'role': 'system', 'content': notice})
                self.turn.reply_later_batch, self.turn.reply_later_called = steered.message_id, False
                self.pending_steer = steered
            incoming = self.accept(steered, self.request_id, defer=self.turn.autonomy)
            if messages[-1].get('role') == 'user':
                prior, extra = messages[-1]['content'], incoming['content']
                incoming['content'] = (prior + '\n' + extra if self.tools_enabled and isinstance(prior, str) and isinstance(extra, str)
                                       else [*(prior if isinstance(prior, list) else [{'type': 'text', 'text': prior}]),
                                             *(extra if isinstance(extra, list) else [{'type': 'text', 'text': extra}])])
                messages[-1] = incoming
            else:
                messages.append(incoming)
            if not self.turn.autonomy:
                self.refresh_input(messages, steered)
            if not self.tools_enabled:
                self.initial.refit_plain_input(messages, self.degrade_photo)
                self.turn.projected_heart = self.initial.projected_heart
        self.turn.reply_displayed = False

class ToolCalls:
    """Resolve, classify and record calls against this turn's offered tools."""

    def __init__(self, chat, turn, request_id, retry_of_request_id):
        self.request_id, self.retry_of_request_id = request_id, retry_of_request_id
        self.autonomy = turn.autonomy
        self.regeneration_parent = None if turn.autonomy else turn.regeneration_parent_message_id
        self.run_id = chat.bg.run_id if turn.autonomy and chat.bg else None
        self.store, self.cfg = chat.store, chat.cfg
        self.publish = getattr(chat, 'publish_timeline', None)
        self.monitor = chat.runtime_monitor
        self.preview_summary = getattr(chat.tools, 'preview_summary', None)
        self.mcp = chat.mcp_services
        self.schemas = partial(chat_tools.tool_schemas, chat)
        self.resolve = partial(chat_tools._resolve_tool_name, chat)
        self.execute = partial(chat_tools._execute_tool_call, chat)
        self.trace = partial(chat_tools._trace, chat)
        self.internal_note = partial(chat_tools._internal_note, chat)
        self.capture = partial(register_tool_captures, chat)
        self.record_result = partial(chat_tools._record_tool_result, chat)
        self.refresh_capabilities = partial(chat_tools._refresh_request_capabilities, chat, include_names=False)
        self.long_tasks = chat.long_tasks
        self.replay_rows = []
        task = self.long_tasks.read() if turn.autonomy else None
        self.replay_task_id = task['task_id'] if task and task.get('status') == 'active' else None
        self.execution_task_id = current_execution_task() or self.replay_task_id or retry_of_request_id or request_id

    def record(self, offered, name, path, state, call_id=None, detail=None, **metadata):
        observe_runtime = metadata.pop('_observe_runtime', True)
        path = path if isinstance(path, str) else name
        metadata['execution_task_id'] = self.execution_task_id
        canonical = self.resolve(name, offered) or name
        row = record_tool_activity(
            self.store, self.cfg.id, self.request_id, name, path, state, canonical_name=canonical,
            retry_of_request_id=None if self.autonomy else self.retry_of_request_id,
            regeneration_parent=self.regeneration_parent,
            autonomy_run_id=self.run_id, autonomous=self.autonomy,
            call_id=call_id, detail=detail, stamp=now(), metadata=metadata,
            result_limit=(self.cfg.tools or {}).get('max_result_bytes', 8192))
        if row.get('side_effect'):
            self.replay_rows.append(row)
        if row['canonical_name'] == 'mcp__printer__print_note' and (publish := self.publish):
            for receipt in visible_tool_timeline([row], ''):
                publish(receipt)
        if observe_runtime and self.monitor and state != '进行中':
            receipt = (f'{"receipt" if self.autonomy else "foreground"}:{self.request_id}:{call_id}'
                       if call_id and not self.replay_task_id and (self.autonomy or row.get('foreground_unknown')) else None)
            self.monitor.observe_tool(canonical, state, receipt=receipt, **metadata)

    def preview(self, call, canonical_name):
        checkpoint_name = canonical_name or call.function.name
        mcp_name = next((n for n in (checkpoint_name, call.function.name) if n.startswith('mcp__')), None)
        args = {}
        try:
            args = decode_tool_arguments(call.function.arguments) or {}
            summary = self.preview_summary(canonical_name, args) if self.preview_summary and canonical_name not in (None, 'send_message') else call.function.name
        except (ValueError, TypeError, AttributeError):
            summary = call.function.name
        return args, summary if isinstance(summary, str) else call.function.name, checkpoint_name, (
            self.mcp.needs_checkpoint(mcp_name, args) if mcp_name else None)


class ModelSteps:
    """Reserve the next step and keep fallback routing within the wake budget."""

    def __init__(self, chat, initial, request_id, kind):
        self.role, self.tools_enabled = initial.role, chat.tool_mode
        self.aliases, self.groups = chat.tool_aliases, tuple(chat.tool_groups or ())
        self.snapshots = TurnSnapshots(initial, request_id, kind, write_step=partial(record_turn_step, chat),
                                       write_relationship=partial(record_relationship_selection, chat))
        self.confirm_delivery = partial(_confirm_delivery, chat, chat.turn, request_id)
        self.trim_note = chat.trim_note if chat.trim_noted else ''
        self.remember_trim = partial(_remember_trim, chat)
        self.budget = chat.budget
        self.routing = chat.model_router.turn
        self.plan = chat.model_router.planning_output
        self.fits = partial(chat.model_router.wake_tool_route_fits, chat)
        self.dispatch = partial(chat.model_router.dispatch_step, chat)
        self.notices = chat.user_notices.chat_context

    def transform(self, messages):
        return alias_system_messages(messages, self.aliases, self.groups) if self.tools_enabled else messages

    def reserve(self, base_cfg, messages, tools):
        override = getattr(self.routing, 'override', None)
        if isinstance(override, dict) and isinstance(override.get('provider'), dict):
            base_cfg = replace(base_cfg, provider=dict(override['provider']), provider_name=override.get('channel') or base_cfg.provider_name)
        cfg = replace(base_cfg, max_output_tokens=base_cfg.tools.get('max_output_tokens', base_cfg.max_output_tokens)) if tools is not None else base_cfg
        return self.budget.reserve(self.plan(cfg, self.role, tool_turn=self.tools_enabled),
                                   messages=messages, tools=tools)[0]

    def wake_fits(self, role_id, run_id, run_cap, cfg, estimated, messages, offered):
        room = run_cap - self.budget.wake_cost(role_id, run_id)
        minimum = self.budget.estimate_reserve_amount(replace(cfg, max_output_tokens=1), estimated_input_tokens=estimated)
        return room > 0 and (room >= minimum or self.fits(self.transform(messages), offered, room))


def start_tool_turn(chat, initial, request_id, processing_batch, checkpoint_goal, retry_of_request_id, kind):
    turn = chat.turn
    enabled = chat.tool_mode
    calls = ToolCalls(chat, turn, request_id, retry_of_request_id)
    inputs = TurnInput(chat, initial, request_id, processing_batch)
    model = ModelSteps(chat, initial, request_id, kind)
    execution = ToolTurn(
        turn, initial, calls, inputs, model, checkpoint_goal, chat.investigation,
        history_events=chat.history_events, output=chat_delivery.turn_output(chat, turn.autonomy),
        limits=chat_tools._tool_step_limits(chat, turn.autonomy) if enabled else (None, 0, float('inf')))
    if enabled:
        chat_tools._tick_expanded_groups(chat, turn.autonomy)
    return execution


class ToolTurn:
    """Own the live tool request context and continuation state for one turn."""

    def __init__(self, turn, initial, calls, inputs, model, checkpoint_goal, investigation, *,
                 history_events, output, limits):
        self.turn, self.initial, self.request_id = turn, initial, calls.request_id
        self.calls, self.inputs, self.model = calls, inputs, model
        self.autonomy, self.tools_enabled = turn.autonomy, model.tools_enabled
        self.cfg, self.investigation, self.checkpoint_goal = calls.cfg, investigation, checkpoint_goal
        self.output = output
        retry_of_request_id = calls.retry_of_request_id
        self.checkpoint_resuming = not self.autonomy and bool(retry_of_request_id) and investigation.resumes(retry_of_request_id)
        self.summaries = turn.tool_summaries
        self.replay_guard = self.investigation.tool_replay_guard(
            autonomy=self.autonomy, checkpoint_resuming=self.checkpoint_resuming, history_events=history_events,
            regeneration_parent_message_id=None if self.autonomy else self.turn.regeneration_parent_message_id,
            retry_of_request_id=retry_of_request_id, task_id=self.calls.replay_task_id,
            current_rows=self.calls.replay_rows, model_switched=lambda: self.model_switched)
        self.turn.trace_request_id, self.turn.trace_started = self.request_id, time.monotonic()
        self.context = ToolRequestContext(
            initial.messages, len(initial.head), len(initial.history), initial.cfg.provider, initial.observed_ratio,
            degrade_photo=self.inputs.degrade_photo, cfg=self.cfg, log_tool=self.log_tool,
            trim_note=model.trim_note)
        self.loop_messages = self.context.loop_messages
        self.offered = None
        self.run_cap, self.autonomy_tool_limit, self.max_steps = limits
        self.active_cfg, self.final, self.continuation_prefix, self.shown_thoughts = initial.cfg, '', '', None
        self.checkpoint_interrupted = self.output_recovered = self.force_text_only_reply = self.model_switched = False
        self.snapshot_step_no = int(self.tools_enabled)
        self.autonomy_tool_steps = self.empty_retries = self.steer_sent_boundary = 0
        self.no_progress_batches = self.no_progress_nudges = self.empty_memory_notices_omitted = 0
        self.mixed_sent_messages, self.loop_progress_seen, self.next_reservation = [], set(), self.request_id

    def log_tool(self, *args, **kwargs):
        self.calls.record(self.offered, *args, **kwargs)

    def _fit_context(self, offered):
        if (size := self.context.fit_old_tool_results(offered)) is None:
            self.context.fit_history(offered)
            size = self.context.request_size(offered)
        self.model.remember_trim(self.context.trim_note)
        return size

    def _log_step_context(self, offered, step, estimated_tokens, **extra):
        with suppress(OSError, UserError):
            append_context_log(self.calls.store, self.cfg.id, {
                'kind': 'tool_step_context', 'request_id': self.request_id, 'step': step, 'time': now(),
                'sent': True, 'usage_status': 'reported', 'finish_reason': '',
                'completion_tokens': None, 'cached_tokens': None, 'latency_seconds': None,
                'actual_input_tokens': None, 'actual_input_bytes': None,
                'last_actual_input_tokens': None, 'last_actual_input_bytes': None, 'local_limit_trigger': None,
                'empty_memory_notices_omitted': self.empty_memory_notices_omitted,
                'model': self.active_cfg.provider['model'], 'model_input_limit': self.active_cfg.provider['max_input_tokens'],
                'estimated_input_tokens': estimated_tokens,
                'tool_schema_bytes': len(json.dumps(offered or [], ensure_ascii=False).encode('utf-8')),
                **extra,
            })

    def _diagnostic(self, code, **fields):
        self.calls.store.append(f'{self.cfg.id}/memory/_agent/diagnostics.jsonl', {'time': now(), 'code': code, **fields})

    def _record_checkpoint(self, name, args, state, summary, result, side_effect, checkpoint_name, call_id):
        self.investigation.record(
            self.checkpoint_goal, self.request_id, name, args, state, summary, result,
            self.checkpoint_resuming, side_effect, checkpoint_name, call_id=call_id)

    def end_turn_here(self):
        if self.mixed_sent_messages:
            self.turn.reply_displayed = True
            return self.mixed_sent_messages[-1]
        raise RequestFailed(identity_text('已停止：{character_name} 这一轮还没有发出消息。', self.cfg))

    def _lan_wrote_meanwhile(self, step):
        return bool(not self.autonomy and not self.inputs.stopped()
                    and step + 1 < self.max_steps and self.inputs.pending())

    def take_steer(self, steered):
        self.inputs.merge(self.loop_messages, steered)
        self.steer_sent_boundary = len(self.mixed_sent_messages)

    def prepare_model_step(self, messages, model_messages, cfg):
        if callable(stage := getattr(self.initial.memory, 'stage_recall_attempt', None)):
            stage(messages, self.request_id)
        if self.initial.thought_offer:
            channel, content, ideas = self.initial.thought_offer
            self.shown_thoughts = (channel, ideas) if any(m.get('role') == 'system' and m.get('content') == content for m in messages) else None
        self.snapshot_step_no += 1
        self.model.snapshots.tool_step(self.snapshot_step_no, model_messages, self.offered, cfg)
        return request_byte_size(model_messages, self.offered)

    def _yielded(self, reason):
        if self.autonomy and self.inputs.should_yield and self.inputs.should_yield():
            self.turn.autonomy_interrupted, self.final = True, reason
            return True
        return False

    def interrupt(self, reason):
        if not self.autonomy and not self.checkpoint_interrupted:
            self.investigation.interrupt(reason, self.request_id, self.checkpoint_resuming)
            self.checkpoint_interrupted = True

    def _report_continuation_failure(self, reason):
        self.interrupt('output_limit')
        self.turn.record_stop_reason(self.request_id, reason)
        self.output(ChatOutput(reason, request_id=self.request_id, is_error=True))
        return self.continuation_prefix

    def reserve_next_step(self, step, *, text_only=False):
        tools = self.calls.schemas() if self.tools_enabled and not text_only and step + 1 < self.max_steps - 1 else None
        return self.model.reserve(self.active_cfg, self.loop_messages, tools)

    def try_reserve(self, step, *, text_only=False):
        try:
            self.next_reservation = self.reserve_next_step(step, text_only=text_only)
            return True
        except BudgetExceeded:
            return False

    def run(self):
        try:
            if self.tools_enabled:
                self.model.snapshots.step(1, self.initial.messages, self.initial.tool_schema, sent=False)
            with execution_task(self.calls.execution_task_id):
                for step in count():
                    if step > self.max_steps or (step == self.max_steps and not self.force_text_only_reply):
                        break
                    if step == 0 and not self.autonomy:
                        while (prepared := self.inputs.claim()) is not None:
                            self.take_steer(prepared)
                    if step > 0:
                        before = len(self.loop_messages)
                        self.loop_messages[:] = [m for m in self.loop_messages if not empty_memory_notice(m)]
                        self.empty_memory_notices_omitted += before - len(self.loop_messages)
                    if not self.autonomy and self.inputs.stopped():
                        self.interrupt('user_stop')
                        self.final = self.end_turn_here()
                        break
                    tool_limit_hit = self.tools_enabled and self.autonomy and self.autonomy_tool_steps >= self.autonomy_tool_limit
                    self.turn.autonomy_step_limited |= tool_limit_hit
                    if self._yielded('Autonomous activity stopped before this tool step.'):
                        break
                    self.text_only_recovery, self.force_text_only_reply = self.force_text_only_reply, False
                    offer_tools = (self.tools_enabled and step < self.max_steps - 1 and not tool_limit_hit
                                   and not self.turn.autonomy_cost_limited and not self.continuation_prefix and not self.text_only_recovery)
                    if offer_tools and self.autonomy and (steered := self.inputs.claim(wait=False)) is not None:
                        self.take_steer(steered)
                    self.offered = self.calls.schemas() if offer_tools else None
                    response = self._request_step(step)
                    if response is None or not self._handle_response(step, *response):
                        break
                if not self.final and not self.turn.reply_displayed and not self.autonomy and self.tools_enabled:
                    self.interrupt('step_limit')
                    self.final = LIMIT_MESSAGE
                    self.output(self.final)
                if not self.autonomy and not self.checkpoint_interrupted:
                    self.investigation.complete(self.request_id, self.checkpoint_resuming)
                return self.final
        finally:
            if self.next_reservation:
                self.model.budget.release_not_sent(self.next_reservation)
            if self.tools_enabled:
                self.model.snapshots.save_relationship()

    def _request_step(self, step):
        if step and not self.autonomy and (update := self.model.notices(jobs_only=True)):
            self.loop_messages.append({'role': 'system', 'content': update})
        self.calls.refresh_capabilities(self.loop_messages, self.offered)
        estimated = self._fit_context(self.offered) if self.tools_enabled else self.context.request_size(self.offered)
        if self.offered and self.run_cap is not None and self.calls.run_id:
            if not self.model.wake_fits(self.cfg.id, self.calls.run_id, self.run_cap, self.active_cfg, estimated,
                                        self.loop_messages, self.offered):
                self.turn.autonomy_cost_limited, self.offered = True, None
                self.calls.refresh_capabilities(self.loop_messages, None)
                estimated = self.context.request_size(None)
        try:
            hold, self.next_reservation = self.next_reservation, None
            response, step_cfg, sent_bytes, latency, model_messages, switched = self.model.dispatch(
                role=self.initial.role, messages=self.loop_messages, tools=self.offered, request_id=self.request_id,
                autonomy=self.autonomy, tool_turn=self.tools_enabled, precomputed_tokens=estimated, reservation=hold,
                previous_usage=(self.context.measured_tokens, self.context.measured_bytes),
                short_receipt=self.autonomy and self.text_only_recovery, transform_messages=self.model.transform, prepare_step=self.prepare_model_step)
        except TooLong:
            self._log_step_context(
                self.offered, step, estimated, sent=False, usage_status='preflight', finish_reason='',
                last_actual_input_tokens=self.context.measured_tokens, last_actual_input_bytes=self.context.measured_bytes,
                local_limit_trigger='local_preflight_after_tool_step' if step else 'local_preflight_before_first_model_call')
            if not self.tools_enabled or not step:
                raise
            self.turn.tool_stop_reason = '本轮上下文达到长度上限，已停止后续步骤。'
            if self.autonomy:
                self.final = self.turn.tool_stop_reason
            else:
                self.interrupt('context_limit')
                self.output(ChatOutput(self.turn.tool_stop_reason, request_id=self.request_id, is_error=True))
                self.final = self.continuation_prefix
                if not self.continuation_prefix:
                    self.turn.reply_displayed = True
            return None
        except ModelStopped:
            self.interrupt('user_stop')
            self.final = (self._report_continuation_failure('回复续接已中断，已保留此前生成的内容。')
                          if self.continuation_prefix and not self.inputs.stopped() else self.end_turn_here())
            return None
        except (KeyboardInterrupt, EOFError, RequestNotSent, BudgetExceeded, RequestFailed) as exc:
            if not self.continuation_prefix:
                raise
            self.final = self._report_continuation_failure(
                '回复续接已中断，已保留此前生成的内容。' if isinstance(exc, (KeyboardInterrupt, EOFError))
                else '回复续接未发送，已保留此前生成的内容。' if isinstance(exc, RequestNotSent) else str(exc))
            return None
        self.model_switched |= switched
        self.model.confirm_delivery(model_messages, self.shown_thoughts)
        if self.shown_thoughts:
            self.initial.thought_offer = self.shown_thoughts = None
        if step_cfg.provider != self.context.provider:
            self.context.set_provider(step_cfg.provider, self.model.budget.input_token_ratio(step_cfg))
        self.active_cfg = step_cfg
        message, prompt, completion, cached, *tail = response
        finish = tail[0] if tail else None
        if self.tools_enabled:
            self._log_step_context(
                self.offered, step, estimated, sent=True, usage_status=self.context.observe_usage(prompt, sent_bytes, self.offered),
                actual_input_tokens=prompt, actual_input_bytes=sent_bytes, completion_tokens=completion,
                cached_tokens=cached if isinstance(cached, int) else getattr(cached, 'tokens', None),
                finish_reason=finish or '', latency_seconds=latency)
        return message, prompt, completion, finish

    def _handle_response(self, step, message, prompt, completion, finish):
        from veil.tools.tools_agent import MAX_THOUGHT_CHARS
        if not self.autonomy:
            if self.inputs.stopped():
                self.final = self.end_turn_here()
                return False
            if not self.mixed_sent_messages and (
                    not self.tools_enabled or self.inputs.pending()):
                if (steered := self.inputs.claim()) is not None:
                    self.take_steer(steered)
                    if step + 1 >= self.max_steps:
                        raise RequestFailed('已保留补充，没有发送旧回复。')
                    self.next_reservation = self.reserve_next_step(step) if self.tools_enabled else None
                    self.continuation_prefix = ''
                    return True
                if self.inputs.stopped():
                    self.final = self.end_turn_here()
                    return False
        if self._yielded('Autonomous activity yielded after the model request to let chat or a control action proceed.'):
            return False
        if not self.tools_enabled:
            self.final = chat_delivery.separate_heart(self.turn, message)
            if not (isinstance(self.final, str) and (self.final.strip() or (self.autonomy and self.turn.has_private_update))):
                raise EmptyReplyError('接口没有返回文字回复。')
            return False
        self.inputs.commit_preview()
        field = reasoning_field_for(self.active_cfg.provider)
        reasoning = message_field(message, field)
        thought = reasoning.strip()[:MAX_THOUGHT_CHARS] if isinstance(reasoning, str) and reasoning.strip() else ''
        if thought and '<heart' not in reasoning.lower() and '</heart' not in reasoning.lower():
            self.calls.trace(thought, 'thought')
        if message.tool_calls:
            if finish == 'length':
                failed = 'The model reached its output limit, so this step did not run; previously confirmed operations were preserved.'
                if not self.output_recovered and step + 1 < self.max_steps:
                    try:
                        self.next_reservation = self.reserve_next_step(step)
                    except BudgetExceeded as exc:
                        self.turn.autonomy_budget_limited, self.turn.autonomy_budget_reason = self.autonomy, str(exc)
                    else:
                        self.output_recovered, self.turn.tool_stop_reason, self.final = True, '', ''
                        self.loop_messages.append({'role': 'system', 'content': prompts.text('chat.loop.output_recovery')})
                        self._diagnostic('tool_output_recovery', attempt=1, prompt_tokens=prompt, completion_tokens=completion, tool_count=len(message.tool_calls))
                        self.output('This step was too long, so no tool ran; the request is being shortened for one retry.')
                        return True
                self.final = self.turn.tool_stop_reason = failed
                self.interrupt('output_limit')
                self.output(failed)
                return False
            message.content = chat_delivery.separate_heart(self.turn, message.content)
            return self._execute_tool_calls(step, message)
        return self._handle_text(step, message, prompt, completion, finish, field)

    def _handle_text(self, step, message, prompt, completion, finish, field):
        content = message.content or ''
        if finish == 'length':
            self.turn.tool_stop_reason = LENGTH_STOP_MESSAGE
            if content.strip() or self.continuation_prefix or self.autonomy:
                short_wake = self.autonomy and self.initial.role != 'glance' and bool(message_field(message, field))
                if (content.strip() or short_wake) and not self.output_recovered and step + 1 < self.max_steps and self.try_reserve(step, text_only=True):
                    self.output_recovered, self.turn.tool_stop_reason = True, ''
                    if content.strip():
                        self.continuation_prefix = content
                        self.loop_messages.append(assistant_retry_turn(message, content, field))
                        inst = ('Your reply reached the output limit. Continue from the exact end of your previous '
                                'message without repeating its words. Finish the sentence and complete the reply; do not call tools in this continuation.')
                    else:
                        self.force_text_only_reply = True
                        inst = 'Finish briefly from the confirmed tool results. Do not use tools or claim unfinished work.'
                    self.loop_messages.append({'role': 'system', 'content': inst})
                    self._diagnostic('reply_output_continuation', attempt=1, prompt_tokens=prompt, completion_tokens=completion)
                    return True
                self.interrupt('output_limit')
                self.output(LENGTH_STOP_MESSAGE if self.autonomy else ChatOutput(LENGTH_STOP_MESSAGE, request_id=self.request_id, is_error=True))
                self.final = join_reply_continuation(self.continuation_prefix, content) if self.continuation_prefix else content
                if not self.final.strip() and not self.autonomy:
                    self.turn.reply_displayed = True
                return False
        if self.continuation_prefix:
            content, self.continuation_prefix, self.turn.tool_stop_reason = join_reply_continuation(self.continuation_prefix, content), '', ''
        content = chat_delivery.separate_heart(self.turn, content)
        empty = not self.autonomy and not content.strip() and not self.mixed_sent_messages
        flags_ok = not self.turn.reply_later_called and not self.turn.silent_chosen and not self.turn.interaction_reply_ids
        if empty and (self.turn.force_reply or flags_ok):
            if self.turn.force_reply and step + 1 < self.max_steps and self.try_reserve(step):
                self.loop_messages.extend((assistant_retry_turn(message, content, field), {'role': 'system', 'content': identity_text(
                    '{user_name} pressed Request Reply. This one request must produce actual message text. '
                    'reply_later is unavailable; write your reply directly before ending.', self.cfg)}))
                return True
            if not self.turn.force_reply or flags_ok:
                reasoning = message_field(message, field)
                self._diagnostic('empty_reply', attempt=self.empty_retries + 1, request_id=self.request_id, step=step,
                                 model=self.active_cfg.provider.get('model'), finish_reason=finish, prompt_tokens=prompt,
                                 completion_tokens=completion, reasoning_chars=len(reasoning) if isinstance(reasoning, str) else 0)
                if not self.empty_retries and self.try_reserve(step, text_only=True):
                    self.empty_retries, self.force_text_only_reply, self.turn.tool_stop_reason = 1, True, ''
                    self.output(identity_text('The model returned an empty reply ({character_name} did not choose silence); asking once more.', self.cfg))
                    return True
                raise RequestFailed(identity_text(f'模型返回了空内容，{{character_name}} 这一轮没有发出消息（不是他选择不回）。'
                                                  f'模型 {self.active_cfg.provider.get("model")}；详情在 '
                                                  f'data/{self.cfg.id}/memory/_agent/diagnostics.jsonl', self.cfg))
        if raw_format := raw_tool_call_text_format(content, self.model.aliases):
            self.final = self.turn.tool_stop_reason = '接口返回了无法识别的工具调用文本；这段内容未执行，请重试。'
            self._diagnostic('raw_tool_call_text', format=raw_format, request_id=self.request_id, step=step,
                             model=self.active_cfg.provider.get('model'), finish_reason=finish, content_chars=len(content))
            if not self.autonomy:
                if self.mixed_sent_messages:
                    self.turn.reply_displayed, self.final = True, self.mixed_sent_messages[-1]
                elif self.offered is None:
                    return self._stop_at_step_limit()
                else:
                    raise RequestFailed(self.final)
        else:
            self.final = content
            if not self.autonomy and not self.final.strip() and not self.turn.force_reply:
                self.turn.reply_displayed = True
            if not self.autonomy and self.mixed_sent_messages:
                sent_after = self.mixed_sent_messages[self.steer_sent_boundary:]
                filtered = _filter_delivered_restatement(self.final, sent_after)
                self.final = self.mixed_sent_messages[-1] if not filtered.strip() else filtered
                if self.final in sent_after:
                    self.turn.reply_displayed = True
        if not raw_format and self._lan_wrote_meanwhile(step):
            if (steered := self.inputs.claim() if self.try_reserve(step) else None) is not None:
                self.final = ''
                self.take_steer(steered)
                return True
            if self.inputs.stopped():
                self.final = self.end_turn_here()
                return False
        if step == self.max_steps - 1 and self.summaries:
            self.interrupt('step_limit')
            self.output(LIMIT_MESSAGE)
        elif self.text_only_recovery and step >= self.max_steps and self.summaries and not self.autonomy:
            self.interrupt('step_limit')
        return False

    def _stop_at_step_limit(self):
        self.interrupt('step_limit')
        self.final = self.turn.tool_stop_reason = LIMIT_MESSAGE
        self.output(self.final)
        return False

    def _run_batch_call(self, step, call_index, call, canonical_name, refusal, overflow, next_offered, unsent_reply):
        from veil.tools.tools_agent import display_call
        from veil.windows.windows_interaction import WINDOWS_DESKTOP_TOOL_NAMES
        sent_before = len(self.turn.sent_messages)
        refused = bool(refusal or (overflow and canonical_name != 'send_message'))
        call_id = f'{self.request_id}:{step}:{getattr(call, "id", None) or ("budget" if refusal else call_index)}'
        args, summary, cp_name, classified = self.calls.preview(call, canonical_name)
        if refusal:
            self.calls.trace(display_call(self.cfg, call.function.name, summary, '被拒绝', refusal), 'tool')
            self.log_tool(call.function.name, summary, '被拒绝', call_id=call_id, detail=refusal)
            if not self.autonomy:
                self._record_checkpoint(call.function.name, args if isinstance(args, dict) else {}, '被拒绝', summary, refusal, classified, cp_name, call_id)
            return False, False, unsent_reply
        explicit_continue = canonical_name == 'send_message' and isinstance(args, dict) and args.get('done') is False
        if cp_name in ('set_next_wake', 'set_wake_rhythm'):
            classified = True
        elif cp_name == 'stickers':
            classified = sticker_write_requested(args)
        elif cp_name in ('life_record', 'thought'):
            classified = isinstance(args, dict) and args.get('action') != 'list'
        private_print, private_thought = cp_name in PRIVATE_PRINT_TOOLS, cp_name == 'thought'
        bg_job = ((cp_name == 'long_task_status' and isinstance(args, dict) and ('job_id' in args or args.get('action') == 'list'))
                  or (cp_name == 'subagent' and isinstance(args, dict)))
        if bg_job:
            classified = args.get('action') in ('start', 'stop')
        record_inv = not (self.autonomy or private_print or private_thought or bg_job)
        side_effect = bool(classified if classified is not None else self.calls.long_tasks.is_side_effect(cp_name))
        replay_se = replay_has_side_effect(cp_name, classified)
        target = self.calls.long_tasks.checkpoint_target(cp_name, args, cp_name if cp_name in INDIVIDUAL_RECEIPT else summary)
        replay_block = overflow if refused else self.replay_guard(call.function.name, args, cp_name, replay_se, target)
        args_hash = tool_arguments_hash(call.function.arguments)
        if replay_block:
            execution = _ToolExecution(replay_block, '被拒绝', summary)
        else:
            self.log_tool(call.function.name, summary, '进行中', call_id=call_id, arguments_hash=args_hash, side_effect=side_effect,
                          task_id=self.calls.replay_task_id, **autonomous_receipt_metadata(cp_name, target, self.autonomy),
                          **mcp_tool_fact_metadata(canonical_name, call.function.name, {} if private_print else args, None, ''))
            if record_inv:
                self._record_checkpoint(call.function.name, args, '结果未知', summary, 'Tool execution started; its outcome was not recorded.', replay_se, cp_name, call_id)
            try:
                execution = self.calls.execute(call, self.request_id, f'{step}:{getattr(call, "id", None) or call_index}',
                                                          self.autonomy, self.offered, messages=self.loop_messages, canonical_name=canonical_name)
            except BaseException as exc:
                note = 'Private printer tool.' if private_print else self.calls.internal_note(call.function.name, exc, args)
                self.log_tool(call.function.name, summary, '结果未知' if side_effect else '出错', call_id=call_id, detail=note, side_effect=side_effect)
                if record_inv:
                    self._record_checkpoint(call.function.name, args, '结果未知', summary, note, replay_se, cp_name, call_id)
                raise
        if side_effect and execution.state == '出错' and (execution.outcome_unknown or (
                self.autonomy and cp_name not in WINDOWS_WRITES | {'hold', 'trace'})):
            execution = replace(execution, state='结果未确认')
        if record_inv and (not replay_block or refused):
            self._record_checkpoint(call.function.name, args, execution.state, execution.summary, execution.result, replay_se, cp_name, call_id)
        result_hash = stable_hash(execution.result)
        advances = tool_result_advances(self.loop_progress_seen, (canonical_name or call.function.name, args_hash), result_hash,
                                        execution, canonical_name, args, replay_se, bounded=self.max_steps != float('inf'))
        state, raw_result = execution.state, execution.result
        if canonical_name == 'send_message' and state == '成功' and self.turn.sent_messages:
            self.mixed_sent_messages.extend(self.turn.sent_messages[sent_before:])
        if state == '成功' and getattr(execution.result, 'capture_payload', None):
            execution = replace(execution, result=self.calls.capture(execution.result))
        reply_note = ''
        if unsent_reply and canonical_name == 'hold' and state == '成功':
            reply_note = identity_text("\n\nThe reply text you wrote alongside the tool call was not sent to {user_name}. "
                                       "In your final reply, answer {user_name}'s original question in full.", self.cfg)
            unsent_reply = False
        if overflow:
            display_detail, result_state = execution.result, execution.state
        else:
            display_detail, result_state = self.context.append_tool_result(call, execution, canonical_name or call.function.name, next_offered, reply_note=reply_note)
            self.model.remember_trim(self.context.trim_note)
        if private_print or bg_job:
            log_detail = display_detail = 'Private printer tool.' if private_print else execution.summary
        elif private_thought and state == '成功':
            log_detail = display_detail = 'Private thought updated or read.'
        else:
            desktop = canonical_name in WINDOWS_DESKTOP_TOOL_NAMES or canonical_name == 'browser'
            log_detail = (execution.activity_detail or ('Isolated public browser step.' if canonical_name == 'browser' else 'Windows desktop action completed.')) if desktop else execution.result
            if result_state == '结果过长':
                log_detail = display_detail
            if desktop and state != '成功' and (rt := str(execution.result or '').strip()[:400]) and rt not in str(log_detail or ''):
                log_detail = f'{log_detail} {rt}'
            if state != '成功' and execution.failure_detail:
                log_detail = execution.failure_detail
        meta = tool_activity_metadata(cp_name, call.function.name, args, raw_result, state, private=private_print or private_thought or bg_job)
        self.calls.record_result(
            call, execution, result_state, display_detail, self.summaries,
            lambda n, p, st, **m: self.log_tool(n, p, st, call_id=call_id, detail=log_detail, arguments_hash=args_hash, result_hash=result_hash, side_effect=side_effect, **m, **meta),
            canonical_name=canonical_name)
        self.summaries[-1].update(autonomy_tool_refs(meta))
        self.context.results[call.id] = self.summaries[-1], call_id
        return advances, explicit_continue, unsent_reply

    def _execute_tool_calls(self, step, message):
        if self.offered is None:
            return self._stop_at_step_limit()
        overflow = refusal = next_offered = None
        try:
            self.next_reservation = self.reserve_next_step(step)
        except BudgetExceeded as exc:
            self.turn.autonomy_budget_reason, self.turn.autonomy_budget_limited = str(exc), self.autonomy
            self.interrupt('budget_limit')
            refusal, self.final = BUDGET_REFUSAL, BUDGET_STOP
        else:
            assistant_record = message.model_dump(exclude_none=True)
            copy_reasoning(assistant_record, message, reasoning_field_for(self.active_cfg.provider))
            if not self.autonomy and step + 1 == self.max_steps - 1:
                self.loop_messages.append({'role': 'system', 'content': 'Tool steps are finished. Reply with confirmed results and say what is unfinished. No more tools.'})
            self.loop_messages.append(assistant_record)
            next_offered = None if step + 1 == self.max_steps - 1 else self.calls.schemas()
            placeholders = [{'role': 'tool', 'tool_call_id': c.id, 'content': OMITTED_RESULT} for c in message.tool_calls]
            self.loop_messages.extend(placeholders)
            can_report = self._fit_context(next_offered) <= self.context.limit
            del self.loop_messages[-len(placeholders):]
            if not can_report:
                overflow = self.turn.tool_stop_reason = '本轮工具结果仍超过输入长度上限；未执行的工具已停止。'
                self.interrupt('context_limit')
                next_offered = None
        batch_new_info = step_explicit_continue = False
        batch_start = len(self.summaries)
        names = [self.calls.resolve(c.function.name, self.offered) for c in message.tool_calls]
        unsent_reply = not (self.autonomy or self.initial.role == 'glance' or self.mixed_sent_messages) and bool((message.content or '').strip()) and 'send_message' not in names
        for idx, (call, cname) in enumerate(zip(message.tool_calls, names)):
            refused = bool(refusal or (overflow and cname != 'send_message'))
            if self.autonomy and not refused and self.autonomy_tool_steps >= self.autonomy_tool_limit:
                self.turn.autonomy_step_limited = True
                self.final = f'Autonomous activity reached the {self.autonomy_tool_limit}-tool-step limit for this run.'
                break
            if self.autonomy and not refused:
                self.autonomy_tool_steps += 1
            adv, cont, unsent_reply = self._run_batch_call(step, idx, call, cname, refusal, overflow, next_offered, unsent_reply)
            batch_new_info, step_explicit_continue = batch_new_info | adv, step_explicit_continue | cont
            if self._yielded('Autonomous activity yielded after this step to let chat or a control action proceed.'):
                break
        if refusal:
            self.output(self.final)
            return False
        if overflow:
            if not self.mixed_sent_messages:
                raise RequestFailed(overflow)
            self.turn.reply_displayed, self.final = True, self.mixed_sent_messages[-1]
            return False
        if not self.autonomy and self.inputs.stopped():
            self.final = self.end_turn_here()
            return False
        mixed, batch_rows = self.mixed_sent_messages, self.summaries[batch_start:]
        if (not self.autonomy and not self.turn.reply_later_called and not self.turn.silent_chosen and not self.turn.turn_done
                and all(n == 'send_message' for n in names) and batch_rows and all(r.get('state') == '成功' for r in batch_rows)
                and not step_explicit_continue and mixed):
            self.turn.turn_done = self.turn.message_turn_done = True
        self.no_progress_batches = 0 if batch_new_info else self.no_progress_batches + 1
        stop_reason = '工具结果反复没有变化，已暂停；已有进度保留。'
        if self.no_progress_batches >= 2 and not self.turn.turn_done and not self.turn.autonomy_interrupted and not self.inputs.stopped():
            if not self.autonomy and self.no_progress_nudges < 2 and step + 1 < self.max_steps:
                self.loop_messages.append({'role': 'system', 'content': prompts.text('chat.loop.no_progress')})
                self.no_progress_batches, self.no_progress_nudges = 0, self.no_progress_nudges + 1
            elif self.max_steps == float('inf') and (self.autonomy or self.no_progress_nudges >= 2):
                self.turn.tool_stop_reason, self.final = stop_reason, mixed[-1] if mixed else stop_reason
                self.interrupt('tool_failure')
                if mixed:
                    self.turn.reply_displayed = True
                    self.output(ChatOutput(stop_reason, request_id=self.request_id, is_error=True))
                return False
        if self.turn.autonomy_interrupted or self.turn.autonomy_step_limited:
            self.context.pending_image_messages.clear()
            return False
        if self.autonomy and self.initial.role == 'glance' and self.turn.turn_done and mixed:
            self.final = self.end_turn_here()
            return False
        if not self.autonomy and self.turn.turn_done and not self.turn.reply_later_called and self._lan_wrote_meanwhile(step):
            if (steered := self.inputs.claim()) is not None:
                self.turn.turn_done = self.turn.message_turn_done = self.turn.silent_chosen = False
                self.loop_messages.extend(self.context.pending_image_messages)
                self.context.pending_image_messages.clear()
                self.take_steer(steered)
                return True
        if not self.autonomy and self.turn.turn_done:
            if not mixed and (self.turn.reply_later_called or self.turn.silent_chosen):
                self.turn.reply_displayed, self.final = True, ''
                return False
            self.final = self.end_turn_here()
            return False
        self.loop_messages.extend(self.context.pending_image_messages)
        self.context.pending_image_messages.clear()
        if not self.autonomy and step + 1 < self.max_steps and (steered := self.inputs.claim()) is not None:
            self.take_steer(steered)
        return True


def tool_result_advances(seen, key, result_hash, execution, name, args, side_effect, *, bounded):
    delivered = execution.state == '成功' and name in LOOP_MESSAGE_TOOLS
    fingerprint = (key, result_hash, execution.state)
    fresh = fingerprint not in seen
    seen.add(fingerprint)
    return (fresh or delivered or (bounded and name not in LOOP_DEDUP_TOOLS)
            or (execution.state == '成功' and side_effect) or is_live_job_poll(name, args, execution.result))
