import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from veil.brain.learned_context import LearnedContext
from veil.chat.tool_dispatch import execute_profile_tool
from tests.test_learned_context import add_note, replace_note


class SovereigntyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.profile = LearnedContext(Path(self.tmp.name), 'test', {'file': 'learned.json'})

    def test_relationship_correction_blocks_cross_section_replace_and_compound_append(self):
        wrong = 'Open the balcony door every morning before breakfast.'
        right = 'Do not open the balcony door before breakfast.'
        add_note(self.profile, 'facts', 'Spare note.')
        self.profile.save_relationship([{'id': 'r', 'text': wrong, 'status': 'confirmed'}])
        self.profile.save_relationship([{'id': 'r', 'text': right, 'status': 'confirmed'}])
        for section in ('facts', 'growth', 'relationship', 'ongoing'):
            with self.subTest(section=section):
                if section == 'ongoing':
                    result = self.profile.invoke('ongoing_update', {'action': 'add', 'text': wrong})
                else:
                    result = self.profile.invoke('profile_edit', {'section': section, 'ops': [
                        {'op': 'add', 'text': wrong},
                    ]})
                self.assertEqual(result[1], '被拒绝')
        self.assertEqual(add_note(self.profile, 'growth', 'Another note. ' + wrong)[1], '被拒绝')
        self.assertEqual(add_note(self.profile, 'relationship', wrong[:-1] + '!')[1], '被拒绝')
        self.assertEqual(replace_note(self.profile, 'facts', 'Spare note.', wrong)[1], '被拒绝')

    def test_lan_confirmed_unlocked_is_not_replaced_or_retired(self):
        text = 'The balcony is closed in the evenings.'
        self.profile.save_relationship([{'id': 'r', 'text': text, 'status': 'confirmed'}])
        for replacement in ('', 'The balcony is open at night.'):
            with self.subTest(replacement=replacement):
                self.assertEqual(replace_note(self.profile, 'relationship', text, replacement)[1], '被拒绝')
        self.assertEqual(self.profile.read()['relationship']['items'][0]['text'], text)

    def test_approved_edit_cannot_overwrite_a_newer_user_save(self):
        original = 'Close the balcony in the evenings.'
        updated = 'Close the balcony before dinner.'
        requested = 'Keep the balcony open at night.'
        self.profile.save_relationship([{'id': 'r', 'text': original, 'status': 'confirmed'}])
        manifest = self.profile.profile_manifest({'section': 'relationship'})[0]
        entry = json.loads(manifest)['sections']['relationship']['entries'][0]
        args = {'section': 'relationship', 'ops': [{'op': 'replace', 'id': entry['id'], 'text': requested}]}
        chat = SimpleNamespace(profile=self.profile, approval=object())

        def concurrent_save(_approval, **kwargs):
            self.assertIn(original, kwargs['prompt'])
            self.assertIn(requested, kwargs['prompt'])
            self.profile.save_relationship([{'id': 'r', 'text': updated, 'status': 'confirmed'}])

        with patch('veil.chat.tool_dispatch.approvals.authorize_now', side_effect=concurrent_save) as ask:
            call = SimpleNamespace(function=SimpleNamespace(name='profile_edit', arguments=json.dumps(args)))
            text, state, _ = execute_profile_tool(chat, call, autonomy=False, request_id='r1', tool_call_id='c1')
        ask.assert_called_once()
        self.assertEqual('被拒绝', state)
        self.assertIn('changed after you read it', text)
        self.assertEqual(updated, self.profile.read()['relationship']['items'][0]['text'])

    def test_lan_facts_edit_remains_authoritative(self):
        old = 'Lan accepts phone calls during long work meetings.'
        add_note(self.profile, 'facts', old)
        self.profile.save_section('facts', 'Lan does not take calls at work.')
        growth = self.profile.read()['growth']['text']
        self.assertEqual(self.profile.rewrite_dream_section(
            'growth', growth, growth + '\n\n' + old)[1], '被拒绝')
        self.assertEqual(replace_note(self.profile, 'facts', 'Lan does not take calls at work.', 'Lan does take calls at work.')[1], '被拒绝')

    def test_veto_remains_after_more_than_200_subsequent_deletions(self):
        first = 'Keep outdoor lights on after midnight.'
        self.profile.save_relationship([{'id': 'first', 'text': first, 'status': 'confirmed'}])
        self.profile.save_relationship([])
        for group in range(5):
            self.profile.save_relationship([
                {'id': str(i), 'text': f'entry label {i}', 'status': 'confirmed'}
                for i in range(41 * group, 41 * (group + 1))
            ])
            self.profile.save_relationship([])
        new_instance = LearnedContext(Path(self.tmp.name), 'test', {'file': 'learned.json'})
        result = new_instance.invoke('profile_edit', {'section': 'relationship', 'ops': [
            {'op': 'add', 'text': first},
        ]})
        self.assertEqual(result[1], '被拒绝')

    def test_ongoing_deleted_or_user_completed_cannot_be_revived(self):
        text = 'Return the library book by Saturday.'
        self.profile.invoke('ongoing_update', {'action': 'add', 'text': text})
        item = self.profile.read()['ongoing']['items'][0]
        self.profile.save_ongoing([{**item, 'status': 'completed'}])
        self.assertEqual(self.profile.invoke('ongoing_update', {
            'action': 'reopen', 'id': item['id'],
        })[1], '被拒绝')
        self.profile.save_ongoing([])
        self.assertEqual(self.profile.invoke('ongoing_update', {
            'action': 'add', 'text': text,
        })[1], '被拒绝')
