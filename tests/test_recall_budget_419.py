"""Recall allocation, protected history, sentence previews and marked unbroken excerpts."""
import json
import re
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from test_native_memory import fixture_event_append
from test_recall_rotation import FakeEmbedder, RecallMemoryFixture, seed_brain_rows

from veil import prompts
from veil.brain.event_memory import EventMemory
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from veil.brain.recall.recall_budget import (
    assemble,
    bookends,
    protected_recent_tokens,
    split,
    tokens_for,
    without_recalled_notes,
)
from veil.brain.storage.brain_authority import Sidecar
from veil.core.veil_agent import Store, estimate_message_tokens

LONG_PARAGRAPHS = [
    'The first evening we found the little brass lamp and polished it until the table shook.',
    'She laughed so hard that the tea went cold, and we agreed never to tell anyone about it.',
    'The next morning the lamp was gone, and only a note on the table said she had taken it home.',
]


class BudgetArithmeticTests(unittest.TestCase):
    def test_matching_revision_does_not_mean_the_full_note_was_shown(self):
        note = dict(id='a', revision='same', body='morning and evening', line='full note')
        hit = dict(id='a', revision='same', text='morning', partial=True, limit=0)
        self.assertEqual(without_recalled_notes('Notes\nfull note', [note], [hit]), 'Notes\nfull note')

    def test_the_token_estimate_matches_the_request_builder(self):
        text = '一段中文和三 English words'
        self.assertEqual(estimate_message_tokens([{'role': 'system', 'content': text}], 0.4),
                         tokens_for(text, 0.4))

    def test_overflow_splits_in_proportion_and_never_drops_below_protected(self):
        plan = split(1000, 8000, 2000, 300)
        self.assertEqual(1000, plan['history'] + plan['memory'] + plan['auxiliary'])
        self.assertGreaterEqual(plan['history'], 300)
        self.assertEqual('proportional', plan['reason'])
        tiny = split(100, 8000, 2000, 300)
        self.assertEqual(100, tiny['history'] + tiny['memory'] + tiny['auxiliary'])
        self.assertEqual(100, tiny['history'])   # protected is capped by the space itself

    def test_protected_exchange_is_only_the_newest_user_message_and_reply(self):
        rows = [
            {'role': 'user', 'content': 'older question'},
            {'role': 'assistant', 'content': 'older answer'},
            {'role': 'user', 'content': 'she is angry because the lamp broke'},
            {'role': 'assistant', 'content': 'I said I would fix it tomorrow'},
        ]
        tokens = protected_recent_tokens(rows, 0.4)
        self.assertEqual(estimate_message_tokens(rows[2:], 0.4), tokens)
        self.assertLess(tokens, estimate_message_tokens(rows, 0.4))
        self.assertEqual(0, protected_recent_tokens([], 0.4))

CAT_STAGES = {
    's1': {'content': 'we met the stray cat at the station on a rainy night', 'title': 'The cat',
           'created': '2026-10-01T20:00:00'},
    's2': {'content': 'I thought she had abandoned the cat because she left early', 'title': 'The misunderstanding',
           'created': '2026-10-02T20:00:00'},
    's3': {'content': 'she explained she had gone to buy a carrier and we both cried',
           'title': 'The correction', 'created': '2026-10-03T20:00:00'},
    's4': {'content': 'the cat now lives with us and sleeps on the windowsill',
           'title': 'The result', 'created': '2026-10-20T20:00:00'},
}

def five_events():
    return {f'ev{i}': {'content': f'Video night {i}. We watched a brass lamp film. Then we talked for hours.',
                       'title': f'Video night {i}', 'importance': 5,
                       'created': f'2026-10-{10 + i:02d}T10:00:00'} for i in range(5)}


class MemoryLevelFixture(RecallMemoryFixture):
    def memory(self, rows, recall=None):
        return self.open_memory(rows, recall=recall or {
            'cooldown_turns': 0, 'association_enabled': False,
        })


class MemoryLevelBudgetTests(MemoryLevelFixture, unittest.TestCase):
    def test_live_followup_fits_before_an_unpinned_opening(self):
        memory = self.memory({'whale': {'content': 'ceramic blue whale ' * 10},
                              'garden': {'content': 'garden rose ' * 20}},
                             recall={'association_enabled': False})
        memory.opening = [{'id': 'garden', 'title': 'Garden'}]
        memory.context('and then?', recent=[{'role': 'user', 'content': 'ceramic blue whale'}], defer=True)
        memory.finish_recall(space=190)
        self.assertEqual(memory.last_context_kinds.get('whale'), 'followup')
        self.assertNotIn('garden', memory.last_context_refs)

    def test_unbroken_middle_match_survives_both_budgets(self):
        memory = self.memory({'long': {'content': '前' * 1100 + ' 她选了振袖 ' + '后' * 1100}})
        memory.context('振袖', include_opening=False, defer=True)
        for space in (3000, 180):
            sent = memory.finish_recall(space=space, request_id='long')
            text = message_text(sent)
            self.assertIn('她选了振袖', text)
            if space == 3000:
                self.assertIn('前' * 1100 + ' 她选了振袖 ' + '后' * 1100, text)
            else:
                self.assertIn('read_memory', text)
                self.assertEqual(2, text.count('[…]'))
            self.assertLessEqual(estimate_message_tokens(sent, 0.4), space)
            self.assertEqual(space == 3000, memory.last_recall_debug['items'][0]['complete'])
        memory.stage_recall_attempt(sent, 'long')
        memory.receive_recall('long')
        native = NativeMemoryTools(memory)
        self.assertIn('long', memory.surfaced_versions)
        update = {'bucket_id': 'long', 'content': 'Only the preview'}
        self.assertEqual(native.invoke('trace_mem', update)[1], '被拒绝')
        full = memory.finish_recall(space=3000, request_id='full')
        memory.stage_recall_attempt(full, 'full')
        memory.receive_recall('full')
        self.assertEqual(native.invoke('trace_mem', update)[1], '成功')

    def test_chinese_particle_hit_does_not_hide_previous_turn_clue(self):
        memory = self.memory({'whale': {'content': '陶瓷蓝鲸托起了一座小小图书馆。'},
                              'sand': {'content': '那是我发现的沙丘。我在修收音机，当时调台没反应。'}})
        opts = {'previous': '陶瓷蓝鲸', 'weights': (0, 1)}
        current, previous = {}, {}
        first = memory.recall_index.search('那我当时是什么反应？', diagnostics=current, weights=(0, 1))
        with_prior = memory.recall_index.search('那我当时是什么反应？', diagnostics=previous, **opts)
        self.assertTrue(first)
        self.assertEqual(first, with_prior)
        self.assertEqual(previous.get('previous_candidate'), 'whale')
        previous = {}
        memory.recall_index.search('沙丘', diagnostics=previous, **opts)
        self.assertNotIn('previous_candidate', previous)

    def test_one_long_hit_cannot_consume_a_short_independent_hit(self):
        memory = self.memory({
            'first': {'title': 'Needle special', 'content': 'x' * 6000 + ' needle special ' + 'y' * 6000,
                      'vector': [1, 0]},
            'second': {'title': 'Needle second', 'content': 'The second relevant fact is here. Needle.',
                       'vector': [0.9, 0.1]},
        })
        memory.embedder = lambda: lambda _: [1, 0]
        memory.context('needle special', include_opening=False, defer=True)
        self.assertEqual(['first', 'second'], [item['id'] for item in memory._blocks])
        for space in (150, 200, 300, 500):
            with self.subTest(space=space):
                sent = memory.finish_recall(space=space, calibration=0.4)
                text = message_text(sent)
                self.assertIn('needle special', text)
                self.assertIn('The second relevant fact is here.', text)
                self.assertCountEqual(memory.last_context_refs, ['first', 'second'])
                self.assertLessEqual(estimate_message_tokens(sent, 0.4), space)

    def test_pointer_without_body_does_not_count_as_read(self):
        memory = self.memory({'long': {'content': 'observatory ' * 200}})
        memory.context('observatory', include_opening=False, defer=True)
        memory._blocks[0]['limit'] = 1
        sent = memory.finish_recall(space=3000, request_id='pointer')
        self.assertIn('read_memory', message_text(sent))
        memory.stage_recall_attempt(sent, 'pointer')
        memory.receive_recall('pointer')
        self.assertNotIn('long', memory.surfaced_versions)
        self.assertNotIn('long', memory.last_context_refs)
        self.assertTrue(memory.last_recall_debug['items'][0]['not_shown'])

    def test_repeated_match_includes_nearby_correction_and_outcome(self):
        story = '我以为她不喜欢丝带。' + '商量包装。' * 180 + '又聊到丝带。她担心扣子刮花画。' + '检查包装。' * 180 + '后来寄出了。'
        memory = self.memory({'parcel': {'title': '包装和丝带', 'content': story}})
        memory.context('如何包装', include_opening=False, defer=True)
        sent = memory.finish_recall(space=400)
        text = message_text(sent)
        self.assertIn('她担心扣子刮花画。', text)
        self.assertIn('后来寄出了。', text)
        self.assertEqual(text.count('[…]'), 2)
        self.assertIn('read_memory', text)
        self.assertLessEqual(estimate_message_tokens(sent, 0.4), 400)

    def test_title_match_does_not_replace_the_sentence_under_pressure(self):
        memory = self.memory({'trip': {'title': 'Kyoto', 'content': 'Travel notes. ' * 45 + 'Kyoto was our last stop.'}})
        memory.context('Kyoto', include_opening=False, defer=True)
        sent = memory.finish_recall(space=160)
        self.assertIn('Kyoto was our last stop.', message_text(sent))

    def test_pinned_excerpt_precedes_lower_priority_whole_record(self):
        memory = self.memory({'pin': {'content': '她选了振袖。' + '那天很开心。' * 160, 'pinned': True},
                              'other': {'content': '晚饭很好吃。' * 46}})
        memory.context('振袖 晚饭', include_opening=False, defer=True)
        sent = memory.finish_recall(space=430)
        self.assertIn('她选了振袖。', message_text(sent))
        self.assertLessEqual(estimate_message_tokens(sent, 0.4), 430)

    def test_a_tight_budget_keeps_whole_memories_and_drops_only_the_rest(self):
        memory = self.memory(five_events())
        memory.context('video night brass lamp', include_opening=False, defer=True)
        whole = memory._blocks[:2]
        allowance = estimate_message_tokens([{'role': 'system', 'content':
            '\n'.join([prompts.text('memory.recall.head'), *(block['text'] for block in whole)])}], 0.4)
        rows = memory.finish_recall(space=allowance, history_tokens=0, protected_tokens=0, calibration=0.4)
        text = '\n'.join(row['content'] for row in rows)
        self.assertEqual(2, text.count('[bucket_id:'))
        self.assertEqual(3, len(memory.last_recall_debug['dropped']))
        self.assertTrue(all(item['reason'] == 'budget' for item in memory.last_recall_debug['dropped']))
        self.assertEqual(memory.last_memory_budget['memory_used'],
                         estimate_message_tokens(rows, 0.4))
        self.assertEqual(sorted(memory.last_recall_debug['budget_dropped']),
                         sorted(item['id'] for item in memory.last_recall_debug['dropped']
                                if item['reason'] == 'budget'))

    def test_a_long_story_gets_whole_paragraphs_and_a_read_pointer(self):
        story = '\n\n'.join(LONG_PARAGRAPHS * 8)
        rows = {'long': {'content': story, 'title': 'The brass lamp'}}
        memory = self.memory(rows)
        memory.context('brass lamp', include_opening=False, defer=True)
        allowance = tokens_for('[bucket_id:long]\n' + '\n\n'.join((LONG_PARAGRAPHS * 8)[:2]) + ' ' + 'p' * 400, 0.4)
        out = memory.finish_recall(space=allowance, history_tokens=0, protected_tokens=0, calibration=0.4)
        text = out[-1]['content']
        self.assertIn(LONG_PARAGRAPHS[0], text)
        self.assertIn('(excerpt: read_memory)', text)
        self.assertTrue(len(text) < len(story))
        self.assertIn('"complete": false', json.dumps(memory.last_recall_debug['items']))

    def test_four_stages_of_one_story_recover_the_before_and_after(self):
        """Acceptance 1: only the middle stage is a search hit; the event story supplies the opening,
        the misunderstanding, the correction and the result."""
        rows = CAT_STAGES
        memory = self.memory(rows)
        sidecar = Sidecar(memory.store, 'fake', memory.budget.clock)
        for left, right in (('s2', 's1'), ('s3', 's2'), ('s4', 's3')):
            sidecar.link(left, right)
        story = ('We met the stray cat at the station on a rainy night. I thought she had abandoned it '
                 'because she left early, but she had gone to buy a carrier; we both cried. The cat now '
                 'lives with us and sleeps on the windowsill.')
        fixture_event_append(memory, 'events', {'event_id': 'cat', 'memory_id': 's2', 'title': 'The cat',
                                                'story': story, 'first_at': '2026-10-01T20:00:00'})
        memory.context('misunderstanding abandoned carrier', include_opening=False, defer=True)
        out = memory.finish_recall()
        text = out[-1]['content']
        self.assertIn('We met the stray cat', text)                 # the beginning
        self.assertIn('The cat now lives with us', text)            # the result / ending
        self.assertIn('[event_id:cat]', text)
        self.assertNotIn('Stages and sources', text)

    def test_an_ending_only_question_still_finds_the_event(self):
        """Acceptance 2: the question names only the last fact, not the title."""
        rows = {'claude': {'content': ('We spent months getting the Claude account through the long '
                                       'verification queue, and after all of it the account was finally '
                                       'suspended without any notice.'),
                           'title': 'The Claude account',
                           'created': '2026-10-10T10:00:00'}}
        memory = self.memory(rows)
        memory.embedder = lambda: FakeEmbedder()
        memory.context('was it ever suspended', include_opening=False)
        self.assertEqual(['claude'], memory.last_context_refs)
        self.assertIn('finally suspended', memory.context('was it ever suspended', include_opening=False)[-1]['content'])

    def test_an_association_candidate_still_reaches_chat_when_search_fills_the_pool(self):
        rows = {f'hit{i}': {'content': f'Video night {i} about the brass lamp and the film.',
                            'title': f'Night {i}', 'importance': 5,
                            'created': f'2026-10-{10 + i:02d}T10:00:00'} for i in range(8)}
        rows['assoc'] = {'content': 'A quiet morning when she photographed the old brass key.',
                         'title': 'The brass key', 'importance': 9,
                         'created': '2026-10-01T10:00:00'}
        memory = self.memory(rows, recall={'cooldown_turns': 0, 'association_enabled': True})
        memory.embedder = lambda: FakeEmbedder()
        memory.context('brass lamp film', include_opening=False)
        self.assertIn('assoc', memory.last_context_refs)
        self.assertNotIn('assoc', memory.last_recall_debug['relevant_recall'])

    def test_short_chat_can_surface_a_non_search_memory_without_forcing_recall(self):
        rows = {f'fixed{i}': {'content': f'Fictional project review {i}.', 'importance': 9,
                              'title': f'Project note {i}'} for i in range(8)}
        rows['fixed0']['content'] += ' 哈哈 嘿嘿'
        rows.update(old={'content': 'A tiny paper boat got stuck in the sink and we made it into a joke.',
                         'title': 'Paper boat', 'importance': 3},
                    deleted={'content': 'Deleted private fiction', 'title': 'Never surface', 'deleted': True},
                    archived={'content': 'Archived private fiction', 'title': 'Never surface archive', 'type': 'archived'})
        memory = self.memory(rows, recall={'association_enabled': True, 'dedup': False})
        memory.embedder = lambda: FakeEmbedder()
        memory.rng.choice = lambda rows: next(row for row in rows if row[0] == 'old')
        memory.context('哈哈', include_opening=False)
        self.assertNotIn('old', memory.last_recall_debug['candidate_ids'])
        self.assertEqual(['old'], memory.last_recall_debug['association']['sampled'])
        # The existing switch disables independent associative candidates, not direct retrieval.
        self.assertIn('old', memory.last_context_refs)
        memory.set_association_enabled(False)
        memory.context('哈哈', include_opening=False)
        self.assertEqual(['fixed0'], memory.last_context_refs)

    def test_natural_sampling_dependency_failure_preserves_direct_recall(self):
        from veil.brain.recall.brain_retrieval import BrainIndex
        memory = self.memory({'lamp': {'content': 'We found a brass lamp.', 'title': 'Brass lamp'}},
                             recall={'association_enabled': True, 'dedup': False})
        memory.embedder = lambda: FakeEmbedder()
        with patch.object(BrainIndex, 'association_candidate', side_effect=ImportError('rank_bm25')):
            memory.context('brass lamp', include_opening=False)
        self.assertEqual(['lamp'], memory.last_context_refs)



def message_text(messages):
    return '\n'.join(row['content'] for row in messages if isinstance(row.get('content'), str))


def native_chat_tools(memory):
    native = NativeMemoryTools(memory)
    from veil.tools.tool_access import ToolBinding, ToolDirectory
    tools = ToolDirectory([ToolBinding(
        lambda: native.tools, lambda n, a, p, stop, _: native.invoke(n, a, p, should_stop=stop),
        native.preview_summary)], begin=lambda autonomy: setattr(native, 'autonomy_mode', autonomy))
    tools.invoke = Mock(wraps=tools.invoke)
    return native, tools


class ChatAssemblyFixture:
    """The real request builder over a real Memory: what Lan's model actually receives."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'peter.md').write_text('Peter is a test companion.', encoding='utf-8')
        (self.root / 'characters' / 'peter').mkdir(parents=True)
        (self.root / 'characters' / 'peter' / 'character.toml').write_text('''
name = "Peter"
provider = "fake"
persona = "persona/peter.md"
history_rounds = 20
max_output_tokens = 1024

[providers.fake]
model = "fake-model"
base_url = "https://fake.local/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 32768
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"

[tools]
enabled = true
max_steps = 2
''', encoding='utf-8')
        self.store = Store(self.root / 'data')
        self.rows = five_events()

    def build(self, limit, cooldown=0, *, seed=True):
        from veil.core.veil_agent import Budget, Chat, load_character
        cfg = load_character(self.root, 'peter')
        cfg.provider['max_input_tokens'] = limit
        cfg.memory['recall'] = {'cooldown_turns': cooldown, 'association_enabled': False}
        cfg.memory.update({'model': 'fake-embedding', 'input_cny_per_million': '0',
                           'mode': 'native', 'base_url': 'https://example.invalid/v1'})
        budget = Budget(self.store)
        model = Mock(return_value=(types.SimpleNamespace(content='Fictional reply', tool_calls=[]),
                                   100, 20, 0))
        chat = Chat(cfg, self.store, budget, model, output=[].append)
        if seed:
            seed_brain_rows(self.store.root / 'peter' / 'brain.db', self.rows)
        memory = Memory(cfg, self.store, budget)
        memory.embedder = lambda: FakeEmbedder()
        chat.memory = memory
        self.addCleanup(memory.__exit__, None, None, None)
        self.addCleanup(chat.mcp_services.close)
        return chat, model, memory

    def seed_history(self, rounds=8):
        # An older block of rounds plus the exchange that explains why she is upset now.
        for i in range(rounds):
            self.store.append('peter/chat.jsonl', {'role': 'user', 'content': f'older round {i} ' + 'x' * 400,
                                                   'message_id': f'u{i}'})
            self.store.append('peter/chat.jsonl', {'role': 'assistant', 'content': f'older reply {i} ' + 'y' * 400,
                                                   'message_id': f'a{i}'})
        self.store.append('peter/chat.jsonl', {'role': 'user', 'content': '我今天真的很烦，因为那个 brass lamp 又裂了',
                                               'message_id': 'anger'})
        self.store.append('peter/chat.jsonl', {'role': 'assistant', 'content': '我知道你为什么烦，是灯的事情让你累了。',
                                               'message_id': 'anger-reply'})


class ChatAssemblyBudgetTests(ChatAssemblyFixture, unittest.TestCase):
    def test_wake_recall_stays_in_one_pool_and_cannot_spend_after_the_cap(self):
        from decimal import Decimal

        from embedding_fixture import embedding_client

        from veil.core.agent_types import BudgetExceeded

        self.rows['ev0']['vector'] = [1., 0., 0.]
        chat, model, memory = self.build(24000)
        budget = chat.budget
        memory.cfg.memory['input_cny_per_million'] = '1'
        memory.embedder = lambda: embedding_client(memory.cfg, budget, lambda _: [1., 0., 0.], tokens=100)
        with chat.background_turn('first'):
            chat.send('wake', autonomy=True, memory_query='video night brass lamp')
        spent = budget.totals()[0]
        self.assertEqual(budget.wake_cost(chat.cfg.id, 'first'), spent)
        self.assertTrue(any(row.get('accounting') == 'embedding-usage' for row in self.store.read('costs.jsonl')))
        budget.autonomy_daily = spent
        with chat.background_turn('second'), self.assertRaises(BudgetExceeded):
            chat.send('wake', autonomy=True, memory_query='video night brass lamp')
        self.assertEqual(budget.totals(), (spent, spent, Decimal(0)))
        self.assertEqual(budget.wake_cost(chat.cfg.id, 'second'), 0)
        self.assertEqual(model.call_count, 1)

    def test_chat_and_autonomous_wake_send_memories_and_preserve_the_recent_exchange(self):
        self.seed_history()
        chat, model, memory = self.build(24000)
        chat.send("你还记得第一次挑视频 video 那次吗", message_id='q1')
        sent = model.call_args.args[0]
        joined = message_text(sent)
        self.assertGreaterEqual(joined.count('[bucket_id:'), 4)
        self.assertIn('是灯的事情让你累了', joined)          # the reason she is upset survives
        self.assertNotIn('…\n(Only the beginning', joined)

        chat.send('wake context', autonomy=True, memory_query='video night brass lamp')
        sent_text = message_text(model.call_args.args[0])
        self.assertEqual(5, sent_text.count('[bucket_id:'))
        self.assertIsNotNone(memory.last_memory_budget)
        self.assertTrue(all(kind == 'relevant' for kind in memory.last_context_kinds.values()))

    def test_a_tight_limit_keeps_at_least_one_memory_and_never_cuts_a_sentence(self):
        self.seed_history()
        chat, model, memory = self.build(6500)
        chat.send("你还记得第一次挑视频 video 那次吗", message_id='q2')
        sent = model.call_args.args[0]
        joined = message_text(sent)
        self.assertIn('是灯的事情让你累了', joined)
        self.assertGreaterEqual(joined.count('[bucket_id:'), 1)
        self.assertLess(joined.count('[bucket_id:'), 5)
        self.assertTrue(memory.last_recall_debug['dropped'])
        recall = next(row['content'] for row in sent
                      if row['role'] == 'system' and row['content'].startswith(prompts.text('memory.recall.head')))
        match = re.search(r'\[bucket_id:[^\]]+\][^\n]*\n(.*?)(?:\n\n|\Z)', recall, re.S)
        self.assertIsNotNone(match)
        body = match.group(1).split('\n(')[0].rstrip()
        self.assertTrue(body.endswith('.'), 'a partially shown memory must end on a sentence')
        budget = memory.last_memory_budget
        self.assertIsNotNone(budget)
        self.assertEqual('proportional', budget['reason'])
        self.assertGreaterEqual(budget['history_allowance'], 0)

    def test_history_copy_does_not_hide_recall_from_the_current_model_request(self):
        self.rows = {'video': {'content': 'A brass lamp film. The ending is a fictional blue key.',
                               'title': 'Video night'}}
        block = '[bucket_id:video] Video night\n' + self.rows['video']['content']
        self.store.append('peter/chat.jsonl', {'role': 'user', 'content': 'video night brass lamp',
                                             'message_id': 'old-u'})
        self.store.append('peter/chat.jsonl', {'role': 'assistant', 'content': block.rsplit(' ', 4)[0],
                                             'message_id': 'old-a'})
        chat, model, _ = self.build(9000)
        chat.send('还记得 brass lamp video night 吗', message_id='reuse-q')
        sent = model.call_args.args[0]
        self.assertEqual(['video'], chat.memory.last_context_refs)
        recall_head = prompts.text('memory.recall.head')
        self.assertTrue(any(str(row.get('content')).startswith(recall_head)
                            and block in str(row.get('content')) for row in sent))

    def test_empty_memory_headers_cannot_displace_recent_history(self):
        self.seed_history()
        chat, model, memory = self.build(6000)
        chat.send('那怎么办？', message_id='huge-aux',
                  extra_context='OPTIONAL_BACKGROUND ' + 'noise ' * 300000)
        sent = model.call_args.args[0]
        self.assertTrue(any(row['role'] == 'user' and '我今天真的很烦' in str(row.get('content'))
                            for row in sent))
        self.assertTrue(any(row['role'] == 'assistant' and '是灯的事情' in str(row.get('content'))
                            for row in sent))
        budget = memory.last_memory_budget
        self.assertNotIn('noise noise noise noise noise noise',
                         '\n'.join(str(row.get('content')) for row in sent if isinstance(row.get('content'), str)))
        self.assertGreaterEqual(budget['history_allowance'], budget['protected'])
        self.assertLessEqual(budget['memory_used'], budget['memory_allowance'])

class AuthoritativeStoryTests(MemoryLevelFixture, unittest.TestCase):
    def test_active_search_shows_the_current_match_even_when_it_is_past_the_byte_limit(self):
        memory = self.memory({'account': {'content': 'The account was banned.'}})
        native = NativeMemoryTools(memory, max_result_bytes=230)
        self.assertIn('banned', native.invoke('recall', {'query': 'banned'})[0])
        fixture_event_append(memory, 'events', {
            'event_id': 'account', 'memory_id': 'account', 'title': 'Appeal',
            'story': 'We waited. ' * 60 + 'The account was restored.' + ' Then we talked.' * 60,
            'first_at': '2026-10-01T10:00:00'})
        text, state, _ = native.invoke('recall', {'query': 'restored'})
        self.assertEqual(state, '成功')
        self.assertIn('The account was restored.', text)
        self.assertNotIn('banned', text)
        self.assertLessEqual(len(text.encode()), 230)

    def test_a_shorter_authoritative_story_replaces_the_longer_old_fragment(self):
        rows = {'claude': {'content': 'the old fragment about the ban that was later reversed',
                           'title': 'The Claude account'}}
        memory = self.memory(rows)
        fixture_event_append(memory, 'events', {'event_id': 'claude', 'memory_id': 'claude',
                                                'title': 'The Claude account',
                                                'story': 'The ban was reversed. UNIQUE_NEW_END.',
                                                'first_at': '2026-10-01T10:00:00'})
        memory.context('UNIQUE_NEW_END', include_opening=False, defer=True)
        text = memory.finish_recall()[-1]['content']
        self.assertIn('The ban was reversed. UNIQUE_NEW_END.', text)
        self.assertNotIn('the old fragment about the ban', text)


class FinalStateTests(MemoryLevelFixture, unittest.TestCase):
    def test_short_real_memory_fits_when_empty_notices_do_not(self):
        memory = self.memory({'short': {'content': 'Tiny fact.', 'title': 'Short'}})
        memory.context('Tiny', include_opening=True, defer=True)
        from veil import prompts
        actual = [{'role': 'system', 'content':
                   prompts.text('memory.recall.head') + '\n'
                   + memory._blocks[0]['text']}]
        allowance = estimate_message_tokens(actual, 0.4)
        out = memory.finish_recall(space=86 + allowance, history_tokens=86, protected_tokens=86)
        self.assertIn('Tiny fact.', '\n'.join(row['content'] for row in out))
        self.assertGreaterEqual(memory.last_memory_budget['history_allowance'], 86)
        self.assertLessEqual(memory.last_memory_budget['memory_used'], allowance)

    def test_final_measurement_drops_an_opening_block_when_even_its_pointer_cannot_fit(self):
        memory = self.memory({})
        memory.context('unmatched', include_opening=True, defer=True)
        block = {'id': 'opening', 'group': 'opening', 'priority': 500,
                 'text': '[bucket_id:opening]\n' + 'A long complete sentence. ' * 100,
                 'tokens': 10000, 'complete': True}
        memory._blocks = [block]
        out = memory.finish_recall(space=128, history_tokens=110, protected_tokens=110, auxiliary_tokens=0)
        self.assertNotIn('opening', memory.last_context_refs)
        self.assertLessEqual(estimate_message_tokens(out, 0.4),
                             memory.last_memory_budget['memory_allowance'])
        self.assertGreaterEqual(memory.last_memory_budget['history_allowance'], 110)

    def test_roomy_recall_budget_counts_present_and_empty_messages(self):
        for query, rows in (('video night brass lamp', five_events()),
                            ('quantum spreadsheets', {'x': {'content': 'unrelated filler'}})):
            with self.subTest(query=query):
                memory = self.memory(rows)
                memory.context(query, include_opening=False, defer=True)
                messages = memory.finish_recall(space=5000, history_tokens=0, protected_tokens=0)
                used = memory.last_memory_budget['memory_used']
                self.assertEqual(used, estimate_message_tokens(messages, 0.4))
                if query == 'quantum spreadsheets':
                    self.assertEqual([], messages)
                    self.assertEqual(0, used)
                else:
                    self.assertGreater(used, 0)


class BoundaryTests(unittest.TestCase):
    def test_partial_sentence_keeps_closing_quotes(self):
        for sentence in ('“我会回来。”', '「我会回来。」', '“I will return.”', '（我会回来。）', 'First sentence.】'):
            text = sentence + ' ' + '后续还有很多内容。' * 20
            body = bookends(text, lambda t: tokens_for(t, 0.4) <= tokens_for(sentence, 0.4))
            self.assertEqual(sentence, body)

    def test_wrapped_line_is_not_a_sentence_boundary(self):
        text = '这句话写到这里\n才接着说完。'
        self.assertEqual('', bookends(text, lambda t: len(t) <= len('这句话写到这里')))

    def test_chinese_sentences_split_without_spaces(self):
        text = '第一句话。第二句话。第三句话。'
        allowance = tokens_for('第一句话。第二句话。\n(read more)', 0.4)
        body = bookends(text, lambda t: tokens_for(t + '\n(read more)', 0.4) <= allowance)
        self.assertTrue(body.startswith('第一句话。'))
        self.assertTrue(body.endswith('。'))
        self.assertNotIn('第三句', body)

    def test_tight_budget_without_tools_keeps_the_matching_sentence(self):
        ending = 'I changed my mind.'
        block = {'id': 'a', 'group': 'recall', 'matches': ['changed'], 'limit': 0,
                 'text': '[bucket_id:a] Night\nFirst sentence. ' + 'Many more words. ' * 40 + ending}
        messages, _, dropped, _ = assemble(
            [block], False, space=72, history_tokens=0, protected_tokens=0, auxiliary_tokens=0,
            calibration=0.4, read_tools={})
        self.assertFalse(dropped)
        self.assertIn(ending, messages['recall']['content'])

    def test_unbroken_text_without_a_literal_match_keeps_a_marked_preview(self):
        text = 'one very long sentence without punctuation that keeps going and going ' * 40
        messages, groups, dropped, plan = assemble(
            [{'id': 'x', 'group': 'recall', 'text': '[bucket_id:x]\n' + text,
              'limit': 0, 'priority': 1}],
            False, space=180, history_tokens=0, protected_tokens=0, auxiliary_tokens=0,
            calibration=0.4, read_tools={'read_memory': 'read_memory'})
        selected = groups['recall']
        self.assertEqual(1, len(selected))
        self.assertFalse(selected[0]['not_shown'])
        self.assertFalse(dropped)
        self.assertIn('read_memory', messages['recall']['content'])
        self.assertIn('[…]', messages['recall']['content'])
        self.assertIn('one very long sentence', messages['recall']['content'])
        self.assertLessEqual(plan['memory_used'], 180)


class AdjacentStoryOwnershipTests(MemoryLevelFixture, unittest.TestCase):
    def test_two_adjacent_events_keep_their_own_endings(self):
        rows = {
            'a': {'content': 'rainy Tuesday tea: we laughed about the broken umbrella.', 'title': 'Tea and umbrella',
                  'created': '2026-10-10T10:00:00'},
            'b': {'content': 'rainy Tuesday tea: we argued about the broken umbrella.', 'title': 'Tea and leaving',
                  'created': '2026-10-10T20:00:00'},
        }
        memory = self.memory(rows, recall={'cooldown_turns': 0, 'association_enabled': False, 'dedup': False})
        query = 'rainy Tuesday tea broken umbrella'
        plain = memory.context(query, include_opening=False)[-1]['content']
        self.assertEqual(plain.count('[bucket_id:'), 2)
        self.assertIn('laughed about the broken umbrella', plain)
        self.assertIn('argued about the broken umbrella', plain)
        fixture_event_append(memory, 'events', {'event_id': 'ea', 'memory_id': 'a', 'title': 'Tea and umbrella',
                                                'story': 'We laughed about the broken umbrella. OWN_END_A.',
                                                'first_at': '2026-10-10T10:00:00'})
        fixture_event_append(memory, 'events', {'event_id': 'eb', 'memory_id': 'b', 'title': 'Tea and leaving',
                                                'story': 'We argued about the broken umbrella. OWN_END_B.',
                                                'first_at': '2026-10-10T20:00:00'})
        memory.context(query, include_opening=False, defer=True)
        text = '\n'.join(message['content'] for message in memory.finish_recall())
        self.assertIn('OWN_END_A', text)
        self.assertIn('OWN_END_B', text)
        events = EventMemory(memory, {'enabled': True})
        a, _, _ = events.timeline('ea')
        b, _, _ = events.timeline('eb')
        self.assertIn('OWN_END_A', a)
        self.assertNotIn('OWN_END_B', a)
        self.assertIn('OWN_END_B', b)
        self.assertNotIn('OWN_END_A', b)




if __name__ == '__main__':
    unittest.main()
