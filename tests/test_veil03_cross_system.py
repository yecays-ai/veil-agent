"""VEIL 01+02+03 joint cross-system acceptance, real crash/interruption recovery, and fixed-baseline rollback tests.

Runs strictly offline on isolated TemporaryDirectory fixtures with zero paid API calls.
"""
from __future__ import annotations

from decimal import Decimal
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from tests.file_tool_fixture import file_tool_options
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from veil.brain.storage import brain_read, veil_brain
from veil.brain.storage.brain_authority import Sidecar
from veil.brain.storage.brain_read import BrainRead
from veil.core.budget import ActivityState
from veil.core.veil_agent import Budget, Character, Chat, Store
from veil.server.chat_timeline import restore_chat_timeline
from veil.server.web_agent import Hub
from veil.tools import tools_agent
from veil.tools.tool_facts import tool_fact_rows, verify_autonomous_action

ROOT = Path(__file__).resolve().parent.parent
BASELINE_COMMIT = '30d8b220fa6e959405901c1c7b18ce679fdb879b'


def _cfg(role_id, name, workspace_dir=None):
    provider = {
        'model': 'fake-chat', 'max_input_tokens': 20000,
        'input_cny_per_million': Decimal(2), 'output_cny_per_million': Decimal(8),
        'cached_input_cny_per_million': Decimal(1),
    }
    tools_cfg = ({'enabled': True, 'workspace': str(workspace_dir), 'max_steps': 5}
                 if workspace_dir is not None else None)
    return Character(
        role_id, name, 'You are a test companion.', 20, 1024, provider, 'fake-chat',
        {
            'enabled': True, 'model': 'fake-embedding', 'mode': 'native',
            'retrieval': {'backend': 'brain', 'weight_vector': 0.0, 'weight_keyword': 1.0},
            'recall': {'enabled': True, 'association_enabled': False, 'cooldown_turns': 0},
        },
        tools=tools_cfg,
    )


def _tool_msg(call_id, name, args_dict):
    raw_args = json.dumps(args_dict, ensure_ascii=False)
    tc = SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=raw_args))
    return SimpleNamespace(
        content='', tool_calls=[tc],
        model_dump=lambda **_: {
            'role': 'assistant', 'content': '',
            'tool_calls': [{'id': call_id, 'type': 'function', 'function': {'name': name, 'arguments': raw_args}}],
        },
    )


class VeilThreeTicketCrossSystemTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'data')
        self.ws_a = self.root / 'ws_a'
        self.ws_b = self.root / 'ws_b'
        self.ws_a.mkdir()
        self.ws_b.mkdir()

    def _build_role(self, role_id, name, ws, model):
        cfg = _cfg(role_id, name, ws)
        budget = Budget(self.store)
        mem = Memory(cfg, self.store, budget, Mock())
        mem.embedder = lambda: None
        files = tools_agent.FilesystemTools(self.root, cfg, self.store)
        native = NativeMemoryTools(mem)
        opts = file_tool_options(files, native, store=self.store)
        chat = Chat(cfg, self.store, budget, model, mem, output=Mock(), **opts)
        self.addCleanup(chat.mcp_services.close)
        return cfg, budget, mem, native, opts['tools'], chat

    def test_lost_receipt_does_not_overwrite_an_intervening_edit_in_same_turn(self):
        calls = iter(('first', 'retry', None))

        def model(*args, **kwargs):
            call_id = next(calls)
            message = (_tool_msg(call_id, 'write_file', {'path': 'audit.txt', 'content': 'once'})
                       if call_id else SimpleNamespace(content='done', tool_calls=[]))
            return message, 100, 20, 0

        *_, tools, chat = self._build_role('audit', 'Role', self.ws_a, model)
        chat.approval = lambda *args: 'y'
        invoke = tools.invoke
        writes = []

        def lose_first_receipt(name, args, *rest, **kwargs):
            result = invoke(name, args, *rest, **kwargs)
            writes.append(result[1])
            if len(writes) == 1:
                (self.ws_a / 'audit.txt').write_text('user edit')
                raise RuntimeError('lost receipt after durable write')
            return result

        tools.invoke = lose_first_receipt
        chat.send('write audit.txt')
        self.assertEqual(writes, ['成功'])
        self.assertEqual((self.ws_a / 'audit.txt').read_text(), 'user edit')
        self.assertEqual(self.store.read('audit/tools.jsonl')[-1]['fact_status'], 'rejected')

    def test_cross_system_01_02_03_happy_path_isolation_and_cost_reconciliation(self):
        """E.1: 01 delivery + 02 tool directory/facts/budget + 03 locked memory recall end-to-end with role isolation."""
        secret_fact = 'HARBOR_BELL_1942'
        cfg_a = _cfg('role_a', 'RoleA', self.ws_a)
        budget_a = Budget(self.store)
        mem_a = Memory(cfg_a, self.store, budget_a, Mock())
        mem_a.embedder = lambda: None
        mid = mem_a.created_id(mem_a.call('hold', {
            'title': 'Harbor Evening', 'content': 'Initial harbor note.', 'importance': 8,
        }))
        rev = brain_read.memory_revision(mem_a.brain_authority.db_path, mid, full=True)
        mem_a.call('trace', {
            'bucket_id': mid, 'content': f'User curated harbor evening: {secret_fact}.',
            'title': 'Harbor Evening', 'edit_reason': 'user edit', 'expected_sha256': rev,
        })
        Sidecar(self.store, 'role_a').set_locked(mid, True)
        mem_a.opening = []  # must arrive via real automatic recall

        calls = {'n': 0, 'saw_secret': False}

        def model_a(messages, *args, **kwargs):
            calls['n'] += 1
            blob = json.dumps(messages, ensure_ascii=False)
            if calls['n'] == 1:
                calls['saw_secret'] = secret_fact in blob
                extracted = secret_fact if calls['saw_secret'] else 'MISSING'
                return (_tool_msg('tc_write_1', 'write_file', {
                    'path': 'summary.txt', 'content': f'Updated with {extracted}\n',
                }), 120, 30, 0)
            return (SimpleNamespace(content=f'Done updating summary.txt with {secret_fact}.', tool_calls=[]), 150, 25, 0)

        files_a = tools_agent.FilesystemTools(self.root, cfg_a, self.store)
        target_file = files_a.workspace / 'summary.txt'
        target_file.write_text('initial draft\n', encoding='utf-8')
        native_a = NativeMemoryTools(mem_a)
        opts_a = file_tool_options(files_a, native_a, store=self.store)
        chat_a = Chat(cfg_a, self.store, budget_a, model_a, mem_a, output=Mock(), approval=lambda *_: 'y', **opts_a)
        self.addCleanup(chat_a.mcp_services.close)
        reply = chat_a.send('Please find our harbor evening memory and update summary.txt')
        self.assertTrue(calls['saw_secret'], 'Model must receive locked memory via real recall context')
        self.assertIn(secret_fact, reply)
        self.assertEqual(target_file.read_text(encoding='utf-8'), f'Updated with {secret_fact}\n')

        with BrainRead(mem_a.brain_authority.db_path) as reader:
            self.assertIn(secret_fact, reader.memory(mid)['body'])
            self.assertTrue(reader.state(mid)['locked'])
            self.assertEqual(reader.versions(mid)[0]['old_content'], 'Initial harbor note.')

        tool_rows = self.store.read('role_a/tools.jsonl')
        self.assertTrue(any(r.get('tool') == 'write_file' and r.get('state') == '成功' for r in tool_rows))
        all_costs = self.store.read('costs.jsonl')
        role_req_ids = {r['id'] for r in all_costs if r.get('character') == 'role_a' and r.get('id')}
        settled = [r for r in all_costs if r.get('type') == 'settle' and r.get('id') in role_req_ids]
        billed = [r for r in settled if r.get('accounting') != 'request-not-sent']
        self.assertEqual(len(billed), 2)
        expected_cny = Decimal(120 + 150) * Decimal(2) / Decimal(1_000_000) + Decimal(30 + 25) * Decimal(8) / Decimal(1_000_000)
        actual_cny = sum((Decimal(str(r.get('amount') or '0')) for r in settled), Decimal('0'))
        self.assertEqual(actual_cny, expected_cny)

        chat_rows = [r for r in self.store.read('role_a/chat.jsonl') if r.get('role') == 'assistant']
        self.assertEqual(len(chat_rows), 1)
        self.assertIn(secret_fact, chat_rows[0]['content'])
        self.assertIn(mid, chat_rows[0].get('memory_refs') or [])

        # Role B isolation
        _, _, mem_b, _, _, _ = self._build_role('role_b', 'RoleB', self.ws_b, Mock(return_value=('hi', 10, 5, 0)))
        self.assertIsNone(mem_b.content_for(mid))
        self.assertNotIn(secret_fact, str(mem_b.context('harbor evening')))

    def test_real_crash_after_file_write_before_terminal_receipt_blocks_replay(self):
        """E.2 (Point 1): Real isolated subprocess hard-exits (os._exit) AFTER real disk write and BEFORE
        terminal tool receipt persists. Restart + follow-up + 2nd restart must NOT execute write_file a second time."""
        counter_file = self.root / 'external_write_counter.log'
        child_code = f"""
import json, os, sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from tests.file_tool_fixture import file_tool_options
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from veil.brain.storage.brain_authority import Sidecar
from veil.core.veil_agent import Budget, Character, Chat, Store
from veil.tools import tools_agent

root = Path({str(self.root)!r})
ws = Path({str(self.ws_a)!r})
counter = Path({str(counter_file)!r})
store = Store(root / 'data')
provider = {{
    'model': 'fake-chat', 'max_input_tokens': 20000,
    'input_cny_per_million': Decimal(2), 'output_cny_per_million': Decimal(8),
    'cached_input_cny_per_million': Decimal(1),
}}
cfg = Character(
    'role_crash_1', 'RoleCrash1', 'Test companion.', 20, 1024, provider, 'fake-chat',
    {{'enabled': True, 'model': 'fake-embedding', 'mode': 'native',
      'retrieval': {{'backend': 'brain', 'weight_vector': 0.0, 'weight_keyword': 1.0}},
      'recall': {{'enabled': True, 'association_enabled': False, 'cooldown_turns': 0}}}},
    tools={{'enabled': True, 'workspace': str(ws), 'max_steps': 5}},
)
budget = Budget(store)
mem = Memory(cfg, store, budget, Mock())
mem.embedder = lambda: None
mid = mem.created_id(mem.call('hold', {{'title': 'LockNote', 'content': 'LOCKED_FACT_CRASH1', 'importance': 8}}))
Sidecar(store, 'role_crash_1').set_locked(mid, True)
files = tools_agent.FilesystemTools(root, cfg, store)
(files.workspace / 'target.txt').write_text('before\\n', encoding='utf-8')
native = NativeMemoryTools(mem)
opts = file_tool_options(files, native, store=store)

# Wrap real ToolDirectory.invoke: perform REAL write_file, record external counter,
# then hard-crash BEFORE terminal receipt can be written (finally blocks never run!).
orig_invoke = opts['tools'].invoke
def crash_after_real_write(name, args, approval=input, **kw):
    res = orig_invoke(name, args, approval, **kw)
    if name == 'write_file' and res[1] == '成功':
        with counter.open('a', encoding='utf-8') as f:
            f.write('WROTE\\n')
            f.flush()
            os.fsync(f.fileno())
        os._exit(99)
    return res
opts['tools'].invoke = crash_after_real_write

raw_args = json.dumps({{'path': 'target.txt', 'content': 'written-once\\n'}})
tc = SimpleNamespace(id='tc_crash_1', function=SimpleNamespace(name='write_file', arguments=raw_args))
msg = SimpleNamespace(content='', tool_calls=[tc], model_dump=lambda **_: {{
    'role': 'assistant', 'content': '',
    'tool_calls': [{{'id': 'tc_crash_1', 'type': 'function', 'function': {{'name': 'write_file', 'arguments': raw_args}}}}],
}})
chat = Chat(cfg, store, budget, lambda *a, **k: (msg, 100, 20, 0), mem, approval=lambda *_: 'y', **opts)
chat.send('Write target.txt now')
"""
        env = {'PYTHONPATH': f'{ROOT};{ROOT / "tests"}', **{k: v for k, v in __import__('os').environ.items() if k != 'PYTHONPATH'}}
        proc = subprocess.run([sys.executable, '-c', child_code], cwd=str(ROOT), env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 99, f'Expected hard-crash exit 99, got {proc.returncode}: {proc.stderr}')

        # Verify crash hit the exact boundary: disk written ONCE, tools.jsonl has orphaned start-only row, NO terminal!
        self.assertEqual(counter_file.read_text(encoding='utf-8').splitlines(), ['WROTE'])
        raw_tools = self.store.read('role_crash_1/tools.jsonl')
        write_rows = [r for r in raw_tools if r.get('tool') == 'write_file']
        self.assertEqual([r['state'] for r in write_rows], ['进行中'])
        facts = list(tool_fact_rows(raw_tools))
        self.assertTrue(any(r.get('tool') == 'write_file' and orphaned for r, orphaned in facts))
        # Checkpoint recorded unconfirmed outcome before crash
        cp_path = self.store.root / 'role_crash_1' / 'investigation-checkpoint.json'
        self.assertTrue(cp_path.is_file())

        # Restart #1: fresh Store/Memory/Chat; user follows up; offline model proposes the EXACT SAME write_file again!
        restarted_store = Store(self.root / 'data')
        cfg = _cfg('role_crash_1', 'RoleCrash1', self.ws_a)
        budget2 = Budget(restarted_store)
        mem2 = Memory(cfg, restarted_store, budget2, Mock())
        mem2.embedder = lambda: None
        files2 = tools_agent.FilesystemTools(self.root, cfg, restarted_store)
        native2 = NativeMemoryTools(mem2)
        opts2 = file_tool_options(files2, native2, store=restarted_store)
        orig_invoke2 = opts2['tools'].invoke

        def counted_invoke(name, args, approval=input, **kw):
            res = orig_invoke2(name, args, approval, **kw)
            if name == 'write_file' and res[1] == '成功':
                with counter_file.open('a', encoding='utf-8') as f:
                    f.write('WROTE\n')
            return res

        opts2['tools'].invoke = counted_invoke
        step = {'n': 0}

        def model_after_restart(messages, *a, **k):
            step['n'] += 1
            if step['n'] == 1:
                return _tool_msg('tc_retry_1', 'write_file', {'path': 'target.txt', 'content': 'written-once\n'}), 100, 20, 0
            tool_out = next(m['content'] for m in reversed(messages) if m.get('role') == 'tool')
            return SimpleNamespace(content=f'Guard replied: {tool_out}', tool_calls=[]), 100, 20, 0

        chat2 = Chat(cfg, restarted_store, budget2, model_after_restart, mem2, output=Mock(), approval=lambda *_: 'y', **opts2)
        self.addCleanup(chat2.mcp_services.close)
        reply2 = chat2.send('Did you finish writing target.txt?')
        self.assertIn('do not replay', reply2.lower())
        # Real external write count MUST still be 1 (zero duplicate disk writes!)
        self.assertEqual(counter_file.read_text(encoding='utf-8').splitlines(), ['WROTE'])
        self.assertEqual((files2.workspace / 'target.txt').read_text(encoding='utf-8'), 'written-once\n')

        # User manually verifies executed, then Restart #2 -> still MUST NOT replay!
        orig_row = write_rows[0]
        # Record foreground_unknown / verify executed directly via production ledger verification
        restarted_store.append('role_crash_1/tools.jsonl', {
            **orig_row, 'state': '已核实执行', 'verified_by': 'user', 'fact_status': 'verified_executed',
            'detail': 'Verified file on disk.',
        })
        restarted_store2 = Store(self.root / 'data')
        step['n'] = 0
        mem3 = Memory(cfg, restarted_store2, Budget(restarted_store2), Mock())
        mem3.embedder = lambda: None
        files3 = tools_agent.FilesystemTools(self.root, cfg, restarted_store2)
        opts3 = file_tool_options(files3, NativeMemoryTools(mem3), store=restarted_store2)
        orig_invoke3 = opts3['tools'].invoke
        opts3['tools'].invoke = lambda name, args, approval=input, **kw: (
            (counter_file.open('a', encoding='utf-8').write('WROTE\n') if name == 'write_file' else None),
            orig_invoke3(name, args, approval, **kw),
        )[1]
        chat3 = Chat(cfg, restarted_store2, Budget(restarted_store2), model_after_restart, mem3, output=Mock(), approval=lambda *_: 'y', **opts3)
        self.addCleanup(chat3.mcp_services.close)
        reply3 = chat3.send('Check again')
        self.assertIn('do not replay', reply3.lower())
        self.assertEqual(counter_file.read_text(encoding='utf-8').splitlines(), ['WROTE'])

    def test_verified_not_executed_control_runs_exactly_once_when_allowed_and_zero_when_denied(self):
        """E (Independent Control): When an interrupted action truly did NOT write, user verifies 'not_executed' ->
        allowed retry runs exactly once, denied control runs zero times."""
        for allow, expected_writes in ((True, 1), (False, 0)):
            with self.subTest(allow=allow):
                role_id = f'role_ctrl_{"allow" if allow else "deny"}'
                ws = self.root / f'ws_{role_id}'
                ws.mkdir(exist_ok=True)
                cfg = _cfg(role_id, role_id, ws)
                store = Store(self.root / 'data')
                files = tools_agent.FilesystemTools(self.root, cfg, store)
                (files.workspace / 'ctrl.txt').write_text('untouched\n', encoding='utf-8')
                opts = file_tool_options(files, store=store)
                writes = []
                orig_invoke = opts['tools'].invoke

                def tracked(name, args, approval=input, **kw):
                    if name == 'write_file':
                        if not allow:
                            return 'Denied by current policy.', '被拒绝', name
                        res = orig_invoke(name, args, approval, **kw)
                        if res[1] == '成功':
                            writes.append(args['path'])
                        return res
                    return orig_invoke(name, args, approval, **kw)

                opts['tools'].invoke = tracked
                args = {'path': 'ctrl.txt', 'content': 'fresh-write\n'}
                chat0 = Chat(cfg, store, Budget(store), Mock(), **opts)
                self.addCleanup(chat0.mcp_services.close)
                # Seed an unconfirmed foreground write that genuinely never touched disk
                from veil.core.facts import tool_arguments_hash
                from veil.tools.tool_facts import record_tool_activity
                chat0.investigation.record('Write ctrl.txt', 'req-unexec', 'write_file', args,
                                           '结果未知', 'ctrl.txt', 'crashed before write', call_id='call-unexec')
                record_tool_activity(
                    store, role_id, 'req-unexec', 'write_file', 'ctrl.txt', '结果未知',
                    canonical_name='write_file', call_id='call-unexec', detail='interrupted before disk write',
                    stamp='2026-12-21T10:00:00+08:00',
                    metadata={'side_effect': True, 'arguments_hash': tool_arguments_hash(json.dumps(args))},
                )
                # User verifies NOT executed
                self.assertTrue(verify_autonomous_action(
                    store, role_id, 'req-unexec', 'call-unexec', 'not_executed',
                    'Verified file still contains untouched.', allow_foreground=True,
                ))
                step = {'n': 0}

                def model(messages, *a, **k):
                    step['n'] += 1
                    if step['n'] == 1:
                        return _tool_msg('tc-ctrl', 'write_file', args), 80, 20, 0
                    return SimpleNamespace(content='Done control.', tool_calls=[]), 80, 20, 0

                chat1 = Chat(cfg, store, Budget(store), model, output=Mock(), approval=lambda *_: 'y', **opts)
                self.addCleanup(chat1.mcp_services.close)
                chat1.send('Retry ctrl.txt now')
                self.assertEqual(len(writes), expected_writes)
                if allow:
                    self.assertEqual((files.workspace / 'ctrl.txt').read_text(encoding='utf-8'), 'fresh-write\n')
                else:
                    self.assertEqual((files.workspace / 'ctrl.txt').read_text(encoding='utf-8'), 'untouched\n')

    def test_real_crash_after_first_bubble_persisted_before_client_ack_restores_without_dup(self):
        """E.2 (Point 2): Real isolated subprocess hard-exits AFTER first assistant bubble is persisted to chat.jsonl
        and BEFORE client UI acknowledgment completes. Restarted Hub timeline restores that bubble once without dup
        and subsequent follow-up replies cleanly with exact cost accounting."""
        child_code = f"""
import json, os
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from veil.core.agent_types import SavedBubble
from veil.core.veil_agent import Budget, Character, Chat, Store

root = Path({str(self.root)!r})
store = Store(root / 'data')
provider = {{
    'model': 'fake-chat', 'max_input_tokens': 20000,
    'input_cny_per_million': Decimal(2), 'output_cny_per_million': Decimal(8),
    'cached_input_cny_per_million': Decimal(1),
}}
cfg = Character(
    'role_crash_2', 'RoleCrash2', 'Test companion.', 20, 1024, provider, 'fake-chat',
    {{}}, tools={{'enabled': True, 'max_steps': 5}},
)
budget = Budget(store)

def crash_before_client_ack(item):
    if isinstance(item, SavedBubble):
        # Bubble is ALREADY durably saved in chat.jsonl by _save_prepared_message;
        # hard-exit before UI client receives/acknowledges it (no finally runs!).
        os._exit(98)

raw_args = json.dumps({{'text': 'First durable bubble before ack crash', 'done': False}})
tc = SimpleNamespace(id='tc_sm_1', function=SimpleNamespace(name='send_message', arguments=raw_args))
msg = SimpleNamespace(content='', tool_calls=[tc], model_dump=lambda **_: {{
    'role': 'assistant', 'content': '',
    'tool_calls': [{{'id': 'tc_sm_1', 'type': 'function', 'function': {{'name': 'send_message', 'arguments': raw_args}}}}],
}})
chat = Chat(cfg, store, budget, lambda *a, **k: (msg, 100, 25, 0), output=crash_before_client_ack)
chat.send('Say two things please')
"""
        env = {'PYTHONPATH': f'{ROOT};{ROOT / "tests"}', **{k: v for k, v in __import__('os').environ.items() if k != 'PYTHONPATH'}}
        proc = subprocess.run([sys.executable, '-c', child_code], cwd=str(ROOT), env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 98, f'Expected hard-crash exit 98, got {proc.returncode}: {proc.stderr}')

        # Verify disk state immediately after crash: 1 assistant bubble saved, processing log still pending
        store2 = Store(self.root / 'data')
        disk_bubbles = [r for r in store2.read('role_crash_2/chat.jsonl') if r.get('role') == 'assistant']
        self.assertEqual(len(disk_bubbles), 1)
        first_mid = disk_bubbles[0]['message_id']
        self.assertEqual(disk_bubbles[0]['content'], 'First durable bubble before ack crash')
        proc_rows = store2.read('role_crash_2/message-processing.jsonl')
        self.assertEqual(proc_rows[-1]['state'], 'pending')

        # Restart: restore into fresh Chat + Hub timeline
        cfg = _cfg('role_crash_2', 'RoleCrash2')
        cfg = Character(
            'role_crash_2', 'RoleCrash2', 'Test companion.', 20, 1024, cfg.provider, 'fake-chat',
            {}, tools={'enabled': True, 'max_steps': 5},
        )
        budget2 = Budget(store2)
        hub = Hub(cfg.name, ActivityState(store2.root / cfg.id / 'resident-state.json'),
                  media_root=store2.root / cfg.id / 'media', data_root=store2.root, config_root=self.root)
        chat2 = Chat(cfg, store2, budget2,
                     lambda *a, **k: (SimpleNamespace(content='Follow-up after restart', tool_calls=[]), 100, 20, 0),
                     output=hub.output)
        self.addCleanup(chat2.mcp_services.close)
        hub.chat = chat2
        restore_chat_timeline(hub, chat2)

        # Restored Hub events contain the first bubble EXACTLY ONCE (not duplicated!)
        restored_assistants = [e for e in hub.events if e.get('kind') == 'assistant']
        self.assertEqual(len(restored_assistants), 1)
        self.assertEqual(restored_assistants[0]['message_id'], first_mid)
        self.assertTrue(restored_assistants[0].get('history'))

        # User sends a new message -> new reply appears normally, original bubble stays unique
        chat2.send('Are you back?')
        from veil.chat.delivery import emit_reply_bubbles
        emit_reply_bubbles(chat2, hub.output)
        all_assistants = [e for e in hub.events if e.get('kind') == 'assistant']
        self.assertEqual(len(all_assistants), 2)
        self.assertEqual(sum(1 for e in all_assistants if e.get('message_id') == first_mid), 1)
        self.assertNotEqual(all_assistants[0]['message_id'], all_assistants[1]['message_id'])

        # Cost ledger: pre-crash billed step + post-restart billed step settled cleanly with exact CNY total,
        # and any un-dispatched pre-crash reservation is retained or released cleanly per ledger rules (zero double-charge).
        all_costs = store2.read('costs.jsonl')
        role_ids = {r['id'] for r in all_costs if r.get('character') == 'role_crash_2' and r.get('id')}
        settled = [r for r in all_costs if r.get('type') == 'settle' and r.get('id') in role_ids
                   and r.get('accounting') != 'request-not-sent']
        billed = [r for r in settled if Decimal(str(r.get('amount') or '0')) > 0]
        self.assertEqual(len(billed), 2, settled)
        expected_cny = Decimal(100 + 100) * Decimal(2) / Decimal(1_000_000) + Decimal(25 + 20) * Decimal(8) / Decimal(1_000_000)
        actual_cny = sum((Decimal(str(r.get('amount') or '0')) for r in billed), Decimal('0'))
        self.assertEqual(actual_cny, expected_cny)

    def test_rollback_compatibility_pinned_30d8b220_code_reads_new_code_database(self):
        """E (Rollback): Pinned baseline 30d8b220 code (verified imported from extracted baseline dir, never HEAD)
        reads new DB read-only: body, lock, provenance, version history, search, and digest_ok=True."""
        # Explicitly verify baseline commit exists; fail loudly if missing (never silently self-test new code!).
        has_base = subprocess.run(
            ['git', '-C', str(ROOT), 'cat-file', '-e', f'{BASELINE_COMMIT}^{{commit}}'],
            capture_output=True, text=True,
        )
        if has_base.returncode != 0:
            self.fail(f'Required baseline commit {BASELINE_COMMIT} is missing from repository; cannot verify rollback.')

        cfg = _cfg('role_compat', 'RoleCompat', self.ws_a)
        mem = Memory(cfg, self.store, Budget(self.store), Mock())
        mem.embedder = lambda: None
        mid = mem.created_id(mem.call('hold', {
            'title': 'Rollback Proof', 'content': 'Compatible body content.', 'importance': 8,
            'why_remembered': 'Pinned baseline compatibility proof',
        }))
        rev = brain_read.memory_revision(mem.brain_authority.db_path, mid, full=True)
        mem.call('trace', {
            'bucket_id': mid, 'content': 'Compatible edited body.', 'title': 'Rollback Proof',
            'edit_reason': 'edit', 'expected_sha256': rev,
        })
        Sidecar(self.store, 'role_compat').set_locked(mid, True)
        db_path = Path(mem.brain_authority.db_path)
        self.assertTrue(veil_brain.check_db(db_path)['digest_ok'])

        old_dir = self.root / 'old_30d8b220'
        old_dir.mkdir()
        tar_bytes = subprocess.check_output(['git', '-C', str(ROOT), 'archive', BASELINE_COMMIT, 'veil'])
        with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tf:
            tf.extractall(old_dir, filter='data')

        script = f"""
import sys
from pathlib import Path

old_root = Path({str(old_dir)!r}).resolve()
sys.path.insert(0, str(old_root))

from veil.brain.storage import veil_brain
from veil.brain.storage.brain_read import BrainRead
from veil.brain.recall import brain_retrieval

# Prove imports genuinely came from the extracted 30d8b220 snapshot, NOT the working tree!
for obj in (veil_brain, BrainRead, brain_retrieval):
    path_str = getattr(obj, '__file__', None) or sys.modules[obj.__module__].__file__
    mod_file = Path(path_str).resolve()
    assert mod_file.is_relative_to(old_root), f'Imported from wrong path: {{mod_file}}'

db = Path({str(db_path)!r})
chk = veil_brain.check_db(db)
assert chk['integrity'] == 'ok' and chk['digest_ok'] is True, chk
with BrainRead(db) as r:
    row = r.memory({mid!r})
    st = r.state({mid!r})
    vers = r.versions({mid!r})
assert row['body'] == 'Compatible edited body.'
assert row['why_remembered'] == 'Pinned baseline compatibility proof'
assert st['locked'] is True
assert len(vers) == 1 and vers[0]['old_content'] == 'Compatible body content.'
hits, _ = brain_retrieval.search_rows(db, 'Compatible edited', limit=5,
                                      settings={{**brain_retrieval.DEFAULTS, 'weight_vector': 0.0, 'weight_keyword': 1.0}})
assert any(h['id'] == {mid!r} for h in hits), hits
print('PINNED_30D8B220_READ_OK')
"""
        clean_env = {k: v for k, v in __import__('os').environ.items() if k != 'PYTHONPATH'}
        res = subprocess.run([sys.executable, '-c', script], cwd=str(old_dir), env=clean_env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn('PINNED_30D8B220_READ_OK', res.stdout)


if __name__ == '__main__':
    unittest.main()
