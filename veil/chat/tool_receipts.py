"""Execution receipts for one turn, including interrupted and replayed calls."""
import time
from dataclasses import replace

from veil.chat import delivery, tool_dispatch
from veil.core.agent_types import _ToolExecution, now
from veil.core.facts import autonomy_tool_refs, decode_tool_arguments, stable_hash
from veil.tools.host_turn import current_execution_task
from veil.tools.job_control import is_live_job_poll
from veil.tools.tool_access import (
    SIDE_EFFECT_TOOLS,
    WINDOWS_WRITES,
    replay_has_side_effect,
)
from veil.tools.tool_activity import (
    PRIVATE_BROWSER_RESULT,
    PRIVATE_PRINT_TOOLS,
    private_browser_tool,
    tool_activity_metadata,
    visible_tool_timeline,
)
from veil.tools.tool_facts import (
    LOOP_DEDUP_TOOLS,
    append_tool_receipt,
    autonomous_receipt_metadata,
    call_effect,
    receipt_hashes,
    record_tool_activity,
    tool_fact_rows,
)

INDIVIDUAL_RECEIPT = frozenset({'stickers', 'life_record', 'thought', 'set_my_alarm', 'adjust_my_clock'})
LOOP_MESSAGE_TOOLS = frozenset({'bubble_up', 'stay_silent', 'reply_later'})


class TurnJournal:
    def __init__(self, chat, request_id, goal, retry_of_request_id, run_id):
        self.request_id, self.goal, self.run_id = request_id, goal, run_id
        self.turn, self.cfg, self.store = chat.turn, chat.cfg, chat.store
        self.monitor, self.publish = chat.runtime_monitor, chat.publish_timeline
        self.output = delivery.turn_output(chat)
        self.receipt_output = chat.message_receipt_output or self.output
        self.trace_started = time.monotonic()
        self.results = {}
        self.checkpoint = chat.investigation
        self.autonomy = self.turn.autonomy
        self.retry_of_request_id = retry_of_request_id
        self.interrupted = False
        self.seen = set()
        self.regeneration_parent = None if self.autonomy else self.turn.regeneration_parent_message_id
        task = chat.long_tasks.read() if self.autonomy else None
        self.replay_task_id = task['task_id'] if task and task.get('status') == 'active' else None
        self.turn.execution_task_id = (
            current_execution_task() or self.replay_task_id or self.retry_of_request_id or self.request_id
        )
        self.replay_rows, self.before_switch = [], []
        self.resuming = (
            not self.autonomy and bool(self.retry_of_request_id)
            and self.checkpoint.resumes(self.retry_of_request_id)
        )
        parent = self.regeneration_parent
        if self.retry_of_request_id and self.turn.input_message_ids:
            parent = self.turn.input_message_ids[0]
        resumed = []
        if self.autonomy and self.retry_of_request_id and self.run_id:
            rows = self.store.read_incremental(f'{self.cfg.id}/tools.jsonl')
            resumed = list(tool_fact_rows(r for r in rows if isinstance(r, dict) and r.get('autonomy_run_id') == self.run_id))
        self.replay_guard = self.checkpoint.tool_replay_guard(
            autonomy=self.autonomy, checkpoint_resuming=self.resuming, history_events=chat.history_events,
            regeneration_parent_message_id=parent, retry_of_request_id=self.retry_of_request_id,
            task_id=self.replay_task_id, current_rows=self.replay_rows, before_switch=self.before_switch,
            resumed_receipts=resumed,
        )
        self.resumed_steps = len(resumed)

    def route_changed(self):
        self.before_switch[:] = tool_fact_rows(self.replay_rows)

    def interrupt(self, reason):
        if not self.autonomy and not self.interrupted:
            self.checkpoint.interrupt(reason, self.request_id, self.resuming)
            self.interrupted = True

    def complete(self):
        if not self.autonomy and not self.interrupted:
            self.checkpoint.complete(self.request_id, self.resuming)

    def record_truncation(self, message):
        if not (receipt := self.results.pop(id(message), None)):
            return
        summary, row = receipt
        summary['result_state'] = '已截断'
        keys = ('request_id', 'call_id', 'tool', 'path', 'state', 'time', 'fact_status',
                'autonomy_run_id', 'chat_message_ids', 'chat_elapsed')
        update = {key: row[key] for key in keys if key in row}
        append_tool_receipt(self.store, self.cfg.id, dict(update, result_state='已截断'))

    def trace(self, text, kind):
        from veil.tools.tools_agent import TraceLine
        output = self.receipt_output if self.turn.steered_message_ids else self.output
        output(TraceLine(text, kind, self.request_id, round(time.monotonic() - self.trace_started, 1)))

    def log(self, tool, path, state, call_id=None, detail=None, **metadata):
        metadata['execution_task_id'] = self.turn.execution_task_id
        if self.turn.steered_message_ids:
            metadata['chat_message_ids'] = list(self.turn.steered_message_ids)
            metadata['chat_elapsed'] = round(time.monotonic() - self.trace_started, 1)
        row = record_tool_activity(
            self.store, self.cfg.id, self.request_id, tool, path if isinstance(path, str) else tool, state,
            retry_of_request_id=None if self.autonomy else self.retry_of_request_id,
            regeneration_parent=self.regeneration_parent, autonomy_run_id=self.run_id, autonomous=self.autonomy,
            call_id=call_id, detail=detail, stamp=now(), metadata=metadata, result_limit=(self.cfg.tools or {}).get('max_result_bytes', 8192))
        # A fallback also needs receipts for calls outside the long-task write set.
        self.replay_rows.append(row)
        if tool == 'mcp__printer__print_note' and callable(self.publish):
            for receipt in visible_tool_timeline([row], ''):
                self.publish(receipt)
        if self.monitor and state != '进行中':
            receipt = (
                f'{"receipt" if self.autonomy else "foreground"}:{self.request_id}:{call_id}'
                if call_id and not self.replay_task_id and (self.autonomy or row.get('foreground_unknown')) else None
            )
            self.monitor.observe_tool(tool, state, receipt=receipt, **metadata)
        return row


class ToolAttempt:
    """One provider call keeps the same identity and effect classification through its final receipt."""

    def __init__(self, journal, chat, step, call, offered_name):
        self.journal, self.call, self.offered_name = journal, call, offered_name
        self.tag = f'{step}:{call.id}'
        self.id = f'{journal.request_id}:{self.tag}'
        self.sent_before = len(journal.turn.sent_messages)
        self.name = name = call.function.name
        self.private_browser = private_browser_tool(chat.mcp_services, name)
        self.mcp_detail = PRIVATE_BROWSER_RESULT if self.private_browser else None
        if name in PRIVATE_PRINT_TOOLS:
            self.mcp_detail = 'Private printer tool.'
        self.args, self.summary = {}, name
        try:
            self.args = decode_tool_arguments(call.function.arguments) or {}
            preview = getattr(chat.tools, 'preview_summary', None)
            if preview and offered_name not in (None, 'bubble_up', 'check_phone') and not self.private_browser:
                summary = preview(offered_name, self.args)
                if isinstance(summary, str):
                    self.summary = summary
        except (ValueError, TypeError, AttributeError):
            pass
        if name.startswith('mcp__'):
            self.effect = chat.mcp_services.needs_checkpoint(name, self.args)
            self.github_read = self.effect is False and chat.mcp_services.managed_provider(name) == 'github'
        else:
            self.effect, self.github_read = call_effect(name, self.args), False
        self.side_effect = self.effect if self.effect is not None else name in SIDE_EFFECT_TOOLS
        self.replay_effect = replay_has_side_effect(name, self.effect)
        self.job = isinstance(self.args, dict) and (
            name == 'minime' or (name == 'quest_check' and ('job_id' in self.args or self.args.get('action') == 'list'))
        )
        self.omit_detail = name in ('dig_back', 'check_phone')
        self.private = self.job or self.omit_detail or name == 'thought' or self.mcp_detail is not None

    def _checkpoint(self, state, summary, evidence, *, refused=False):
        journal = self.journal
        if journal.autonomy or self.name == 'check_phone':
            return
        # Browser actions keep a masked checkpoint to prevent a second click on retry.
        if not refused and self.private and not self.private_browser:
            return
        args = {} if refused and not isinstance(self.args, dict) else self.args
        journal.checkpoint.record(
            journal.goal, journal.request_id, self.name, args, state, summary, evidence,
            journal.resuming, self.effect if refused else self.replay_effect, call_id=self.id,
        )

    def refuse(self, reason):
        from veil.tools.tools_agent import display_call
        self.journal.trace(display_call(self.journal.cfg, self.name, self.summary, '被拒绝', reason), 'tool')
        self.journal.log(self.name, self.summary, '被拒绝', call_id=self.id, detail=reason)
        self._checkpoint('被拒绝', self.summary, reason, refused=True)

    def execute(self, chat, offered, messages, refusal):
        name, args, journal = self.name, self.args, self.journal
        target = chat.long_tasks.checkpoint_target(name, args, name if name in INDIVIDUAL_RECEIPT else self.summary)
        self.hashes = receipt_hashes(name, args, workspace=getattr(chat.files, 'workspace', None))
        if name == 'bubble_up' and isinstance(args, dict):
            self.hashes['effect_hash'] = stable_hash(delivery.bubble_effect(args, journal.cfg.tools))
        blocked = refusal or journal.replay_guard(name, args, self.replay_effect, target, hashes=self.hashes)
        if blocked:
            result = blocked if isinstance(blocked, _ToolExecution) else _ToolExecution(blocked, '被拒绝', self.summary)
        else:
            result = self._dispatch(chat, offered, messages, target)
        if self.side_effect and result.state == '出错' and (
            result.outcome_unknown or journal.autonomy and name not in WINDOWS_WRITES | {'hold', 'trace_mem', 'generate_image'}
        ):
            result = replace(result, state='结果未确认')
        if self.private_browser:
            self.mcp_detail = result.activity_detail or self.mcp_detail
            result = replace(result, summary=name)
        self.metadata = tool_activity_metadata(name, args, result.result, result.state, private=self.private)
        if self.metadata.get('fact_status') == 'confirmation_required':
            result = replace(result, state='待确认')
        if not blocked or refusal:
            self._checkpoint(result.state, result.summary, self.mcp_detail or result.result)
        return result

    def _dispatch(self, chat, offered, messages, target):
        journal = self.journal
        journal.log(
            self.name, self.summary, '进行中', call_id=self.id, **self.hashes,
            side_effect=self.side_effect, task_id=journal.replay_task_id,
            **autonomous_receipt_metadata(self.name, target, journal.autonomy),
            **tool_activity_metadata(self.offered_name, self.args, None, '进行中', private=self.private),
        )
        self._checkpoint('结果未知', self.summary, 'Tool execution started; its outcome was not recorded.')
        try:
            return tool_dispatch._execute_tool_call(
                chat, self.call, journal.request_id, self.tag, journal.autonomy, offered, messages=messages,
                private_browser=self.private_browser,
            )
        except BaseException as exc:
            state = '结果未知' if self.side_effect else '出错'
            if self.offered_name == 'bubble_up' and (sent := journal.turn.sent_ids_since(self.sent_before)):
                note, state, _ = delivery.partial_bubble_receipt(sent)
            elif self.mcp_detail:
                note = self.mcp_detail
            else:
                note = tool_dispatch._internal_note(chat, self.name, exc, self.args)
            journal.log(self.name, self.summary, state, call_id=self.id, detail=note,
                        **self.hashes, side_effect=self.side_effect)
            self._checkpoint(state, self.summary, note)
            raise

    def _activity_details(self, execution, display, result_state):
        from veil.windows.windows_interaction import WINDOWS_DESKTOP_TOOL_NAMES
        if execution.state == '待确认':
            return '工具要求确认，尚无执行成功的回执。', None
        if self.omit_detail:
            return None, None
        if self.mcp_detail:
            return self.mcp_detail, self.mcp_detail
        if self.job:
            return execution.summary, execution.summary
        if self.name == 'thought' and execution.state == '成功':
            return 'Private thought updated or read.', 'Private thought updated or read.'
        desktop = self.name in WINDOWS_DESKTOP_TOOL_NAMES
        detail = (execution.activity_detail or 'Windows desktop action completed.') if desktop else execution.result
        if result_state == '结果过长':
            detail = display
        if execution.state != '成功':
            if desktop and (text := str(execution.result or '').strip()[:400]) and text not in str(detail or ''):
                detail = text if text.startswith(detail) else f'{detail} {text}'
            detail = execution.failure_detail or detail
        return detail, display

    def _advances(self, state, raw_result, result_hash, bounded):
        key = (self.name, self.hashes['arguments_hash'], result_hash, state)
        fresh = key not in self.journal.seen
        self.journal.seen.add(key)
        if fresh or (state == '成功' and (self.offered_name in LOOP_MESSAGE_TOOLS or self.replay_effect)):
            return True
        return (bounded and self.offered_name not in LOOP_DEDUP_TOOLS and not self.github_read
                or is_live_job_poll(self.offered_name, self.args, raw_result))

    def finish(self, execution, raw_result, display, result_state, message, *, bounded):
        result_hash = stable_hash(raw_result)
        advances = self._advances(execution.state, raw_result, result_hash, bounded)
        detail, display = self._activity_details(execution, display, result_state)
        receipt = self._receipt(execution, result_state, display)
        self.journal.turn.tool_summaries.append(receipt)
        row = self.journal.log(**receipt, call_id=self.id, detail=detail, result_hash=result_hash,
                               side_effect=self.side_effect, **self.hashes, **self.metadata)
        receipt.update(autonomy_tool_refs(self.metadata))
        # Providers can reuse a call ID in each step. Track the exact result message.
        if message is not None and not result_state:
            self.journal.results[id(message)] = receipt, row
        return advances

    def _receipt(self, execution, result_state, display):
        from veil.tools.tools_agent import display_call
        if execution.state != '成功' or result_state or self.name not in LOOP_MESSAGE_TOOLS | {'nudge'}:
            detail = None
            if execution.state != '成功' and display and not result_state:
                detail = ' '.join(str(display).split())[:400]
            line = display_call(self.journal.cfg, self.name, execution.summary, execution.state, detail, result_state=result_state)
            self.journal.trace(line, 'tool')
        receipt = {'tool': self.name, 'path': execution.summary, 'state': execution.state}
        if result_state:
            receipt['result_state'] = result_state
        if self.name == 'bubble_up':
            ids = execution.queued_ids or self.journal.turn.queued_message_ids
            self.journal.turn.queued_message_ids = []
            if ids:
                receipt['queued_ids'] = list(ids)
        return receipt
