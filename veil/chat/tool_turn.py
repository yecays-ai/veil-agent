"""Execute the model and tool steps of a single chat turn without retaining Chat."""
from contextlib import suppress
from dataclasses import dataclass, replace
from functools import partial
from itertools import count
import json
import sys
import time
from typing import Any

from veil import prompts
from veil.chat import (
    delivery as chat_delivery, interactions as chat_interactions, reply_cadence as chat_cadence,
    tool_dispatch as chat_dispatch, tool_schemas as chat_tools,
)
from veil.chat.attachment_utils import register_tool_captures, voice_recording
from veil.chat.delivery import _filter_delivered_restatement, join_reply_continuation
from veil.chat.request_context import (
    OMITTED_RESULT, PRIVATE_PRINT_TOOLS, assistant_retry_turn, copy_reasoning, empty_memory_notice,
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
from veil.system.request_snapshots import TurnSnapshots, record_relationship_selection, record_turn_step
from veil.tools.host_turn import current_execution_task, execution_task
from veil.tools.job_control import is_live_job_poll
from veil.tools.tool_access import WINDOWS_WRITES, replay_has_side_effect
from veil.tools.tool_activity import (
    PRIVATE_BROWSER_RESULT, mcp_tool_fact_metadata, private_browser_tool, tool_activity_metadata, visible_tool_timeline,
)
from veil.tools.tool_aliases import alias_system_messages
from veil.tools.tool_facts import LOOP_DEDUP_TOOLS, autonomous_receipt_metadata, record_tool_activity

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
    if callable(recv := getattr(chat.memory, 'receive_recall', None)) and isinstance(received := recv(request_id), dict):
        turn.record_memory_receipt(request_id, received)
    if shown_thoughts:
        with suppress(OSError, UserError):
            chat.thoughts.confirm_shown(*shown_thoughts)


def _refresh_input(chat, context, processing_batch, messages, steered):
    rec = partial(chat_delivery.record_processing, chat, processing_batch, 'pending') if processing_batch else None
    context.refresh_input(
        messages, steered, history=chat.history, background=chat.cfg.background,
        recall_id=chat.turn.recall_request_id, record_pending=rec,
    )


def _remember_trim(chat, note):
    if note and not chat.trim_noted:
        chat.trim_noted, chat.trim_note = True, note


@dataclass(frozen=True)
class TurnDeps:
    """Narrow service collaborators required by ToolTurn (never holds Chat)."""
    cfg: Any
    store: Any
    budget: Any
    investigation: Any
    long_tasks: Any
    mcp_services: Any
    user_notices: Any
    user_stop: Any
    runtime_monitor: Any
    model_router: Any
    output: Any
    history_events: Any


@dataclass(frozen=True)
class TurnHooks:
    """Bound operational callbacks supplied by start_tool_turn."""
    schemas: Any
    resolve_tool: Any
    refresh_capabilities: Any
    execute_tool: Any
    trace: Any
    internal_note: Any
    record_tool_result: Any
    register_captures: Any
    accept_steer: Any
    commit_steer: Any
    finish_steer: Any
    pending_reply_later: Any
    refresh_input: Any
    confirm_delivery: Any
    record_voice_listen: Any
    remember_trim: Any
    dispatch_step: Any
    wake_tool_route_fits: Any
    degrade_photo: Any
    should_yield: Any
    wait_for_composer: Any
    claim_steer: Any
    steer_pending: Any
    publish_timeline: Any
    preview_summary: Any


@dataclass(frozen=True)
class TurnRunSpec:
    """Per-turn configuration, routing limits, and correlation identifiers."""
    request_id: str
    checkpoint_goal: Any
    retry_of_request_id: Any
    tools_enabled: bool
    tool_aliases: Any
    tool_groups: tuple
    run_id: Any
    initial_trim_note: str
    step_limits: tuple


def start_tool_turn(chat, context, request_id, processing_batch, checkpoint_goal, retry_of_request_id, kind):
    """Build an isolated ToolTurn with narrow collaborators; ToolTurn never retains Chat."""
    autonomy = chat.turn.autonomy
    if chat.tool_mode:
        chat_tools._tick_expanded_groups(chat, autonomy)
    snapshots = TurnSnapshots(
        context, request_id, kind,
        write_step=partial(record_turn_step, chat),
        write_relationship=partial(record_relationship_selection, chat),
    )
    deps = TurnDeps(
        cfg=chat.cfg, store=chat.store, budget=chat.budget, investigation=chat.investigation,
        long_tasks=chat.long_tasks, mcp_services=chat.mcp_services, user_notices=chat.user_notices,
        user_stop=chat.user_stop, runtime_monitor=chat.runtime_monitor, model_router=chat.model_router,
        output=chat_delivery.turn_output(chat, autonomy), history_events=chat.history_events,
    )
    hooks = TurnHooks(
        schemas=partial(chat_tools.tool_schemas, chat),
        resolve_tool=partial(chat_tools._resolve_tool_name, chat),
        refresh_capabilities=partial(chat_tools._refresh_request_capabilities, chat, include_names=False),
        execute_tool=partial(chat_dispatch._execute_tool_call, chat),
        trace=partial(chat_dispatch._trace, chat),
        internal_note=partial(chat_dispatch._internal_note, chat),
        record_tool_result=partial(chat_dispatch._record_tool_result, chat),
        register_captures=partial(register_tool_captures, chat),
        accept_steer=partial(chat_delivery.accept_steer, chat),
        commit_steer=partial(chat_delivery.commit_steer, chat),
        finish_steer=partial(chat_delivery.finish_steer, chat),
        pending_reply_later=partial(chat_cadence.pending_reply_later_context, chat),
        refresh_input=partial(_refresh_input, chat, context, processing_batch),
        confirm_delivery=partial(_confirm_delivery, chat, chat.turn, request_id),
        record_voice_listen=partial(chat_interactions.record_character_voice_listen, chat),
        remember_trim=partial(_remember_trim, chat),
        dispatch_step=partial(chat.model_router.dispatch_step, chat),
        wake_tool_route_fits=partial(chat.model_router.wake_tool_route_fits, chat),
        degrade_photo=chat._degrade_oldest_history_photo,
        should_yield=chat.bg.should_yield if autonomy and chat.bg else None,
        wait_for_composer=chat.wait_for_composer, claim_steer=chat.claim_steer, steer_pending=chat.steer_pending,
        publish_timeline=getattr(chat, 'publish_timeline', None),
        preview_summary=getattr(chat.tools, 'preview_summary', None),
    )
    spec = TurnRunSpec(
        request_id=request_id, checkpoint_goal=checkpoint_goal, retry_of_request_id=retry_of_request_id,
        tools_enabled=chat.tool_mode, tool_aliases=chat.tool_aliases, tool_groups=tuple(chat.tool_groups or ()),
        run_id=chat.bg.run_id if autonomy and chat.bg else None,
        initial_trim_note=chat.trim_note if chat.trim_noted else '',
        step_limits=chat_tools._tool_step_limits(chat, autonomy) if chat.tool_mode else (None, 0, float('inf')),
    )
    return ToolTurn(context=context, turn=chat.turn, snapshots=snapshots, deps=deps, hooks=hooks, spec=spec)


class ToolTurn:
    """Own the live tool-turn execution loop over a unified TurnContext, isolated from Chat."""

    def __init__(self, *, context, turn, snapshots, deps: TurnDeps, hooks: TurnHooks, spec: TurnRunSpec):
        self.context, self.turn, self.snapshots = context, turn, snapshots
        self.deps, self.hooks, self.spec = deps, hooks, spec
        self.cfg, self.store, self.budget = deps.cfg, deps.store, deps.budget
        self.investigation, self.long_tasks, self.mcp_services = deps.investigation, deps.long_tasks, deps.mcp_services
        self.user_notices, self.user_stop, self.runtime_monitor = deps.user_notices, deps.user_stop, deps.runtime_monitor
        self.model_router, self.output = deps.model_router, deps.output
        self.autonomy, self.tools_enabled = turn.autonomy, spec.tools_enabled
        self.tool_aliases, self.tool_groups, self.run_id = spec.tool_aliases, spec.tool_groups, spec.run_id
        self.request_id, self.checkpoint_goal, self.retry_of_request_id = (
            spec.request_id, spec.checkpoint_goal, spec.retry_of_request_id,
        )
        self.should_yield, self.wait_for_composer = hooks.should_yield, hooks.wait_for_composer
        self._claim, self._pending = hooks.claim_steer, hooks.steer_pending
        self.publish_timeline, self.preview_summary, self._degrade_photo = (
            hooks.publish_timeline, hooks.preview_summary, hooks.degrade_photo,
        )
        self._schemas, self._resolve_tool, self._refresh_capabilities = (
            hooks.schemas, hooks.resolve_tool, hooks.refresh_capabilities,
        )
        self._execute_tool, self._trace, self._internal_note = hooks.execute_tool, hooks.trace, hooks.internal_note
        self._record_tool_result, self._register_captures = hooks.record_tool_result, hooks.register_captures
        self._accept_steer, self._commit_steer, self._pending_reply_later = (
            hooks.accept_steer, hooks.commit_steer, hooks.pending_reply_later,
        )
        self._refresh_input, self._confirm_delivery_fn, self._remember_trim = (
            hooks.refresh_input, hooks.confirm_delivery, hooks.remember_trim,
        )
        self._dispatch_step, self._wake_tool_route_fits = hooks.dispatch_step, hooks.wake_tool_route_fits

        self.regeneration_parent = None if self.autonomy else turn.regeneration_parent_message_id
        task = self.long_tasks.read() if self.autonomy else None
        self.replay_task_id = task['task_id'] if task and task.get('status') == 'active' else None
        self.execution_task_id = (
            current_execution_task() or self.replay_task_id or self.retry_of_request_id or self.request_id
        )
        self.replay_rows, self.summaries = [], turn.tool_summaries
        self.checkpoint_resuming = (
            not self.autonomy and bool(self.retry_of_request_id)
            and self.investigation.resumes(self.retry_of_request_id)
        )
        self.replay_guard = self.investigation.tool_replay_guard(
            autonomy=self.autonomy, checkpoint_resuming=self.checkpoint_resuming, history_events=deps.history_events,
            regeneration_parent_message_id=self.regeneration_parent, retry_of_request_id=self.retry_of_request_id,
            task_id=self.replay_task_id, current_rows=self.replay_rows, model_switched=lambda: self.model_switched,
        )
        turn.trace_request_id, turn.trace_started = self.request_id, time.monotonic()
        context.bind_tool_loop(
            degrade_photo=hooks.degrade_photo, log_tool=self.log_tool, trim_note=spec.initial_trim_note,
        )
        self.messages = context.messages
        current_voices = [(row.get('message_id'), row['media']['id']) for row in context.rows
                          if isinstance(row.get('message_id'), str) and isinstance(row.get('media'), dict)
                          and row['media'].get('kind') == 'voice' and isinstance(row['media'].get('id'), str)]
        for message in self.messages:
            if message.get('role') == 'user' and isinstance(content := message.get('content'), list):
                sent = [(message_id, media_id) for message_id, media_id in current_voices
                        if any(isinstance(part, dict) and part.get('type') == 'media_reference' and part.get('id') == media_id
                               for part in content)]
                if sent:
                    message['_voice_delivery'] = sent
        self.run_cap, self.autonomy_tool_limit, self.max_steps = spec.step_limits
        self.offered = self.shown_thoughts = self.pending_steer = None
        self.active_cfg, self.final, self.continuation_prefix = context.cfg, '', ''
        self.checkpoint_interrupted = self.output_recovered = self.force_text_only_reply = self.model_switched = False
        self.snapshot_step_no, self.autonomy_tool_steps, self.steer_sent_boundary = int(self.tools_enabled), 0, 0
        self.no_progress_batches = self.no_progress_nudges = self.empty_memory_notices_omitted = 0
        self.mixed_sent_messages, self.loop_progress_seen, self.next_reservation = [], set(), self.request_id

    def _transform(self, messages):
        return alias_system_messages(messages, self.tool_aliases, self.tool_groups) if self.tools_enabled else messages

    def log_tool(self, name, path, state, call_id=None, detail=None, **metadata):
        observe = metadata.pop('_observe_runtime', True)
        metadata['execution_task_id'] = self.execution_task_id
        if self.turn.steered_message_ids:
            metadata['chat_message_ids'] = list(self.turn.steered_message_ids)
            metadata['chat_elapsed'] = round(time.monotonic() - self.turn.trace_started, 1)
        canonical = self._resolve_tool(name, self.offered) or name
        row = record_tool_activity(
            self.store, self.cfg.id, self.request_id, name, path if isinstance(path, str) else name, state,
            canonical_name=canonical, retry_of_request_id=None if self.autonomy else self.retry_of_request_id,
            regeneration_parent=self.regeneration_parent, autonomy_run_id=self.run_id, autonomous=self.autonomy,
            call_id=call_id, detail=detail, stamp=now(), metadata=metadata, result_limit=(self.cfg.tools or {}).get('max_result_bytes', 8192))
        if row.get('side_effect'):
            self.replay_rows.append(row)
        if row['canonical_name'] == 'mcp__printer__print_note' and callable(self.publish_timeline):
            for receipt in visible_tool_timeline([row], ''):
                self.publish_timeline(receipt)
        if observe and self.runtime_monitor and state != '进行中':
            receipt = (
                f'{"receipt" if self.autonomy else "foreground"}:{self.request_id}:{call_id}'
                if call_id and not self.replay_task_id and (self.autonomy or row.get('foreground_unknown')) else None
            )
            self.runtime_monitor.observe_tool(canonical, state, receipt=receipt, **metadata)

    def _fit_context(self, offered):
        if (size := self.context.fit_old_tool_results(offered)) is None:
            self.context.fit_history(offered)
            size = self.context.request_size(offered)
        self._remember_trim(self.context.trim_note)
        return size

    def _log_step_context(self, offered, step, estimated_tokens, **extra):
        defaults = dict.fromkeys(('completion_tokens', 'cached_tokens', 'latency_seconds', 'actual_input_tokens', 'actual_input_bytes',
                                  'last_actual_input_tokens', 'last_actual_input_bytes', 'local_limit_trigger'))
        with suppress(OSError, UserError):
            append_context_log(self.store, self.cfg.id, {
                'kind': 'tool_step_context', 'request_id': self.request_id, 'step': step, 'time': now(), 'sent': True,
                'usage_status': 'reported', 'finish_reason': '', 'empty_memory_notices_omitted': self.empty_memory_notices_omitted,
                'model': self.active_cfg.provider['model'], 'model_input_limit': self.active_cfg.provider['max_input_tokens'],
                'estimated_input_tokens': estimated_tokens, 'tool_schema_bytes': len(json.dumps(offered or [], ensure_ascii=False).encode('utf-8')),
                **defaults, **extra,
            })

    def _diagnostic(self, code, **fields):
        self.store.append(f'{self.cfg.id}/memory/_agent/diagnostics.jsonl', {'time': now(), 'code': code, **fields})

    def _record_checkpoint(self, name, args, state, summary, result, side_effect, cp_name, call_id):
        self.investigation.record(
            self.checkpoint_goal, self.request_id, name, args, state, summary,
            result, self.checkpoint_resuming, side_effect, cp_name, call_id=call_id,
        )

    def _end_turn_here(self):
        if self.mixed_sent_messages:
            self.turn.reply_displayed = True
            return self.mixed_sent_messages[-1]
        raise RequestFailed(identity_text('已停止：{character_name} 这一轮还没有发出消息。', self.cfg))

    def _steer_pending(self):
        return bool(self._claim and self._pending and self._pending())

    def _claim_steer(self, *, wait=True):
        if self._claim:
            return self._claim() if wait else self._claim(wait=False)

    def _lan_wrote_meanwhile(self, step):
        return bool(not self.autonomy and not self.user_stop.is_set() and step + 1 < self.max_steps and self._steer_pending())

    def _take_steer(self, steered):
        if getattr(steered, 'action', None) == 'request_reply':
            self.turn.force_reply = self.turn.requested_reply = True
            text = '\n\n'.join(filter(None, (identity_text('{user_name} pressed Request Reply: she wants an actual reply now. reply_later is unavailable.', self.cfg),
                                             self._pending_reply_later())))
            self.messages.append({'role': 'system', 'content': text})
        else:
            if self.autonomy:
                self.hooks.finish_steer(self.request_id)
                self.turn.trace_started = time.monotonic()
                if not self.turn.reply_later_batch:
                    self.messages.append({'role': 'system', 'content': identity_text(prompts.text('autonomy.incoming_chat'), self.cfg)})
                self.turn.reply_later_batch, self.turn.reply_later_called, self.pending_steer = steered.message_id, False, steered
            incoming = self._accept_steer(steered, self.request_id, defer=self.autonomy)
            if self.messages[-1].get('role') == 'user':
                prior, extra = self.messages[-1]['content'], incoming['content']
                incoming['content'] = (prior + '\n' + extra if self.tools_enabled and isinstance(prior, str) and isinstance(extra, str)
                                       else [*(prior if isinstance(prior, list) else [{'type': 'text', 'text': prior}]),
                                             *(extra if isinstance(extra, list) else [{'type': 'text', 'text': extra}])])
                self.messages[-1] = incoming
            else:
                self.messages.append(incoming)
            if not self.autonomy:
                self._refresh_input(self.messages, steered)
            if not self.tools_enabled:
                self.context.refit_plain_input(self.messages, self._degrade_photo)
                self.turn.projected_heart = self.context.projected_heart
        self.turn.reply_displayed, self.steer_sent_boundary = False, len(self.mixed_sent_messages)

    def _prepare_model_step(self, messages, model_messages, cfg):
        if callable(stage := getattr(self.context.memory, 'stage_recall_attempt', None)):
            stage(messages, self.request_id)
        if self.context.thought_offer:
            channel, content, ideas = self.context.thought_offer
            self.shown_thoughts = (channel, ideas) if any(m.get('role') == 'system' and m.get('content') == content for m in messages) else None
        self.snapshot_step_no += 1
        steered_ids = self.turn.steered_message_ids
        if self.pending_steer is not None and self.context.role != 'glance':
            steered_ids = tuple(row['message_id'] for row in chat_delivery._steer_events(self.pending_steer) if row.get('message_id'))
        self.snapshots.tool_step(self.snapshot_step_no, model_messages, self.offered, cfg, message_ids=steered_ids or None)
        return request_byte_size(model_messages, self.offered)

    def _confirm_delivery(self, model_messages):
        self._confirm_delivery_fn(model_messages, self.shown_thoughts)
        if self.shown_thoughts:
            self.context.thought_offer = self.shown_thoughts = None

    def _yielded(self, reason):
        if self.autonomy and self.should_yield and self.should_yield():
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

    def _reserve_next_step(self, step, *, text_only=False):
        tools = self._schemas() if self.tools_enabled and not text_only and step + 1 < self.max_steps - 1 else None
        base = self.active_cfg
        if isinstance(ov := getattr(self.model_router.turn, 'override', None), dict) and isinstance(ov.get('provider'), dict):
            base = replace(base, provider=dict(ov['provider']), provider_name=ov.get('channel') or base.provider_name)
        cfg = replace(base, max_output_tokens=base.tools.get('max_output_tokens', base.max_output_tokens)) if tools is not None else base
        planned = self.model_router.planning_output(cfg, self.context.role, tool_turn=self.tools_enabled)
        return self.budget.reserve(planned, messages=self.messages, tools=tools)[0]

    def _try_reserve(self, step, *, text_only=False):
        try:
            self.next_reservation = self._reserve_next_step(step, text_only=text_only)
            return True
        except BudgetExceeded:
            return False

    def run(self):
        try:
            if self.tools_enabled:
                self.snapshots.step(1, self.context.messages, self.context.tool_schema, sent=False)
            with execution_task(self.execution_task_id):
                for step in count():
                    if step > self.max_steps or (step == self.max_steps and not self.force_text_only_reply):
                        break
                    if step == 0 and not self.autonomy:
                        while (prepared := self._claim_steer()) is not None:
                            self._take_steer(prepared)
                    if step > 0:
                        before = len(self.messages)
                        self.messages[:] = [m for m in self.messages if not empty_memory_notice(m)]
                        self.empty_memory_notices_omitted += before - len(self.messages)
                    if not self.autonomy and self.user_stop.is_set():
                        self.interrupt('user_stop')
                        self.final = self._end_turn_here()
                        break
                    limit_hit = self.tools_enabled and self.autonomy and self.autonomy_tool_steps >= self.autonomy_tool_limit
                    self.turn.autonomy_step_limited |= limit_hit
                    if self._yielded('Autonomous activity stopped before this tool step.'):
                        break
                    self.text_only_recovery, self.force_text_only_reply = self.force_text_only_reply, False
                    offer_tools = (
                        self.tools_enabled and step < self.max_steps - 1 and not limit_hit
                        and not self.turn.autonomy_cost_limited and not self.continuation_prefix
                        and not self.text_only_recovery
                    )
                    if offer_tools and self.autonomy and (steered := self._claim_steer(wait=False)) is not None:
                        self._take_steer(steered)
                    self.offered = self._schemas() if offer_tools else None
                    if (response := self._request_step(step)) is None or not self._handle_response(step, *response):
                        break
                if not self.final and not self.turn.reply_displayed and not self.autonomy and self.tools_enabled:
                    self._stop_at_step_limit(record_reason=False)
                if not self.autonomy and not self.checkpoint_interrupted:
                    self.investigation.complete(self.request_id, self.checkpoint_resuming)
                return self.final
        finally:
            if self.next_reservation:
                self.budget.release_not_sent(self.next_reservation)
            if self.tools_enabled:
                self.snapshots.save_relationship()
            self.hooks.finish_steer(self.request_id, failed=sys.exc_info()[0] is not None or self.turn.autonomy_interrupted)

    def _request_step(self, step):
        if step and not self.autonomy and (update := self.user_notices.chat_context(jobs_only=True)):
            self.messages.append({'role': 'system', 'content': update})
        self._refresh_capabilities(self.messages, self.offered)
        estimated = self._fit_context(self.offered) if self.tools_enabled else self.context.request_size(self.offered)
        if self.offered and self.run_cap is not None and self.run_id:
            room = self.run_cap - self.budget.wake_cost(self.cfg.id, self.run_id)
            minimum = self.budget.estimate_reserve_amount(replace(self.active_cfg, max_output_tokens=1), estimated_input_tokens=estimated)
            if not (room > 0 and (room >= minimum or self._wake_tool_route_fits(self._transform(self.messages), self.offered, room))):
                self.turn.autonomy_cost_limited, self.offered = True, None
                self._refresh_capabilities(self.messages, None)
                estimated = self.context.request_size(None)
        try:
            hold, self.next_reservation = self.next_reservation, None
            response, step_cfg, sent_bytes, latency, model_messages, switched = self._dispatch_step(
                role=self.context.role, messages=self.messages, tools=self.offered, request_id=self.request_id,
                autonomy=self.autonomy, tool_turn=self.tools_enabled, precomputed_tokens=estimated, reservation=hold,
                previous_usage=(self.context.measured_tokens, self.context.measured_bytes),
                short_receipt=self.autonomy and self.text_only_recovery, transform_messages=self._transform, prepare_step=self._prepare_model_step,
                voice_listener=self.hooks.record_voice_listen)
        except TooLong:
            self._log_step_context(self.offered, step, estimated, sent=False, usage_status='preflight',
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
                self.turn.reply_displayed |= not self.continuation_prefix
            return None
        except ModelStopped:
            if not self._yielded('Autonomous activity yielded before the next model request.'):
                self.interrupt('user_stop')
                if self.continuation_prefix and not self.user_stop.is_set():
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
        self.model_switched |= switched
        self._confirm_delivery(model_messages)
        if step_cfg.provider != self.context.provider:
            self.context.set_provider(step_cfg.provider, self.budget.input_token_ratio(step_cfg))
        self.active_cfg = step_cfg
        message, prompt, completion, cached, *tail = response
        finish = tail[0] if tail else None
        if self.tools_enabled:
            self._log_step_context(self.offered, step, estimated, usage_status=self.context.observe_usage(prompt, sent_bytes, self.offered),
                                   actual_input_tokens=prompt, actual_input_bytes=sent_bytes, completion_tokens=completion,
                                   cached_tokens=cached if isinstance(cached, int) else getattr(cached, 'tokens', None),
                                   finish_reason=finish or '', latency_seconds=latency)
        return message, prompt, completion, finish

    def _handle_response(self, step, message, prompt, completion, finish):
        from veil.tools.tools_agent import MAX_THOUGHT_CHARS
        ready = not self.wait_for_composer or self.wait_for_composer()
        if self._yielded('Autonomous activity yielded after the model request to let chat or a control action proceed.'):
            return False
        if not ready:
            self.interrupt('user_stop')
            self.final = self._end_turn_here()
            return False
        if not self.autonomy:
            if self.user_stop.is_set():
                self.final = self._end_turn_here()
                return False
            if not self.mixed_sent_messages and (not self.tools_enabled or self._steer_pending()):
                if (steered := self._claim_steer()) is not None:
                    self._take_steer(steered)
                    if step + 1 >= self.max_steps:
                        raise RequestFailed('已保留补充，没有发送旧回复。')
                    self.next_reservation, self.continuation_prefix = (self._reserve_next_step(step) if self.tools_enabled else None), ''
                    return True
                if self.user_stop.is_set():
                    self.final = self._end_turn_here()
                    return False
        if finish == 'length' and self.turn.regeneration_parent_message_id:
            raise RequestFailed('重新生成达到输出上限，旧回复已保留。')
        if not self.tools_enabled:
            self.final = chat_delivery.separate_heart(self.turn, message)
            if not (isinstance(self.final, str) and (self.final.strip() or (self.autonomy and self.turn.has_private_update))):
                raise EmptyReplyError('接口没有返回文字回复。')
            return False
        if self.pending_steer is not None:
            self._commit_steer(self.pending_steer, self.request_id)
            self.pending_steer = None
        field = reasoning_field_for(self.active_cfg.provider)
        reasoning = message_field(message, field)
        thought = reasoning.strip()[:MAX_THOUGHT_CHARS] if isinstance(reasoning, str) and reasoning.strip() else ''
        if thought and '<heart' not in reasoning.lower() and '</heart' not in reasoning.lower():
            self._trace(thought, 'thought')
        if message.tool_calls:
            if finish == 'length':
                failed = 'The model reached its output limit, so this step did not run; previously confirmed operations were preserved.'
                if self.autonomy and not self.output_recovered and step + 1 < self.max_steps:
                    try:
                        self.next_reservation = self._reserve_next_step(step)
                    except BudgetExceeded as exc:
                        self.turn.autonomy_budget_limited, self.turn.autonomy_budget_reason = self.autonomy, str(exc)
                    else:
                        self.output_recovered, self.turn.tool_stop_reason, self.final = True, '', ''
                        self.messages.append({'role': 'system', 'content': prompts.text('chat.loop.output_recovery')})
                        self._diagnostic(
                            'tool_output_recovery', attempt=1, prompt_tokens=prompt,
                            completion_tokens=completion, tool_count=len(message.tool_calls),
                        )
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
                short_wake = self.autonomy and self.context.role != 'glance' and bool(message_field(message, field))
                if (
                    self.autonomy and (content.strip() or short_wake) and not self.output_recovered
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
                        self.force_text_only_reply = True
                        inst = 'Finish briefly from the confirmed tool results. Do not use tools or claim unfinished work.'
                    self.messages.append({'role': 'system', 'content': inst})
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
        if not self.autonomy and not content.strip() and not self.mixed_sent_messages and (
                self.turn.force_reply or not (self.turn.reply_later_called or self.turn.silent_chosen or self.turn.interaction_reply_ids)):
            reasoning = message_field(message, field)
            self._diagnostic('empty_reply', attempt=1, request_id=self.request_id, step=step, model=self.active_cfg.provider.get('model'),
                             finish_reason=finish, prompt_tokens=prompt, completion_tokens=completion,
                             reasoning_chars=len(reasoning) if isinstance(reasoning, str) else 0)
            raise RequestFailed('模型返回了空内容，这次没发出新回复。没有自动重试。')
        if raw_format := raw_tool_call_text_format(content, self.tool_aliases):
            self.final = self.turn.tool_stop_reason = '接口返回了无法识别的工具调用文本；这段内容未执行，请重试。'
            self._diagnostic(
                'raw_tool_call_text', format=raw_format, request_id=self.request_id, step=step,
                model=self.active_cfg.provider.get('model'), finish_reason=finish, content_chars=len(content),
            )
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
                self.turn.reply_displayed |= self.final in sent_after
        if not raw_format and self._lan_wrote_meanwhile(step):
            if (steered := self._claim_steer() if self._try_reserve(step) else None) is not None:
                self.final = ''
                self._take_steer(steered)
                return True
            if self.user_stop.is_set():
                self.final = self._end_turn_here()
                return False
        if step == self.max_steps - 1 and self.summaries:
            self.interrupt('step_limit')
            self.output(LIMIT_MESSAGE)
        elif self.text_only_recovery and step >= self.max_steps and self.summaries and not self.autonomy:
            self.interrupt('step_limit')
        return False

    def _stop_at_step_limit(self, *, record_reason=True):
        self.interrupt('step_limit')
        self.final = LIMIT_MESSAGE
        if record_reason:
            self.turn.tool_stop_reason = LIMIT_MESSAGE
        self.output(self.final)
        return False

    def _preview_call(self, call, canonical_name):
        cp_name = canonical_name or call.function.name
        mcp_name = next((n for n in (cp_name, call.function.name) if n.startswith('mcp__')), None)
        args = {}
        try:
            args = decode_tool_arguments(call.function.arguments) or {}
            summary = (
                self.preview_summary(canonical_name, args)
                if self.preview_summary and canonical_name not in (None, 'send_message') else call.function.name
            )
        except (ValueError, TypeError, AttributeError):
            summary = call.function.name
        needs_cp = self.mcp_services.needs_checkpoint(mcp_name, args) if mcp_name else None
        return args, summary if isinstance(summary, str) else call.function.name, cp_name, needs_cp

    def _run_batch_call(self, step, call_index, call, canonical_name, refusal, overflow, next_offered, unsent_reply):
        from veil.tools.tools_agent import display_call
        from veil.windows.windows_interaction import WINDOWS_DESKTOP_TOOL_NAMES
        sent_before = len(self.turn.sent_messages)
        refused = bool(refusal or (overflow and canonical_name != 'send_message'))
        call_id = f'{self.request_id}:{step}:{getattr(call, "id", None) or ("budget" if refusal else call_index)}'
        args, summary, cp_name, classified = self._preview_call(call, canonical_name)
        private_browser = private_browser_tool(self.mcp_services, cp_name)
        if private_browser:
            summary = cp_name
        if refusal:
            self._trace(display_call(self.cfg, call.function.name, summary, '被拒绝', refusal), 'tool')
            self.log_tool(call.function.name, summary, '被拒绝', call_id=call_id, detail=refusal)
            if not self.autonomy:
                self._record_checkpoint(call.function.name, args if isinstance(args, dict) else {}, '被拒绝', summary, refusal, classified, cp_name, call_id)
            return False, False, unsent_reply
        explicit_continue = canonical_name == 'send_message' and isinstance(args, dict) and args.get('done') is False
        bg_job = (
            (cp_name == 'long_task_status' and isinstance(args, dict) and ('job_id' in args or args.get('action') == 'list'))
            or (cp_name == 'subagent' and isinstance(args, dict))
        )
        classified = (True if cp_name in ('set_next_wake', 'set_wake_rhythm') else sticker_write_requested(args) if cp_name == 'stickers'
                      else isinstance(args, dict) and args.get('action') not in ('list', 'view') if cp_name in ('life_record', 'thought', 'wallet', 'bookkeeping')
                      else args.get('action') in ('start', 'stop') if bg_job else classified)
        private_print, private_thought = cp_name in PRIVATE_PRINT_TOOLS, cp_name == 'thought'
        record_inv = not (self.autonomy or private_print or private_thought or bg_job)
        side_effect = bool(classified if classified is not None else self.long_tasks.is_side_effect(cp_name))
        replay_se = replay_has_side_effect(cp_name, classified)
        target = self.long_tasks.checkpoint_target(cp_name, args, cp_name if cp_name in INDIVIDUAL_RECEIPT else summary)
        replay_block = overflow if refused else self.replay_guard(call.function.name, args, cp_name, replay_se, target)
        args_hash = tool_arguments_hash(call.function.arguments)
        if replay_block:
            execution = _ToolExecution(replay_block, '被拒绝', summary)
        else:
            self.log_tool(
                call.function.name, summary, '进行中', call_id=call_id, arguments_hash=args_hash,
                side_effect=side_effect, task_id=self.replay_task_id,
                **autonomous_receipt_metadata(cp_name, target, self.autonomy),
                **mcp_tool_fact_metadata(canonical_name, call.function.name, {} if private_print or private_browser else args, None, ''),
            )
            if record_inv:
                self._record_checkpoint(
                    call.function.name, args, '结果未知', summary,
                    'Tool execution started; its outcome was not recorded.', replay_se, cp_name, call_id,
                )
            try:
                call_tag = f'{step}:{getattr(call, "id", None) or call_index}'
                execution = self._execute_tool(
                    call, self.request_id, call_tag, self.autonomy, self.offered,
                    messages=self.messages, canonical_name=canonical_name,
                )
            except BaseException as exc:
                note = ('Private printer tool.' if private_print else PRIVATE_BROWSER_RESULT if private_browser
                        else self._internal_note(call.function.name, exc, args))
                self.log_tool(call.function.name, summary, '结果未知' if side_effect else '出错', call_id=call_id, detail=note, side_effect=side_effect)
                if record_inv:
                    self._record_checkpoint(call.function.name, args, '结果未知', summary, note, replay_se, cp_name, call_id)
                raise
        unknown_side_effect = execution.outcome_unknown or (
            self.autonomy and cp_name not in WINDOWS_WRITES | {'hold', 'trace'}
        )
        if side_effect and execution.state == '出错' and unknown_side_effect:
            execution = replace(execution, state='结果未确认')
        if private_browser:
            execution = replace(execution, summary=cp_name)
        private_detail = (execution.activity_detail or PRIVATE_BROWSER_RESULT) if private_browser else None
        if record_inv and (not replay_block or refused):
            evidence = private_detail if private_browser else execution.result
            self._record_checkpoint(call.function.name, args, execution.state, execution.summary, evidence, replay_se, cp_name, call_id)
        result_hash = stable_hash(execution.result)
        advances = tool_result_advances(
            self.loop_progress_seen, (canonical_name or call.function.name, args_hash), result_hash,
            execution, canonical_name, args, replay_se, bounded=self.max_steps != float('inf'),
            github_read=(classified is False and cp_name.startswith('mcp__') and self.mcp_services.managed_provider(cp_name) == 'github'),
        )
        state, raw_result = execution.state, execution.result
        if canonical_name == 'send_message' and state == '成功' and self.turn.sent_messages:
            self.mixed_sent_messages.extend(self.turn.sent_messages[sent_before:])
        if state == '成功' and getattr(execution.result, 'capture_payload', None):
            execution = replace(execution, result=self._register_captures(execution.result))
        reply_note = ''
        if unsent_reply and canonical_name == 'hold' and state == '成功':
            reply_note = identity_text(
                "\n\nThe reply text you wrote alongside the tool call was not sent to {user_name}. "
                "In your final reply, answer {user_name}'s original question in full.", self.cfg,
            )
            unsent_reply = False
        if overflow:
            display_detail, result_state = execution.result, execution.state
        else:
            display_detail, result_state = self.context.append_tool_result(
                call, execution, canonical_name or call.function.name, next_offered, reply_note=reply_note, private_browser=private_browser,
            )
            if execution.state == '成功' and (replay := getattr(raw_result, 'voice_replay', None)):
                try:
                    recording = voice_recording(self.store.root / self.cfg.id / 'media', replay)
                except UserError:
                    recording = None
                if recording is not None:
                    self.context.pending_image_messages.append({
                        'role': 'user', 'content': [
                            {'type': 'text', 'text': 'Saved original recording requested via chat search.'},
                            {**recording, 'historical': True, 'transcribed': bool(replay.get('transcript')),
                             'transcript': replay.get('transcript', '')},
                        ],
                        '_voice_replay_id': replay['id'], '_voice_replay_message_id': replay['message_id'],
                        '_voice_replay_call_id': replay['tool_call_id'],
                    })
            self._remember_trim(self.context.trim_note)
        if private_browser:
            log_detail = display_detail = private_detail
        elif private_print or bg_job:
            log_detail = display_detail = 'Private printer tool.' if private_print else execution.summary
        elif private_thought and state == '成功':
            log_detail = display_detail = 'Private thought updated or read.'
        else:
            desktop = canonical_name in WINDOWS_DESKTOP_TOOL_NAMES
            fallback = 'Windows desktop action completed.'
            log_detail = (execution.activity_detail or fallback) if desktop else execution.result
            if result_state == '结果过长':
                log_detail = display_detail
            if desktop and state != '成功' and (rt := str(execution.result or '').strip()[:400]) and rt not in str(log_detail or ''):
                log_detail = f'{log_detail} {rt}'
            if state != '成功' and execution.failure_detail:
                log_detail = execution.failure_detail
        meta = tool_activity_metadata(cp_name, call.function.name, args, raw_result, state, private=private_print or private_thought or private_browser or bg_job)
        self._record_tool_result(
            call, execution, result_state, display_detail, self.summaries,
            lambda n, p, st, **m: self.log_tool(
                n, p, st, call_id=call_id, detail=log_detail, arguments_hash=args_hash,
                result_hash=result_hash, side_effect=side_effect, **m, **meta,
            ),
            canonical_name=canonical_name)
        self.summaries[-1].update(autonomy_tool_refs(meta))
        self.context.results[call.id] = self.summaries[-1], call_id
        if state == '成功' and (canonical_name in ('stay_silent', 'reply_later') or (canonical_name == 'send_message' and args.get('done') is True)):
            self.hooks.finish_steer(self.request_id)
        return advances, explicit_continue, unsent_reply

    def _execute_tool_calls(self, step, message):
        if self.offered is None:
            return self._stop_at_step_limit()
        overflow = refusal = next_offered = None
        try:
            self.next_reservation = self._reserve_next_step(step)
        except BudgetExceeded as exc:
            self.turn.autonomy_budget_reason, self.turn.autonomy_budget_limited = str(exc), self.autonomy
            self.interrupt('budget_limit')
            refusal, self.final = BUDGET_REFUSAL, BUDGET_STOP
        else:
            assistant_record = message.model_dump(exclude_none=True)
            copy_reasoning(assistant_record, message, reasoning_field_for(self.active_cfg.provider))
            if not self.autonomy and step + 1 == self.max_steps - 1:
                self.messages.append({
                    'role': 'system',
                    'content': 'Tool steps are finished. Reply with confirmed results and say what is unfinished. No more tools.',
                })
            self.messages.append(assistant_record)
            next_offered = None if step + 1 == self.max_steps - 1 else self._schemas()
            placeholders = [{'role': 'tool', 'tool_call_id': c.id, 'content': OMITTED_RESULT} for c in message.tool_calls]
            self.messages.extend(placeholders)
            can_report = self._fit_context(next_offered) <= self.context.limit
            del self.messages[-len(placeholders):]
            if not can_report:
                overflow = self.turn.tool_stop_reason = '本轮工具结果仍超过输入长度上限；未执行的工具已停止。'
                self.interrupt('context_limit')
                next_offered = None
        batch_new_info = step_explicit_continue = False
        batch_start, names = len(self.summaries), [self._resolve_tool(c.function.name, self.offered) for c in message.tool_calls]
        unsent_reply = (
            not (self.autonomy or self.context.role == 'glance' or self.mixed_sent_messages)
            and bool((message.content or '').strip()) and 'send_message' not in names
        )
        for idx, (call, cname) in enumerate(zip(message.tool_calls, names)):
            if not self.autonomy and self.user_stop.is_set():
                self.interrupt('user_stop')
                self.final = self._end_turn_here()
                return False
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
        if not self.autonomy and self.user_stop.is_set():
            self.interrupt('user_stop')
            self.final = self._end_turn_here()
            return False
        mixed, batch_rows = self.mixed_sent_messages, self.summaries[batch_start:]
        if (not self.autonomy and not self.turn.reply_later_called and not self.turn.silent_chosen and not self.turn.turn_done
                and all(n == 'send_message' for n in names) and batch_rows
                and all(r.get('state') == '成功' for r in batch_rows) and not step_explicit_continue and mixed):
            self.turn.turn_done = self.turn.message_turn_done = True
        self.no_progress_batches = 0 if batch_new_info else self.no_progress_batches + 1
        stop_reason = '工具结果反复没有变化，已暂停；已有进度保留。'
        if self.no_progress_batches >= 2 and not self.turn.turn_done and not self.turn.autonomy_interrupted and not self.user_stop.is_set():
            if not self.autonomy and self.no_progress_nudges < 2 and step + 1 < self.max_steps:
                self.messages.append({'role': 'system', 'content': prompts.text('chat.loop.no_progress')})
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
        if self.autonomy and self.context.role == 'glance' and self.turn.turn_done and mixed:
            self.final = self._end_turn_here()
            return False
        if (
            not self.autonomy and self.turn.turn_done and not self.turn.reply_later_called
            and self._lan_wrote_meanwhile(step) and (steered := self._claim_steer()) is not None
        ):
            self.turn.turn_done = self.turn.message_turn_done = self.turn.silent_chosen = False
            self.messages.extend(self.context.pending_image_messages)
            self.context.pending_image_messages.clear()
            self._take_steer(steered)
            return True
        if not self.autonomy and self.turn.turn_done:
            if not mixed and (self.turn.reply_later_called or self.turn.silent_chosen):
                self.turn.reply_displayed, self.final = True, ''
                return False
            self.final = self._end_turn_here()
            return False
        self.messages.extend(self.context.pending_image_messages)
        self.context.pending_image_messages.clear()
        if not self.autonomy and step + 1 < self.max_steps and (steered := self._claim_steer()) is not None:
            self._take_steer(steered)
        return True


def tool_result_advances(seen, key, result_hash, execution, name, args, side_effect, *, bounded, github_read=False):
    fingerprint = (key, result_hash, execution.state)
    fresh = fingerprint not in seen
    seen.add(fingerprint)
    return (fresh or (execution.state == '成功' and name in LOOP_MESSAGE_TOOLS)
            or (bounded and name not in LOOP_DEDUP_TOOLS and not github_read) or (execution.state == '成功' and side_effect)
            or is_live_job_poll(name, args, execution.result))
