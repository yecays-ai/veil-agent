"""End-to-end tests for tool-first Dream consolidation and generic memory tool capabilities."""
import json
import sys
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from veil.brain.cognitive_consolidation import COST_CATEGORY
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from veil.brain.storage.brain_read import BrainRead
from veil.chat.tool_schemas import DREAM_TOOLS
from veil.core.model_settings import ModelSettings
from veil.core.veil_agent import Budget, Character, Chat, Store
from veil.tools.tool_access import ToolBinding, ToolDirectory


def _tool_msg(calls, content=''):
    items = [
        SimpleNamespace(
            id=cid, type='function',
            function=SimpleNamespace(name=name, arguments=json.dumps(args, ensure_ascii=False)),
        )
        for cid, name, args in calls
    ]
    dumped = {
        'role': 'assistant',
        'content': content,
        'tool_calls': [
            {'id': cid, 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(args, ensure_ascii=False)}}
            for cid, name, args in calls
        ],
    }
    return SimpleNamespace(content=content, tool_calls=items, model_dump=lambda **_: dumped)


def _text_msg(content):
    return SimpleNamespace(content=content, tool_calls=[])


class ToolFirstDreamTests(unittest.TestCase):
    def _build_env(self, model_fn, *, max_input_tokens=20000, models_json=None, persona='I am Probe.'):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = Store(root / 'data')
        provider = {
            'model': 'fake-chat', 'max_input_tokens': max_input_tokens, 'max_output_tokens': 4096,
            'input_cny_per_million': Decimal(2), 'output_cny_per_million': Decimal(8),
            'cached_input_cny_per_million': Decimal(1), 'base_url': 'https://example.invalid/v1', 'api_key_env': 'K',
        }
        cfg = Character(
            'probe', 'Probe', persona, 20, 4096, provider, 'fake',
            {'mode': 'native', 'events': {'enabled': True}},
            {'enabled': True, 'max_steps': 12},
            profile={'learned': True, 'file': 'learned-context.json'},
        )
        budget = Budget(store, daily=Decimal('10'), monthly=Decimal('100'))
        memory = Memory(cfg, store, budget)
        memory.embedder = lambda: None
        self.addCleanup(memory.__exit__, None, None, None)
        if models_json is not None:
            (root / '.env').write_text('K=fake-key\nVEIL_KEY_E111111=fake-key\n', encoding='utf-8')
            path = root / 'data' / 'probe' / 'models.json'
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(models_json), encoding='utf-8')
            cfg = Character(
                'probe', 'Probe', persona, 20, 4096, provider, 'fake',
                {'mode': 'native', 'events': {'enabled': True}},
                {'enabled': True, 'max_steps': 12},
                profile={'learned': True, 'file': 'learned-context.json'},
                models=ModelSettings(root, 'probe', {'fake': provider}, 'fake'),
            )
            memory.cfg = cfg
        native = NativeMemoryTools(memory, 8192)
        tools = ToolDirectory([
            ToolBinding(lambda: native.tools, lambda n, a, ap, st, _o: native.invoke(n, a, ap, should_stop=st), native.preview_summary),
        ])
        chat = Chat(cfg, store, budget, model_fn, memory=memory, tools=tools, memory_tools=native)
        chat.consolidation._now = lambda: '2026-12-28T23:45:00+08:00'
        return root, store, budget, memory, native, chat

    def test_dream_uses_generic_tools_to_lookup_merge_close_update_profile_and_thoughts(self):
        seen_tools = []
        step = {'n': 0}

        def model(messages, tools=None, **kwargs):
            step['n'] += 1
            if tools:
                seen_tools.append({t['function']['name'] for t in tools})
            if step['n'] == 1:
                payload = json.loads(messages[-1]['content'])
                by_title = {m['title']: m for m in payload['new_memories']}
                self.assertIn('Morning walk', by_title)
                self.assertIn('Morning walk follow-up', by_title)
                self.assertIn('Lost umbrella', by_title)
                self.assertEqual(len(payload['autonomy_activities']), 1)
                self.assertEqual(payload['autonomy_activities'][0]['focus'], 'Sketching canal bridge')
                self.assertTrue(all('text' not in m for m in by_title.values()))
                return _tool_msg([
                    ('read-p', 'read_memory', {'memory_id': by_title['Morning walk']['memory_id']}),
                    ('read-d', 'read_memory', {'memory_id': by_title['Morning walk follow-up']['memory_id']}),
                    ('read-a', 'my_log', {'view': 'detail', 'activity_id': payload['autonomy_activities'][0]['activity_id']}),
                    ('c1', 'dig_back', {'message_id': 'u1'}),
                    ('c1b', 'dig_back', {'message_id': 'u2'}),
                    ('c2', 'memory_timeline', {'event_id': by_title['Lost umbrella']['event_id']}),
                    ('c3', 'profile_sheet', {}),
                ]), 200, 40, 0, 'tool_calls'
            if step['n'] == 2:
                payload = json.loads(messages[2]['content'])
                by_title = {m['title']: m for m in payload['new_memories']}
                primary = by_title['Morning walk']['memory_id']
                dup = by_title['Morning walk follow-up']['memory_id']
                umbrella = by_title['Lost umbrella']['memory_id']
                return _tool_msg([
                    ('c4', 'trace_mem', {
                        'bucket_id': primary,
                        'merge_ids': [dup],
                        'content': 'We walked by the canal at dawn and later agreed to keep weekend mornings quiet.',
                    }),
                    ('c5', 'trace_mem', {
                        'bucket_id': umbrella,
                        'close_event': True,
                        'edit_reason': 'Found the umbrella at the cafe per chat:u2.',
                    }),
                    ('c6', 'profile_edit', {
                        'section': 'facts',
                        'ops': [{'op': 'add', 'text': 'Prefers quiet weekend mornings.', 'sources': ['chat:u1']}],
                    }),
                    ('c7', 'profile_edit', {
                        'section': 'relationship',
                        'ops': [{'op': 'add', 'text': 'Keep Sunday mornings unhurried.', 'status': 'confirmed', 'sources': ['chat:u1']}],
                    }),
                    ('c8', 'profile_edit', {
                        'section': 'growth',
                        'ops': [{'op': 'add', 'text': 'Solo sketching helped me slow down.', 'sources': ['memory:' + primary]}],
                    }),
                    ('c9', 'thought', {'action': 'create', 'keep': True, 'text': 'Draw the canal bridge next weekend'}),
                ]), 300, 80, 0, 'tool_calls'
            return _text_msg('Merged walk memories, closed umbrella event, updated profile and saved a thought.'), 150, 25, 0, 'stop'

        _, store, _, memory, native, chat = self._build_env(model)
        store.append('probe/chat.jsonl', {'role': 'user', 'content': 'Sunday mornings are for quiet walks.', 'message_id': 'u1', 'time': '2026-12-28T09:00:00+08:00'})
        store.append('probe/chat.jsonl', {'role': 'user', 'content': 'Found the umbrella at the cafe, all sorted.', 'message_id': 'u2', 'time': '2026-12-28T14:00:00+08:00'})
        store.append('probe/autonomy.jsonl', {
            'started_at': '2026-12-28T15:00:00+08:00', 'result': '完成',
            'current_focus': 'Sketching canal bridge', 'decision': 'Saved a rough study.', 'ok_tools': ['scribble'],
        })
        self.assertEqual(native.invoke('hold', {'title': 'Morning walk', 'content': 'Walked by the canal at dawn.'})[1], '成功')
        self.assertEqual(native.invoke('hold', {'title': 'Morning walk follow-up', 'content': 'Talked about keeping weekend mornings quiet.'})[1], '成功')
        self.assertEqual(native.invoke('hold', {'title': 'Lost umbrella', 'content': 'Left the blue umbrella at the cafe.'})[1], '成功')
        memory.surfaced_versions.clear()

        cons = chat.consolidation
        cons.update_settings({'enabled': True})
        chat.mcp_services.schemas = Mock(side_effect=AssertionError('Dream must not start external discovery'))
        out = cons.run_once(trigger='manual')
        self.assertTrue(out['ok'], out)
        self.assertEqual(out['status'], 'completed')

        # Only Dream-scoped generic tools are exposed (no live chat / host / screen tools).
        self.assertTrue(seen_tools)
        self.assertTrue(seen_tools[0] <= DREAM_TOOLS)
        self.assertTrue({'recall', 'read_memory', 'memory_timeline', 'hold', 'trace_mem', 'profile_sheet', 'profile_edit', 'dig_back', 'thought'} <= seen_tools[0])
        self.assertNotIn('bubble_up', seen_tools[0])
        self.assertNotIn('shell', seen_tools[0])

        # Foreground surfaced_versions stays isolated from Dream reads.
        self.assertEqual(memory.surfaced_versions, {})

        # Actual modifications are persisted in Brain, LearnedContext, and ThoughtIndex.
        events = {e['title']: e for e in native.events.events().values()}
        self.assertIn('keep weekend mornings quiet', memory.content_for(events['Morning walk']['memory_id']))
        self.assertEqual(events['Morning walk follow-up']['status'], 'merged')
        self.assertEqual(events['Lost umbrella']['status'], 'closed')
        # Closed event remains searchable on demand.
        found_text, found_state, _ = native.invoke('recall', {'query': 'blue umbrella'})
        self.assertEqual(found_state, '成功')
        self.assertIn('Lost umbrella', found_text)

        profile = chat.profile.read()
        self.assertIn('Prefers quiet weekend mornings.', profile['facts']['text'])
        self.assertIn('Solo sketching helped me slow down.', profile['growth']['text'])
        rel = profile['relationship']['items']
        self.assertEqual(len(rel), 1)
        self.assertEqual(rel[0]['status'], 'confirmed')
        self.assertEqual(rel[0]['sources'], ['chat:u1'])
        self.assertIn('canal bridge', chat.thoughts.invoke({'action': 'list'})[0])

        # Real changes and note are recorded in the run log.
        changed_tools = [c['tool'] for c in out['changes']]
        self.assertEqual(changed_tools, ['trace_mem', 'trace_mem', 'profile_edit', 'profile_edit', 'profile_edit', 'thought'])
        self.assertIn('Merged walk memories', out['note'])
        self.assertEqual(cons.recent_runs(1)[0]['changes'], out['changes'])

        # Only successful, delivered reads and writes advance progress. A manual review is still available.
        self.assertEqual(cons.status()['effective']['pending_memories'], 0)
        self.assertEqual(cons.status()['effective']['pending_autonomy'], 0)
        self.assertEqual(cons.tick()['reason'], 'interval_not_elapsed')
        again = cons.run_once(trigger='manual')
        self.assertTrue(again['ok'])
        self.assertEqual(again['status'], 'completed')

    def test_dream_respects_locks_user_authorship_and_source_truthfulness(self):
        receipts = {}
        step = {'n': 0}

        def model(messages, **kwargs):
            step['n'] += 1
            if step['n'] == 1:
                payload = json.loads(messages[-1]['content'])
                mid = payload['new_memories'][0]['memory_id']
                return _tool_msg([('read', 'read_memory', {'memory_id': mid})]), 100, 10, 0, 'tool_calls'
            if step['n'] == 2:
                mid = json.loads(messages[2]['content'])['new_memories'][0]['memory_id']
                return _tool_msg([
                    ('c1', 'trace_mem', {'bucket_id': mid, 'content': 'Try editing locked memory', 'edit_reason': 'test'}),
                    ('c2', 'trace_mem', {'bucket_id': mid, 'close_event': True, 'edit_reason': 'test'}),
                    ('c3', 'profile_edit', {'section': 'relationship', 'ops': [{'op': 'replace', 'id': 'rel-lock', 'text': 'Overwrite locked rule'}]}),
                    ('c4', 'profile_edit', {'section': 'facts', 'ops': [{'op': 'add', 'text': 'Fake fact', 'sources': ['chat:does-not-exist']}]}),
                    ('c5', 'profile_edit', {'section': 'growth', 'ops': [{'op': 'add', 'text': 'Fake growth', 'sources': ['memory:does-not-exist']}]}),
                    ('c6', 'profile_edit', {'section': 'relationship', 'ops': [{'op': 'add', 'text': 'Unbacked agreement', 'status': 'confirmed', 'sources': ['chat:does-not-exist']}]}),
                ]), 200, 60, 0, 'tool_calls'
            for msg in messages:
                if msg.get('role') == 'tool':
                    receipts[msg['tool_call_id']] = msg['content']
            return _text_msg('Respected all protections.'), 120, 15, 0, 'stop'

        _, _, _, _, native, chat = self._build_env(model)
        self.assertEqual(native.invoke('hold', {'title': 'Locked diary', 'content': 'User protected entry.'})[1], '成功')
        mid = next(iter(native.events.events().values()))['memory_id']
        native.panel_lock(mid, True)
        chat.profile.save_section('facts', 'Lan wrote this line.')
        chat.profile.save_relationship([{'id': 'rel-lock', 'text': 'Never break this boundary.', 'locked': True, 'status': 'confirmed', 'source': 'user', 'sources': []}])

        out = chat.consolidation.run_once(trigger='manual')
        self.assertTrue(out['ok'], out)
        self.assertIn('locked', receipts['c1'].lower())
        self.assertIn('locked', receipts['c2'].lower())
        self.assertIn('locked', receipts['c3'].lower())
        self.assertIn('real user message', receipts['c4'])
        self.assertIn('does not exist', receipts['c5'])
        # Unbacked relationship claim is downgraded to uncertain, never confirmed.
        rels = {r['text']: r for r in chat.profile.read()['relationship']['items']}
        self.assertEqual(rels['Never break this boundary.']['locked'], True)
        self.assertEqual(rels['Unbacked agreement']['status'], 'uncertain')
        self.assertNotIn('Fake fact', chat.profile.read()['facts']['text'])
        self.assertNotIn('Fake growth', chat.profile.read()['growth']['text'])
        with BrainRead(chat.memory.brain_authority.db_path) as reader:
            self.assertEqual(reader.memory(mid)['body'], 'User protected entry.')

    def test_profile_read_does_not_authorize_overwriting_a_later_manual_edit(self):
        receipts = []
        def model(messages, **kwargs):
            if messages[-1]['role'] == 'user':
                return _tool_msg([('sheet', 'profile_sheet', {'section': 'facts'})]), 100, 10, 0, 'tool_calls'
            if messages[-1].get('tool_call_id') == 'sheet':
                chat.profile.save_section('facts', 'I prefer roses.')
                return _tool_msg([('edit', 'profile_edit', {'section': 'facts', 'ops': [
                    {'op': 'add', 'text': 'She likes orchids.'}]})]), 100, 10, 0, 'tool_calls'
            receipts.append(messages[-1]['content'])
            return _text_msg('Done.'), 100, 10, 0, 'stop'

        *_, native, chat = self._build_env(model)
        native.invoke('hold', {'title': 'Plants', 'content': 'I saw orchids.'})
        self.assertTrue(chat.consolidation.run_once()['ok'])
        self.assertIn('changed since reading', receipts[-1])
        self.assertEqual(chat.profile.read()['facts']['text'], 'I prefer roses.')

    def test_concurrent_user_edit_blocks_stale_dream_write_and_reenters_next_run(self):
        step = {'n': 0}

        def model(messages, **kwargs):
            step['n'] += 1
            if step['n'] == 1:
                mid = json.loads(messages[-1]['content'])['new_memories'][0]['memory_id']
                return _tool_msg([('read', 'read_memory', {'memory_id': mid})]), 100, 10, 0, 'tool_calls'
            if step['n'] == 2:
                mid = json.loads(messages[2]['content'])['new_memories'][0]['memory_id']
                # Simulate user editing after the model received the old version.
                ok, _ = native.panel_edit(mid, {'content': 'Lan updated this memory herself.'})
                self.assertTrue(ok)
                return _tool_msg([
                    ('c1', 'trace_mem', {'bucket_id': mid, 'content': 'Stale Dream rewrite', 'edit_reason': 'tidy'}),
                ]), 100, 30, 0, 'tool_calls'
            return _text_msg('Saw conflict, left it alone.'), 100, 15, 0, 'stop'

        _, _, _, _, native, chat = self._build_env(model)
        self.assertEqual(native.invoke('hold', {'title': 'Evening plan', 'content': 'Initial evening plan.'})[1], '成功')
        mid = next(iter(native.events.events().values()))['memory_id']

        out = chat.consolidation.run_once(trigger='manual')
        self.assertTrue(out['ok'])
        self.assertEqual(out['changes'], [])
        with BrainRead(chat.memory.brain_authority.db_path) as reader:
            self.assertEqual(reader.memory(mid)['body'], 'Lan updated this memory herself.')
        # Because Lan edited it concurrently, its new fingerprint is still pending for the next Dream.
        self.assertEqual(chat.consolidation.status()['effective']['pending_memories'], 1)

    def test_panel_edit_after_dream_write_remains_pending(self):
        from unittest.mock import patch

        from veil.chat.request_context import TurnContext

        append = TurnContext.append_tool_result

        def panel_edit_before_receipt(context, call_id, *args, **kwargs):
            if call_id == 'edit':
                mid = next(iter(native.events.events().values()))['memory_id']
                with BrainRead(chat.memory.brain_authority.db_path) as reader:
                    self.assertEqual(reader.memory(mid)['body'], 'Dream version.')
                self.assertTrue(native.panel_edit(mid, {'content': 'Later panel version.'})[0])
            return append(context, call_id, *args, **kwargs)

        def model(messages, **kwargs):
            if messages[-1]['role'] == 'user':
                mid = json.loads(messages[-1]['content'])['new_memories'][0]['memory_id']
                return _tool_msg([('read', 'read_memory', {'memory_id': mid})]), 80, 10, 0, 'tool_calls'
            if messages[-1]['tool_call_id'] == 'read':
                mid = json.loads(messages[-1]['content'])['memory_id']
                return _tool_msg([('edit', 'trace_mem', {'bucket_id': mid, 'content': 'Dream version.',
                                                         'edit_reason': 'tidy'})]), 80, 10, 0, 'tool_calls'
            return _text_msg('Done.'), 80, 10, 0, 'stop'

        *_, native, chat = self._build_env(model)
        native.invoke('hold', {'title': 'Evening', 'content': 'First version.'})
        cons = chat.consolidation
        with patch.object(TurnContext, 'append_tool_result', panel_edit_before_receipt):
            out = cons.run_once()
        self.assertTrue(out['ok'], out)
        self.assertEqual([c['tool'] for c in out['changes']], ['trace_mem'])
        self.assertEqual(cons.status()['effective']['pending_memories'], 1)

    def test_daytime_manual_retry_preserves_explicit_skip_only(self):
        *_, native, chat = self._build_env(lambda *a, **k: (_text_msg('cut'), 80, 10, 0, 'length'))
        cons = chat.consolidation
        cons.update_settings({'enabled': True})
        native.invoke('hold', {'title': 'Morning', 'content': 'Rain.'})
        cons.control('skip')
        cons._now = lambda: '2026-12-29T07:29:00+08:00'
        self.assertEqual(cons.status()['effective']['code'], 'skipped_night')
        cons._now = lambda: '2026-12-29T07:30:00+08:00'
        self.assertEqual(cons.status()['effective']['code'], 'active')
        self.assertEqual(cons.run_once()['reason'], 'output_truncated')
        self.assertEqual(cons.status()['effective']['code'], 'active')
        cons.control('skip')
        cons.control('start')
        cons._manual.join(timeout=5)
        self.assertFalse(cons._manual.is_alive())
        cons._now = lambda: '2026-12-29T23:50:00+08:00'
        self.assertEqual(cons.tick()['reason'], 'skipped_night')

    def test_old_run_cannot_replace_next_night_skip(self):
        *_, native, chat = self._build_env(lambda *a, **k: (_text_msg('cut'), 80, 10, 0, 'length'))
        cons = chat.consolidation
        record = cons._record_outcome

        def skip_before_recording(*args):
            cons._now = lambda: '2026-12-29T07:31:00+08:00'
            cons.control('skip')
            return record(*args)

        cons._record_outcome = skip_before_recording
        cons.update_settings({'enabled': True})
        native.invoke('hold', {'title': 'Morning', 'content': 'Rain.'})
        cons._now = lambda: '2026-12-29T07:29:00+08:00'
        self.assertEqual(cons.tick()['reason'], 'output_truncated')
        cons._now = lambda: '2026-12-29T23:50:00+08:00'
        self.assertEqual(cons.tick()['reason'], 'skipped_night')

    def test_dream_model_routing_shared_budget_stop_and_truncation(self):
        models_json = {
            'version': 1,
            'endpoints': [{'id': 'e111111', 'name': 'EP', 'base_url': 'https://example.invalid/v1', 'key_env': 'VEIL_KEY_E111111'}],
            'models': [
                {'id': 'm111111', 'endpoint': 'e111111', 'model': 'chat-model', 'billing': 'tokens',
                 'max_input_tokens': 20000, 'max_output_tokens': 4096,
                 'input_cny_per_million': '2', 'output_cny_per_million': '8'},
                {'id': 'm222222', 'endpoint': 'e111111', 'model': 'dream-model', 'billing': 'tokens',
                 'max_input_tokens': 20000, 'max_output_tokens': 8192,
                 'input_cny_per_million': '2', 'output_cny_per_million': '8'},
            ],
            'use': {'peter': 'm111111', 'dream': 'm222222'},
            'route_request_options': {'dream': {
                json.dumps(['VEIL_KEY_E111111', 'https://example.invalid/v1', 'dream-model', 'openai'],
                           separators=(',', ':')): {'reasoning_effort': 'high'},
            }},
        }
        mode = {'kind': 'truncate'}
        started = threading.Event()
        release = threading.Event()

        def model(messages, **kwargs):
            if mode['kind'] == 'truncate':
                return _text_msg('partial'), 100, 50, 0, 'length'
            if mode['kind'] == 'block_stop':
                started.set()
                release.wait(2)
                return _text_msg('should not commit'), 100, 20, 0, 'stop'
            if messages[-1]['role'] == 'user':
                mid = json.loads(messages[-1]['content'])['new_memories'][0]['memory_id']
                return _tool_msg([('read', 'read_memory', {'memory_id': mid})]), 100, 10, 0, 'tool_calls'
            return _text_msg('Done cleanly.'), 100, 20, 0, 'stop'

        _, _, budget, _, native, chat = self._build_env(model, models_json=models_json)
        self.assertEqual(native.invoke('hold', {'title': 'Cafe visit', 'content': 'Had oat latte.'})[1], '成功')
        cons = chat.consolidation
        cons.update_settings({'enabled': True})

        st = cons.status()['effective']
        self.assertEqual(st['model'], 'dream-model')
        self.assertFalse(st['follow_chat'])
        self.assertEqual(st['effort'], 'high')

        # 1. Truncation is surfaced clearly without advancing cursors.
        trunc = cons.run_once(trigger='manual')
        self.assertFalse(trunc['ok'])
        self.assertEqual(trunc['reason'], 'output_truncated')
        self.assertEqual(cons.status()['effective']['pending_memories'], 1)

        # 2. Shared budget exhaustion blocks dispatch and recovers immediately when raised.
        mode['kind'] = 'ok'
        budget.daily = Decimal('0.0001')
        exhausted = cons.run_once(trigger='manual')
        self.assertEqual(exhausted['status'], 'budget_exhausted')
        budget.daily = Decimal('10')

        # 3. Stop control cancels mid-run and sets skip_night without advancing cursors.
        mode['kind'] = 'block_stop'
        res = cons.control('start')
        self.assertEqual(res['status'], 'running')
        self.assertTrue(started.wait(2))
        stop_res = cons.control('stop')
        self.assertEqual(stop_res['status'], 'stopped')
        release.set()
        cons._manual.join(timeout=3)
        self.assertEqual(cons.status()['effective']['code'], 'skipped_night')
        self.assertEqual(cons.status()['effective']['pending_memories'], 1)

        # 4. Subsequent manual run succeeds and clears pending materials.
        mode['kind'] = 'ok'
        ok = cons.run_once(trigger='manual')
        self.assertTrue(ok['ok'], ok)
        self.assertEqual(cons.status()['effective']['pending_memories'], 0)
        spent, _ = budget.category_totals('probe', category=COST_CATEGORY)
        self.assertGreater(spent, Decimal('0'))

    def test_subscription_dream_reads_and_finishes_at_zero_or_exhausted_cash_without_using_grant(self):
        from veil.core.model_settings import PLAN_PROTOCOL, PLAN_URL

        for kind in ('builtin', 'gift', 'plan'):
            for exhausted in (False, True):
                with self.subTest(kind=kind, exhausted=exhausted), patch('veil.core.chatgpt_plan.connected', return_value=True):
                    config = {'builtin_overrides': {'fake': {'billing': 'subscription'}}}
                    if kind != 'builtin':
                        config.update(endpoints=[{'id': 'e111111', 'name': kind, 'key_env': 'VEIL_KEY_E111111',
                                                  'base_url': PLAN_URL if kind == 'plan' else 'https://api.deepseek.com/v1',
                                                  **({'auth': PLAN_PROTOCOL} if kind == 'plan' else {})}],
                                      models=[{'id': 'm111111', 'endpoint': 'e111111', 'model': kind,
                                               'billing': 'subscription', 'max_input_tokens': 20000}],
                                      use={'dream': 'm111111'})
                    calls = []

                    def model(messages, **kwargs):
                        calls.append(messages)
                        if len(calls) == 1:
                            memory_id = json.loads(messages[-1]['content'])['new_memories'][0]['memory_id']
                            return _tool_msg([('read', 'read_memory', {'memory_id': memory_id})]), 100, 10, 0, 'tool_calls'
                        self.assertEqual(messages[-1]['role'], 'tool')
                        self.assertIn('oat latte', messages[-1]['content'])
                        return _text_msg('Reviewed the cafe visit.'), 100, 20, 0, 'stop'

                    _, store, budget, _, native, chat = self._build_env(model, models_json=config)
                    self.assertEqual(native.invoke('hold', {'title': 'Cafe visit', 'content': 'Had oat latte.'})[1], '成功')
                    if exhausted:
                        budget.settle_estimate(budget.reserve_amount('probe', 'earlier-paid', Decimal(1), 'fixture'))
                    budget.daily = budget.monthly = budget.autonomy_daily = budget.glance_daily = Decimal(1 if exhausted else 0)
                    before = budget.totals()
                    released = Mock()
                    with budget.granted(Decimal(1), claim_id='fixture-dream', release_unused=released):
                        result = chat.consolidation.run_once(trigger='manual')
                    self.assertTrue(result['ok'], result)
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(chat.consolidation.status()['effective']['pending_memories'], 0)
                    self.assertEqual(budget.totals(), before)
                    released.assert_called_once()
                    self.assertTrue(all('grant_claim' not in row for row in store.read('costs.jsonl')))

    def test_monthly_budget_rechecked_before_tool_continuation(self):
        calls = []

        def model(messages, **kwargs):
            calls.append(messages[-1]['role'])
            budget.monthly = Decimal('0.0001')
            return _tool_msg([('p', 'profile_sheet', {})]), 80, 10, 0, 'tool_calls'

        _, _, budget, _, native, chat = self._build_env(model)
        native.invoke('hold', {'title': 'Rain', 'content': 'Cold night.'})
        cons = chat.consolidation
        out = cons.run_once()
        self.assertEqual(out['status'], 'budget_exhausted')
        self.assertEqual(calls, ['user'])
        self.assertEqual(cons.status()['effective']['pending_memories'], 1)
        spent, pending = budget.category_totals('probe', category=COST_CATEGORY)
        self.assertEqual(pending, 0)
        self.assertEqual(float(spent), out['cost_cny'])

    def test_directory_does_not_advance_and_manual_review_needs_no_backlog(self):
        packets = []
        mode = 'ignore'

        def model(messages, **kwargs):
            if messages[-1]['role'] == 'user':
                data = json.loads(messages[-1]['content'])
                packets.append(data)
                if mode == 'read':
                    return _tool_msg([('page', 'read_memory', {'memory_id': data['new_memories'][0]['memory_id'], 'limit': 80})]), 80, 10, 0, 'tool_calls'
            return _text_msg('Reviewed what mattered.'), 80, 10, 0, 'stop'

        _, _, _, _, native, chat = self._build_env(model, max_input_tokens=8000, persona='Short.')
        huge = '窗外下了一整夜的雨，檐角一直在滴水。' * 200
        self.assertEqual(native.invoke('hold', {'title': 'Long rainy night', 'content': huge})[1], '成功')
        cons = chat.consolidation
        self.assertEqual(cons.run_once(trigger='scheduled')['reason'], 'disabled')
        cons.update_settings({'enabled': True, 'interval_hours': 48})
        cons._now = lambda: '2026-12-28T14:00:00+08:00'
        self.assertEqual(cons.run_once(trigger='scheduled')['reason'], 'outside_dream_window')
        cons._now = lambda: '2026-12-28T23:50:00+08:00'
        self.assertTrue(cons.run_once(trigger='scheduled')['ok'])
        self.assertNotIn('text', packets[-1]['new_memories'][0])
        self.assertNotIn(huge, json.dumps(packets[-1], ensure_ascii=False))
        self.assertEqual(cons.status()['effective']['pending_memories'], 1)
        cons._now = lambda: '2026-12-28T23:55:00+08:00'
        self.assertEqual(cons.tick()['reason'], 'interval_not_elapsed')
        self.assertEqual(len(packets), 1)
        self.assertEqual(cons.status()['effective']['last_reason'], 'no_pending_progress')
        # Peter can stop, but the unseen remainder must stay discoverable.
        mode = 'read'
        self.assertTrue(cons.run_once()['ok'])
        self.assertEqual(cons.status()['effective']['pending_memories'], 1)
        self.assertEqual(cons.tick()['reason'], 'interval_not_elapsed')
        mode = 'ignore'
        self.assertTrue(cons.run_once()['ok'])
        self.assertEqual(len(packets[-1]['new_memories']), 1)
        self.assertEqual(packets[-1]['last_review'], 'Reviewed what mattered.')
        self.assertEqual(native.invoke('hold', {'title': 'Next day note', 'content': 'Sunny morning.'})[1], '成功')
        cons._now = lambda: '2026-12-29T23:50:00+08:00'
        self.assertEqual(cons.run_once(trigger='scheduled')['reason'], 'interval_not_elapsed')

    def test_scheduled_dream_finishes_once_per_night_and_leaves_new_material(self):
        requests = []

        def model(messages, **kwargs):
            requests.append(messages[-1]['role'])
            if messages[-1]['role'] == 'user':
                packet = json.loads(messages[-1]['content'])
                return _tool_msg([('read', 'read_memory', {'memory_id': packet['new_memories'][0]['memory_id']})]), 80, 10, 0, 'tool_calls'
            return _text_msg('Reviewed.'), 80, 10, 0, 'stop'

        *_, native, chat = self._build_env(model)
        cons = chat.consolidation
        cons.update_settings({'enabled': True})
        native.invoke('hold', {'title': 'Morning note', 'content': 'The morning was sunny.'})
        native.invoke('hold', {'title': 'Evening note', 'content': 'I watched a documentary.'})
        self.assertEqual(cons.tick()['reason'], '')
        self.assertEqual(cons.status()['effective']['pending_memories'], 1)
        native.invoke('hold', {'title': 'Another note', 'content': 'I found a new book.'})
        cons._now = lambda: '2026-12-29T02:00:00+08:00'
        # Midnight stays in the same night. Ending does not discard unread or newly arrived material.
        self.assertEqual(cons.status()['effective']['pending_memories'], 2)
        with patch.object(cons, '_pending_materials', side_effect=AssertionError('do not scan again')):
            self.assertEqual(cons.tick()['reason'], 'interval_not_elapsed')
        self.assertEqual(len(requests), 2)
        self.assertTrue(cons.run_once(trigger='manual')['ok'])
        self.assertEqual(cons.status()['effective']['pending_memories'], 1)
        cons._now = lambda: '2026-12-29T23:50:00+08:00'
        self.assertTrue(cons.tick()['ok'])
        self.assertEqual(cons.status()['effective']['pending_memories'], 0)
        self.assertEqual(cons.tick()['reason'], 'interval_not_elapsed')
        self.assertEqual(len(requests), 6)

    def test_empty_night_does_not_keep_polling_new_material(self):
        calls = []

        def model(messages, **kwargs):
            calls.append(messages[-1]['role'])
            if messages[-1]['role'] == 'user':
                packet = json.loads(messages[-1]['content'])
                return _tool_msg([('read', 'read_memory', {'memory_id': packet['new_memories'][0]['memory_id']})]), 80, 10, 0, 'tool_calls'
            return _text_msg('Reviewed.'), 80, 10, 0, 'stop'

        *_, native, chat = self._build_env(model)
        cons = chat.consolidation
        cons.update_settings({'enabled': True})
        self.assertEqual(cons.tick()['reason'], 'no_new_material')
        self.assertEqual(cons.recent_runs(1)[0]['status'], 'skipped')
        native.invoke('hold', {'title': 'Late note', 'content': 'A new story arrived.'})
        self.assertEqual(cons.status()['effective']['pending_memories'], 1)
        with patch.object(cons, '_pending_materials', side_effect=AssertionError('do not scan again')):
            self.assertEqual(cons.tick()['reason'], 'skipped_night')
        self.assertEqual(calls, [])
        cons._now = lambda: '2026-12-29T23:50:00+08:00'
        self.assertTrue(cons.tick()['ok'])
        self.assertEqual(cons.status()['effective']['pending_memories'], 0)
        self.assertEqual(calls, ['user', 'tool'])

    def test_dream_history_keeps_full_note_and_stable_older_pages(self):
        note = 'A real review note. ' * 80
        *_, chat = self._build_env(lambda *_a, **_k: (_text_msg(note), 80, 10, 0, 'stop'))
        cons = chat.consolidation
        out = cons.run_once(trigger='manual')
        self.assertEqual(out['note'], note.strip())
        self.assertEqual(out['model_responses'], 1)
        for n in range(25):
            cons.store.append(cons.log_file, {'run_id': f'fixture-{n}', 'status': 'completed', 'note': f'Note {n}'})
        page = cons.history()
        self.assertEqual(page['next_before'], 'fixture-13')
        cons.store.append(cons.log_file, {'run_id': 'new-arrival', 'status': 'completed'})
        second = cons.history(before=page['next_before'])
        third = cons.history(before=second['next_before'])
        rows = page['recent_runs'] + second['recent_runs'] + third['recent_runs']
        self.assertEqual([r['run_id'] for r in rows], [f'fixture-{n}' for n in reversed(range(25))] + [out['run_id']])
        self.assertEqual(rows[-1]['note'], note.strip())
        self.assertEqual(third['next_before'], '')

    def test_long_previous_review_does_not_displace_new_material(self):
        packets = []

        def model(messages, **kwargs):
            if messages[-1]['role'] == 'user':
                packet = json.loads(messages[-1]['content'])
                packets.append(packet)
                return _tool_msg([('read', 'read_memory', {'memory_id': packet['new_memories'][0]['memory_id']})]), 80, 10, 0, 'tool_calls'
            return _text_msg('Reviewed.'), 80, 10, 0, 'stop'

        *_, native, chat = self._build_env(model, max_input_tokens=8000, persona='Short.')
        cons = chat.consolidation
        cons.store.append(cons.log_file, {'run_id': 'old-review', 'status': 'completed', 'note': 'Previous review. ' * 3000})
        for i in range(15):
            native.invoke('hold', {'title': f'New material {i}', 'content': f'I found book {i}.'})
        from veil.core.facts import estimate_request_tokens
        materials = cons._pending_materials(cons._load_state())
        provider = chat.cfg.provider
        full = cons._build_messages(materials, 100_000, .25, [], provider)
        limit = estimate_request_tokens(full, [], calibration=.25, provider=provider) - 50
        reduced = json.loads(cons._build_messages(materials, limit, .25, [], provider)[-1]['content'])
        self.assertEqual(reduced['last_review'], '')
        self.assertEqual(len(reduced['new_memories']), 15)
        self.assertTrue(cons.run_once(trigger='manual')['ok'])
        self.assertEqual(packets[0]['last_review'], '')
        self.assertEqual(len(packets[0]['new_memories']), 15)
        self.assertEqual(cons.status()['effective']['pending_memories'], 14)

    def test_previous_review_yields_to_real_tool_continuation(self):
        from veil.chat.tool_turn import ToolTurn
        from veil.core.facts import estimate_request_tokens
        from veil.core.model_settings import request_config

        packets = []

        def model(messages, **kwargs):
            packet = json.loads(next(m['content'] for m in messages if m['role'] == 'user'))
            packets.append(packet)
            if len(packets) == 1:
                return _tool_msg([('read', 'read_memory', {'memory_id': packet['new_memories'][0]['memory_id']})]), 80, 10, 0, 'tool_calls'
            self.assertIn('A new story.', messages[-1]['content'])
            return _text_msg('Reviewed.'), 80, 10, 0, 'stop'

        *_, native, chat = self._build_env(model, max_input_tokens=8000, persona='Short.')
        cons = chat.consolidation
        native.invoke('hold', {'title': 'New story', 'content': 'A new story.'})
        materials = cons._pending_materials(cons._load_state())
        cfg = request_config(chat.cfg, 'dream', None, chat_limit=False)
        turn = ToolTurn.dream(chat, cfg, 'fixture', lambda: False, cons.cancel)
        offered = turn._step_tools(0)
        base = cons._build_messages(materials, 8000, turn.context.calibration, offered, cfg.provider)
        packet = json.loads(base[-1]['content'])
        low, high = 0, 40000
        while low < high:
            mid = (low + high + 1) // 2
            packet['last_review'] = 'x' * mid
            base[-1]['content'] = json.dumps(packet, ensure_ascii=False, allow_nan=False)
            size = estimate_request_tokens(base, offered, calibration=turn.context.calibration, provider=cfg.provider)
            if size <= 8000:
                low = mid
            else:
                high = mid - 1
        note = 'x' * low
        cons.store.append(cons.log_file, {'run_id': 'old-review', 'status': 'completed', 'note': note})
        result = cons.run_once(trigger='manual')
        self.assertTrue(result['ok'], result['reason'])
        self.assertEqual(len(packets), 2)
        self.assertEqual(packets[0]['last_review'], note)
        self.assertEqual(packets[1]['last_review'], '')
        self.assertEqual(packets[0]['new_memories'], packets[1]['new_memories'])
        self.assertEqual(cons.status()['effective']['pending_memories'], 0)
        self.assertEqual(cons.recent_runs()[-1]['note'], note)

    def test_large_dream_directory_can_filter_pending_without_hiding_old_material(self):
        mode = 'prime'
        receipts = {}

        def model(messages, tools=None, **kwargs):
            if messages[-1]['role'] == 'user':
                packet = json.loads(messages[-1]['content'])
                if mode == 'prime':
                    return _tool_msg([
                        ('old-mem', 'read_memory', {'memory_id': packet['new_memories'][0]['memory_id']}),
                        ('old-act', 'my_log', {'view': 'detail', 'activity_id': packet['autonomy_activities'][0]['activity_id']}),
                    ]), 100, 10, 0, 'tool_calls'
                self.assertNotIn('new_memories', packet)
                self.assertEqual(packet['pending_memories'], 1)
                self.assertEqual(packet['pending_autonomy'], 100)
                schemas = {t['function']['name']: t['function']['parameters']['properties'] for t in tools}
                self.assertIn('pending_only', schemas['mem_shelf'])
                self.assertIn('pending_only', schemas['my_log'])
                self.assertIn('pending_only', schemas['dig_back'])
                self.assertIn('pending_only=true', schemas['dig_back']['after']['description'])
                self.assertNotIn('capabilities', schemas['my_log']['view']['enum'])
                return _tool_msg([
                    ('pending-memory', 'mem_shelf', {'pending_only': True}),
                    ('all-memory', 'mem_shelf', {}),
                    ('pending-activity', 'my_log', {'view': 'directory', 'pending_only': True, 'count': 1}),
                    ('all-activity', 'my_log', {'view': 'directory', 'count': 1}),
                ]), 100, 10, 0, 'tool_calls'
            if mode == 'browse':
                receipts.update((m['tool_call_id'], m['content']) for m in messages if m['role'] == 'tool')
            return _text_msg('That is enough for tonight.'), 100, 10, 0, 'stop'

        _, store, _, _, native, chat = self._build_env(model)
        cons = chat.consolidation
        cons.update_settings({'enabled': True})
        self.assertEqual(native.invoke('hold', {'title': 'Old lantern', 'content': 'I repaired the lantern.'})[1], '成功')
        store.append('probe/autonomy.jsonl', {'started_at': '2026-12-28T23:00:00+08:00', 'result': '完成', 'decision': 'Old activity'})
        self.assertTrue(cons.run_once()['ok'])
        self.assertEqual(cons.status()['effective']['pending_memories'], 0)
        self.assertEqual(cons.status()['effective']['pending_autonomy'], 0)
        self.assertEqual(native.invoke('hold', {'title': 'New parcel', 'content': 'I collected a parcel.'})[1], '成功')
        for i in range(100):
            store.append('probe/autonomy.jsonl', {'started_at': f'2026-12-27T{i//60:02}:{i%60:02}:00+08:00',
                                                 'result': '完成', 'decision': 'New activity'})
        mode = 'browse'
        cons._now = lambda: '2026-12-29T23:50:00+08:00'
        self.assertTrue(cons.tick()['ok'])
        self.assertIn('New parcel', receipts['pending-memory'])
        self.assertNotIn('Old lantern', receipts['pending-memory'])
        self.assertIn('Old lantern', receipts['all-memory'])
        self.assertIn('New activity', receipts['pending-activity'])
        self.assertNotIn('Old activity', receipts['pending-activity'])
        self.assertIn('Old activity', receipts['all-activity'])
        self.assertEqual(cons.status()['effective']['pending_memories'], 1)
        self.assertEqual(cons.status()['effective']['pending_autonomy'], 100)
        self.assertEqual(cons.tick()['reason'], 'interval_not_elapsed')

    def test_empty_or_truncated_reply_keeps_backlog_and_pauses_auto_retry(self):
        responses = iter([('cut', 'length'), ('', 'stop'), ('No changes needed.', 'stop'), ('Done.', 'stop')])
        packets = []

        def model(messages, **kwargs):
            packets.append(json.loads(messages[-1]['content']))
            note, finish = next(responses)
            return _text_msg(note), 80, 10, 0, finish

        *_, native, chat = self._build_env(model)
        cons = chat.consolidation
        cons.update_settings({'enabled': True})
        native.invoke('hold', {'title': 'Rain', 'content': 'Cold night.'})
        self.assertEqual(cons.tick()['reason'], 'output_truncated')
        cons._now = lambda: '2026-12-28T23:50:00+08:00'
        self.assertEqual(cons.tick()['reason'], 'skipped_night')
        self.assertEqual(len(packets), 1)
        self.assertEqual(cons.run_once()['reason'], 'empty_response')
        cons._now = lambda: '2026-12-29T23:50:00+08:00'
        self.assertTrue(cons.tick()['ok'])
        self.assertEqual(packets[0]['new_memories'], packets[2]['new_memories'])
        native.invoke('hold', {'title': 'Sun', 'content': 'Warm day.'})
        self.assertTrue(cons.run_once()['ok'])
        self.assertEqual(packets[-1]['last_success_at'], cons._now())
        self.assertEqual(len(packets[-1]['new_memories']), 2)

    def test_my_log_directory_range_and_versioned_detail_use_shared_capacity(self):
        from veil.autonomy.wake_record import read_activity
        from veil.brain.storage.primitives import json_fingerprint
        from veil.core.facts import activity_evidence

        _, store, _, _, _, chat = self._build_env(lambda *_a, **_k: None)
        for i in range(15):
            row = {'started_at': f'2026-12-28T15:{i:02}:00+08:00', 'result': '完成',
                   'decision': 'A detailed note ' + '长记录' * 3500}
            store.append('probe/autonomy.jsonl', row)
        result, state, _ = read_activity(chat, {'view': 'directory', 'count': 12, 'created_from': '2026-12-28'})
        self.assertEqual(state, '成功')
        directory = json.loads(result)
        self.assertEqual(len(directory['items']), 12)
        self.assertNotIn('detailed note ' + '长记录' * 100, result)
        self.assertEqual(len(json.loads(read_activity(chat, {'view': 'directory', 'after': directory['next_after'], 'created_from': '2026-12-28'})[0])['items']), 3)
        mid = directory['items'][0]['activity_id']
        args = {'view': 'detail', 'activity_id': mid}
        parts = []
        while True:
            raw, state, _ = read_activity(chat, args)
            self.assertEqual(state, '成功')
            self.assertLessEqual(len(raw.encode('utf-8')), 8192)
            page = json.loads(raw)
            parts.append(page['text'])
            if page['next_offset'] is None:
                break
            args.update(offset=page['next_offset'], version=page['version'])
        self.assertGreater(len(parts), 1)
        self.assertEqual(json.loads(''.join(parts)), activity_evidence(row))
        self.assertEqual(page['version'], json_fingerprint(activity_evidence(row))[:24])

    def test_trace_mem_close_event_contract(self):
        _, _, _, memory, native, _ = self._build_env(lambda *a, **k: (_text_msg('ok'), 10, 5, 0, 'stop'))
        self.assertEqual(native.invoke('hold', {'title': 'Parcel delivery', 'content': 'Waiting for package.'})[1], '成功')
        mid = next(iter(native.events.events().values()))['memory_id']
        eid = native.events.event_for_memory(mid)
        memory.surfaced_versions.clear()

        # Must provide edit_reason and must read first.
        msg, state, _ = native.invoke('trace_mem', {'bucket_id': mid, 'close_event': True})
        self.assertEqual(state, '被拒绝')
        self.assertIn('edit_reason', msg)
        msg, state, _ = native.invoke('trace_mem', {'bucket_id': mid, 'close_event': True, 'edit_reason': 'Delivered.'})
        self.assertEqual(state, '被拒绝')
        self.assertIn('Read it again', msg)

        # Reading via memory_timeline authorizes closing.
        self.assertEqual(native.invoke('memory_timeline', {'event_id': eid})[1], '成功')
        # Cannot combine close_event with other edits.
        msg, state, _ = native.invoke('trace_mem', {'bucket_id': mid, 'close_event': True, 'title': 'Other', 'edit_reason': 'Delivered.'})
        self.assertEqual(state, '被拒绝')
        # Valid close succeeds and is idempotent.
        msg, state, _ = native.invoke('trace_mem', {'bucket_id': mid, 'close_event': True, 'edit_reason': 'Delivered.'})
        self.assertEqual(state, '成功', msg)
        self.assertEqual(native.events.events()[eid]['status'], 'closed')
        msg2, state2, _ = native.invoke('trace_mem', {'bucket_id': mid, 'close_event': True, 'edit_reason': 'Delivered.'})
        self.assertEqual(state2, '成功')
        self.assertIn('already closed', msg2)


if __name__ == '__main__':
    unittest.main()
