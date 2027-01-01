"""Peter's maintenance loop, from the information he actually receives.

Every id, exact text, author and byte count used below comes from profile_sheet or from the
receipt; the test never feeds him an id or original text that the product did not show him.
"""
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.test_learned_context import add_note
from veil.chat import tool_dispatch as chat_dispatch
from veil.chat.tool_schemas import ONGOING_TOOL, PROFILE_EDIT, PROFILE_MANIFEST
from veil.core.agent_types import UserError
from veil.core.veil_agent import Budget, Chat, Store, load_character
from veil.persona import persona_versions

CONFIG = '''name = "Test"
provider = "fake"
persona = "persona/test.md"
user_name = "Lan"
[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 32000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
[profile]
file = "learned-context.json"
learned = true
max_bytes = 7200
'''


def item(item_id, text, *, status='confirmed', source='character', sources=(), locked=False):
    row = {'id': item_id, 'text': text, 'status': status, 'source': source,
           'sources': list(sources), 'created_at': '2026-12-11T20:00:00',
           'updated_at': '2026-12-11T20:00:00'}
    if locked:
        row['locked'] = True
    return row


class ProfileMaintenanceLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('Fictional persona', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text(CONFIG, encoding='utf-8')
        (self.root / 'data' / 'test').mkdir(parents=True)
        self.cfg = load_character(self.root, 'test')
        self.store = Store(self.root / 'data')

    def seed(self, *, relationship=(), facts='', growth='', ongoing=(), lan_text=()):
        data = {
            'version': 1, 'updated_at': '2026-12-11T20:00:00',
            'facts': {'text': facts, 'updated_at': '2026-12-11T20:00:00'},
            'growth': {'text': growth, 'updated_at': '2026-12-11T20:00:00'},
            'relationship': {'items': list(relationship), 'vetoed': [],
                             'updated_at': '2026-12-11T20:00:00'},
            'ongoing': {'items': list(ongoing), 'updated_at': '2026-12-11T20:00:00'},
        }
        if lan_text:
            data['facts']['lan_text'] = list(lan_text)
        from veil.brain.learned_context import LearnedContext
        profile = LearnedContext(self.store.root, 'test', self.cfg.profile)
        with profile._storage(writing=True) as db:
            db.execute('INSERT INTO revisions(body) VALUES(?)', (json.dumps(data, ensure_ascii=False),))

    def chat(self, approve=None):
        self.requests = []

        def model(messages, **kwargs):
            self.requests.append(messages)
            return ('ok', 1, 1, 0)
        approval = approve if approve is not None else (lambda prompt: 'n')
        return Chat(self.cfg, self.store, Budget(self.store), Mock(side_effect=model),
                    approval=approval, output=lambda _: None)

    @staticmethod
    def call(name, args):
        return SimpleNamespace(id='call-' + name, function=SimpleNamespace(
            name=name, arguments=json.dumps(args, ensure_ascii=False)))

    def run_tool(self, chat, name, args):
        offered = {'profile_edit': [PROFILE_EDIT], 'profile_sheet': [PROFILE_MANIFEST],
                   'ongoing': [ONGOING_TOOL]}[name]
        return chat_dispatch._execute_tool_call(chat, self.call(name, args), 'req-1', 'call-1', False, offered)

    def manifest(self, chat, section=None):
        args = {'section': section} if section else {}
        result = self.run_tool(chat, 'profile_sheet', args)
        self.assertEqual('成功', result.state, result.result)
        return json.loads(result.result)['sections']

    def test_lan_veto_releases_bytes_in_the_other_section(self):
        rejected = 'The balcony stays open all night.'
        mine = 'Water the plants before breakfast.'
        self.seed(facts=rejected, growth=f'{rejected}\n\n{mine}')
        chat = self.chat()
        self.assertEqual(self.manifest(chat, 'growth')['growth']['used_bytes'],
                         len(f'{rejected}\n\n{mine}'.encode()))
        from veil.core.budget import ActivityState
        from veil.server.web_agent import Hub
        hub = Hub('Fixture', ActivityState(self.root / 'activity.json'), media_root=self.root / 'media', data_root=self.store.root)
        hub.chat = chat
        persona_versions.save_peter_page(hub.chat, {'action': 'save_learned', 'section': 'facts',
                             'text': 'The balcony stays closed at night.'})
        growth = self.manifest(chat, 'growth')['growth']
        self.assertEqual(growth['used_bytes'], len(mine.encode()))
        self.assertEqual([entry['text'] for entry in growth['entries']], [mine])
        chat.send('What did we change?')
        context = '\n'.join(msg['content'] for msg in self.requests[-1] if isinstance(msg.get('content'), str))
        self.assertIn(mine, context)
        self.assertNotIn(rejected, context)

    def test_owner_correction_preserves_exceptions_history_and_other_characters(self):
        self.seed()
        chat = self.chat()
        old = '她不喝咖啡。'
        current = '她喝咖啡了。'
        exception = old + '只有周日散步时例外。'
        history = '我五月的笔记写的是：\n' + old + '现在这句话已经过时了。'
        for section, text in [('facts', old), ('growth', exception)]:
            self.assertEqual('成功', self.run_tool(chat, 'profile_edit', {
                'section': section, 'ops': [{'op': 'add', 'text': text}]}).state)
        chat.profile.save_section('facts', current)
        for text, expected in [(old, '被拒绝'), (history, '成功')]:
            result = self.run_tool(chat, 'profile_edit', {
                'section': 'growth', 'ops': [{'op': 'add', 'text': text}]})
            self.assertEqual(expected, result.state, result.result)
        self.assertCountEqual([exception, history], [r['text'] for r in self.manifest(chat, 'growth')['growth']['entries']])
        chat.send('嗨。')
        prompt = '\n'.join(r['content'] for r in self.requests[-1] if r['role'] == 'system')
        for note in (current, exception, history):
            self.assertIn(note, prompt)
        other = type(chat.profile)(self.store.root, 'another-character', self.cfg.profile)
        self.assertEqual('成功', add_note(other, 'facts', old)[1])
        self.assertNotIn(current, other.build_prompt()['notes'])

    def test_owner_restores_relationship_without_reviving_the_rejected_replacement(self):
        self.seed()
        chat = self.chat()
        old, newer = 'We meet on Sundays.', 'We meet on Mondays.'
        exception = 'On holidays the old note said: ' + newer
        for section, text in [('relationship', old), ('facts', newer), ('growth', exception)]:
            self.assertEqual('成功', add_note(chat.profile, section, text)[1])
        first = self.entry(chat, 'relationship', old)
        result = self.run_tool(chat, 'profile_edit', {'section': 'relationship', 'ops': [
            {'op': 'replace', 'id': first['id'], 'text': newer}]})
        self.assertEqual('成功', result.state, result.result)
        second = self.entry(chat, 'relationship', newer)

        persona_versions.save_peter_page(chat, {'action': 'restore_relationship', 'id': first['id']})
        chat.send('Hello.')
        prompt = '\n'.join(r['content'] for r in self.requests[-1] if r['role'] == 'system')
        self.assertIn(old, prompt)
        self.assertIn(exception, prompt)
        self.assertNotIn(newer, prompt.replace(exception, ''))
        self.assertEqual([], self.manifest(chat, 'facts')['facts']['entries'])
        self.assertEqual('被拒绝', add_note(chat.profile, 'growth', newer)[1])

        page = persona_versions.save_peter_page(chat, {'action': 'restore_relationship', 'id': second['id']})
        self.assertEqual(page, {'ok': True})
        self.assertEqual([old], [r['text'] for r in chat.profile.read()['relationship']['vetoed']])
        self.assertEqual([newer], [r['text'] for r in self.manifest(chat, 'relationship')['relationship']['entries']])
        self.assertEqual('被拒绝', add_note(chat.profile, 'facts', old)[1])

    def test_retiring_a_relationship_is_not_a_veto_on_an_independent_note(self):
        self.seed()
        chat = self.chat()
        old = 'We met at the bakery.'
        for section in ('relationship', 'growth'):
            self.assertEqual('成功', add_note(chat.profile, section, old)[1])
        relation = self.entry(chat, 'relationship', old)
        result = self.run_tool(chat, 'profile_edit', {'section': 'relationship', 'ops': [
            {'op': 'retire', 'id': relation['id']}]})
        self.assertEqual('成功', result.state)
        chat.send('Hey.')
        prompt = '\n'.join(r['content'] for r in self.requests[-1] if r['role'] == 'system')
        self.assertIn(old, prompt)
        self.assertEqual([], self.manifest(chat, 'relationship')['relationship']['entries'])

    def entry(self, chat, section, contains):
        rows = self.manifest(chat, section)[section]['entries']
        matches = [row for row in rows if contains in row['text']]
        self.assertEqual(1, len(matches), rows)
        return matches[0]

    def test_rejected_relationship_replacement_preserves_the_batch_and_returns_a_reason(self):
        self.seed(relationship=[item('pin', 'Wednesday is our movie night.', source='user', locked=True),
                                item('a', 'We went to the park last week.')])
        chat = self.chat()
        before = self.manifest(chat, 'relationship')['relationship']
        pinned, old = (self.entry(chat, 'relationship', part) for part in ('movie night', 'park'))
        for fields, reason in (({'text': pinned['text']}, 'locked'),
                               ({'text': 'A different afternoon.', 'sources': [42]}, 'sources')):
            with self.subTest(reason=reason):
                result = self.run_tool(chat, 'profile_edit', {'section': 'relationship', 'ops': [
                    {'op': 'add', 'text': 'This addition must not be committed.'},
                    {'op': 'replace', 'id': old['id'], **fields},
                ]})
                self.assertEqual('被拒绝', result.state, result.result)
                self.assertIn(reason, result.result)
                self.assertEqual(before, self.manifest(chat, 'relationship')['relationship'])

    def test_merge_from_a_full_relationship_preserves_sources_preview_and_restore(self):
        locked_text = '每周三晚上一起看一部电影。'
        first = '她忙的时候不要连发消息，等她先回。'
        second = '重要的事当面说，别在她忙的时候丢长消息。'
        merged_text = '她忙时不要连发消息；重要的事当面说。'
        filler = 'x' * (1400 - sum(len(text.encode()) for text in (locked_text, first, second)))
        self.seed(relationship=[
            item('locked', locked_text, source='user', locked=True),
            item('a', first, source='evidence', sources=['chat:aaa111']),
            item('b', second, source='evidence', sources=['chat:bbb222']),
            item('c', filler, status='uncertain'),
        ])
        chat = self.chat()
        before = self.manifest(chat, 'relationship')['relationship']
        entries = {row['text']: row for row in before['entries']}
        a, b = entries[first], entries[second]
        self.assertEqual('character', a['author'])
        self.assertFalse(a['requires_approval'])
        result = self.run_tool(chat, 'profile_edit', {'section': 'relationship', 'ops': [
            {'op': 'replace', 'id': a['id'], 'text': merged_text, 'inherit_from': [b['id']]},
            {'op': 'retire', 'id': b['id']},
        ]})
        self.assertEqual('成功', result.state, result.result)
        after = self.manifest(chat, 'relationship')['relationship']
        freed = before['used_bytes'] - after['used_bytes']
        self.assertGreater(freed, 0)
        self.assertIn(f'freed {freed} UTF-8 bytes', result.result)
        entries = {row['text']: row for row in after['entries']}
        self.assertTrue(entries[locked_text]['locked'])
        merged = entries[merged_text]
        self.assertEqual({'chat:aaa111', 'chat:bbb222'}, set(merged['sources']))
        self.assertEqual(('evidence', 'character', 'uncertain'),
                         (merged['source'], merged['author'], merged['status']))

        chat.send('嗯。')
        block = next(message['content'] for message in self.requests[-1]
                     if isinstance(message.get('content'), str) and 'CURRENT BETWEEN' in message['content'])
        self.assertIn(locked_text, block)
        self.assertEqual(block.count(merged_text), 1)
        retired = next(row for row in chat.profile.read()['relationship']['items'] if row['id'] == b['id'])
        self.assertEqual(merged['id'], retired['superseded_by'])
        chat.profile.restore_relationship_item(b['id'])
        current = self.manifest(chat, 'relationship')['relationship']['entries']
        self.assertCountEqual([locked_text, second, filler], [row['text'] for row in current])

    def test_user_text_can_be_edited_only_after_current_approval(self):
        old, new = '她不喜欢被追问行程。', '她不想被追问行程。'
        self.seed(relationship=[item('u', old, source='user')])
        seen = []

        def approve(prompt):
            seen.append(prompt)
            if decision == 'edited':
                add_note(chat.profile, 'relationship', '她周末一般不出门。', status='uncertain')
            return 'n' if decision == 'denied' else 'y'

        chat = self.chat(approve)
        for decision in ('denied', 'edited', 'approved'):
            with self.subTest(decision=decision):
                target = self.entry(chat, 'relationship', old)
                result = self.run_tool(chat, 'profile_edit', {'section': 'relationship', 'ops': [
                    {'op': 'replace', 'id': target['id'], 'text': new},
                ]})
                expected = '成功' if decision == 'approved' else '被拒绝'
                self.assertEqual(expected, result.state, result.result)
                if decision == 'edited':
                    self.assertIn('changed after you read', result.result)
                saved = new if decision == 'approved' else old
                self.assertEqual(saved, self.entry(chat, 'relationship', saved)['text'])
        self.assertEqual(len(seen), 3)
        self.assertTrue(all(old in prompt for prompt in seen))
        rows = chat.profile.status()['relationship']['items']
        chat.profile.save_relationship(rows)
        self.assertEqual('character', self.entry(chat, 'relationship', new)['author'])

    def test_her_desktop_save_no_longer_freezes_peters_own_paragraph(self):
        mine = '兰喜欢在早上喝热茶。'
        hers = '她说工作忙的时候不要连发消息。'
        self.seed(facts=mine + '\n\n' + hers, lan_text=[hers])
        chat = self.chat()
        chat.profile.save_section('facts', mine + '\n\n' + hers + '\n\n她周末一般不出门。')
        rows = self.manifest(chat, 'facts')['facts']['entries']
        by_text = {row['text']: row for row in rows}
        self.assertEqual('character', by_text[mine]['author'])
        self.assertEqual('user', by_text[hers]['author'])
        self.assertEqual('user', by_text['她周末一般不出门。']['author'])
        result = self.run_tool(chat, 'profile_edit', {
            'section': 'facts', 'ops': [{'op': 'replace', 'id': by_text[mine]['id'], 'text': '她喜欢早上喝热茶。'}]})
        self.assertEqual('成功', result.state, result.result)
        self.assertIn('她喜欢早上喝热茶。', self.manifest(chat, 'facts')['facts']['entries'][0]['text'])

    def test_identical_old_paragraphs_do_not_guess_author_or_bypass_approval(self):
        duplicate = '周末喜欢窝在家。'
        content = f'{duplicate}\n\n早上喝热茶。\n\n{duplicate}'
        self.seed(facts=content, lan_text=[duplicate])
        approvals = []
        chat = self.chat(lambda prompt: approvals.append(prompt) or 'n')
        chat.profile.save_section('facts', content + '\n\n晚上早点休息。')
        rows = self.manifest(chat, 'facts')['facts']['entries']
        matching = [row for row in rows if row['text'] == duplicate]
        self.assertEqual(['unknown', 'unknown'], [row['author'] for row in matching])
        self.assertTrue(all(row['requires_approval'] for row in matching))
        denied = self.run_tool(chat, 'profile_edit', {'section': 'facts',
                               'ops': [{'op': 'retire', 'id': matching[1]['id']}]})
        self.assertEqual('被拒绝', denied.state)
        self.assertEqual(1, len(approvals))
        self.assertEqual(1, chat.profile.read()['facts']['lan_text'].count(duplicate))
        self.assertEqual(2, chat.profile.read()['facts']['text'].count(duplicate))

    def test_completed_items_continue_from_the_returned_offset(self):
        rows = [{'id': f'o{n}', 'text': f'第{n}件完成的事。' + '已经结束。' * 25,
                 'status': 'completed', 'sources': [], 'completed_at': '2026-12-11T20:00:00',
                 'created_at': '2026-12-11T20:00:00', 'updated_at': '2026-12-11T20:00:00'}
                for n in range(1, 30)]
        rows[0]['status'] = 'active'
        rows[0].pop('completed_at')
        self.seed(ongoing=rows)
        chat = self.chat()
        done = self.run_tool(chat, 'ongoing', {'action': 'complete', 'id': 'o1'})
        self.assertEqual('成功', done.state, done.result)
        listed = self.run_tool(chat, 'ongoing', {'action': 'list', 'status': 'all'})
        self.assertEqual('成功', listed.state, listed.result)
        self.assertIn('- o1', listed.result)
        self.assertIn(rows[0]['text'], listed.result)
        args, seen = {'action': 'list', 'status': 'completed'}, []
        for _ in range(len(rows)):
            page = self.run_tool(chat, 'ongoing', args)
            self.assertEqual('成功', page.state, page.result)
            seen.extend(re.findall(r'^- (o\d+) ', page.result, re.M))
            cursor = re.search(r'offset=(\d+) to continue', page.result.splitlines()[0])
            if not cursor:
                break
            args['offset'] = int(cursor.group(1))
        self.assertIn('offset', args)
        self.assertEqual([row['id'] for row in rows], seen)

    def test_ongoing_manifest_lists_every_id_and_author(self):
        rows = [{'id': f'o{n}', 'text': f'第{n}件没做完的事。', 'status': 'active', 'sources': [],
                 'created_at': '2026-12-11T20:00:00', 'updated_at': '2026-12-11T20:00:00'}
                for n in range(1, 26)]
        rows[4]['lan_text'] = True
        self.seed(ongoing=rows)
        chat = self.chat()
        entries = self.manifest(chat, 'ongoing')['ongoing']['entries']
        self.assertEqual(25, len(entries))
        self.assertEqual('user', [row for row in entries if row['id'] == 'o5'][0]['author'])
        self.assertTrue([row for row in entries if row['id'] == 'o5'][0]['requires_approval'])
        self.assertEqual('character', [row for row in entries if row['id'] == 'o25'][0]['author'])
        self.assertFalse([row for row in entries if row['id'] == 'o25'][0]['requires_approval'])

    def test_normal_wake_can_ask_for_one_live_edit_but_glance_cannot(self):
        from veil.chat.tool_dispatch import _tool_approval
        chat = self.chat()
        hub = Mock()
        hub.approval.return_value = 'y'
        hub.is_user_composing.return_value = False
        chat.autonomy_controller = SimpleNamespace(hub=hub)
        with chat.background_turn('fake-wake'):
            approval, stop = _tool_approval(chat, 'profile_edit', True)
            self.assertEqual(approval('before → after'), 'y')
            self.assertFalse(stop())
            hub.approval.assert_called_once()
            chat.bg.glance_steps = 4
            self.assertIsNone(_tool_approval(chat, 'trace_mem', True)[0])

    def test_autonomy_profile_edit_sees_sources_and_skips_protected_item(self):
        self.seed(relationship=[
            item('u', '她不喜欢被追问行程。', source='user'),
            item('c', '他记得她喜欢安静的店。', status='uncertain'),
        ])
        chat = self.chat()
        entries = self.manifest(chat, 'relationship')['relationship']['entries']
        self.assertEqual(2, len(entries))
        self.assertEqual(list, type(entries[0]['sources']))
        first, first_state, _ = chat.profile.profile_edit({'section': 'relationship', 'ops': [
            {'op': 'replace', 'id': 'u', 'text': '她不想被追问行程。'},
        ]})
        self.assertEqual('被拒绝', first_state, first)
        second, second_state, _ = chat.profile.profile_edit({'section': 'relationship', 'ops': [
            {'op': 'replace', 'id': 'c', 'text': '她喜欢安静的店。'},
        ]})
        self.assertEqual('成功', second_state, second)
        after = self.manifest(chat, 'relationship')['relationship']['entries']
        self.assertEqual(1, len([row for row in after if row['id'] == 'u' and row['text'] == '她不喜欢被追问行程。']))
        self.assertTrue(any('安静的店' in row['text'] for row in after))

    def test_facts_batch_can_retire_first_and_replace_a_later_paragraph(self):
        self.seed(facts='第一段。\n\n第二段。\n\n第三段。')
        chat = self.chat()
        rows = {row['text']: row for row in self.manifest(chat, 'facts')['facts']['entries']}
        result = self.run_tool(chat, 'profile_edit', {
            'section': 'facts',
            'ops': [
                {'op': 'retire', 'id': rows['第一段。']['id']},
                {'op': 'replace', 'id': rows['第二段。']['id'], 'text': '第二段改。'},
            ]})
        self.assertEqual('成功', result.state, result.result)
        texts = [row['text'] for row in self.manifest(chat, 'facts')['facts']['entries']]
        self.assertEqual(['第二段改。', '第三段。'], texts)

    def test_vetoed_fact_cannot_be_written_back(self):
        self.seed(facts='第一段。\n\n第二段。')
        chat = self.chat()
        chat.profile.save_section('facts', '第一段。')
        result = self.run_tool(chat, 'profile_edit', {
            'section': 'facts', 'ops': [{'op': 'add', 'text': '第二段。'}]})
        self.assertEqual('被拒绝', result.state, result.result)
        self.assertIn('vetoed', result.result)
        self.assertEqual(['第一段。'], [row['text'] for row in self.manifest(chat, 'facts')['facts']['entries']])

    def test_approval_shows_full_long_edit_and_retirement(self):
        old = '她说过：' + ('这是一段很长的旧关系约定，需要完整看到，' * 8) + '结尾旧。'
        new = '她说过：' + ('这是一段很长的新的关系约定，需要完整看到，' * 8) + '结尾新。'
        self.seed(relationship=[
            item('u1', old, source='user'),
            item('u2', '她忙的时候不要连发消息。', source='user'),
        ])
        seen = []
        chat = self.chat(lambda prompt: (seen.append(prompt), 'y')[1])
        rows = {row['text']: row for row in self.manifest(chat, 'relationship')['relationship']['entries']}
        result = self.run_tool(chat, 'profile_edit', {
            'section': 'relationship',
            'ops': [
                {'op': 'replace', 'id': rows[old]['id'], 'text': new},
                {'op': 'retire', 'id': rows['她忙的时候不要连发消息。']['id']},
            ]})
        self.assertEqual('成功', result.state, result.result)
        prompt = seen[0]
        self.assertIn(old, prompt)
        self.assertIn(new, prompt)
        self.assertIn('她忙的时候不要连发消息。', prompt)
        self.assertIn('retire', prompt)
        merged = [row for row in self.manifest(chat, 'relationship')['relationship']['entries']
                  if row['text'] == new][0]
        self.assertEqual('character', merged['author'])
        self.assertEqual('user', merged['source'])
        self.assertTrue(merged['requires_approval'])

    def test_chat_evidence_note_is_authored_by_peter_not_lan(self):
        self.seed()
        chat = self.chat()
        chat.send('我喜欢先看短摘要。', message_id='src-1')
        result = self.run_tool(chat, 'profile_edit', {
            'section': 'relationship',
            'ops': [{'op': 'add', 'text': '她喜欢先看短摘要。', 'status': 'confirmed',
                     'sources': ['chat:src-1']}]})
        self.assertEqual('成功', result.state, result.result)
        row = self.entry(chat, 'relationship', '她喜欢先看短摘要')
        self.assertEqual('character', row['author'])
        self.assertEqual('evidence', row['source'])
        self.assertFalse(row['requires_approval'])
        result = self.run_tool(chat, 'profile_edit', {'section': 'relationship', 'ops': [{
            'op': 'replace', 'id': row['id'], 'text': '也许只是那次聊天她想先看摘要。', 'sources': []}]})
        self.assertEqual('成功', result.state, result.result)
        revised = self.entry(chat, 'relationship', '也许')
        self.assertEqual((revised['source'], revised['status'], revised['sources']), ('character', 'uncertain', []))

    def test_lan_written_ongoing_text_requires_approval_with_before_and_after(self):
        old, new = '她写的旧事项。', '她写的新事项。'
        self.seed(ongoing=[{'id': 'o1', 'text': old, 'status': 'active', 'sources': [], 'lan_text': True,
                            'created_at': '2026-12-11T20:00:00', 'updated_at': '2026-12-11T20:00:00'}])
        seen = []
        chat = self.chat(lambda prompt: seen.append(prompt) or decision)
        for decision in ('n', 'y'):
            with self.subTest(decision=decision):
                result = self.run_tool(chat, 'ongoing', {'action': 'update', 'id': 'o1', 'text': new})
                self.assertEqual('成功' if decision == 'y' else '被拒绝', result.state, result.result)
                self.assertIn(old, seen[-1])
                self.assertIn(new, seen[-1])
                self.assertEqual(new if decision == 'y' else old, chat.profile.read()['ongoing']['items'][0]['text'])

    def test_note_lan_vetoed_is_retired_not_left_hidden_and_counted(self):
        text = '她不喜欢被追问行程。'
        self.seed(facts=text, relationship=[
            item('c', text, status='uncertain'), item('keep', '重要的事当面说。')])
        chat = self.chat()
        shown = chat.profile.read()['relationship']
        with patch('veil.brain.learned_context._now', return_value='2026-12-12T08:00:00'):
            chat.profile.save_section('facts', '')
        with self.assertRaisesRegex(UserError, '请先刷新'):
            chat.profile.save_relationship(shown['items'], expected_updated_at=shown['updated_at'])
        rows = self.manifest(chat, 'relationship')['relationship']
        self.assertEqual(['重要的事当面说。'], [row['text'] for row in rows['entries']])
        self.assertEqual(len('重要的事当面说。'.encode()), rows['used_bytes'])


if __name__ == '__main__':
    unittest.main()
