"""Phase 4 M2 acceptance tests: memory autonomy, full-section compaction, event rewrite/merge, and P7 pause."""
import json
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_experience_memory import DAY1, Fixture, long_talk
from test_event_memory import StubModel
from veil.brain.storage import brain_writer
from veil.brain.cognitive_consolidation import CognitiveConsolidator, parse_consolidation_output
from veil.brain.learned_context import LearnedContext
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from veil.core.veil_agent import Budget, Character, Chat, Store
from tests.test_learned_context import add_note, replace_note


class _ScriptedModel:
    def __init__(self, reply='ok'):
        self.reply = reply
        self.calls = []

    def __call__(self, messages, **kwargs):
        self.calls.append(messages)
        return SimpleNamespace(content=self.reply, tool_calls=[]), 10, 5, 0, 'stop'


class Phase4M2MemoryTests(unittest.TestCase):
    def test_experience_legitimate_quote_saves_with_source(self):
        fx = Fixture()
        fx.setUp()
        try:
            fx.add(long_talk(DAY1))
            fx.clock[0] = f'{DAY1}T12:00:00+08:00'
            draft = '11月12日 Lan 原话说：“我想把你的记忆系统整个换掉”，我当时觉得不能丢掉旧经历。'
            fx.reply([{'title': '记忆系统讨论', 'text': draft}])
            self.assertEqual(fx.feature.run_if_due(), 'written')
            self.assertEqual(fx.ombre.items['m1']['content'], draft)
            entries = [r for r in fx.store.read('fake/experience-memory.jsonl') if r.get('kind') == 'entry']
            self.assertEqual(len(entries), 1)
            self.assertTrue(entries[0].get('covers'))
            self.assertTrue(entries[0].get('source') or entries[0].get('source_key') or entries[0].get('covers'))
            reviews = [r for r in fx.store.read('fake/experience-memory.jsonl') if r.get('kind') == 'manual-review']
            self.assertEqual(reviews, [])
        finally:
            fx.tearDown()

    def test_cognition_full_section_can_compact_and_save_new_while_keeping_protections(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'data')
            cfg = SimpleNamespace(id='fake', name='Peter', user='Lan')
            lc = LearnedContext(store.root, 'fake', {'file': 'learned-context.json', 'legacy_file': 'about-lan.md',
                                                     'facts_max_bytes': 1800})

            # Fill 'facts' right up to its 1800-byte budget (with one Lan-authored paragraph + one Peter-authored paragraph).
            lan_para = 'Lan prefers concise updates.'
            fill_para = 'Old detail: ' + ('a' * 1700)
            lc.save_section('facts', lan_para)
            _, st_fill, _ = add_note(lc, 'facts', fill_para)
            self.assertEqual(st_fill, '成功')
            used = lc.status()['sections']['facts']['bytes']
            pad_len = 1800 - used - 4
            if pad_len > 10:
                _, st, _ = add_note(lc, 'facts', 'b' * pad_len)
                self.assertEqual(st, '成功')

            # Appending new understanding fails without raising limit or auto-evicting.
            before = lc.path.read_bytes()
            msg, st, _ = add_note(lc, 'facts', 'New fact: Lan likes oolong tea.')
            self.assertEqual(lc.path.read_bytes(), before)
            self.assertEqual(st, '被拒绝')
            self.assertIn('1800 UTF-8 bytes', msg)
            self.assertIn('profile_edit', msg)

            # Replacing Lan-authored text is still blocked.
            msg_lan, st_lan, _ = replace_note(lc, 'facts', lan_para, 'Short.')
            self.assertEqual(st_lan, '被拒绝')
            self.assertIn('用户', msg_lan)

            # Compressing Peter's old paragraph frees space, then new understanding saves cleanly.
            _, st_rep, _ = replace_note(lc, 'facts', fill_para, 'Old detail summarized.')
            self.assertEqual(st_rep, '成功')
            _, st_add, _ = add_note(lc, 'facts', 'New fact: Lan likes oolong tea.')
            self.assertEqual(st_add, '成功')
            self.assertIn('Lan likes oolong tea.', lc.status(with_text=True)['sections']['facts']['text'])

            # CognitiveConsolidator snapshot exposes relationship section_capacity too.
            cons = CognitiveConsolidator(
                cfg=SimpleNamespace(id='fake', name='Peter', user='Lan', persona='', provider={}, models=None, memory={}),
                store=store,
                budget=Budget(store),
                model=_ScriptedModel(),
                memory=None,
                profile=lc,
            )
            snap = cons._existing_cognition_snapshot()
            self.assertIn('relationship', snap['section_capacity'])

    def test_full_growth_can_be_revised_by_scheduled_consolidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'data')
            provider = {
                'model': 'fake', 'max_input_tokens': 20000,
                'input_cny_per_million': Decimal(2), 'output_cny_per_million': Decimal(8),
                'cached_input_cny_per_million': Decimal(1),
            }
            cfg = Character('fake', 'Example', 'fictional persona', 20, 1024, provider, 'fake',
                            {'mode': 'native', 'events': {'enabled': True}}, {'enabled': False})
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

            def model(messages, **kwargs):
                request = json.loads(messages[-1]['content'])
                self.assertLess(request['existing_cognition']['section_capacity']['growth']['remaining_bytes'], 20)
                common = {'section': 'growth', 'reason': 'A later conversation changed my understanding.',
                          'evidence_refs': ['memory:' + mid], 'claim_status': 'evidence_backed'}
                updates = [
                    {**common, 'kind': 'rewrite', 'text': lan_text + '\n\nI can listen without fixing everything.'},
                ]
                return json.dumps({'cognition_updates': updates}), 100, 30, 0, 'stop'

            cons = CognitiveConsolidator(cfg, store, budget, model, memory=memory, profile=profile,
                                         now_fn=lambda: '2026-12-03T23:40:00+08:00')
            cons.update_settings({'enabled': True, 'min_new_items': 1})
            out = cons.run_once(trigger='scheduled')
            self.assertTrue(out['ok'], out)
            growth = profile.status(with_text=True)['sections']['growth']['text']
            self.assertIn(lan_text, growth)
            self.assertIn('I can listen without fixing everything.', growth)
            self.assertNotIn(authored, growth)
            self.assertEqual(out['results']['cognition_updates'][0]['governance_outcome'], 'accepted')
            version = profile.read_version_history()[0]
            before = json.loads(version['before'])['growth']['text']
            self.assertIn(authored, before)
            profile.save_section('growth', before)
            self.assertEqual(profile.status(with_text=True)['sections']['growth']['text'], before)

    def test_dream_parser_requires_the_correct_kind_for_each_section(self):
        rows = [{'kind': kind, 'section': section, 'text': 'value', 'reason': 'reason',
                 'evidence_refs': ['memory:x']} for section in ('facts', 'growth', 'relationship')
                for kind in ('new', 'revision', 'rewrite')]
        accepted = []
        for row in rows:
            parsed = parse_consolidation_output(json.dumps({'cognition_updates': [row]}))
            accepted += [(x['section'], x['kind']) for x in parsed['cognition_updates']]
        self.assertEqual(accepted, [('facts', 'rewrite'), ('growth', 'rewrite'),
                                    ('relationship', 'new'), ('relationship', 'revision')])

    def test_section_rewrite_protects_budget_and_lan_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = LearnedContext(Path(tmp), 'fake', {'file': 'learned-context.json'})
            profile.save_section('growth', 'Lan protected.')
            add_note(profile, 'growth', 'Old Peter text.')
            old = profile.status(with_text=True)['sections']['growth']['text']
            def rewrite(text, expected=old, key=None):
                return profile.rewrite_dream_section('growth', expected, text, idempotency_key=key)
            self.assertEqual(rewrite('Lan protected.\n\n' + 'x' * 3000)[2]['code'], 'rejected_budget')
            self.assertEqual(rewrite('Erase Lan protected.')[2]['code'], 'blocked_sovereignty')
            self.assertEqual(rewrite('Lan protected.\n\nUpdated.', key='rewrite-test')[1], '成功')
            self.assertEqual(rewrite('Lan protected.\n\nUpdated.', key='rewrite-test')[1], '成功')
            profile.save_section('growth', 'Lan changed this.')
            self.assertEqual(rewrite('Lan protected.\n\nUpdated again.')[2]['code'], 'conflict_stale')
            self.assertEqual(profile.status(with_text=True)['sections']['growth']['text'], 'Lan changed this.')

    def test_event_rewrite_merge_and_recall_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'data')
            provider = {
                'model': 'fake', 'max_input_tokens': 20000,
                'input_cny_per_million': Decimal(2), 'output_cny_per_million': Decimal(8),
                'cached_input_cny_per_million': Decimal(1),
            }
            cfg = Character(
                'fake', 'Example', 'fictional persona', 20, 1024, provider, 'fake',
                {'model': 'fake-embedding', 'input_cny_per_million': '0.07', 'mode': 'native',
                 'events': {'enabled': True}},
                {'enabled': False, 'folder': 'data/fake/workspace', 'max_steps': 4, 'max_result_bytes': 200},
            )
            budget = Budget(store)
            memory = Memory(cfg, store, budget, Mock())
            memory.embedder = lambda: None
            self.addCleanup(memory.__exit__, None, None, None)
            native = NativeMemoryTools(memory, 8192, model=StubModel())

            # 1. Previously: initial stage & understanding ("以前怎么想")
            res1, st1, _ = native.invoke('hold', {
                'title': 'The charcoal note',
                'content': 'On Dec 1 I thought the charcoal note meant Lan was upset about step 7.',
                'why_remembered': 'First impression',
            })
            self.assertEqual(st1, '成功', res1)
            event_id = next(iter(native.events.events()))
            mem_id = native.events.events()[event_id]['memory_id']

            # Also create a duplicate event for the same matter.
            res2, st2, _ = native.invoke('hold', {
                'title': 'Oslo call duplicate',
                'content': 'Duplicate note: Oslo conference and charcoal note step 7.',
                'why_remembered': 'Duplicate',
            })
            self.assertEqual(st2, '成功', res2)
            dup_event_id = [eid for eid in native.events.events() if eid != event_id][0]
            dup_mem_id = native.events.events()[dup_event_id]['memory_id']

            # 2. Now: revise understanding (omitting old details like "step 7") and merge duplicate ("现在改了理解 + 去重")
            native.search_results[mem_id] = memory.content_for(mem_id, refresh=True) or ''
            native.search_results[dup_mem_id] = memory.content_for(dup_mem_id, refresh=True) or ''
            new_story = 'Later I realized the charcoal note was just a quick reminder, not upset at all.'
            merge = {
                'target_id': mem_id,
                'merge_ids': [dup_mem_id],
                'title': 'The charcoal note',
                'content': new_story,
            }
            with patch.object(brain_writer, 'apply_merge_into', side_effect=OSError('test archive failure')):
                failed, status, _ = native.invoke('hold', merge)
            self.assertEqual(status, '被拒绝', failed)
            self.assertIn('thought', memory.content_for(mem_id, refresh=True))
            self.assertEqual(len(native.events.stages(event_id)), 1)
            self.assertEqual(len(native.events.stages(dup_event_id)), 1)
            self.assertTrue(memory.refresh_visibility(dup_mem_id))
            res3, st3, _ = native.invoke('hold', merge)
            self.assertEqual(st3, '成功', res3)
            self.assertIn(dup_mem_id, res3)

            # 3. Next turn: recall brings the new understanding.
            recalled = memory.content_for(mem_id, refresh=True)
            self.assertEqual(recalled, new_story)
            self.assertTrue(memory.is_archived(dup_mem_id))
            self.assertEqual(native.events.events()[dup_event_id]['status'], 'merged')

            model = _ScriptedModel('I see it differently now.')
            chat = Chat(cfg, store, budget, model, memory=memory)
            self.addCleanup(chat.stop_memory_background_tasks)
            chat.send('Can we talk about the charcoal note again?')
            request_text = '\n'.join(m.get('content', '') for m in model.calls[-1]
                                     if isinstance(m.get('content'), str))
            self.assertIn(new_story, request_text)

            # Inspect the actual event reader, including old versions and moved stages.
            detail = native.events.detail(event_id)
            self.assertEqual(len(detail['stages']), 2)
            self.assertTrue(any('step 7' in stage.get('text', '') for stage in detail['stages']))
            self.assertTrue(any('upset' in version.get('old_story', '') for version in detail['versions']))
            self.assertIn('step 7', native.events.timeline(event_id)[0])

            # Lock protection still blocks rewriting/merging.
            native.sidecar.set_locked(mem_id, True)
            native.search_results[mem_id] = recalled
            _, st_locked, _ = native.invoke('hold', {'target_id': mem_id, 'content': 'Attempt when locked'})
            self.assertEqual(st_locked, '被拒绝')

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

            tool_names = [t['function']['name'] for t in chat.tool_schemas()]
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
                events._call_story_model(messages, 1200)
                options = {'thinking': 'disabled'} if scoped else {}
                model.assert_called_once_with(messages, max_tokens=1200, detail=True, **options)
                self.assertEqual(cfg.provider['thinking'], 'enabled')
