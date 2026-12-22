"""Closure tests for VEIL-03 V2 items C (MCP side-effect/permission split) and D (structured tool facts)."""
from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from tests.test_wake_control import write_wake_character
from veil.chat.chat_search import search_tool_history
from veil.core.agent_types import now
from veil.core.budget import Budget
from veil.system.ledger_recovery import Store
from veil.core.facts import tool_arguments_hash
from veil.integrations.mcp_services import MCPServices
from veil.integrations.qq_adapter import QQAdapter
from veil.integrations.qq_social import Social
from veil.system.diagnostics import recent_issues
from veil.tools.subagents import Subagents, _build_subagent_tools
from veil.tools.tool_access import ToolDirectory
from veil.tools.tool_activity import recent_tool_facts_context, tool_activity_metadata
from veil.tools.tool_facts import (
    classify_tool_fact_row, record_tool_activity, replay_receipt,
    side_effect_receipts, tool_fact_rows, verify_autonomous_action,
)


_PNG_1X1 = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a8b8AAAAASUVORK5CYII='
)


class _StubQQAdapter(Social):
    """Local QQ adapter double exposing the real QQ tool catalog and QQAdapter policy."""

    subagent_readable = QQAdapter.subagent_readable
    needs_checkpoint = staticmethod(QQAdapter.needs_checkpoint)

    def __init__(self):
        self.enabled = True
        self.error = ''
        self.calls = []

    def set_enabled(self, enabled):
        self.enabled = bool(enabled)

    def active(self):
        return self.enabled

    def invoke(self, name, args, approval, *, should_stop=None):
        if not self.enabled:
            return 'QQ is off.', '出错', 'qq:' + name
        self.calls.append((name, dict(args or {})))
        if name == 'picture':
            return json.dumps({
                'ok': True, 'ref': args.get('ref'), 'index': args.get('index', 0),
                'bytes': len(_PNG_1X1),
            }, ensure_ascii=False), '成功', 'qq:picture'
        if name == 'browse':
            return json.dumps({
                'ok': True, 'view': (args or {}).get('view', 'recent'), 'items': [],
            }, ensure_ascii=False), '成功', 'qq:browse'
        if name == 'space':
            return json.dumps({
                'ok': True, 'action': (args or {}).get('action'), 'posts': [],
            }, ensure_ascii=False), '成功', 'qq:space'
        return json.dumps({'ok': True, 'tool': name}, ensure_ascii=False), '成功', 'qq:' + name


class _StubNotices:
    def __init__(self, role_dir: Path):
        self.path = role_dir / 'user-notices.jsonl'

    def add(self, *args, **kwargs):
        return None

    def record_timeline(self, *args, **kwargs):
        return None


def _make_cfg(root: Path, *, host_execution=True):
    return write_wake_character(
        root, input_tokens=32768, output_tokens=400, persona='Test persona.',
        character='user_name = "Lan"',
        config=f'[tools]\nenabled = true\nhost_execution = {"true" if host_execution else "false"}\n',
    )


def _tool_call(name, args, call_id='c1'):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(args, ensure_ascii=False)),
    )


class TestItemCMcpSideEffectAndAuthorization(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = _make_cfg(self.root)
        self.store = Store(self.root / 'data')
        (self.root / 'data' / self.cfg.id).mkdir(parents=True, exist_ok=True)
        self.mcp = MCPServices(
            self.root / 'data' / self.cfg.id / 'mcp-services.json',
            cfg=self.cfg,
            host_execution_allowed=lambda: True,
        )
        self.mcp.save({'enabled': True, 'services': [
            {'id': 'qq', 'adapter': 'qq', 'builtin': True, 'enabled': True}]})
        self.qq = _StubQQAdapter()
        self.mcp.register_adapter('qq', self.qq)
        self.addCleanup(self.mcp.close)
        self.addCleanup(self.tmp.cleanup)
        self.subs = Subagents(_StubNotices(self.root / 'data' / self.cfg.id))
        self.deps = {
            'mcp_services': self.mcp,
            'tools': ToolDirectory([]),
            'store': self.store,
            'workspace': self.root / 'data' / self.cfg.id / 'workspace',
            'step_cfg': self.cfg,
            'budget': Budget(self.store),
            'host_access': True,
            'parse_args': lambda raw: json.loads(raw or '{}'),
        }
        self.deps['workspace'].mkdir(parents=True, exist_ok=True)

    def _invoke(self, name, args, *, mode='full', allowed_names=None, step=0, sub_id='sub-1111111111111111'):
        if allowed_names is None:
            offered = _build_subagent_tools(
                self.deps['tools'], self.mcp, host_access=(mode != 'readonly'), mode=mode, has_host_jobs=False
            )
            allowed_names = {s['function']['name'] for s in offered}
        data = {
            'subagent_id': sub_id,
            'execution_task_id': 'task-1',
            'mode': mode,
            'cwd': '',
        }
        return self.subs._invoke_tool(
            _tool_call(name, args, f'call-{step}'),
            allowed_names,
            self.deps,
            mode != 'readonly',
            lambda: False,
            data,
            step,
            0,
        )

    def test_full_subagent_and_main_agree_on_parameter_level_qq_side_effects(self):
        """Counterexample for C: picture / browse(recent) / space(feeds) must not false-block on repeat,
        while browse(unread) and space(comment) MUST be treated as side effects and guarded."""
        pic_args = {'ref': 'qq-0123456789abcdef0123456789abcdef', 'index': 0}
        # Main chat classification via MCPServices.needs_checkpoint
        self.assertFalse(self.mcp.needs_checkpoint('mcp__qq__picture', pic_args))
        self.assertFalse(self.mcp.needs_checkpoint('mcp__qq__browse', {'view': 'recent'}))
        self.assertTrue(self.mcp.needs_checkpoint('mcp__qq__browse', {'view': 'unread'}))
        self.assertFalse(self.mcp.needs_checkpoint('mcp__qq__space', {'action': 'feeds'}))
        self.assertFalse(self.mcp.needs_checkpoint('mcp__qq__space', {'action': 'timeline'}))
        self.assertFalse(self.mcp.needs_checkpoint('mcp__qq__space', {'action': 'detail', 'ref': 'r1'}))
        self.assertTrue(self.mcp.needs_checkpoint('mcp__qq__space', {'action': 'comment', 'ref': 'r1', 'text': 'hi'}))

        # Repeat picture read in full subagent: both calls succeed (old code rejected the 2nd!)
        _, state1, _, _, _ = self._invoke('mcp__qq__picture', pic_args, step=0)
        _, state2, _, _, _ = self._invoke('mcp__qq__picture', pic_args, step=1)
        self.assertEqual((state1, state2), ('成功', '成功'))

        # Repeat browse(recent) and space(feeds): both succeed
        _, b1, _, _, _ = self._invoke('mcp__qq__browse', {'view': 'recent'}, step=2)
        _, b2, _, _, _ = self._invoke('mcp__qq__browse', {'view': 'recent'}, step=3)
        self.assertEqual((b1, b2), ('成功', '成功'))
        _, s1, _, _, _ = self._invoke('mcp__qq__space', {'action': 'feeds'}, step=4)
        _, s2, _, _, _ = self._invoke('mcp__qq__space', {'action': 'feeds'}, step=5)
        self.assertEqual((s1, s2), ('成功', '成功'))

        # Side-effect variants MUST be guarded against replay
        _, u1, _, _, _ = self._invoke('mcp__qq__browse', {'view': 'unread'}, step=6)
        res_u2, u2, _, _, _ = self._invoke('mcp__qq__browse', {'view': 'unread'}, step=7)
        self.assertEqual((u1, u2), ('成功', '被拒绝'))
        self.assertIn('do not replay', res_u2)

        comment_args = {'action': 'comment', 'ref': 'qq-post-1', 'text': 'hello'}
        _, c1, _, _, _ = self._invoke('mcp__qq__space', comment_args, step=8)
        res_c2, c2, _, _, _ = self._invoke('mcp__qq__space', comment_args, step=9)
        self.assertEqual((c1, c2), ('成功', '被拒绝'))
        self.assertIn('do not replay', res_c2)

        # Persisted tools.jsonl side_effect flags match MCPServices.needs_checkpoint
        rows = [r for r in self.store.read(f'{self.cfg.id}/tools.jsonl') if r.get('state') == '成功']
        by_key = {(r['tool'], r['call_id']): r['side_effect'] for r in rows}
        self.assertFalse(by_key[('mcp__qq__picture', 'sub-1111111111111111:0:0')])
        self.assertFalse(by_key[('mcp__qq__browse', 'sub-1111111111111111:2:0')])
        self.assertFalse(by_key[('mcp__qq__space', 'sub-1111111111111111:4:0')])
        self.assertTrue(by_key[('mcp__qq__browse', 'sub-1111111111111111:6:0')])
        self.assertTrue(by_key[('mcp__qq__space', 'sub-1111111111111111:8:0')])

    def test_readonly_subagent_cannot_see_or_call_qq_even_with_forged_allowlist(self):
        offered = _build_subagent_tools(
            self.deps['tools'], self.mcp, host_access=False, mode='readonly', has_host_jobs=False
        )
        names = {s['function']['name'] for s in offered}
        self.assertFalse(any(n.startswith('mcp__qq__') for n in names))
        # Even if a stale/forged allowlist includes mcp__qq__picture, execution re-checks mode & policy
        _, state, _, _, _ = self._invoke(
            'mcp__qq__picture', {'ref': 'qq-1'}, mode='readonly', allowed_names={'mcp__qq__picture'}, step=0
        )
        self.assertEqual(state, '被拒绝')
        self.assertEqual(self.qq.calls, [])

    def test_disable_revoke_or_rebuild_after_catalog_blocks_stale_grant_and_allows_fresh_valid_call(self):
        offered = _build_subagent_tools(
            self.deps['tools'], self.mcp, host_access=True, mode='full', has_host_jobs=False
        )
        allowed = {s['function']['name'] for s in offered}
        self.assertIn('mcp__qq__picture', allowed)

        # Disable qq service AFTER catalog generation -> stale allowlist must be denied at invoke time
        for svc in self.mcp.config['services']:
            if svc['id'] == 'qq':
                svc['enabled'] = False
        _, state_disabled, _, _, _ = self._invoke(
            'mcp__qq__picture', {'ref': 'qq-1'}, mode='full', allowed_names=allowed, step=0
        )
        self.assertEqual(state_disabled, '被拒绝')
        self.assertEqual(self.qq.calls, [])

        # Re-enable and rebuild adapter -> fresh valid request executes normally
        for svc in self.mcp.config['services']:
            if svc['id'] == 'qq':
                svc['enabled'] = True
        fresh_qq = _StubQQAdapter()
        self.mcp.register_adapter('qq', fresh_qq)
        _, state_fresh, _, _, _ = self._invoke(
            'mcp__qq__picture', {'ref': 'qq-2'}, mode='full', allowed_names=allowed, step=1
        )
        self.assertEqual(state_fresh, '成功')
        self.assertEqual(len(fresh_qq.calls), 1)
        self.assertEqual(self.qq.calls, [])

    def test_external_mcp_permission_downgrade_and_worker_rebuild_reject_stale_approval(self):
        """External MCP: approval granted before worker rebuild or permission revocation cannot bypass current policy."""
        from veil.tools import approvals

        class _FakeWorker:
            def __init__(self, tag):
                self.tag = tag
                self.retired = False
                self.closing = SimpleNamespace(is_set=lambda: False)
                self.thread = SimpleNamespace(is_alive=lambda: True)
                self.ready = SimpleNamespace(done=lambda: True, result=lambda: None)
                self.tools = [SimpleNamespace(name='ping', description='ping', inputSchema={'type': 'object', 'properties': {}})]
                self.calls = []
                self.stderr_tail = None
                self.observer_url = None
                self.tool_limit_hit = False

            def call(self, tool_name, forward, should_stop=None):
                self.calls.append((tool_name, forward))
                return f'ok:{self.tag}'

            def stop(self):
                self.retired = True

            def close(self):
                self.retired = True

        svc = {'id': 'demo', 'enabled': True, 'permission': 'ask', 'transport': 'http', 'url': 'http://127.0.0.1:9', 'cwd': ''}
        self.mcp.config['services'].append(svc)
        w1 = _FakeWorker('w1')
        link = self.mcp._link('demo')
        link.worker = w1

        # 1. Worker rebuilt with same service name while approval prompt is in flight -> old grant must be rejected
        def approve_after_rebuild(_prompt):
            link.worker = _FakeWorker('w2')
            return 'y'

        _, state_rebuilt, _ = self.mcp.invoke('mcp__demo__ping', {}, approve_after_rebuild, host_task=True)
        self.assertEqual(state_rebuilt, '被拒绝')
        self.assertEqual(w1.calls, [])
        self.assertEqual(link.worker.calls, [])

        # 2. Expired approval grant cannot execute
        def expired_approval(prompt, **_kwargs):
            return approvals.ApprovalDecision(
                status=approvals.STATUS_APPROVED, grant_id='g-exp', kind='action',
                scope={'op': 'mcp_call', 'service': 'demo', 'tool': 'ping', 'args': {}},
                expires_at=0.0,
            )

        _, state_expired, _ = self.mcp.invoke('mcp__demo__ping', {}, expired_approval, host_task=True)
        self.assertEqual(state_expired, '被拒绝')
        self.assertEqual(link.worker.calls, [])

        # 3. Fresh valid approval on current worker succeeds
        _, state_ok, _ = self.mcp.invoke('mcp__demo__ping', {}, lambda _p: 'y', host_task=True)
        self.assertEqual(state_ok, '成功')
        self.assertEqual(len(link.worker.calls), 1)


class TestItemDStructuredToolFacts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root)
        (self.root / 'role_d').mkdir(parents=True, exist_ok=True)
        self.addCleanup(self.tmp.cleanup)

    def test_delegate_records_confirmation_but_does_not_replay_same_call(self):
        name = 'mcp__galatea_garden__create_reply'
        payload = json.dumps({'hint': 'x' * 500, 'status': 'write_confirmation_required'})
        service = SimpleNamespace(
            schemas=lambda **kw: [{'type': 'function', 'function': {'name': name}}],
            permission_for=lambda *a, **kw: 'allow', subagent_readable=lambda _: False,
            needs_checkpoint=lambda *a: True, invoke=lambda *a, **kw: (payload, '成功', name))
        deps = dict(store=self.store, parse_args=json.loads, mcp_services=service, tools=None, step_cfg=SimpleNamespace())
        schemas = _build_subagent_tools(None, service, host_access=True, mode='full', has_host_jobs=False)
        names = {schema['function']['name'] for schema in schemas}
        call = SimpleNamespace(function=SimpleNamespace(name=name, arguments='{"thread_id":9}'))
        data = dict(mode='full', subagent_id='sub-a', execution_task_id='task', cwd='')
        for step in range(2):
            result = Subagents._invoke_tool(SimpleNamespace(role='role_d'), call, names, deps, True,
                                            lambda: False, data, step, 0)
            self.assertEqual(result[1], '成功' if step == 0 else '被拒绝')
        call.function.arguments = '{"thread_id":9,"confirmed":true}'
        self.assertEqual(Subagents._invoke_tool(SimpleNamespace(role='role_d'), call, names, deps, True,
                                               lambda: False, data, 2, 0)[1], '成功')
        row, _ = next(tool_fact_rows(self.store.read('role_d/tools.jsonl')))
        self.assertEqual(row['fact_status'], 'confirmation_required')
        self.assertNotIn('write_confirmation_required', row['detail'])

    def test_wording_changes_truncation_and_json_key_order_do_not_change_conclusion_or_replay(self):
        """Counterexample for D: changing detail wording/language/truncation/JSON key order must NOT alter
        classification, search, model context, diagnostics, or replay guard for structured records."""
        args = {'path': 'lab/out.txt', 'content': 'hello'}
        args_hash = tool_arguments_hash(json.dumps(args))

        # 1. Unconfirmed foreground side-effect error with DIFFERENT wording (no "执行结果未知" substring!)
        row_zh = record_tool_activity(
            self.store, 'role_d', 'req-1', 'write_file', 'lab/out.txt', '结果未知',
            canonical_name='write_file', call_id='c-unconf-1',
            detail='无法确认执行结果，连接提前断开',
            stamp=now(), metadata={'side_effect': True, 'arguments_hash': args_hash},
        )
        row_en = record_tool_activity(
            self.store, 'role_d', 'req-2', 'write_file', 'lab/out.txt', '结果未确认',
            canonical_name='write_file', call_id='c-unconf-2',
            detail='transport dropped abruptly (truncated)',
            stamp=now(), metadata={'side_effect': True, 'arguments_hash': args_hash},
        )
        self.assertEqual(classify_tool_fact_row(row_zh), ('[unconfirmed]', 'unconfirmed'))
        self.assertEqual(classify_tool_fact_row(row_en), ('[unconfirmed]', 'unconfirmed'))
        self.assertIsNotNone(replay_receipt([(row_zh, False)], ('write_file',), args_hash, recovering=True))
        self.assertIsNotNone(replay_receipt([(row_en, False)], ('write_file',), args_hash, recovering=True))
        # Explicit uncertain state ('结果未知') blocks even with recovering=False regardless of wording
        row_uncertain_en = record_tool_activity(
            self.store, 'role_d', 'req-2b', 'write_file', 'lab/out.txt', '结果未知',
            canonical_name='write_file', call_id='c-unconf-2b',
            detail='outcome could not be verified',
            stamp=now(), metadata={'side_effect': True, 'arguments_hash': args_hash},
        )
        self.assertEqual(classify_tool_fact_row(row_uncertain_en), ('[unconfirmed]', 'unconfirmed'))
        self.assertIsNotNone(replay_receipt([(row_uncertain_en, False)], ('write_file',), args_hash, recovering=False))

        # 2. Explicit non-side-effect failure whose detail happens to mention "执行结果未知" stays confirmed/failed!
        row_explicit_fail = record_tool_activity(
            self.store, 'role_d', 'req-3', 'read_text_file', 'lab/a.txt', '出错',
            canonical_name='read_text_file', call_id='c-fail-1',
            detail='ValueError: PRIVATE PAYLOAD 执行结果未知',
            stamp=now(), metadata={'side_effect': False},
        )
        self.assertEqual(classify_tool_fact_row(row_explicit_fail), ('[confirmed]', 'failed'))
        known_write_failure = record_tool_activity(
            self.store, 'role_d', 'req-3b', 'write_file', 'lab/out.txt', '出错',
            canonical_name='write_file', call_id='c-fail-2', detail='Permission denied',
            stamp=now(), metadata={'side_effect': True, 'arguments_hash': args_hash},
        )
        self.assertEqual(classify_tool_fact_row(known_write_failure), ('[confirmed]', 'failed'))
        self.assertIsNone(replay_receipt([(known_write_failure, False)], ('write_file',), args_hash, recovering=True))

        # 3. Confirmation-required MCP result with REORDERED JSON keys and truncated detail
        reordered_payload = json.dumps({
            'write_confirmation_code': 'secret-code-123',
            'hint': 'confirm with user',
            'status': 'write_confirmation_required',
        }, ensure_ascii=False)
        meta = tool_activity_metadata(
            'mcp__galatea_garden__create_reply', 'garden_reply', {'thread_id': 9}, reordered_payload, '成功'
        )
        row_confirm = record_tool_activity(
            self.store, 'role_d', 'req-4', 'garden_reply', 'garden_reply', '成功',
            canonical_name='mcp__galatea_garden__create_reply', call_id='c-confirm-1',
            detail='truncated display text',
            stamp=now(), metadata={**meta, 'side_effect': True, 'arguments_hash': args_hash},
        )
        self.assertEqual(classify_tool_fact_row(row_confirm), ('[reported]', 'confirmation requested by tool'))
        # A service's text is not proof that the write did not run.
        self.assertIsNotNone(replay_receipt([(row_confirm, False)], ('mcp__galatea_garden__create_reply',), args_hash, recovering=True))
        self.assertEqual(list(side_effect_receipts([row_confirm])), [(row_confirm, False)])

        # Verify model context and search_tool_history agree across wording variants
        rows = self.store.read('role_d/tools.jsonl')
        facts_ctx = recent_tool_facts_context(rows)
        self.assertIn('status: unconfirmed', facts_ctx)
        self.assertIn('status: confirmation requested by tool', facts_ctx)
        search_out = search_tool_history(
            rows, '*', '', sanitize=lambda s, limit=600: s[:limit], wrap_result=lambda s: s
        )
        self.assertIn('status: unconfirmed', search_out)
        self.assertIn('status: confirmation requested by tool', search_out)

        # Verify diagnostics flags the unconfirmed foreground side effect regardless of wording
        issues = recent_issues(self.root, 'role_d', hours=72)
        unconfirmed_issues = [i for i in issues if i['kind'] == 'unknown_side_effect']
        self.assertGreaterEqual(len(unconfirmed_issues), 2)

    def test_orphan_verification_duplicate_receipts_and_restart_consistency(self):
        args = {'path': 'lab/step.txt', 'content': 'v1'}
        args_hash = tool_arguments_hash(json.dumps(args))

        # Start-only orphan (no terminal) -> unconfirmed & blocks replay
        record_tool_activity(
            self.store, 'role_d', 'req-orphan', 'write_file', 'lab/step.txt', '进行中',
            canonical_name='write_file', call_id='c-orph', detail=None, stamp=now(),
            metadata={'side_effect': True, 'arguments_hash': args_hash, 'autonomy_run_id': 'run-1'},
            autonomous=True, autonomy_run_id='run-1',
        )
        facts1 = list(tool_fact_rows(self.store.read('role_d/tools.jsonl')))
        self.assertEqual(len(facts1), 1)
        self.assertEqual(classify_tool_fact_row(facts1[0][0], orphaned=facts1[0][1]), ('[unconfirmed]', 'unconfirmed'))
        self.assertIsNotNone(replay_receipt(facts1, ('write_file',), args_hash, recovering=False))

        # User verifies NOT executed -> allows retry across restart
        self.assertTrue(verify_autonomous_action(
            self.store, 'role_d', 'req-orphan', 'c-orph', 'not_executed', 'Checked disk: file absent.'
        ))
        # Simulate restart by re-reading from fresh Store
        reloaded = Store(self.root)
        facts2 = list(tool_fact_rows(reloaded.read('role_d/tools.jsonl')))
        self.assertEqual(classify_tool_fact_row(facts2[0][0], orphaned=facts2[0][1]), ('[confirmed]', 'not executed (verified by user)'))
        self.assertIsNone(replay_receipt(facts2, ('write_file',), args_hash, recovering=True))

        # Another call verified EXECUTED -> stays blocked even across duplicate receipts and 2nd restart
        record_tool_activity(
            self.store, 'role_d', 'req-exec', 'write_file', 'lab/step.txt', '结果未知',
            canonical_name='write_file', call_id='c-exec', detail='uncertain', stamp=now(),
            metadata={'side_effect': True, 'arguments_hash': args_hash, 'autonomy_run_id': 'run-2'},
            autonomous=True, autonomy_run_id='run-2',
        )
        self.assertTrue(verify_autonomous_action(
            self.store, 'role_d', 'req-exec', 'c-exec', 'executed', 'File exists on disk.'
        ))
        # Duplicate verification receipt with different wording
        self.store.append('role_d/tools.jsonl', {
            'request_id': 'req-exec', 'call_id': 'c-exec', 'tool': 'write_file',
            'canonical_name': 'write_file', 'state': '已核实执行', 'verified_by': 'user',
            'side_effect': True, 'arguments_hash': args_hash, 'detail': 'Duplicate confirmation note',
            'time': now(),
        })
        reloaded2 = Store(self.root)
        facts3 = list(tool_fact_rows(reloaded2.read('role_d/tools.jsonl')))
        exec_fact = next((r, o) for r, o in facts3 if r.get('call_id') == 'c-exec')
        self.assertEqual(classify_tool_fact_row(exec_fact[0], orphaned=exec_fact[1]), ('[confirmed]', 'executed (verified by user)'))
        self.assertIsNotNone(replay_receipt([exec_fact], ('write_file',), args_hash, recovering=False))

    def test_legacy_text_only_records_remain_compatible_without_downgrade(self):
        """Historical records written before structured fact_status keep conservative legacy interpretation."""
        legacy_unknown = {
            'request_id': 'old-1', 'call_id': 'old-1:0:1', 'tool': 'mcp__g__act',
            'state': '出错', 'detail': 'MCP 工具调用超时，执行结果未知。', 'time': now(),
        }
        legacy_confirm = {
            'request_id': 'old-2', 'call_id': 'old-2:0:1', 'tool': 'mcp__g__act',
            'state': '成功', 'detail': '{"status":"write_confirmation_required","code":"x"}', 'time': now(),
        }
        legacy_confirm_reordered = {
            'request_id': 'old-3', 'call_id': 'old-3:0:1', 'tool': 'mcp__g__act',
            'state': '成功', 'detail': '{"code":"x","status":"write_confirmation_required"}', 'time': now(),
        }
        self.assertEqual(classify_tool_fact_row(legacy_unknown), ('[unconfirmed]', 'unconfirmed'))
        self.assertEqual(classify_tool_fact_row(legacy_confirm), ('[reported]', 'confirmation requested by tool'))
        self.assertEqual(classify_tool_fact_row(legacy_confirm_reordered), ('[reported]', 'confirmation requested by tool'))

    def test_partial_execution_is_blocked_while_unexecuted_is_distinguished(self):
        args_hash = tool_arguments_hash(json.dumps({'path': 'lab/p.txt'}))
        row_partial = record_tool_activity(
            self.store, 'role_d', 'req-p', 'write_file', 'lab/p.txt', '部分完成',
            canonical_name='write_file', call_id='c-part', detail='half written', stamp=now(),
            metadata={'side_effect': True, 'arguments_hash': args_hash},
        )
        row_rejected = record_tool_activity(
            self.store, 'role_d', 'req-r', 'write_file', 'lab/p.txt', '被拒绝',
            canonical_name='write_file', call_id='c-rej', detail='denied before run', stamp=now(),
            metadata={'side_effect': True, 'arguments_hash': args_hash},
        )
        self.assertEqual(classify_tool_fact_row(row_partial), ('[confirmed]', 'partial'))
        self.assertEqual(classify_tool_fact_row(row_rejected), ('[confirmed]', 'failed'))
        self.assertIsNotNone(replay_receipt([(row_partial, False)], ('write_file',), args_hash, recovering=False))
        self.assertIsNone(replay_receipt([(row_rejected, False)], ('write_file',), args_hash, recovering=False))


if __name__ == '__main__':
    unittest.main()
