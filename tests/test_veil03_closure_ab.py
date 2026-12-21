"""Closure tests for VEIL-03 V2 items A (background callback isolation), B/B1 (single writers), and B2 (standalone runs)."""
from __future__ import annotations

from decimal import Decimal
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from tests.test_wake_control import write_wake_character
from veil.autonomy.autonomy import AutonomyController, GlanceController
from veil.autonomy.long_tasks import PausedTasks
from veil.chat import delivery as chat_delivery
from veil.chat.delivery import TurnState
from veil.chat.request_context import TurnContext
from veil.chat.tool_turn import ToolTurn
from veil.core.agent_types import RequestNotSent, SavedBubble, now
from veil.core.budget import ActivityState, Budget
from veil.core.veil_agent import Chat
from veil.server.web_agent import ChatInput, Hub
from veil.system.ledger_recovery import Store
from veil.tools.tool_access import ToolBinding, ToolDirectory


def _text_msg(text):
    return SimpleNamespace(
        content=text, tool_calls=[], reasoning_content='',
        model_dump=lambda **kw: {'role': 'assistant', 'content': text},
    )


def _tool_msg(calls, content=None):
    payload = {
        'role': 'assistant', 'content': content,
        'tool_calls': [
            {'id': c.id, 'type': 'function', 'function': {'name': c.function.name, 'arguments': c.function.arguments}}
            for c in calls
        ],
    }
    return SimpleNamespace(
        content=content, tool_calls=list(calls), reasoning_content='',
        model_dump=lambda **kw: payload,
    )


def _call(name, args, call_id='c1'):
    return SimpleNamespace(
        id=call_id, type='function',
        function=SimpleNamespace(name=name, arguments=json.dumps(args, ensure_ascii=False)),
    )


def _make_role(root: Path):
    cfg = write_wake_character(
        root, input_tokens=32768, output_tokens=400, persona='Test persona.',
        character='user_name = "Lan"',
        config='''[tools]
enabled = true
max_steps = 8
[autonomy]
interval_minutes = 30
daily_budget_cny = 2
daily_max_runs = 5
[glance]
enabled = true
daily_budget_cny = 1
max_steps = 4
''',
    )
    return cfg, Store(root / 'data')


class TestItemABackgroundCallbackIsolation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.cfg, self.store = _make_role(self.root)
        self.budget = Budget(self.store, daily=Decimal('10'), monthly=Decimal('100'))
        self.activity = ActivityState(self.store.root / self.cfg.id / 'resident-state.json')
        self.activity.set(True)

    def test_autonomy_glance_and_paused_wake_never_mutate_foreground_callbacks(self):
        """Counterexample for A: during active Autonomy, Glance, and PausedTasks wake runs,
        chat.output and chat.approval MUST keep their exact foreground identities while background
        tools receive the background approval policy."""
        fg_outputs, fg_approvals, bg_tool_approvals = [], [], []
        observed_identities = []

        def fg_output(item):
            fg_outputs.append(item)

        def fg_approval(prompt=''):
            fg_approvals.append(prompt)
            return 'y'

        def tool_exec(name, args, approval, should_stop, owner_host_turn):
            bg_tool_approvals.append(approval)
            # Invoke the approval callback to verify foreground approval is NOT hit during background
            decision = approval('confirm background tool')
            return f'ran:{decision}', '成功', name

        schema = SimpleNamespace(
            name='read_text_file', description='read',
            inputSchema={'type': 'object', 'properties': {'path': {'type': 'string'}}},
        )
        tools = ToolDirectory([ToolBinding(schemas=lambda: [schema], execute=tool_exec, preview=lambda n, a: n)])

        step_box = {'n': 0}

        def model(messages, **kwargs):
            # Capture live callback identity INSIDE the running background turn!
            observed_identities.append((chat.output is fg_output, chat.approval is fg_approval))
            step_box['n'] += 1
            if step_box['n'] == 1:
                return _tool_msg([_call('read_text_file', {'path': 'a.txt'}, 'bg-c1')]), 50, 10, 0
            return _text_msg('Background done.'), 50, 10, 0

        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, approval=fg_approval, output=fg_output)
        self.addCleanup(chat.mcp_services.close)
        hub = Hub(self.cfg.name, self.activity, media_root=self.store.root / self.cfg.id / 'media',
                  data_root=self.store.root, config_root=self.root)
        hub.chat = chat

        # 1. AutonomyController.run()
        ctrl = AutonomyController(chat, hub)
        ctrl.run()
        self.assertTrue(observed_identities, 'Model was not invoked during autonomy run')
        self.assertTrue(all(out_ok and app_ok for out_ok, app_ok in observed_identities),
                        f'Foreground callbacks mutated while autonomy was running: {observed_identities}')
        self.assertEqual(fg_approvals, [], 'Foreground approval must NEVER be invoked by background turn')
        self.assertEqual(len(bg_tool_approvals), 1)
        self.assertIsNot(bg_tool_approvals[0], fg_approval)
        self.assertFalse(hub.autonomy_busy)
        self.assertFalse(hub.autonomy_interrupted.is_set())

        # 2. GlanceController.run()
        observed_identities.clear()
        step_box['n'] = 10  # skip tool call, go straight to reply
        glance = GlanceController(chat, hub, clock=SimpleNamespace(idle_seconds=lambda: 0))
        glance.platform_enabled = True
        glance._desktop_is_open = lambda: True
        glance._enabled = True
        chat.windows = SimpleNamespace(
            invoke=lambda name, args, **kw: ('Bare desktop.\n{"application":"desktop"}', '已降级', 'desktop')
        )
        glance.desktop_items = lambda: (['notes.txt'], False)
        with patch.object(hub.background_state, 'should_yield', return_value=True) as policy:
            self.assertTrue(ctrl.should_yield())
            self.assertTrue(glance.should_yield())
            self.assertEqual(policy.call_count, 2)
        glance.run()
        self.assertTrue(observed_identities)
        self.assertTrue(all(out_ok and app_ok for out_ok, app_ok in observed_identities),
                        f'Foreground callbacks mutated while glance was running: {observed_identities}')
        self.assertIs(chat.output, fg_output)
        self.assertIs(chat.approval, fg_approval)
        self.assertFalse(hub.autonomy_busy)

        # 3. PausedTasks._resume_wake() (long-task / paused wake resume)
        observed_identities.clear()
        paused_outputs = []
        PausedTasks._resume_wake(
            chat, {'autonomy_run_id': now(), 'autonomy_base_budget': '1'},
            'resume wake', {'persist_user': False, 'extra_context': ''},
            paused_outputs.append, ctrl,
        )
        self.assertTrue(observed_identities)
        self.assertTrue(all(out_ok and app_ok for out_ok, app_ok in observed_identities))
        self.assertIs(chat.output, fg_output)
        self.assertIs(chat.approval, fg_approval)
        self.assertFalse(hub.autonomy_busy)

        # 4. Ordinary foreground chat still uses fg_output and fg_approval
        step_box['n'] = 0
        fg_approvals.clear()
        chat.send('hello foreground')
        self.assertEqual(len(fg_approvals), 1, 'Foreground turn must still use fg_approval')


class TestItemBSingleWritersAndBoundaries(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.cfg, self.store = _make_role(self.root)
        self.budget = Budget(self.store, daily=Decimal('10'), monthly=Decimal('100'))

    def test_turn_state_isolates_memory_refs_and_rejects_late_old_turn_receipts(self):
        """Counterexample for B: TurnState must copy upstream dicts/lists and reject stale request_id callbacks."""
        turn = TurnState(recall_request_id='req-new')
        upstream = {'mem-1': 'search', 'mem-2': 'relevant'}
        self.assertTrue(turn.record_memory_receipt('req-new', upstream))
        # Mutate upstream shared dict AFTER receipt recorded -> fixed turn result must NOT change (B1 row 1)
        upstream['mem-1'] = 'MUTATED'
        upstream['mem-3'] = 'INJECTED'
        snap = turn.memory_ref_fields()
        self.assertEqual(snap['memory_refs'], ['mem-1', 'mem-2'])
        self.assertEqual(snap['memory_ref_kinds'], {'mem-1': 'search', 'mem-2': 'relevant'})

        # Late callback from an OLD request_id must be rejected and NOT overwrite current turn
        self.assertFalse(turn.record_memory_receipt('req-old', {'mem-stale': 'search'}))
        self.assertEqual(turn.memory_refs, ['mem-1', 'mem-2'])
        self.assertEqual(turn.memory_kinds, {'mem-1': 'search', 'mem-2': 'relevant'})

        # Legacy turn_memory_refs fallback on Chat must be retired from delivery.memory_ref_fields
        fake_legacy = SimpleNamespace(turn_memory_refs=['legacy-id'], turn_memory_kinds={'legacy-id': 'search'})
        self.assertEqual(chat_delivery.memory_ref_fields(fake_legacy), {'memory_refs': []})

    def test_initial_request_does_not_smuggle_chat_or_mutate_turn_memory_refs(self):
        """Counterexample for B: TurnContext must not clear chat.turn.memory_refs or expose initial.chat to ToolTurn."""
        for cls in (TurnContext, ToolTurn):
            for name, method in inspect.getmembers(cls, inspect.isfunction):
                self.assertFalse({'chat', 'hub'} & set(inspect.signature(method).parameters), name)
        request = TurnContext.__new__(TurnContext)
        request.heart_message = {'content': 'private'}
        request.thought_offer, request.heart_time = None, None
        request.projected_heart = 'note'
        request.time_ledger, request.time_ledger_base = {'content': ''}, ''
        messages = [request.heart_message]
        request._fit_private_context(messages, lambda: True)
        self.assertEqual(messages, [])
        self.assertIsNone(request.projected_heart)

    def test_hub_does_not_write_chat_cfg_or_use_dynamic_setattr_wiring(self):
        """Counterexample for B.3 / B1 row 4: Hub must not directly write chat.cfg.background_provider
        or loop setattr(chat, k, v) in serve_chat."""
        from veil.server import web_agent
        hub_src = inspect.getsource(web_agent.Hub)
        serve_src = inspect.getsource(web_agent.serve_chat)
        self.assertNotIn('self.chat.cfg.background_provider =', hub_src)
        self.assertNotIn('setattr(chat,', serve_src)

    def test_b2_exp1_headless_chat_without_hub(self):
        """B2 Experiment 1: Real Chat without Hub runs plain reply and authorized local tool turn
        through real delivery, real ledger, and offline model."""
        from veil.tools.tools_agent import FilesystemTools
        from tests.file_tool_fixture import file_tool_options

        files = FilesystemTools(self.root, self.cfg, self.store)
        (files.workspace / 'note.txt').write_text('secret-fact-42', encoding='utf-8')
        options = file_tool_options(files)
        outputs = []
        calls = {'n': 0}

        def model(messages, **kwargs):
            calls['n'] += 1
            if calls['n'] == 1:
                return _text_msg('Hello without Hub.'), 80, 20, 0
            if calls['n'] == 2:
                return _tool_msg([_call('read_text_file', {'path': 'note.txt'}, 'c-read')]), 90, 25, 0
            tool_out = next(m['content'] for m in messages if m.get('role') == 'tool')
            return _text_msg(f'Read content: {tool_out}'), 120, 30, 0

        chat = Chat(self.cfg, self.store, self.budget, model, **options, approval=lambda _p='': 'y', output=outputs.append)
        self.addCleanup(chat.mcp_services.close)

        # Turn 1: plain reply
        executions = []
        run = ToolTurn.run

        def inspect_execution(execution):
            params = set(inspect.signature(ToolTurn.__init__).parameters)
            self.assertFalse({'chat', 'session'} & params)
            self.assertLessEqual(len(params), 8)
            for owner in (execution, execution.context, execution.snapshots,
                          execution.deps, execution.hooks, execution.spec):
                self.assertFalse(any(value is chat for value in vars(owner).values()), type(owner).__name__)
            executions.append(execution)
            return run(execution)

        with patch.object(ToolTurn, 'run', inspect_execution):
            r1 = chat.send('Hi there')
        chat_delivery.emit_reply_bubbles(chat, outputs.append)
        self.assertEqual(r1, 'Hello without Hub.')
        # Turn 2: local tool + reply
        with patch.object(ToolTurn, 'run', inspect_execution):
            r2 = chat.send('Read note.txt')
        first, second = executions
        self.assertIsNot(first.turn, second.turn)
        self.assertIs(second.turn, chat.turn)
        with patch.object(chat.pending_approvals, 'confirm_delivery') as confirm:
            first._confirm_delivery([])
            confirm.assert_not_called()
            second._confirm_delivery([])
            confirm.assert_called_once_with([])
        chat_delivery.emit_reply_bubbles(chat, outputs.append)
        self.assertIn('secret-fact-42', r2)

        # Verify durable chat log, tool receipt, ledger, and next-turn readability
        rows = self.store.read(chat.path)
        self.assertTrue(any(r.get('role') == 'assistant' and 'Hello without Hub.' in r.get('content', '') for r in rows))
        self.assertTrue(any(r.get('role') == 'assistant' and 'secret-fact-42' in r.get('content', '') for r in rows))
        tool_rows = self.store.read(f'{self.cfg.id}/tools.jsonl')
        self.assertTrue(any(r.get('tool') == 'read_text_file' and r.get('state') == '成功' for r in tool_rows))
        self.assertTrue(any(isinstance(x, SavedBubble) for x in outputs))

        # Reopen Chat cleanly -> previous turns readable
        chat2 = Chat(self.cfg, self.store, self.budget, model, **options, approval=lambda _p='': 'y', output=lambda _: None)
        self.addCleanup(chat2.mcp_services.close)
        self.assertGreaterEqual(chat2.rounds, 2)

    def test_b2_exp2_standalone_input_coordinator_without_chat_or_hub(self):
        """B2 Experiment 2: Production InputCoordinator runs standalone with fake clock and real queue."""
        from veil.server.input_coordinator import InputCoordinator

        now_t = [100.0]
        coord = InputCoordinator(clock=lambda: now_t[0], composing_timeout=90.0)

        # Client A starts composing (seq 10); late seq 5 must be ignored!
        self.assertTrue(coord.set_composing(True, client_id='win-a', seq=10))
        self.assertTrue(coord.is_composing(include_queued=False))
        self.assertTrue(coord.set_composing(False, client_id='win-a', seq=5))
        self.assertTrue(coord.is_composing(include_queued=False), 'Late seq must not clear composing')

        # Client B starts composing; A finishes -> still composing due to B
        coord.set_composing(True, client_id='win-b', seq=1)
        coord.set_composing(False, client_id='win-a', seq=11)
        self.assertTrue(coord.is_composing(include_queued=False))

        # B times out after 90s -> pruned automatically
        now_t[0] += 95.0
        self.assertFalse(coord.is_composing(include_queued=False))

        # Transcribing voice holds occupancy
        coord.set_transcribing(True)
        self.assertTrue(coord.is_composing(include_queued=False))
        coord.set_transcribing(False)
        self.assertFalse(coord.is_composing(include_queued=False))

        # Interleaved user messages + preview claim rollback preserves order with zero loss/dup
        m1 = ChatInput('first', None, message_id='m1')
        m2 = ChatInput('second', None, message_id='m2')
        coord.enqueue(m1)
        coord.enqueue(m2)
        self.assertTrue(coord.steer_pending())

        # Preview steer without committing -> items stay in queue!
        previewed = coord.preview_steer(assemble=lambda rows, consume: (rows, consume))
        self.assertEqual([str(x) for x in previewed[0]], ['first', 'second'])
        self.assertFalse(coord.is_empty(), 'Uncommitted preview must NOT remove queued inputs')

        # Commit consume -> queue drained cleanly without duplication
        previewed[1]()
        self.assertTrue(coord.is_empty())

        # Command stops batch merging
        coord.enqueue(ChatInput('msg-a', None, message_id='ma'))
        coord.enqueue(ChatInput('/cost', None, message_id='mc'))
        first = coord.get_nowait()
        drained = coord.drain_batch(first)
        self.assertEqual([str(x) for x in drained], ['msg-a'])
        self.assertEqual(str(coord.get_nowait()), '/cost')

    def test_b2_exp5_swap_output_sink_without_rebuilding_chat(self):
        """B2 Experiment 5: Swap output boundary on same Chat instance without mutating chat.output/approval."""
        sink_a, sink_b = [], []
        active = {'sink': sink_a}
        observed_before_end = []

        def routed_output(item):
            active['sink'].append(item)

        step = {'n': 0}

        def model(messages, **kwargs):
            step['n'] += 1
            if step['n'] == 1:
                return _tool_msg([_call('send_message', {'text': 'bubble-one', 'done': False}, 'sm-1')]), 50, 10, 0
            if step['n'] == 2:
                # First bubble must already be observable BEFORE the turn finishes!
                observed_before_end.append(len([x for x in active['sink'] if isinstance(x, SavedBubble)]))
                return _text_msg('bubble-two'), 50, 10, 0
            return _text_msg('second-turn-on-sink-b'), 50, 10, 0

        chat = Chat(self.cfg, self.store, self.budget, model, approval=lambda _p='': 'y', output=routed_output)
        self.addCleanup(chat.mcp_services.close)
        fg_out, fg_app = chat.output, chat.approval

        chat.send('split reply please')
        chat_delivery.emit_reply_bubbles(chat, routed_output)
        self.assertEqual(observed_before_end, [1], 'First bubble must be emitted before whole turn ends')
        self.assertEqual(len([x for x in sink_a if isinstance(x, SavedBubble)]), 2)

        # Swap output sink at boundary without mutating chat.output or chat.approval
        active['sink'] = sink_b
        chat.send('turn on sink b')
        chat_delivery.emit_reply_bubbles(chat, routed_output)
        self.assertIs(chat.output, fg_out)
        self.assertIs(chat.approval, fg_app)
        self.assertEqual(len([x for x in sink_b if isinstance(x, SavedBubble)]), 1)
        self.assertEqual(len([x for x in sink_a if isinstance(x, SavedBubble)]), 2, 'Old sink received no new events')

        saved = {'kind': 'attachment', 'id': 'a' * 32, 'name': 'story.md', 'mime': 'text/plain',
                 'filename': 'a' * 32 + '.md', 'view': 'text', 'size': 5}
        chat.attachment_reader = Mock(return_value={'name': 'story.md', 'data': b'hello'})
        chat.attachment_saver = Mock(side_effect=[OSError('disk full'), saved])
        args = {'text': 'story', 'file': 'lab/story.md'}
        before = len(sink_b)
        self.assertEqual(chat_delivery.send_message(chat, args, 'failed')[1], '被拒绝')
        self.assertEqual(len(sink_b), before)
        self.assertEqual(chat_delivery.send_message(chat, args, 'sent')[1], '成功')
        self.assertEqual(sink_b[-1].row['attachments'], [saved])
        self.assertEqual(len(sink_b), before + 1)
        self.assertEqual(len([x for x in sink_a if isinstance(x, SavedBubble)]), 2)

    def test_item_b_continuous_sequence_normal_prefail_normal_late_callback_no_leakage(self):
        """Item B sequence: normal -> fail before dispatch -> normal + late old-turn callback.
        Verifies request_id, memory_refs/kinds, heart_note, stop_reason, cost ledger, and saved bubbles stay isolated."""
        recall_log = {'req': None, 'refs': {}}

        class _StubMemory:
            budgets_recall = False
            last_context_refs = []
            last_context_sources = {}

            def context(self, query, **kw):
                return []

            def bind_recall_request(self, rid):
                recall_log['req'] = rid
                recall_log['refs'][rid] = {f'mem-{rid[:6]}': 'search'}

            def receive_recall(self, rid):
                return dict(recall_log['refs'].get(rid, {}))

            def confirm_delivery(self, rid):
                pass

            def rollback_recall(self, rid):
                pass

            def save_recall_debug(self, rid):
                pass

            def notices(self):
                return []

        turn_num = {'n': 0}

        def model(messages, **kwargs):
            turn_num['n'] += 1
            if turn_num['n'] == 1:
                return _text_msg('<heart>warm-note-1</heart>Reply one'), 60, 15, 0
            if turn_num['n'] == 2:
                raise RequestNotSent('simulated pre-dispatch failure')
            return _text_msg('Reply three clean'), 70, 20, 0

        chat = Chat(self.cfg, self.store, self.budget, model, memory=_StubMemory(),
                    approval=lambda _p='': 'y', output=lambda _: None)
        self.addCleanup(chat.mcp_services.close)

        # 1. Normal turn with heart note & memory refs
        r1 = chat.send('first turn')
        self.assertEqual(r1, 'Reply one')
        rid1 = chat.turn.recall_request_id
        self.assertEqual(chat.turn.memory_refs, [f'mem-{rid1[:6]}'])
        self.assertEqual(chat.turn.heart_note, 'warm-note-1')

        # 2. Pre-dispatch failure -> reservation released, no assistant bubble saved, no leakage
        with self.assertRaises(RequestNotSent):
            chat.send('second turn fails')
        rid2 = chat.turn.recall_request_id
        self.assertNotEqual(rid2, rid1)
        self.assertEqual(chat.turn.memory_refs, [])
        self.assertIsNone(chat.turn.heart_note)

        # 3. Normal turn 3 -> clean request_id, own memory refs, no inherited heart_note/stop_reason
        r3 = chat.send('third turn')
        self.assertEqual(r3, 'Reply three clean')
        rid3 = chat.turn.recall_request_id
        self.assertNotIn(rid3, (rid1, rid2))
        self.assertEqual(chat.turn.memory_refs, [f'mem-{rid3[:6]}'])
        self.assertIsNone(chat.turn.heart_note)
        self.assertEqual(chat.turn.tool_stop_reason, '')

        # 4. Late callback from turn 1 MUST be rejected by TurnState of turn 3
        self.assertFalse(chat.turn.record_memory_receipt(rid1, {'mem-stale': 'search'}))
        self.assertFalse(chat.turn.record_heart_note('stale-heart', now(), request_id=rid1))
        self.assertFalse(chat.turn.record_stop_reason(rid1, 'stale-stop'))
        self.assertEqual(chat.turn.memory_refs, [f'mem-{rid3[:6]}'])
        self.assertIsNone(chat.turn.heart_note)
        self.assertEqual(chat.turn.tool_stop_reason, '')

        # Verify saved assistant bubbles: exactly 2 (turns 1 & 3), each carrying ONLY its own memory_refs
        assistants = [r for r in self.store.read(chat.path) if r.get('role') == 'assistant']
        self.assertEqual(len(assistants), 2)
        self.assertEqual(assistants[0]['memory_refs'], [f'mem-{rid1[:6]}'])
        self.assertEqual(assistants[1]['memory_refs'], [f'mem-{rid3[:6]}'])
        self.assertNotEqual(assistants[0]['request_id'], assistants[1]['request_id'])
        # Pending reservations must be 0 (pre-dispatch failure released cleanly, no double release)
        _, _, pending = self.budget.totals()
        self.assertEqual(pending, Decimal('0'))

    def test_user_stop_halts_subsequent_tools_in_same_batch(self):
        """Setting user_stop during one tool in a batch prevents any later tool in the same batch from running."""
        from veil.chat import tool_dispatch as chat_dispatch
        from veil.core.agent_types import RequestFailed
        from veil.tools.tools_agent import FilesystemTools
        from tests.file_tool_fixture import file_tool_options

        files = FilesystemTools(self.root, self.cfg, self.store)
        (files.workspace / 'note.txt').write_text('hello', encoding='utf-8')
        options = file_tool_options(files)
        seen = []

        def model(messages, **kwargs):
            return _tool_msg([
                _call('read_text_file', {'path': 'note.txt'}, 'c-1'),
                _call('send_message', {'text': 'AFTER_STOP'}, 'c-2'),
            ]), 90, 25, 0

        chat = Chat(self.cfg, self.store, self.budget, model, **options, approval=lambda _p='': 'y', output=lambda _: None)
        self.addCleanup(chat.mcp_services.close)
        real_exec = chat_dispatch._execute_tool_call

        def wrapped(c, call, *args, **kwargs):
            seen.append((call.function.name, c.user_stop.is_set()))
            res = real_exec(c, call, *args, **kwargs)
            if call.function.name == 'read_text_file':
                c.user_stop.set()
            return res

        with patch.object(chat_dispatch, '_execute_tool_call', wrapped):
            with self.assertRaises(RequestFailed):
                chat.send('Read and reply')

        self.assertEqual(seen, [('read_text_file', False)])
        self.assertEqual(chat.turn.sent_messages, [])

    def test_autonomy_flush_does_not_hold_input_lock_during_disk_io_and_preserves_order(self):
        """Autonomy disk writes and history reload run outside Hub.cond while preserving FIFO delivery order."""
        from veil.core.budget import ActivityState
        from veil.server.web_agent import Hub

        chat = Chat(self.cfg, self.store, self.budget, lambda m, **kw: (_text_msg('ok'), 10, 5, 0), output=lambda _: None)
        self.addCleanup(chat.mcp_services.close)
        hub = Hub(self.cfg.name, ActivityState(self.root / 'resident-state.json'),
                  media_root=self.root / 'media', data_root=self.root / 'data', config_root=self.root)
        hub.chat = chat
        emitted = []
        chat._held_autonomy_messages = {
            ('run-1', 'c1'): ({'role': 'assistant', 'content': 'first', 'request_id': 'r1', 'message_id': 'm1', 'autonomy_run_id': 'run-1'},
                              lambda b: emitted.append(b.row['content'])),
            ('run-1', 'c2'): ({'role': 'assistant', 'content': 'second', 'request_id': 'r1', 'message_id': 'm2', 'autonomy_run_id': 'run-1'},
                              lambda b: emitted.append(b.row['content'])),
        }

        entered_write = threading.Event()
        release_write = threading.Event()
        real_append = self.store.append

        def slow_append(path, row):
            if path == chat.path and row.get('content') == 'first':
                entered_write.set()
                release_write.wait(5)
            return real_append(path, row)

        with patch.object(self.store, 'append', slow_append):
            flusher = threading.Thread(target=hub._flush_autonomy_messages, daemon=True)
            flusher.start()
            self.assertTrue(entered_write.wait(2))
            # Updating composing state on another thread must NOT block on the slow disk write.
            done = threading.Event()
            def update_composing():
                hub.input_coordinator.set_composing(True, client_id='win-1', seq=1)
                hub.input_coordinator.set_composing(False, client_id='win-1', seq=2)
                done.set()
            updater = threading.Thread(target=update_composing, daemon=True)
            updater.start()
            self.assertTrue(done.wait(1.0), 'set_composing was blocked by autonomy disk flush')
            updater.join(1)
            release_write.set()
            flusher.join(5)

        self.assertEqual(emitted, ['first', 'second'])
        saved = [r['content'] for r in self.store.read(chat.path) if r.get('role') == 'assistant']
        self.assertEqual(saved, ['first', 'second'])

    def test_stop_cancels_unclaimed_bubbles_before_acknowledging_inflight_delivery(self):
        self._assert_stop_waits_for_autonomy_commit(held=True)

    def test_stop_does_not_acknowledge_direct_delivery_while_it_commits(self):
        self._assert_stop_waits_for_autonomy_commit(held=False)

    def _assert_stop_waits_for_autonomy_commit(self, *, held):
        from veil.server.web_agent import Hub

        chat = Chat(self.cfg, self.store, self.budget, lambda m, **kw: (_text_msg('ok'), 10, 5, 0), output=lambda _: None)
        self.addCleanup(chat.mcp_services.close)
        hub = Hub(self.cfg.name, ActivityState(self.root / 'resident-state.json'),
                  media_root=self.root / 'media', data_root=self.root / 'data', config_root=self.root)
        hub.chat = chat

        emitted = []
        def record(bubble):
            emitted.append(bubble.row['content'])

        if held:
            chat._held_autonomy_messages = {
                ('run', str(n)): ({'role': 'assistant', 'content': f'bubble {n}', 'request_id': 'r',
                                   'message_id': f'm{n}'}, record)
                for n in (1, 2)
            }
            deliver = hub._flush_autonomy_messages
            interrupted = chat.user_stop
        else:
            interrupted = hub.background_state.interrupted

            def deliver():
                chat.turn.autonomy = True
                with chat.background_turn('run', background_state=hub.background_state, message_lock=hub.cond,
                                          on_message=record, should_yield=hub.background_state.should_yield):
                    chat_delivery.send_message(chat, '{"text":"bubble 1"}', 'r', 'c1')

        entered_write = threading.Event()
        release_write = threading.Event()
        acknowledged = threading.Event()
        append = self.store.append

        def slow_append(path, row):
            if path == chat.path and row.get('content') == 'bubble 1':
                entered_write.set()
                release_write.wait(5)
            return append(path, row)

        def stop():
            if hub.stop_turn():
                acknowledged.set()

        with patch.object(self.store, 'append', slow_append):
            flush = threading.Thread(target=deliver, daemon=True)
            flush.start()
            self.assertTrue(entered_write.wait(2))
            halt = threading.Thread(target=stop, daemon=True)
            halt.start()
            try:
                self.assertTrue(interrupted.wait(2))
                self.assertFalse(acknowledged.is_set(), 'Stop acknowledged a bubble that was still committing')
                self.assertFalse(getattr(chat, '_held_autonomy_messages', None))
            finally:
                release_write.set()
                flush.join(2)
                halt.join(2)

        self.assertTrue(acknowledged.is_set())
        self.assertEqual(emitted, ['bubble 1'])


if __name__ == '__main__':
    unittest.main()
