"""Execution receipts for one turn, including interrupted and replayed calls."""
import time
from dataclasses import replace

from veil.chat import bubbles, tool_dispatch
from veil.chat.turn import turn_output
from veil.core.agent_types import ChatOutput, _ToolExecution, now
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
    display_call,
    private_browser_tool,
    tool_activity_facts,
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
    def __init__(self, chat, goal, retry_of_request_id):
        self.turn, self.cfg, self.store = chat.turn, chat.cfg, chat.store
        self.goal = goal
        self.run_id = chat.bg.run_id if self.turn.autonomy and chat.bg else None
        self.monitor, self.publish = chat.runtime_monitor, chat.publish_timeline
        self.output = turn_output(chat)
        self.receipt_output = chat.message_receipt_output or self.output
        self.trace_started = time.monotonic()
        self.results = {}
        self.checkpoint = chat.investigation
        self.retry_of_request_id = retry_of_request_id
        self.interrupted = False
        self.seen = set()
        task = chat.long_tasks.read() if self.turn.autonomy and not self.turn.dream else None
        self.replay_task_id = task['task_id'] if task and task.get('status') == 'active' else None
        self.turn.execution_task_id = (
            current_execution_task() or self.replay_task_id or self.retry_of_request_id or self.turn.request_id
        )
        self.switched_at = 0
        self.resuming = (
            not self.turn.autonomy and bool(self.retry_of_request_id)
            and self.checkpoint.resumes(self.retry_of_request_id)
        )
        parent = None if self.turn.autonomy else self.turn.regeneration_parent_message_id
        if self.retry_of_request_id and self.turn.input_message_ids:
            parent = self.turn.input_message_ids[0]
        resumed = []
        if self.turn.autonomy and self.retry_of_request_id and self.run_id:
            rows = self.store.read_incremental(f'{self.cfg.id}/tools.jsonl')
            resumed = list(tool_fact_rows(r for r in rows if isinstance(r, dict) and r.get('autonomy_run_id') == self.run_id))
        self.replay_guard = self.checkpoint.tool_replay_guard(
            autonomy=self.turn.autonomy, checkpoint_resuming=self.resuming, history_events=chat.history_events,
            regeneration_parent_message_id=parent, retry_of_request_id=self.retry_of_request_id,
            task_id=self.replay_task_id, resumed_receipts=resumed,
        )
        self.resumed_steps = len(resumed)

    def route_changed(self):
        self.switched_at = len(self.results)

    def interrupt(self, reason):
        if not self.turn.autonomy and not self.interrupted:
            self.checkpoint.interrupt(reason, self.turn.request_id, self.resuming)
            self.interrupted = True

    def complete(self):
        if not self.turn.autonomy and not self.interrupted:
            self.checkpoint.complete(self.turn.request_id, self.resuming)

    def record_truncation(self, message):
        if not (receipt := self.results.get(id(message))):
            return
        summary, row = receipt
        if summary.get('result_state'):
            return
        summary['result_state'] = '已截断'
        keys = ('request_id', 'call_id', 'tool', 'path', 'state', 'time', 'fact_status',
                'autonomy_run_id', 'chat_message_ids', 'chat_elapsed')
        update = {key: row[key] for key in keys if key in row}
        append_tool_receipt(self.store, self.cfg.id, dict(update, result_state='已截断'))

    def trace(self, text, kind):
        if text:
            output = self.receipt_output if self.turn.steered_message_ids else self.output
            output(ChatOutput(text, trace=kind, request_id=self.turn.request_id, elapsed=round(time.monotonic() - self.trace_started, 1)))

    def log(self, tool, path, state, call_id=None, detail=None, **metadata):
        metadata['execution_task_id'] = self.turn.execution_task_id
        if self.turn.dream:
            path, detail = tool, None
        if self.turn.steered_message_ids:
            metadata['chat_message_ids'] = list(self.turn.steered_message_ids)
            metadata['chat_elapsed'] = round(time.monotonic() - self.trace_started, 1)
        row = record_tool_activity(
            self.store, self.cfg.id, self.turn.request_id, tool, path if isinstance(path, str) else tool, state,
            retry_of_request_id=None if self.turn.autonomy else self.retry_of_request_id,
            regeneration_parent=None if self.turn.autonomy else self.turn.regeneration_parent_message_id,
            autonomy_run_id=self.run_id, autonomous=self.turn.autonomy,
            call_id=call_id, detail=detail, stamp=now(), metadata=metadata, result_limit=(self.cfg.tools or {}).get('max_result_bytes', 8192))
        if tool in ('mcp__printer__print_note', 'mcp__printer__submit_print'):
            for receipt in visible_tool_timeline([row], ''):
                if self.publish:
                    self.publish(receipt)
                else:
                    self.output(ChatOutput(receipt['content']))
        if self.monitor and state != '进行中':
            receipt = (
                f'{"receipt" if self.turn.autonomy else "foreground"}:{self.turn.request_id}:{call_id}'
                if call_id and not self.replay_task_id and (self.turn.autonomy or row.get('foreground_unknown')) else None
            )
            self.monitor.observe_tool(tool, state, receipt=receipt, **metadata)
        return row


class ToolAttempt:
    """One provider call keeps the same identity and effect classification through its final receipt."""

    def __init__(self, journal, step, call, offered):
        self.journal, self.call = journal, call
        self.tag = f'{step}:{call.id}'
        self.id = f'{journal.turn.request_id}:{self.tag}'
        self.name = call.function.name
        self.offered_name = self.name if self.name in offered else None
        try:
            parsed = decode_tool_arguments(call.function.arguments)
            self.args = {} if parsed is None else parsed
        except (ValueError, TypeError):
            self.args = None

    def prepare(self, chat):
        # Permissions can change between calls in the same batch.
        name = self.name
        self.private_browser = private_browser_tool(chat.mcp_services, name)
        self.mcp_detail = PRIVATE_BROWSER_RESULT if self.private_browser else None
        if name in PRIVATE_PRINT_TOOLS:
            self.mcp_detail = 'Private printer tool.'
        self.summary = name
        self.phone_lookup = name == 'check_phone'
        preview = getattr(chat.tools, 'preview_summary', None)
        if name == 'life_record' and isinstance(self.args, dict) and self.args.get('kind') == 'care':
            self.phone_lookup = True
            self.summary = '睡眠约定'
        elif self.offered_name == 'check_phone':
            from veil.life.phone_snapshots import phone_query_summary
            self.summary = phone_query_summary(self.args)
        elif preview and self.offered_name not in (None, 'bubble_up') and not self.private_browser:
            try:
                summary = preview(name, self.args)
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
        self.omit_detail = self.phone_lookup or name in ('dig_back', 'decorate_chat')
        self.private = self.journal.turn.dream or self.job or self.omit_detail or name == 'thought' or self.mcp_detail is not None

    def _checkpoint(self, state, summary, evidence, *, refused=False):
        journal = self.journal
        if journal.turn.autonomy or self.phone_lookup:
            return
        # Browser actions keep a masked checkpoint to prevent a second click on retry.
        if not refused and self.private and not self.private_browser:
            return
        args = {} if refused and not isinstance(self.args, dict) else self.args
        journal.checkpoint.record(
            journal.goal, journal.turn.request_id, self.name, args, state, summary, evidence,
            journal.resuming, self.effect if refused else self.replay_effect, call_id=self.id,
        )

    def refuse(self, reason):
        row = self.journal.log(self.name, self.summary, '被拒绝', call_id=self.id, detail=reason)
        self._checkpoint('被拒绝', self.summary, reason, refused=True)
        self.journal.trace(display_call(self.journal.cfg, row), 'tool')

    def execute(self, chat, offered, messages, refusal):
        name, args, journal = self.name, self.args, self.journal
        target = chat.long_tasks.checkpoint_target(name, args, name if name in INDIVIDUAL_RECEIPT else self.summary)
        self.hashes = receipt_hashes(name, args, workspace=getattr(chat.files, 'workspace', None))
        if name == 'bubble_up' and isinstance(args, dict):
            self.hashes['effect_hash'] = stable_hash(bubbles.bubble_effect(args, journal.cfg.tools))
        blocked = refusal
        if not blocked and self.replay_effect:
            current = [(row, False) for _, row in journal.results.values()]
            blocked = journal.replay_guard(name, args, True, target, hashes=self.hashes,
                                           current=current, switched_at=journal.switched_at)
        if blocked:
            self.started = {}
            result = blocked if isinstance(blocked, _ToolExecution) else _ToolExecution(blocked, '被拒绝', self.summary)
        else:
            result = self._dispatch(chat, offered, messages, target)
        if self.side_effect and result.state == '出错' and (
            result.outcome_unknown or journal.turn.autonomy and name not in WINDOWS_WRITES | {'hold', 'trace_mem', 'generate_image'}
        ):
            result = replace(result, state='结果未确认')
        if self.private_browser:
            self.mcp_detail = result.activity_detail or self.mcp_detail
            result = replace(result, summary=name)
        state, self.metadata = tool_activity_facts(name, args, result.result, result.state, private=self.private)
        if not blocked and name == 'mcp__printer__submit_print' and state == '成功' and isinstance(args, dict):
            self.metadata['print_proof_id'] = args.get('proof')
        if state != result.state:
            result = replace(result, state=state)
        if not blocked or refusal:
            self._checkpoint(result.state, result.summary, self.mcp_detail or result.result)
        return result

    def _dispatch(self, chat, offered, messages, target):
        journal = self.journal
        _, metadata = tool_activity_facts(self.offered_name, self.args, None, '进行中', private=self.private)
        self.started = journal.log(
            self.name, self.summary, '进行中', call_id=self.id, **self.hashes,
            side_effect=self.side_effect, task_id=journal.replay_task_id,
            **autonomous_receipt_metadata(self.name, target, journal.turn.autonomy), **metadata,
        )
        self._checkpoint('结果未知', self.summary, 'Tool execution started; its outcome was not recorded.')
        before = len(journal.turn.sent_messages)
        try:
            execution = tool_dispatch._execute_tool_call(
                chat, self.call, journal.turn.request_id, self.tag, journal.turn.autonomy, offered, messages=messages,
                private_browser=self.private_browser, arguments=self.args,
            )
        except BaseException as exc:
            state = '结果未知' if self.side_effect else '出错'
            if self.offered_name == 'bubble_up' and (partial := self._bubble_outcome(before)):
                note, state = partial.result, partial.state
            elif self.mcp_detail:
                note = self.mcp_detail
            else:
                note = tool_dispatch._internal_note(chat, self.name, exc, self.args)
            journal.log(self.name, self.summary, state, call_id=self.id, detail=note,
                        **self.hashes, side_effect=self.side_effect)
            self._checkpoint(state, self.summary, note)
            raise
        return self._bubble_outcome(before, execution) if self.offered_name == 'bubble_up' else execution

    def _bubble_outcome(self, offset, execution=None):
        turn = self.journal.turn
        sent = [row['message_id'] for row in turn.sent_messages[offset:]]
        if sent and (execution is None or execution.state not in ('成功', '已存在', '已暂缓')):
            queued = execution.queued_ids if execution else ()
            return _ToolExecution('Sent before interruption: ' + ','.join(sent), '部分完成', 'bubble_up', queued_ids=queued)
        if sent:
            ids = f'message_id={sent[0]}' if len(sent) == 1 else 'message_ids=' + ','.join(sent)
            execution = replace(execution, result=f'{execution.result} {ids}')
        return execution

    def _activity_detail(self, execution, result_state):
        from veil.windows.windows_interaction import WINDOWS_DESKTOP_TOOL_NAMES
        if self.omit_detail:
            return None
        if self.mcp_detail:
            return self.mcp_detail
        if self.job:
            return execution.summary
        if self.name == 'thought' and execution.state == '成功':
            return 'Private thought updated or read.'
        desktop = self.name in WINDOWS_DESKTOP_TOOL_NAMES
        detail = (execution.activity_detail or 'Windows desktop action completed.') if desktop else execution.result
        if result_state == '结果过长':
            detail = '结果过长，未提供给模型。'
        if execution.state != '成功':
            if desktop and (text := str(execution.result or '').strip()[:400]) and text not in str(detail or ''):
                detail = text if text.startswith(detail) else f'{detail} {text}'
            detail = execution.failure_detail or detail
        return detail

    def _advances(self, state, raw_result, result_hash, bounded):
        key = (self.name, self.hashes['arguments_hash'], result_hash, state)
        fresh = key not in self.journal.seen
        self.journal.seen.add(key)
        if fresh or (state == '成功' and (self.offered_name in LOOP_MESSAGE_TOOLS or self.replay_effect)):
            return True
        return (bounded and self.offered_name not in LOOP_DEDUP_TOOLS and not self.github_read
                or is_live_job_poll(self.offered_name, self.args, raw_result))

    def finish(self, execution, result_state, message, *, bounded):
        result_hash = stable_hash(execution.result)
        advances = self._advances(execution.state, execution.result, result_hash, bounded)
        detail = self._activity_detail(execution, result_state)
        receipt = {'tool': self.name, 'path': execution.summary, 'state': execution.state}
        if result_state:
            receipt['result_state'] = result_state
        if execution.queued_ids:
            receipt['queued_ids'] = list(execution.queued_ids)
        self.journal.turn.tool_summaries.append(receipt)
        row = self.journal.log(**receipt, call_id=self.id, detail=detail, result_hash=result_hash,
                               side_effect=self.side_effect, **self.hashes, **self.metadata)
        receipt.update(autonomy_tool_refs(self.metadata))
        if self.journal.run_id:
            receipt.update(request_id=row['request_id'], call_id=row['call_id'])
        # Providers can reuse a call ID in each step. Track the exact result message.
        key = id(message) if message is not None else self.id
        self.journal.results[key] = receipt, {**self.started, **row}
        self.journal.trace(display_call(self.journal.cfg, row), 'tool')
        return advances
