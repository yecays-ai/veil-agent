
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests.chat_fixture import _text_message, _tool_message, write_chat_character
from tests.test_learned_context import add_note, replace_note
from veil.chat import message_actions
from veil.core.veil_agent import Budget, Chat, Store

CONFIG = '''
[profile]
file = "learned-context.json"
learned = true
max_bytes = 4000
[user_persona]
file = "lan.md"
max_bytes = 4000
'''


class LearnedContextChatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = write_chat_character(self.root, persona='Fictional persona', config=CONFIG)
        (self.root / 'persona' / 'lan.md').write_text('Lan is a designer.', encoding='utf-8')
        self.store = Store(self.root / 'data')
        (self.root / 'data' / 'test').mkdir(parents=True, exist_ok=True)
        from veil.brain.learned_context import LearnedContext
        LearnedContext(self.store.root, 'test', self.cfg.profile).save_section('facts', 'Lan likes blue.')
        self.prompts = []

    def chat(self):
        def fake_model(messages, **kwargs):
            self.prompts.append((list(messages), kwargs.get('tools')))
            return ('ok', 10, 1, 0)
        return Chat(self.cfg, self.store, Budget(self.store), Mock(side_effect=fake_model), output=lambda _: None)

    def test_owner_change_between_manifest_and_completion_refuses_stale_work(self):
        self.cfg.tools = {**(self.cfg.tools or {}), 'enabled': True, 'max_steps': 4,
                          'tool_groups': ['memory_admin']}
        self.cfg.provider['max_input_tokens'] = 32768
        receipts = []

        def model(messages, **kwargs):
            results = [r['content'] for r in messages if r['role'] == 'tool']
            if not results:
                tool = ('read', 'profile_sheet', {'section': 'ongoing'})
            elif len(results) == 1:
                shown, = json.loads(results[-1])['sections']['ongoing']['entries']
                self.assertEqual(shown['text'], 'Collect the old envelope.')
                # Owner edits that same item while the model is acting on what it just read.
                row, = chat.profile.status()['ongoing']['items']
                chat.profile.save_ongoing([{**row, 'text': 'Buy new envelopes.'}])
                tool = ('finish', 'ongoing', {'action': 'complete', 'id': shown['id']})
            else:
                receipts.append(results[-1])
                return _text_message('noted'), 10, 1, 0
            return _tool_message(tool), 10, 1, 0

        chat = Chat(self.cfg, self.store, Budget(self.store), Mock(side_effect=model), output=lambda _: None)
        chat.profile.invoke('ongoing', {'action': 'add', 'text': 'Collect the old envelope.'})
        chat.send('The envelope has been collected.')
        self.assertIn('changed after you read', receipts[-1])
        row, = chat.profile.status()['ongoing']['items']
        self.assertEqual((row['text'], row['status']), ('Buy new envelopes.', 'active'))

    def test_about_user_learns_and_replaces_a_routine_via_the_chat_tools(self):
        self.cfg.tools = {**(self.cfg.tools or {}), 'enabled': True, 'max_steps': 4,
                          'tool_groups': ['memory_admin']}
        self.cfg.provider['max_input_tokens'] = 32768
        self.requests = []
        dialogue = [
            ('I usually sleep in the morning.', 'Lan usually sleeps in the morning.'),
            ('My routine changed. I usually sleep at midnight now.', 'Lan usually sleeps at midnight now.'),
        ]

        def response(content='', name=None, args=None):
            message = _tool_message((name + '-about-user', name, args)) if name else _text_message(content)
            return message, 10, 1, 0

        def model(messages, **kwargs):
            self.requests.append(messages)
            query = next(row['content'] for row in reversed(messages) if row['role'] == 'user')
            match = next(((said, fact) for said, fact in dialogue if said in query), None)
            if not match:
                return response('hey')
            _, fact = match
            instruction = next(row['content'] for row in messages if 'Current user message references' in (row.get('content') or ''))
            source = re.findall(r'chat:[a-zA-Z0-9_-]+', instruction)[-1]
            self.assertIn('jot_about_lan', {t['function']['name'] for t in kwargs['tools']})
            results = [row['content'] for row in messages if row['role'] == 'tool']
            if not results:
                return response(name='profile_sheet', args={'section': 'facts'})
            if len(results) == 1:
                entries = json.loads(results[-1])['sections']['facts']['entries']
                old = next((row for row in entries if row['text'] == dialogue[0][1]), None)
                op = {'op': 'replace', 'id': old['id']} if old else {'op': 'add'}
                return response(name='jot_about_lan', args={'section': 'facts', 'ops': [
                    {**op, 'text': fact, 'sources': [source]}]})
            self.assertIn('Saved', results[-1])
            return response('got it')

        chat = Chat(self.cfg, self.store, Budget(self.store), Mock(side_effect=model), output=lambda _: None)
        with patch.object(chat.profile, '_plan_edit', wraps=chat.profile._plan_edit) as plan:
            for i, (said, _) in enumerate(dialogue):
                self.requests.clear()
                self.assertEqual('got it', chat.send(said, message_id=f'routine-{i}'))
                self.assertEqual(i + 1, plan.call_count)
        versions = list(reversed(chat.profile.read_version_history()))
        self.assertEqual([['chat:routine-0'], ['chat:routine-1']],
                         [row['sources'] for row in versions if row['tool'] == 'profile_edit'])
        reopened = Chat(self.cfg, self.store, Budget(self.store), Mock(side_effect=model), output=lambda _: None)
        for autonomy in (False, True):
            self.requests.clear()
            reopened.send('Hey.', message_id='new-context', autonomy=autonomy)
            system = '\n'.join(row['content'] for row in self.requests[0] if row['role'] == 'system')
            self.assertIn(dialogue[1][1], system)
            self.assertNotIn(dialogue[0][1], system)
            self.assertNotIn('chat:routine-', system)
            self.assertIn('Do not infer their current state', system)

    def test_dig_back_source_versions_match_only_complete_visible_user_text(self):
        from veil.chat.chat_search import query_chat_history
        from veil.core.facts import wrap_untrusted_tool_data

        bodies = [
            ('short', 'user', 'Anchor: We walk on Sundays.'),
            ('long', 'user', 'Anchor: ' + 'other words ' * 80),
            ('guess', 'assistant', 'Anchor: I assumed Sunday was right.'),
            ('private', 'user', '[悄悄话]{"secret":"Private plan","hint":"Anchor"}'),
        ]
        for mid, role, content in bodies:
            self.store.append('test/chat.jsonl', {'role': role, 'message_id': mid, 'content': content,
                                                 'time': '2026-12-28T10:00:00+08:00'})
        chat = self.chat()

        def read(args):
            result, state = query_chat_history(chat, args, wrap_untrusted_tool_data)
            self.assertEqual(state, '成功')
            return result, getattr(result, 'chat_source_versions', None) or {}

        text, shown = read({'keywords': ['Anchor']})
        self.assertNotIn('Private plan', text)
        self.assertEqual(set(shown), {'short'})
        text, exact = read({'message_id': 'short'})
        self.assertEqual(exact, shown)
        text, full = read({'message_id': 'long'})
        self.assertEqual(set(full), {'long'})
        text, private = read({'message_id': 'private'})
        self.assertIn('Private plan', text)
        self.assertFalse(private)
        chat.cfg.tools = {**(chat.cfg.tools or {}), 'max_result_bytes': 720}
        first, partial = read({'message_id': 'long'})
        self.assertFalse(partial)
        page = json.loads(first)
        end, complete = read(dict(message_id='long', offset=page['next_offset'], version=page['version']))
        self.assertIn(bodies[1][2], page['text'] + json.loads(end)['text'])
        self.assertEqual(full, complete)
        self.store.append('test/chat.jsonl', dict(role='user', message_id='file', content=bodies[1][2],
                                                  media={'kind': 'file', 'mime': 'text/plain'},
                                                  time='2026-12-28T10:30:00+08:00'))
        file_page, partial = read({'message_id': 'file'})
        self.assertFalse(partial)
        self.assertFalse(getattr(file_page, 'document_message', None))
        page = json.loads(file_page)
        self.assertIn('unavailable', page['attachment_status'])
        self.assertIsNotNone(page['next_offset'])
        parts = [page['text']]
        while page['next_offset'] is not None:
            end, complete = read(dict(message_id='file', offset=page['next_offset'], version=page['version']))
            page = json.loads(end)
            parts.append(page['text'])
        self.assertIn(bodies[1][2], ''.join(parts))
        self.assertEqual(set(complete), {'file'})
        chat.cfg.tools['max_result_bytes'] = 80
        text, clipped = read({'message_id': 'long'})
        self.assertIn('(cut;', text)
        self.assertFalse(clipped)
        text, clipped = read({'keywords': ['Anchor']})
        self.assertFalse(clipped)
        chat.cfg.tools['max_result_bytes'] = 8192
        message_actions.edit_message(chat, 'short', 'Anchor: We walk on Saturdays.')
        text, fresh = read({'message_id': 'short'})
        self.assertIn('Saturdays', text)
        self.assertNotEqual(fresh['short'], exact['short'])

    def _assert_edited_source_from_chat_search_is_refused(self, *, exact, autonomy):
        self.cfg.tools = {**(self.cfg.tools or {}), 'enabled': True, 'max_steps': 6,
                          'tool_groups': ['memory_admin']}
        self.cfg.provider['max_input_tokens'] = 32768
        original = 'Walk on Sundays.' + (' We talked about the park.' * 12 if exact else '')
        self.store.append('test/chat.jsonl', {'role': 'user', 'message_id': 'walk',
                                              'content': original, 'time': '2026-12-28T10:00:00+08:00'})
        receipts = []

        def model(messages, **kwargs):
            results = {r['tool_call_id']: r['content'] for r in messages if r['role'] == 'tool'}
            if 'search' not in results:
                call = ('search', 'dig_back', {'keywords': ['Sundays']})
            elif exact and 'read' not in results:
                self.assertIn('Walk on Sundays.', results['search'])
                ref = re.search(r'\[(chat:[\w-]+)\]', results['search'])[1]
                call = ('read', 'dig_back', {'message_id': ref})
            elif 'note' not in results:
                visible = results['read'] if exact else results['search']
                self.assertIn(original, visible)
                ref = re.search(r'\[(chat:[\w-]+)\]', visible)[1]
                message_actions.edit_message(chat, ref.removeprefix('chat:'), 'I meant Saturdays.')
                call = ('note', 'jot_about_lan', {'section': 'relationship', 'ops': [{
                    'op': 'add', 'text': 'Sunday walks together.', 'sources': [ref], 'status': 'confirmed'}]})
            else:
                receipts.append(results['note'])
                return _text_message('Done.'), 10, 1, 0
            self.assertIn(call[1], {t['function']['name'] for t in kwargs['tools']})
            return _tool_message(call), 10, 1, 0

        chat = Chat(self.cfg, self.store, Budget(self.store), Mock(side_effect=model), output=lambda _: None)
        chat.send('What was our plan?', autonomy=autonomy)
        self.assertIn('changed since reading', receipts[-1])
        self.assertEqual([], chat.profile.read()['relationship']['items'])

    def test_ordinary_chat_cannot_confirm_a_relationship_from_edited_search_result(self):
        self._assert_edited_source_from_chat_search_is_refused(exact=False, autonomy=False)

    def test_autonomy_cannot_confirm_a_relationship_from_an_edited_opened_message(self):
        self._assert_edited_source_from_chat_search_is_refused(exact=True, autonomy=True)

    def test_dream_rechecks_an_edited_chat_before_accepting_the_corrected_source(self):
        from tests import test_phase4_m3_dream as dream

        for filler in ('', 'Further details. ' * 600):
            with self.subTest(paged=bool(filler)):
                receipts = {}
                ref = ''

                def model(messages, **kwargs):
                    nonlocal ref
                    last = messages[-1]
                    cid, body = last.get('tool_call_id'), last['content']
                    if cid:
                        receipts[cid] = body

                    def note(cid, day):
                        return (cid, 'jot_about_lan', {'section': 'relationship', 'ops': [{
                            'op': 'add', 'text': f'{day} walks together.', 'sources': [ref], 'status': 'confirmed'}]})

                    if not cid:
                        call = ('browse', 'dig_back', {'pending_only': True})
                    elif cid == 'browse':
                        self.assertIn('Walk on Sundays.', body)
                        ref = re.search(r'\[(chat:[\w-]+)\]', body)[1]
                        message_actions.edit_message(chat, ref.removeprefix('chat:'), filler + 'Actually, Saturdays.')
                        call = note('stale', 'Sunday')
                    elif cid == 'stale':
                        call = ('reread', 'dig_back', {'message_id': ref})
                    elif cid == 'reread' and filler:
                        call = note('partial', 'Saturday')
                    elif cid == 'partial':
                        page = json.loads(receipts['reread'])
                        self.assertNotIn('Saturdays', page['text'])
                        call = ('tail', 'dig_back', {'message_id': ref, 'version': page['version'], 'offset': page['next_offset']})
                    elif cid in ('reread', 'tail'):
                        self.assertIn('Actually, Saturdays.', body)
                        call = note('corrected', 'Saturday')
                    else:
                        return dream._text_msg('Done.'), 100, 10, 0, 'stop'
                    return dream._tool_msg([call]), 100, 10, 0, 'tool_calls'

                _, store, _, _, _, chat = dream.ToolFirstDreamTests._build_env(self, model)
                store.append(chat.path, {'role': 'user', 'message_id': 'walk', 'content': 'Walk on Sundays.',
                                         'time': '2026-12-28T10:20:00+08:00'})
                result = chat.consolidation.run_once(trigger='manual')
                self.assertTrue(result['ok'], result)
                self.assertIn('changed since reading', receipts['stale'])
                if filler:
                    self.assertIn('changed since reading', receipts['partial'])
                self.assertIn('Saved', receipts['corrected'])
                self.assertEqual(chat.consolidation.status()['effective']['pending_chat'], 1)
                self.assertEqual([(r['text'], r['status']) for r in chat.profile.read()['relationship']['items']],
                                 [('Saturday walks together.', 'confirmed')])

    def test_edited_and_recalled_messages_stop_confirming_previous_relationship_notes(self):
        chat = self.chat()
        for mid, text in [('first', '周末发短消息'), ('second', '周末说简短点')]:
            self.store.append(chat.path, {'role': 'user', 'message_id': mid, 'request_id': mid,
                                         'time': chat.budget.clock(), 'content': text})
        chat.history, chat.rounds = chat.recent()
        agreement = '周末不要发长消息'
        add_note(chat.profile, 'relationship', agreement, status='confirmed', sources=['chat:first', 'chat:second'])
        message_actions.edit_message(chat, 'first', '周末买苹果')
        item, = chat.profile.read()['relationship']['items']
        self.assertEqual((item['status'], item['missing_refs']), ('confirmed', ['chat:first']))

        # A temporarily unreadable evidence index cannot undo an already-observed edit.
        with patch.object(chat.profile, '_chat_user_index', return_value=None) as scan:
            chat.profile.reverify_relationship_evidence()
        scan.assert_called_once()
        self.assertEqual(chat.profile.read()['relationship']['items'][0]['missing_refs'], ['chat:first'])

        # Rewording the note must not give its old citation a fresh start.
        revised = '周末消息简短些'
        result, state, _ = replace_note(chat.profile, 'relationship', agreement, revised, status='confirmed')
        self.assertEqual(state, '成功', result)
        message_actions.recall_message(chat, 'second')
        self.assertEqual(chat.profile.read()['relationship']['items'][-1]['status'], 'uncertain')
        add_note(chat.profile, 'relationship', '周末买苹果', status='confirmed', sources=['chat:first'])
        reopened = self.chat()
        _, old, new = reopened.profile.reverify_relationship_evidence()['items']
        self.assertEqual((old['evidence_state'], new['evidence_state']), ('invalid', 'valid'))
        reopened.send('还记得吗？')
        system = '\n'.join(row['content'] for row in self.prompts[-1][0] if row['role'] == 'system')
        self.assertIn('(not confirmed yet) ' + revised, system)
        self.assertIn('周末买苹果', system)
        self.assertNotIn('(not confirmed yet) 周末买苹果', system)

    def test_multiline_uncertain_duplicate_is_only_sent_as_uncertain(self):
        chat = self.chat()
        agreement = 'We agreed to call every night.\nWe will also use video.'
        self.assertEqual(add_note(chat.profile, 'relationship', agreement, status='uncertain')[1], '成功')
        self.assertEqual(add_note(chat.profile, 'facts', agreement)[1], '成功')
        chat.send('What did we agree on?')
        system = ' '.join(' '.join(row['content'].split()) for row in self.prompts[-1][0] if row['role'] == 'system')
        normalized = ' '.join(agreement.split())
        self.assertIn('(not confirmed yet) ' + normalized, system)
        self.assertEqual(system.count(normalized), 1)

    def test_multiline_uncertain_block_is_not_promoted_inside_larger_notes(self):
        chat = self.chat()
        agreement = 'We agreed to call nightly.\nWe will also use video.'
        self.assertEqual(add_note(chat.profile, 'relationship', agreement, status='uncertain')[1], '成功')
        for section, note in (
            ('facts', agreement + '\nLan enjoys coffee.'),
            ('growth', 'Lan prefers tea.\n' + agreement + '\nLan likes painting.'),
            ('facts', 'Lan has a cat.\n' + agreement),
            ('growth', '- We agreed to call nightly.\n- We will also use video.\nLan reads books.'),
        ):
            self.assertEqual(add_note(chat.profile, section, note)[1], '成功')
        chat.send('What did we agree on?')
        normalized = ' '.join(agreement.split())
        system = ' '.join(' '.join(row['content'].split()) for row in self.prompts[-1][0] if row['role'] == 'system')
        self.assertIn('(not confirmed yet) ' + normalized, system)
        self.assertEqual(system.count('We agreed to call nightly.'), 1)
        self.assertEqual(system.count('We will also use video.'), 1)
        for unrelated in ('Lan enjoys coffee.', 'Lan prefers tea.', 'Lan likes painting.',
                          'Lan has a cat.', 'Lan reads books.'):
            self.assertIn(unrelated, system)

    def test_multiline_manual_fact_takes_precedence_over_uncertain_duplicate(self):
        chat = self.chat()
        agreement = 'We agreed to call every night.\nWe will also use video.'
        self.assertEqual(add_note(chat.profile, 'relationship', agreement, status='uncertain')[1], '成功')
        owner_note = 'Lan enjoys coffee.\n' + agreement + '\nLan prefers tea.'
        chat.profile.save_section('facts', owner_note)
        self.assertIn(owner_note, chat.profile.read()['facts']['lan_text'])
        chat.send('Check our agreement.')
        normalized = ' '.join(agreement.split())
        system = ' '.join(' '.join(row['content'].split()) for row in self.prompts[-1][0] if row['role'] == 'system')
        self.assertIn(normalized, system)
        self.assertNotIn('(not confirmed yet) ' + normalized, system)
        self.assertEqual(system.count(normalized), 1)

    def test_reloaded_relationship_context_keeps_settings_and_downgrades_deleted_source(self):
        chat = self.chat()
        agreement = '以后别猜我的心情，直接问。'
        chat.send(agreement, message_id='source1')
        add_note(chat.profile, 'relationship', agreement, status='confirmed', sources=['chat:source1'])
        add_note(chat.profile, 'growth', 'Anger needs repair, not a report.')
        chat.profile.invoke('ongoing', {'action': 'add', 'text': 'Lan is angry and has not replied.'})
        self.assertEqual(chat.profile.read()['relationship']['items'][0]['status'], 'confirmed')
        (self.root / 'persona/test.md').write_text('A new persona', encoding='utf-8')
        chat.reload_persona()
        chat.send('早。')
        system = [row['content'] for row in self.prompts[-1][0] if row['role'] == 'system']
        self.assertEqual(system[0], 'A new persona')
        text = '\n'.join(system)
        for setting in (agreement, 'Lan is a designer.', 'Lan likes blue.', 'Anger needs repair', 'Lan is angry'):
            self.assertIn(setting, text)

        message_actions.delete_messages(chat, ['source1'])
        reopened = self.chat()
        self.assertEqual(reopened.profile.read()['relationship']['items'][0]['status'], 'uncertain')
        reopened.send('还记得吗？')
        text = '\n'.join(row['content'] for row in self.prompts[-1][0] if row['role'] == 'system')
        self.assertIn('(not confirmed yet) ' + agreement, text)
