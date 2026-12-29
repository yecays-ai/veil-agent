"""Phase 4 M2 acceptance tests: memory autonomy, full-section compaction, event rewrite/merge, and P7 pause."""
from veil.chat import tool_schemas as chat_tools
import json
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_event_memory import StubModel
from veil.brain.storage import brain_writer
from veil.brain.learned_context import LearnedContext
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from veil.core.veil_agent import Budget, Character, Chat, Store
from tests.test_learned_context import add_note


class _ScriptedModel:
    def __init__(self, reply='ok'):
        self.reply = reply
        self.calls = []

    def __call__(self, messages, **kwargs):
        self.calls.append(messages)
        return SimpleNamespace(content=self.reply, tool_calls=[]), 10, 5, 0, 'stop'


class Phase4M2MemoryTests(unittest.TestCase):
    def test_full_growth_can_be_revised_by_scheduled_consolidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'data')
            provider = {
                'model': 'fake', 'max_input_tokens': 20000,
                'input_cny_per_million': Decimal(2), 'output_cny_per_million': Decimal(8),
                'cached_input_cny_per_million': Decimal(1),
            }
            cfg = Character('fake', 'Example', 'fictional persona', 20, 1024, provider, 'fake',
                            {'mode': 'native', 'events': {'enabled': True}}, {'enabled': True})
            budget = Budget(store)
            memory = Memory(cfg, store, budget, Mock())
            memory.embedder = lambda: None
            self.addCleanup(memory.__exit__, None, None, None)
            native = NativeMemoryTools(memory, 8192, model=StubModel())
            result, status, _ = native.invoke('hold', {
                'title': 'Listening before offering help',
                'content': 'Tonight Lan explained that she wanted to finish her story before we solved anything.',
            })
            self.assertEqual(status, '成功', result)
            mid = next(iter(native.events.events().values()))['memory_id']
            profile = LearnedContext(store.root, cfg.id, {'file': 'learned-context.json'})
            lan_text = 'Keep the shared agreement.'
            authored = 'I used to jump in with a solution. ' + 'x' * 2925
            profile.save_section('growth', lan_text)
            self.assertEqual(add_note(profile, 'growth', authored)[1], '成功')

            step = {'n': 0}

            def model(messages, **kwargs):
                step['n'] += 1
                if step['n'] == 1:
                    call = SimpleNamespace(
                        id='c1', type='function',
                        function=SimpleNamespace(name='profile_sheet', arguments=json.dumps({'section': 'growth'})),
                    )
                    return SimpleNamespace(content='', tool_calls=[call], model_dump=lambda **_: {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {'name': 'profile_sheet', 'arguments': json.dumps({'section': 'growth'})}}]}), 100, 20, 0, 'tool_calls'
                if step['n'] == 2:
                    sheet = json.loads(messages[-1]['content'])['sections']['growth']
                    self.assertLess(sheet['remaining_bytes'], 20)
                    own_id = next(e['id'] for e in sheet['entries'] if e['author'] == 'character')
                    args = {'section': 'growth', 'ops': [{'op': 'replace', 'id': own_id, 'text': 'I can listen without fixing everything.', 'sources': ['memory:' + mid]}]}
                    call = SimpleNamespace(
                        id='c2', type='function',
                        function=SimpleNamespace(name='jot_about_lan', arguments=json.dumps(args)),
                    )
                    return SimpleNamespace(content='', tool_calls=[call], model_dump=lambda **_: {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'c2', 'type': 'function', 'function': {'name': 'jot_about_lan', 'arguments': json.dumps(args)}}]}), 120, 30, 0, 'tool_calls'
                return SimpleNamespace(content='Condensed my growth note.', tool_calls=[]), 100, 15, 0, 'stop'

            cfg.profile = {'learned': True, 'file': 'learned-context.json'}
            cons = Chat(cfg, store, budget, model, memory=memory).consolidation
            cons._now = lambda: '2026-12-03T23:40:00+08:00'
            cons.update_settings({'enabled': True})
            out = cons.run_once(trigger='scheduled')
            self.assertTrue(out['ok'], out)
            growth = profile.status(with_text=True)['sections']['growth']['text']
            self.assertIn(lan_text, growth)
            self.assertIn('I can listen without fixing everything.', growth)
            self.assertNotIn(authored, growth)
            self.assertEqual(out['changes'][0]['tool'], 'jot_about_lan')
            version = profile.read_version_history()[0]
            before = json.loads(version['before'])['growth']['text']
            self.assertIn(authored, before)
            profile.save_section('growth', before)
            self.assertEqual(profile.status(with_text=True)['sections']['growth']['text'], before)

    def test_event_rewrite_merge_and_recall_loop(self):
        from dataclasses import replace
        from test_p6_s2_review_fixes import _brain_memory

        memory = _brain_memory(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.addCleanup(memory.__exit__, None, None, None)
        cfg = replace(memory.cfg, memory={**memory.cfg.memory, 'events': {'enabled': True}},
                      tools={'enabled': False, 'max_steps': 4, 'max_result_bytes': 200})
        memory.cfg = cfg
        native = NativeMemoryTools(memory, 8192, model=StubModel())
        for title, body in [('The charcoal note', 'I thought Lan was upset about the charcoal note step 7.'),
                            ('Oslo call duplicate', 'The Oslo conference and the charcoal note step 7.')]:
            text, state, _ = native.invoke('hold', {'title': title, 'content': body, 'why_remembered': title})
            self.assertEqual(state, '成功', text)
        events = {event['title']: event for event in native.events.events().values()}
        primary, copy = events['The charcoal note'], events['Oslo call duplicate']
        main_id, copy_id = primary['memory_id'], copy['memory_id']
        for key in (main_id, copy_id):
            self.assertEqual(native.invoke('read_memory', {'memory_id': key})[1], '成功')
        story = 'It was a quick reminder, not anger.'
        merge = {'target_id': main_id, 'merge_ids': [copy_id], 'title': primary['title'], 'content': story}
        with patch.object(brain_writer, 'apply_merge_into', side_effect=OSError('test archive failure')):
            self.assertEqual(native.invoke('hold', merge)[1], '被拒绝')
        self.assertIn('thought', memory.content_for(main_id))
        self.assertTrue(memory.refresh_visibility(copy_id))
        self.assertEqual([len(native.events.stages(e['event_id'])) for e in (primary, copy)], [1, 1])

        self.assertEqual(native.invoke('read_memory', {'memory_id': copy_id})[1], '成功')
        result, state, _ = native.invoke('hold', merge)
        self.assertEqual(state, '成功', result)
        self.assertTrue(memory.is_archived(copy_id))
        self.assertEqual(native.events.events()[copy['event_id']]['status'], 'merged')
        detail = native.events.detail(primary['event_id'])
        self.assertEqual(len(detail['stages']), 2)
        self.assertIn('step 7', native.events.timeline(primary['event_id'])[0])
        self.assertTrue(any('upset' in v['old_story'] for v in detail['versions']))
        model = _ScriptedModel('I see it differently now.')
        chat = Chat(cfg, memory.store, memory.budget, model, memory=memory)
        self.addCleanup(chat.stop_memory_background_tasks)
        chat.send('Can we talk about the charcoal note again?')
        self.assertIn(story, '\n'.join(m['content'] for m in model.calls[-1] if isinstance(m.get('content'), str)))

        native.sidecar.set_locked(main_id, True)
        self.assertEqual(native.invoke('read_memory', {'memory_id': main_id})[1], '成功')
        self.assertEqual(native.invoke('hold', {'target_id': main_id, 'content': 'Attempt when locked'})[1], '被拒绝')

    def test_retired_p7_cannot_return_even_when_old_config_was_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'data')
            role_dir = store.root / 'fake'
            role_dir.mkdir(parents=True, exist_ok=True)
            old_settings = {'enabled': True, 'allow_in_autonomy': True, 'allow_tool_step_recheck': True,
                            'max_items': 4, 'max_tokens': 600, '_revision': 3}
            (role_dir / 'experience-injection.json').write_text(json.dumps(old_settings), encoding='utf-8')
            old_feedback = {'event_id': 'fb-1', 'event_type': 'user_decision', 'exp_id': 'exp-1'}
            (role_dir / 'experience-feedback.jsonl').write_text(json.dumps(old_feedback) + '\n', encoding='utf-8')
            (role_dir / 'cognitive-consolidation-state.json').write_text(json.dumps({
                'experience_candidates': [{
                    'id': 'exp-1', 'kind': 'work_method', 'experience_type': 'success',
                    'domain': 'work_method', 'trigger_condition': 'checking memory',
                    'guidance': 'Check event stages before guessing.', 'status': 'confirmed',
                    'evidence_refs': ['chat:u1'], 'verification': {'exposures': 1},
                }],
            }), encoding='utf-8')

            provider = {
                'model': 'fake-model', 'max_input_tokens': 20000,
                'input_cny_per_million': Decimal(2), 'output_cny_per_million': Decimal(8),
                'cached_input_cny_per_million': Decimal(1),
            }
            cfg = Character(
                'fake', 'Peter', 'You are Peter.', 20, 1024, provider, 'fake',
                {'enabled': False}, {'enabled': False, 'folder': 'data/fake/workspace', 'max_steps': 4, 'max_result_bytes': 200},
            )
            model = _ScriptedModel('Got it.')
            chat = Chat(cfg, store, Budget(store), model)
            self.addCleanup(chat.stop_memory_background_tasks)

            tool_names = [t['function']['name'] for t in chat_tools.tool_schemas(chat)]
            self.assertNotIn('experience_reflect', tool_names)

            chat.send('hello')
            joined = '\n'.join(m.get('content', '') for m in model.calls[-1] if isinstance(m.get('content'), str))
            self.assertNotIn('EXPERIENCE_DATA', joined)

            persisted = json.loads((role_dir / 'experience-injection.json').read_text(encoding='utf-8'))
            self.assertTrue(persisted['enabled'])
            self.assertEqual(persisted['_revision'], 3)
            state = json.loads((role_dir / 'cognitive-consolidation-state.json').read_text(encoding='utf-8'))
            self.assertEqual(state['experience_candidates'][0]['id'], 'exp-1')


class OfficialStoryThinkingScopeTests(unittest.TestCase):
    def test_only_verified_official_flash_story_disables_thinking(self):
        from dataclasses import dataclass
        from types import SimpleNamespace
        from unittest.mock import Mock
        from veil.brain.event_memory import EventMemory

        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        store = Store(Path(root.name))

        @dataclass
        class Config:
            provider: dict
            id: str = 'story'
            max_output_tokens: int = 100

        cases = (
            ('deepseek-flash', 'https://api.deepseek.com', True),
            ('deepseek-flash', 'https://api.deepseek.com/v1/', True),
            ('deepseek-flash', 'https://api.deepseek.com:8443/v1', False),
            ('deepseek-flash', 'http://127.0.0.1:8080/v1', False),
            ('deepseek-flash', 'https://relay.invalid/v1', False),
            ('deepseek-v4-pro', 'https://api.deepseek.com', False),
            ('deepseek-flash', 'https://api.deepseek.com.evil.invalid', False),
            ('fictional', 'https://api.deepseek.com', False),
        )
        for model_name, url, scoped in cases:
            with self.subTest(model=model_name, base_url=url):
                model = Mock(return_value=('{"story":"The story was written."}', 5, 6, 0, 'stop'))
                cfg = Config(provider={'model': model_name, 'base_url': url, 'thinking': 'enabled'})
                cfg.provider.update(max_input_tokens=20000, input_cny_per_million=1, output_cny_per_million=1)
                events = EventMemory(SimpleNamespace(cfg=cfg, store=store), model=model, budget=Budget(store))
                messages = [{'role': 'user', 'content': 'identical input'}]
                events.story._call_story_model(messages, 1200)
                options = {'thinking': 'disabled'} if scoped else {}
                model.assert_called_once_with(messages, max_tokens=1200, detail=True, **options)
                self.assertEqual(cfg.provider['thinking'], 'enabled')
