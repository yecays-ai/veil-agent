"""Peter's maintenance loop, from the information he actually receives.

Every id, exact text, author and byte count used below comes from profile_manifest or from the
receipt; the test never feeds him an id or original text that the product did not show him.
"""
from veil.persona import persona_versions
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.core.agent_types import UserError
from veil.core.veil_agent import Budget, Chat, Store, load_character
from veil.tools.learned_tools import ONGOING_TOOL, PROFILE_EDIT, PROFILE_MANIFEST
from tests.test_learned_context import add_note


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
legacy_file = "about-lan.md"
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
        (self.root / 'data' / 'test' / 'about-lan.md').write_text('', encoding='utf-8')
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
        (self.root / 'data' / 'test' / 'learned-context.json').write_text(
            json.dumps(data, ensure_ascii=False), encoding='utf-8')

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
        offered = {'profile_edit': [PROFILE_EDIT], 'profile_manifest': [PROFILE_MANIFEST],
                   'ongoing_update': [ONGOING_TOOL]}[name]
        return chat._execute_tool_call(self.call(name, args), 'req-1', 'call-1', False, offered)

    def manifest(self, chat, section=None):
        args = {'section': section} if section else {}
        result = self.run_tool(chat, 'profile_manifest', args)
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

    def entry(self, chat, section, contains):
        rows = self.manifest(chat, section)[section]['entries']
        matches = [row for row in rows if contains in row['text']]
        self.assertEqual(1, len(matches), rows)
        return matches[0]

    def test_merge_is_one_save_from_manifest_ids_and_carries_evidence(self):
        self.seed(relationship=[
            item('locked', '每周三晚上一起看一部电影。', source='user', locked=True),
            item('a', '她忙的时候不要连发消息，等她先回。', source='evidence', sources=['chat:aaa111']),
            item('b', '重要的事当面说，别在她忙的时候丢长消息。', source='evidence', sources=['chat:bbb222']),
        ])
        chat = self.chat()
        a = self.entry(chat, 'relationship', '不要连发消息')
        b = self.entry(chat, 'relationship', '重要的事当面说')
        self.assertEqual('character', a['author'])
        self.assertFalse(a['requires_approval'])
        before = self.manifest(chat, 'relationship')['relationship']['used_bytes']
        result = self.run_tool(chat, 'profile_edit', {
            'section': 'relationship',
            'ops': [
                {'op': 'replace', 'id': a['id'], 'text': a['text'] + '；' + b['text'],
                 'inherit_from': [b['id']]},
                {'op': 'retire', 'id': b['id']},
            ]})
        self.assertEqual('成功', result.state, result.result)
        self.assertIn('relationship:', result.result)
        self.assertIn('UTF-8 bytes', result.result)
        after = self.manifest(chat, 'relationship')
        merged = [row for row in after['relationship']['entries'] if '不要连发消息' in row['text']]
        self.assertEqual(1, len(merged), after['relationship']['entries'])
        self.assertEqual({'chat:aaa111', 'chat:bbb222'}, set(merged[0]['sources']))
        self.assertEqual('evidence', merged[0]['source'])
        self.assertEqual('character', merged[0]['author'])
        self.assertEqual('uncertain', merged[0]['status'])
        locked = [row for row in after['relationship']['entries'] if row['id'] == 'locked'][0]
        self.assertTrue(locked['locked'])
        self.assertEqual('每周三晚上一起看一部电影。', locked['text'])

        # The next request's stable relationship block is the follow-up state Peter actually sees.
        chat.send('嗯。')
        block = next(message['content'] for message in self.requests[-1]
                     if isinstance(message.get('content'), str) and 'CURRENT BETWEEN' in message['content'])
        self.assertIn('每周三晚上一起看一部电影。', block)
        self.assertIn(merged_text := (a['text'] + '；' + b['text']), block)
        self.assertEqual(1, block.count(merged_text), block)

    def test_full_relationship_merge_reports_real_freed_bytes(self):
        first = '排队超过二十分钟就换一家，别硬等。'
        second = '一起吃饭时她喜欢安静的店，不要排队太久。'
        filler = 'x' * (1400 - len(first.encode()) - len(second.encode()))
        self.seed(relationship=[
            item('a', first, status='uncertain'),
            item('b', second, status='uncertain'),
            item('c', filler, status='uncertain'),
        ])
        chat = self.chat()
        a = self.entry(chat, 'relationship', '排队超过二十分钟')
        b = self.entry(chat, 'relationship', '安静的店')
        before = self.manifest(chat, 'relationship')['relationship']['used_bytes']
        result = self.run_tool(chat, 'profile_edit', {
            'section': 'relationship',
            'ops': [
                {'op': 'replace', 'id': a['id'], 'text': '排队超过二十分钟就换一家；她喜欢安静的店。',
                 'inherit_from': [b['id']]},
                {'op': 'retire', 'id': b['id']},
            ]})
        self.assertEqual('成功', result.state, result.result)
        after = self.manifest(chat, 'relationship')['relationship']['used_bytes']
        self.assertLess(after, before)
        self.assertIn(f'freed {before - after} UTF-8 bytes', result.result)

    def test_user_text_needs_approval_and_is_rechecked_after_waiting(self):
        self.seed(relationship=[item('u', '她不喜欢被追问行程。', source='user')])
        seen = []

        def approve(prompt):
            seen.append(prompt)
            return 'y'

        chat = self.chat(approve)
        target = self.entry(chat, 'relationship', '追问行程')
        result = self.run_tool(chat, 'profile_edit', {
            'section': 'relationship', 'ops': [{'op': 'replace', 'id': target['id'], 'text': '她不想被追问行程。'}]})
        self.assertEqual('成功', result.state, result.result)
        self.assertTrue(seen and '她不喜欢被追问行程。' in seen[0])
        self.assertEqual('她不想被追问行程。', self.entry(chat, 'relationship', '不想被追问')['text'])

        # The section changes while she is deciding; the old preview must not overwrite it.
        self.seed(relationship=[item('u', '她不喜欢被追问行程。', source='user')])
        chat = self.chat(lambda prompt: (add_note(chat.profile, 'relationship', '她周末一般不出门。', status='uncertain'), 'y')[1])
        target = self.entry(chat, 'relationship', '追问行程')
        result = self.run_tool(chat, 'profile_edit', {
            'section': 'relationship', 'ops': [{'op': 'replace', 'id': target['id'], 'text': '她不想被追问行程。'}]})
        self.assertEqual('被拒绝', result.state, result.result)
        self.assertIn('changed after you read', result.result)
        self.assertEqual('她不喜欢被追问行程。', self.entry(chat, 'relationship', '追问行程')['text'])

    def test_denied_approval_changes_nothing(self):
        self.seed(relationship=[item('u', '她不喜欢被追问行程。', source='user')])
        chat = self.chat(lambda prompt: 'n')
        target = self.entry(chat, 'relationship', '追问行程')
        result = self.run_tool(chat, 'profile_edit', {
            'section': 'relationship', 'ops': [{'op': 'replace', 'id': target['id'], 'text': '她不想被追问行程。'}]})
        self.assertEqual('被拒绝', result.state, result.result)
        self.assertEqual('她不喜欢被追问行程。', self.entry(chat, 'relationship', '追问行程')['text'])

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
        self.seed(ongoing=rows)
        chat = self.chat()
        args, seen = {'action': 'list', 'status': 'completed'}, []
        for _ in range(len(rows)):
            page = self.run_tool(chat, 'ongoing_update', args)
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

    def test_dream_sees_sources_and_skips_a_protected_item(self):
        from veil.brain import dream_profile
        from veil.brain.cognitive_consolidation import CognitiveConsolidator, parse_consolidation_output
        self.seed(relationship=[
            item('u', '她不喜欢被追问行程。', source='user'),
            item('c', '他记得她喜欢安静的店。', status='uncertain'),
        ])
        chat = self.chat()
        stub = SimpleNamespace(profile=chat.profile, _now=lambda: '2026-12-11T20:00:00')
        snap = CognitiveConsolidator._existing_cognition_snapshot(stub)
        batch = {'existing_cognition': snap, 'new_memories': [], 'anchor_memories': [],
                 'autonomy_items': [], 'previous_night': None}
        payload = CognitiveConsolidator._build_payload(stub, batch)
        self.assertEqual(2, len(payload['existing_cognition']['relationship']))
        self.assertEqual(list, type(payload['existing_cognition']['relationship'][0]['sources']))

        updates = parse_consolidation_output(json.dumps({"cognition_updates": [
            {'kind': 'revision', 'section': 'relationship', 'text': '她不想被追问行程。',
             'replace_id': 'u', 'reason': 'same note', 'evidence_refs': ['chat:x'], 'claim_status': 'uncertain'},
            {'kind': 'revision', 'section': 'relationship', 'text': '她喜欢安静的店。',
             'replace_id': 'c', 'reason': 'same note', 'evidence_refs': ['chat:y'], 'claim_status': 'uncertain'},
        ]}))["cognition_updates"]
        first, first_state, first_detail = dream_profile.apply_relationship(chat.profile, updates[0], 'cons:u')
        self.assertEqual('被拒绝', first_state, first)
        self.assertEqual('blocked_sovereignty', first_detail['code'])
        second, second_state, second_detail = dream_profile.apply_relationship(chat.profile, updates[1], 'cons:c')
        self.assertEqual('成功', second_state, second)
        self.assertEqual('accepted', second_detail['code'])
        entries = self.manifest(chat, 'relationship')['relationship']['entries']
        self.assertIn(second_detail['item']['id'], {row['id'] for row in entries})
        self.assertEqual(1, len([row for row in entries if row['id'] == 'u' and row['text'] == '她不喜欢被追问行程。']))
        self.assertTrue(any('安静的店' in row['text'] for row in entries))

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

    def test_approval_shows_what_changes_and_what_is_retired(self):
        self.seed(relationship=[
            item('u1', '她不喜欢被追问行程。', source='user'),
            item('u2', '她忙的时候不要连发消息。', source='user'),
        ])
        seen = []
        chat = self.chat(lambda prompt: (seen.append(prompt), 'y')[1])
        rows = {row['text']: row for row in self.manifest(chat, 'relationship')['relationship']['entries']}
        result = self.run_tool(chat, 'profile_edit', {
            'section': 'relationship',
            'ops': [
                {'op': 'replace', 'id': rows['她不喜欢被追问行程。']['id'], 'text': '她不想被追问行程。'},
                {'op': 'retire', 'id': rows['她忙的时候不要连发消息。']['id']},
            ]})
        self.assertEqual('成功', result.state, result.result)
        prompt = seen[0]
        self.assertIn('她不喜欢被追问行程。', prompt)
        self.assertIn('她不想被追问行程。', prompt)
        self.assertIn('她忙的时候不要连发消息。', prompt)
        self.assertIn('retire', prompt)
        merged = [row for row in self.manifest(chat, 'relationship')['relationship']['entries']
                  if row['text'] == '她不想被追问行程。'][0]
        self.assertEqual('character', merged['author'])
        self.assertEqual('user', merged['source'])
        self.assertTrue(merged['requires_approval'])

    def test_restoring_a_merged_note_does_not_leave_a_duplicate(self):
        self.seed(relationship=[
            item('a', '她忙的时候不要连发消息。'),
            item('b', '重要的事当面说。'),
        ])
        chat = self.chat()
        rows = {row['text']: row for row in self.manifest(chat, 'relationship')['relationship']['entries']}
        result = self.run_tool(chat, 'profile_edit', {
            'section': 'relationship',
            'ops': [
                {'op': 'replace', 'id': rows['她忙的时候不要连发消息。']['id'],
                 'text': '她忙时别连发消息，重要的事当面说。',
                 'inherit_from': [rows['重要的事当面说。']['id']]},
                {'op': 'retire', 'id': rows['重要的事当面说。']['id']},
            ]})
        self.assertEqual('成功', result.state, result.result)
        items = chat.profile.read()['relationship']['items']
        merged = next(row for row in items if '她忙时别连发消息' in row['text'])
        retired = next(row for row in items if row['text'] == '重要的事当面说。')
        self.assertEqual(merged['id'], retired.get('superseded_by'))
        chat.profile.restore_relationship_item('b')
        current = [row for row in chat.profile.read()['relationship']['items'] if row['status'] != 'outdated']
        self.assertEqual(['重要的事当面说。'], [row['text'] for row in current])

    def test_completed_items_are_readable_through_the_ongoing_tool(self):
        self.seed(ongoing=[{'id': 'o1', 'text': '还没做完的事。', 'status': 'active', 'sources': [],
                            'created_at': '2026-12-11T20:00:00', 'updated_at': '2026-12-11T20:00:00'}])
        chat = self.chat()
        done = self.run_tool(chat, 'ongoing_update', {'action': 'complete', 'id': 'o1'})
        self.assertEqual('成功', done.state, done.result)
        listed = self.run_tool(chat, 'ongoing_update', {'action': 'list', 'status': 'all'})
        self.assertEqual('成功', listed.state, listed.result)
        self.assertIn('- o1', listed.result)
        self.assertIn('还没做完的事。', listed.result)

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

    def test_approval_shows_full_long_before_and_after(self):
        old = '她说过：' + ('这是一段很长的旧关系约定，需要完整看到，' * 8) + '结尾旧。'
        new = '她说过：' + ('这是一段很长的新的关系约定，需要完整看到，' * 8) + '结尾新。'
        self.seed(relationship=[item('long', old, source='user')])
        seen = []
        chat = self.chat(lambda prompt: (seen.append(prompt), 'y')[1])
        row = self.entry(chat, 'relationship', '这是一段很长的旧关系')
        result = self.run_tool(chat, 'profile_edit', {
            'section': 'relationship', 'ops': [{'op': 'replace', 'id': row['id'], 'text': new}]})
        self.assertEqual('成功', result.state, result.result)
        self.assertIn(old, seen[0])
        self.assertIn(new, seen[0])

    def test_lan_written_ongoing_text_uses_approval(self):
        rows = [{'id': 'o1', 'text': '她写的旧事项。', 'status': 'active', 'sources': [],
                 'lan_text': True, 'created_at': '2026-12-11T20:00:00',
                 'updated_at': '2026-12-11T20:00:00'}]
        self.seed(ongoing=rows)
        seen = []
        chat = self.chat(lambda prompt: (seen.append(prompt), 'y')[1])
        result = self.run_tool(chat, 'ongoing_update', {'action': 'update', 'id': 'o1',
                                                        'text': '她写的新事项。'})
        self.assertEqual('成功', result.state, result.result)
        self.assertIn('她写的旧事项。', seen[0])
        self.assertIn('她写的新事项。', seen[0])
        active = chat.profile.read()['ongoing']['items']
        self.assertEqual('她写的新事项。', active[0]['text'])

    def test_denied_ongoing_approval_changes_nothing(self):
        rows = [{'id': 'o1', 'text': '她写的旧事项。', 'status': 'active', 'sources': [],
                 'lan_text': True, 'created_at': '2026-12-11T20:00:00',
                 'updated_at': '2026-12-11T20:00:00'}]
        self.seed(ongoing=rows)
        chat = self.chat(lambda prompt: 'n')
        result = self.run_tool(chat, 'ongoing_update', {'action': 'update', 'id': 'o1',
                                                        'text': '她写的新事项。'})
        self.assertEqual('被拒绝', result.state, result.result)
        self.assertEqual('她写的旧事项。', chat.profile.read()['ongoing']['items'][0]['text'])

    def test_manifest_says_once_when_nothing_can_be_changed(self):
        self.seed(relationship=[item('locked', '每周三晚上一起看一部电影。', source='user', locked=True)])
        chat = self.chat()
        section = self.manifest(chat, 'relationship')['relationship']
        self.assertIn('nothing to merge', section['note'])
        self.seed(relationship=[item('a', '她忙的时候不要连发消息。')])
        self.assertNotIn('note', self.manifest(self.chat(), 'relationship')['relationship'])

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

    def test_section_is_required_and_old_default_is_gone(self):
        self.seed(facts='兰喜欢在早上喝热茶。')
        chat = self.chat()
        result = self.run_tool(chat, 'profile_edit', {
            'ops': [{'op': 'add', 'text': '这条不该落进事实栏。'}]})
        self.assertEqual('被拒绝', result.state, result.result)
        self.assertIn('section', result.result)
        self.assertEqual('兰喜欢在早上喝热茶。', self.manifest(chat, 'facts')['facts']['entries'][0]['text'])


if __name__ == '__main__':
    unittest.main()
