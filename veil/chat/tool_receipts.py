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

    def log(self, tool, path, state, call_id=None, detail=None, **metadata):
        observe = metadata.pop('_observe_runtime', True)
        metadata['execution_task_id'] = self.turn.execution_task_id
        if self.turn.steered_message_ids:
            metadata['chat_message_ids'] = list(self.turn.steered_message_ids)
            metadata['chat_elapsed'] = round(time.monotonic() - self.turn.trace_started, 1)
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
        if observe and self.monitor and state != '进行中':
            receipt = (
                f'{"receipt" if self.autonomy else "foreground"}:{self.request_id}:{call_id}'
                if call_id and not self.replay_task_id and (self.autonomy or row.get('foreground_unknown')) else None
            )
            self.monitor.observe_tool(tool, state, receipt=receipt, **metadata)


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
        self.phone_lookup = name == 'check_phone'
        try:
            self.args = decode_tool_arguments(call.function.arguments) or {}
            preview = getattr(chat.tools, 'preview_summary', None)
            if name == 'life_record' and isinstance(self.args, dict) and self.args.get('kind') == 'care':
                self.phone_lookup = True
                self.summary = '睡眠约定'
            elif offered_name == 'check_phone':
                from veil.phone_activity import phone_query_summary
                self.summary = phone_query_summary(self.args)
            elif preview and offered_name not in (None, 'bubble_up') and not self.private_browser:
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
        self.omit_detail = self.phone_lookup or name == 'dig_back'
        self.private = self.job or self.omit_detail or name == 'thought' or self.mcp_detail is not None

    def _checkpoint(self, state, summary, evidence, *, refused=False):
        journal = self.journal
        if journal.autonomy or self.phone_lookup:
            return
        # Browser actions keep a masked checkpoint to prevent a second click on retry.
        if not refused and self.private and not self.private_browser:
            return
        args = {} if refused and not isinstance(self.args, dict) else self.args
        journal.checkpoint.record(
            journal.goal, journal.request_id, self.name, args, state, summary, evidence,
            journal.resuming, self.effect if refused else self.replay_effect, call_id=self.id,
        )

    def refuse(self, chat, reason):
        from veil.tools.tools_agent import display_call
        tool_dispatch._trace(chat, display_call(chat.cfg, self.name, self.summary, '被拒绝', reason), 'tool')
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
            if self.offered_name == 'bubble_up' and (sent := journal.turn.sent_message_ids[self.sent_before:]):
                state, note = '部分完成', 'Sent before interruption: ' + ','.join(sent)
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

    def finish(self, chat, execution, raw_result, display, result_state, *, bounded):
        result_hash = stable_hash(raw_result)
        advances = self._advances(execution.state, raw_result, result_hash, bounded)
        detail, display = self._activity_details(execution, display, result_state)
        meta = tool_activity_metadata(self.name, self.args, raw_result, execution.state, private=self.private)
        receipt = self._receipt(chat, execution, result_state, display)
        self.journal.turn.tool_summaries.append(receipt)
        self.journal.log(**receipt, call_id=self.id, detail=detail, result_hash=result_hash,
                         side_effect=self.side_effect, **self.hashes, **meta)
        receipt.update(autonomy_tool_refs(meta))
        return receipt, advances

    def _receipt(self, chat, execution, result_state, display):
        from veil.tools.tools_agent import display_call
        if result_state != '成功' or self.name not in LOOP_MESSAGE_TOOLS | {'nudge'}:
            detail = None
            if execution.state != '成功' and display and result_state == execution.state:
                detail = ' '.join(str(display).split())[:400]
            line = display_call(chat.cfg, self.name, execution.summary, execution.state, detail, result_state=result_state)
            tool_dispatch._trace(chat, line, 'tool')
        receipt = {'tool': self.name, 'path': execution.summary, 'state': execution.state}
        if result_state != execution.state:
            receipt['result_state'] = result_state
        if self.name == 'bubble_up':
            ids = execution.queued_ids or chat.turn.queued_message_ids
            chat.turn.queued_message_ids = []
            if ids:
                receipt['queued_ids'] = list(ids)
        return receipt
