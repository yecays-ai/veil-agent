
import json
import tempfile
import unittest
from pathlib import Path

from veil.core.agent_types import UserError
from veil.brain.learned_context import LearnedContext


def add_note(profile, section, text, **evidence):
    return profile.invoke('jot_about_lan', {'section': section, 'ops': [
        {'op': 'add', 'text': text, **evidence},
    ]})


def note_id(profile, section, text):
    raw, state, _ = profile.invoke('profile_sheet', {'section': section})
    assert state == '成功', raw
    entries = json.loads(raw)['sections'][section]['entries']
    return next(row['id'] for row in entries if row['text'] == text)


def replace_note(profile, section, old, new, **evidence):
    ref = note_id(profile, section, old)
    op = {'op': 'replace', 'id': ref, 'text': new, **evidence} if new else {'op': 'retire', 'id': ref}
    return profile.invoke('jot_about_lan', {'section': section, 'ops': [op]})


class LearnedContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ctx = LearnedContext(self.root, 'test', {'file': 'learned-context.json'})
        self.ctx.save_section('facts', 'Lan likes blue.\n\nShe ships orders herself.')

    def test_unconfirmed_relationship_keeps_its_qualifier_in_both_write_orders(self):
        from veil.brain.relationship_base import build
        for first in ('facts', 'relationship'):
            text = f'We agreed to call every night ({first}).'
            for section in (first, 'facts' if first == 'relationship' else 'relationship'):
                options = {'status': 'uncertain'} if section == 'relationship' else {}
                result, state, _ = add_note(self.ctx, section, text, **options)
                self.assertEqual(state, '成功', result)
            projection = self.ctx.build_prompt()
            self.assertNotIn(text, projection['stable'])
            self.assertIn('(not confirmed yet) ' + text, build(projection)['text'])

    def test_uncertain_list_entry_does_not_hide_unrelated_facts_or_override_manual_text(self):
        text = 'We agreed to call every night.'
        add_note(self.ctx, 'relationship', text, status='uncertain')
        add_note(self.ctx, 'facts', '- ' + text + '\n- We use video.')
        stable = self.ctx.build_prompt()['stable']
        self.assertNotIn(text, stable)
        self.assertIn('We use video.', stable)
        self.ctx.save_section('facts', text)
        self.assertIn(text, self.ctx.build_prompt()['stable'])

    def test_many_short_note_lines_do_not_hide_a_distinct_uncertain_claim(self):
        from veil.brain.relationship_base import build
        facts = '\n'.join(['a'] * 600)
        tentative = 'a ' * 300 + 'b'
        add_note(self.ctx, 'facts', facts)
        add_note(self.ctx, 'relationship', tentative, status='uncertain')
        projection = self.ctx.build_prompt()
        self.assertIn(facts, projection['stable'])
        self.assertIn('(not confirmed yet) ' + tentative, build(projection)['text'])

    def test_contiguous_note_matching_keeps_internal_punctuation(self):
        from veil.brain.relationship_base import build
        tentative = 'FIRST. second'
        add_note(self.ctx, 'facts', 'unrelated\n- First.\n2. Second!\nafter')
        add_note(self.ctx, 'relationship', tentative, status='uncertain')
        projection = self.ctx.build_prompt()
        self.assertIn('unrelated\nafter', projection['stable'])
        self.assertNotIn('First.', projection['stable'])
        self.assertIn('(not confirmed yet) ' + tentative, build(projection)['text'])

    def test_profile_edit_protects_the_users_copy_of_a_duplicate_paragraph(self):
        stored = self.ctx.read()
        old = 'Same sentence.\n\nSame sentence.\n\nPeters note.'
        stored['facts']['text'] = old
        stored['facts']['lan_text'] = ['Same sentence.', 'Stale metadata.']
        with self.ctx._storage(writing=True) as db:
            db.execute('UPDATE revisions SET body=? WHERE body IS NOT NULL', (json.dumps(stored),))

        replace_note(self.ctx, 'facts', 'Same sentence.', 'Unauthorized new wording.')
        self.assertEqual(self.ctx.read()['facts']['text'], old)
        result, status, _ = replace_note(self.ctx, 'facts', 'Peters note.', 'Updated Peter note.')
        self.assertEqual(status, '成功', result)
        self.assertIn('Updated Peter note.', self.ctx.read()['facts']['text'])
        self.assertEqual(self.ctx.read()['facts']['text'].count('Same sentence.'), 2)

    def test_append_and_replace_report_a_three_value_success(self):
        result, state, name = add_note(self.ctx, 'growth', 'She hates being managed.')
        self.assertEqual((state, name), ('成功', 'jot_about_lan'))
        self.assertIn('Saved', result)

        result, state, name = replace_note(self.ctx, 'growth', 'She hates being managed.', 'She hates being managed, not being cared for.')
        self.assertEqual((state, name), ('成功', 'jot_about_lan'))
        self.assertIn('Saved', result)
        self.assertIn('not being cared for', self.ctx.read()['growth']['text'])

    def test_stable_and_dynamic_blocks(self):
        (self.root / 'test' / 'chat.jsonl').write_text('{"message_id":"m1","role":"user","content":"desk"}\n')
        add_note(self.ctx, 'growth', 'When she is angry, do not explain like a report.')
        self.ctx.invoke('ongoing', {'action': 'add', 'text': 'We argued about the desk; she has not replied.',
                                           'sources': ['chat:m1']})
        prompt = self.ctx.build_prompt()
        stable = prompt['stable']
        self.assertIn('PERSONAL GROWTH', stable)
        self.assertIn('do not explain', stable)
        self.assertIn('IMPORTANT FACTS', stable)
        self.assertIn('Lan likes blue.', stable)
        dynamic = prompt['ongoing']
        self.assertIn('We argued about the desk', dynamic)
        self.assertNotIn('We argued about the desk', stable)
        self.assertEqual(self.ctx.status()['ongoing']['items'][0]['sources'], ['chat:m1'])

    def test_finished_items_are_not_injected_but_their_count_is(self):
        # archived is gone; finished items leave the context but he is told how many exist.
        self.ctx.invoke('ongoing', {'action': 'add', 'text': 'unfinished'})
        item_id = self.ctx.build_prompt()['ongoing'].split('[active ')[1].split(']')[0]
        self.ctx.invoke('ongoing', {'action': 'complete', 'id': item_id})
        dynamic = self.ctx.build_prompt()['ongoing']
        self.assertNotIn('unfinished', dynamic)
        self.assertIn('1 finished item(s)', dynamic)
        self.assertIn('ongoing', dynamic)
        self.ctx.invoke('ongoing', {'action': 'reopen', 'id': item_id})
        reopened = self.ctx.build_prompt()['ongoing']
        self.assertIn('unfinished', reopened)
        self.assertNotIn('finished item(s)', reopened)

    def test_archive_action_is_gone(self):
        self.ctx.invoke('ongoing', {'action': 'add', 'text': 'still open'})
        item_id = self.ctx.read()['ongoing']['items'][0]['id']
        text, state, _ = self.ctx.invoke('ongoing', {'action': 'archive', 'id': item_id})
        self.assertEqual(state, '被拒绝')
        self.assertIn('complete', text)
        self.assertEqual(self.ctx.read()['ongoing']['items'][0]['status'], 'active')

    def test_list_returns_finished_items_with_their_completion_time(self):
        self.ctx.invoke('ongoing', {'action': 'add', 'text': 'argument about the desk'})
        item_id = self.ctx.read()['ongoing']['items'][0]['id']
        self.ctx.invoke('ongoing', {'action': 'complete', 'id': item_id})
        text, state, _ = self.ctx.invoke('ongoing', {'action': 'list'})
        self.assertEqual(state, '成功')
        self.assertIn(item_id, text)
        self.assertIn('argument about the desk', text)
        self.assertIn('completed ', text)
        active, _, _ = self.ctx.invoke('ongoing', {'action': 'list', 'status': 'active'})
        self.assertIn('No active', active)

    def test_finished_items_do_not_use_the_shared_budget(self):
        # what the model never sees must not block new ongoing items.
        small = LearnedContext(self.root, 'test', {
            'file': 'learned-context.json', 'max_bytes': 100})
        small.invoke('ongoing', {'action': 'add', 'text': 'a' * 40})
        item_id = small.read()['ongoing']['items'][0]['id']
        small.invoke('ongoing', {'action': 'complete', 'id': item_id})
        result, state, _ = small.invoke('ongoing', {'action': 'add', 'text': 'b' * 40})
        self.assertEqual(state, '成功', result)

    def test_section_budget_rejects_without_changing_and_isolates_sections(self):
        small = LearnedContext(self.root, 'test', {
            'file': 'learned-context.json',
            'section_budgets': {'facts': 1800, 'growth': 40, 'relationship': 1500, 'ongoing': 900},
        })
        result, state, _ = add_note(small, 'growth', 'x' * 60)
        self.assertEqual(state, '被拒绝')
        self.assertIn('growth is full', result)
        self.assertIn('of 40 UTF-8 bytes', result)
        self.assertIn('jot_about_lan', result)
        self.assertEqual(small.read()['growth']['text'], '')
        # Another section with available budget still succeeds.
        _, rel_state, _ = add_note(small, 'relationship', 'Agree to keep things concise.', status='uncertain')
        self.assertEqual(rel_state, '成功')

    def test_replace_only_within_section(self):
        add_note(self.ctx, 'growth', 'growth only')
        ref = note_id(self.ctx, 'facts', 'Lan likes blue.')
        result, state, _ = self.ctx.invoke('jot_about_lan', {'section': 'growth', 'ops': [
            {'op': 'replace', 'id': ref, 'text': 'x'},
        ]})
        self.assertEqual(state, '被拒绝')
        self.assertIn('No current growth paragraph', result)

    def test_user_save_wins_and_detects_stale(self):
        before = self.ctx.status()['sections']['facts']['updated_at']
        self.ctx.save_section('facts', 'Lan likes green.')
        with self.assertRaises(UserError):
            self.ctx.save_section('facts', 'late edit', expected_updated_at=before)
        self.assertEqual(self.ctx.read()['facts']['text'], 'Lan likes green.')
        self.ctx.save_section('facts', 'forced edit', expected_updated_at=before, force=True)
        self.assertEqual(self.ctx.read()['facts']['text'], 'forced edit')

    def test_corrupt_profile_does_not_inject_stale_owner_notes(self):
        (self.ctx.root / 'about-lan.md').write_text('Stale facts', encoding='utf-8')
        with self.ctx._storage(writing=True) as db:
            db.execute("UPDATE revisions SET body='broken'")
        self.assertIsNone(self.ctx.build_prompt()['stable'])
        self.assertFalse(self.ctx.status()['available'])
        self.assertTrue(self.ctx.error_path.exists())
        with self.assertRaises(UserError):
            self.ctx.read()

    def test_empty_ongoing_text_is_rejected(self):
        _, state, _ = self.ctx.invoke('ongoing', {'action': 'add', 'text': '  '})
        self.assertEqual(state, '被拒绝')

    def test_absent_database_does_not_overwrite_an_existing_profile(self):
        profile = LearnedContext(self.root, 'other', {'file': 'learned-context.json'})
        profile.root.mkdir()
        original = profile.root / 'learned-context.json'
        original.write_bytes(b'original')
        with self.assertRaises(UserError):
            profile.save_section('facts', 'replacement')
        self.assertEqual(original.read_bytes(), b'original')
        self.assertFalse(profile.path.exists())

    def test_uninitialized_sqlite_does_not_shadow_existing_profile(self):
        import sqlite3
        from contextlib import closing

        for role, existing_table in [('empty-db', False), ('version-zero', True)]:
            with self.subTest(role=role):
                profile = LearnedContext(self.root, role, {'file': 'learned-context.json'})
                profile.root.mkdir()
                original = profile.root / 'about-lan.md'
                original.write_bytes(b'original')
                profile.path.touch()
                if existing_table:
                    with closing(sqlite3.connect(profile.path)) as conn:
                        conn.execute('CREATE TABLE other (id INTEGER)')
                        conn.commit()
                with self.assertRaises(UserError):
                    profile.read()
                self.assertEqual(original.read_bytes(), b'original')
                with closing(sqlite3.connect(profile.path)) as conn:
                    self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 0)
                    self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='revisions'").fetchone())
