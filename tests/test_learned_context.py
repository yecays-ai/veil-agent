
import json
import tempfile
import unittest
from pathlib import Path

from veil.core.agent_types import UserError
from veil.brain.learned_context import LearnedContext


def add_note(profile, section, text, **evidence):
    return profile.invoke('profile_edit', {'section': section, 'ops': [
        {'op': 'add', 'text': text, **evidence},
    ]})


def note_id(profile, section, text):
    raw, state, _ = profile.invoke('profile_manifest', {'section': section})
    assert state == '成功', raw
    entries = json.loads(raw)['sections'][section]['entries']
    return next(row['id'] for row in entries if row['text'] == text)


def replace_note(profile, section, old, new, **evidence):
    ref = note_id(profile, section, old)
    op = {'op': 'replace', 'id': ref, 'text': new, **evidence} if new else {'op': 'retire', 'id': ref}
    return profile.invoke('profile_edit', {'section': section, 'ops': [op]})


class LearnedContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.legacy = "Lan likes blue.\n\nShe ships orders herself.\n"
        (self.root / 'test').mkdir(parents=True)
        (self.root / 'test' / 'about-lan.md').write_text(self.legacy, encoding='utf-8')
        self.ctx = LearnedContext(self.root, 'test', {
            'file': 'learned-context.json', 'legacy_file': 'about-lan.md', 'max_bytes': 4000})

    def test_migration_keeps_legacy_bytes_and_starts_three_sections(self):
        data = self.ctx.read()
        self.assertEqual(data['facts']['text'], self.legacy)
        self.assertEqual(data['growth']['text'], '')
        self.assertEqual(data['ongoing']['items'], [])
        self.assertTrue((self.root / 'test' / 'learned-context.sqlite3').exists())

    def test_startup_migrates_implicit_old_file_or_explicit_role_file(self):
        from veil.core.veil_agent import Budget, Chat, Store, load_character

        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'role.md').write_text('Test persona', encoding='utf-8')
        store = Store(self.root)
        for role, setting, expected in (
            ('test', '', self.legacy),
            ('ghost', 'legacy_file = "about-user.md"\n', 'Mira likes green.\n'),
        ):
            with self.subTest(role=role):
                role_path = self.root / 'characters' / role
                role_path.mkdir(parents=True)
                (self.root / role).mkdir(exist_ok=True)
                (self.root / role / 'about-user.md').write_text('Mira likes green.\n', encoding='utf-8')
                (self.root / role / 'about-lan.md').write_text(self.legacy, encoding='utf-8')
                (role_path / 'character.toml').write_text(
                    f'name = "{role}"\npersona = "persona/role.md"\n'
                    '[profile]\nlearned = true\nfile = "learned-context.json"\n' + setting,
                    encoding='utf-8')
                def no_model(*args, **kwargs):
                    self.fail('Profile migration must not call a model.')
                chat = Chat(load_character(self.root, role), store, Budget(store), no_model)
                self.addCleanup(chat.mcp_services.close)
                self.assertEqual(chat.profile.read()['facts']['text'], expected)
                self.assertTrue((self.root / role / 'learned-context.sqlite3').exists())

    def test_old_migration_protects_legacy_facts_without_freezing_peters_notes(self):
        # Emulate a profile and history written before migrated facts carried authorship.
        self.ctx.read()
        before = self.legacy + '\nPeter: Tea is her favorite.'
        stored = self.ctx.read()
        stored['facts']['text'] = before
        stored['facts'].pop('lan_text', None)
        with self.ctx._storage(writing=True) as db:
            db.execute('UPDATE revisions SET body=? WHERE body IS NOT NULL', (json.dumps(stored),))
        migration = self.ctx.read_version_history()[-1]
        migrated = json.loads(migration['after'])
        migrated['facts'].pop('lan_text', None)
        migration['after'] = json.dumps(migrated)
        with self.ctx._storage(writing=True) as db:
            db.execute('UPDATE revisions SET change=? WHERE change IS NOT NULL', (json.dumps(migration),))
        self.ctx.legacy_path.unlink()

        rejected, status, _ = self.ctx.rewrite_dream_section(
            'facts', before, 'Peter: She likes coffee.')
        self.assertEqual(status, '被拒绝', rejected)
        self.assertEqual(self.ctx.read()['facts']['text'], before)
        section = self.ctx.status()['sections']['facts']
        self.assertEqual(section['lan_text'], ['Lan likes blue.', 'She ships orders herself.'])
        after = self.legacy.strip() + '\n\nPeter: She likes coffee.'
        result, status, _ = self.ctx.rewrite_dream_section('facts', before, after)
        self.assertEqual(status, '成功', result)
        self.assertEqual(self.ctx.read()['facts']['text'], after)

    def test_both_profile_edit_paths_protect_the_users_copy_of_a_duplicate_paragraph(self):
        stored = self.ctx.read()
        old = 'Same sentence.\n\nSame sentence.\n\nPeters note.'
        stored['facts']['text'] = old
        stored['facts']['lan_text'] = ['Same sentence.', 'Stale metadata.']
        with self.ctx._storage(writing=True) as db:
            db.execute('UPDATE revisions SET body=? WHERE body IS NOT NULL', (json.dumps(stored),))

        replace_note(self.ctx, 'facts', 'Same sentence.', 'Unauthorized new wording.')
        self.assertEqual(self.ctx.read()['facts']['text'], old)
        _, _, blocked = self.ctx.rewrite_dream_section('facts', old, 'Peters note.')
        self.assertEqual(blocked['code'], 'blocked_sovereignty')
        new = 'Same sentence.\n\nPeters note.'
        _, _, accepted = self.ctx.rewrite_dream_section('facts', old, new)
        self.assertEqual(accepted['code'], 'accepted')
        self.assertEqual(self.ctx.read()['facts']['text'], new)

    def test_append_and_replace_report_a_three_value_success(self):
        # Ticket 409: the save path returned a 1-tuple, so the caller's three-value unpack
        # raised and every successful save was reported as invalid JSON.
        result, state, name = add_note(self.ctx, 'growth', 'She hates being managed.')
        self.assertEqual((state, name), ('成功', 'profile_edit'))
        self.assertIn('Saved', result)

        result, state, name = replace_note(self.ctx, 'growth', 'She hates being managed.', 'She hates being managed, not being cared for.')
        self.assertEqual((state, name), ('成功', 'profile_edit'))
        self.assertIn('Saved', result)
        self.assertIn('not being cared for', self.ctx.read()['growth']['text'])

    def test_stable_and_dynamic_blocks(self):
        add_note(self.ctx, 'growth', 'When she is angry, do not explain like a report.')
        self.ctx.invoke('ongoing_update', {'action': 'add', 'text': 'We argued about the desk; she has not replied.',
                                           'sources': ['chat:m1']})
        stable = self.ctx.context()
        self.assertIn('RELATIONSHIP GROWTH', stable)
        self.assertIn('do not explain', stable)
        self.assertIn('IMPORTANT FACTS', stable)
        self.assertIn('Lan likes blue.', stable)
        dynamic = self.ctx.dynamic_context()
        self.assertIn('We argued about the desk', dynamic)
        self.assertNotIn('We argued about the desk', stable)
        self.assertEqual(self.ctx.status()['ongoing']['items'][0]['sources'], ['chat:m1'])

    def test_finished_items_are_not_injected_but_their_count_is(self):
        # Ticket 413: archived is gone; finished items leave the context but he is told how many exist.
        self.ctx.invoke('ongoing_update', {'action': 'add', 'text': 'unfinished'})
        item_id = self.ctx.read()['ongoing']['items'][0]['id']
        self.ctx.invoke('ongoing_update', {'action': 'complete', 'id': item_id})
        dynamic = self.ctx.dynamic_context()
        self.assertNotIn('unfinished', dynamic)
        self.assertIn('1 finished item(s)', dynamic)
        self.assertIn('ongoing_update', dynamic)
        self.ctx.invoke('ongoing_update', {'action': 'reopen', 'id': item_id})
        reopened = self.ctx.dynamic_context()
        self.assertIn('unfinished', reopened)
        self.assertNotIn('finished item(s)', reopened)

    def test_archive_action_is_gone(self):
        self.ctx.invoke('ongoing_update', {'action': 'add', 'text': 'still open'})
        item_id = self.ctx.read()['ongoing']['items'][0]['id']
        text, state, _ = self.ctx.invoke('ongoing_update', {'action': 'archive', 'id': item_id})
        self.assertEqual(state, '被拒绝')
        self.assertIn('complete', text)
        self.assertEqual(self.ctx.read()['ongoing']['items'][0]['status'], 'active')

    def test_list_returns_finished_items_with_their_completion_time(self):
        self.ctx.invoke('ongoing_update', {'action': 'add', 'text': 'argument about the desk'})
        item_id = self.ctx.read()['ongoing']['items'][0]['id']
        self.ctx.invoke('ongoing_update', {'action': 'complete', 'id': item_id})
        text, state, _ = self.ctx.invoke('ongoing_update', {'action': 'list'})
        self.assertEqual(state, '成功')
        self.assertIn(item_id, text)
        self.assertIn('argument about the desk', text)
        self.assertIn('completed ', text)
        active, _, _ = self.ctx.invoke('ongoing_update', {'action': 'list', 'status': 'active'})
        self.assertIn('No active', active)

    def test_old_archived_entries_read_as_completed(self):
        # Ticket 413 removed the archived state. Old files must not become unreadable.
        path = self.root / 'test' / 'learned-context.json'
        path.parent.mkdir(exist_ok=True)
        data = self.ctx._empty(self.legacy)
        data['ongoing']['items'] = [{'id': 'old1', 'text': 'old archived thing', 'status': 'archived',
                                     'sources': [], 'updated_at': '2026-11-21T08:20:55+08:00'}]
        path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        item = self.ctx.read()['ongoing']['items'][0]
        self.assertEqual(item['status'], 'completed')
        self.assertIn('2026-11-21', item['completed_at'])
        dynamic = self.ctx.dynamic_context()
        self.assertNotIn('old archived thing', dynamic)
        self.assertIn('1 finished item(s)', dynamic)

    def test_finished_items_do_not_use_the_shared_budget(self):
        # Ticket 413: what the model never sees must not block new ongoing items.
        small = LearnedContext(self.root, 'test', {
            'file': 'learned-context.json', 'legacy_file': 'about-lan.md', 'max_bytes': 100})
        small.invoke('ongoing_update', {'action': 'add', 'text': 'a' * 40})
        item_id = small.read()['ongoing']['items'][0]['id']
        small.invoke('ongoing_update', {'action': 'complete', 'id': item_id})
        result, state, _ = small.invoke('ongoing_update', {'action': 'add', 'text': 'b' * 40})
        self.assertEqual(state, '成功', result)

    def test_section_budget_rejects_without_changing_and_isolates_sections(self):
        small = LearnedContext(self.root, 'test', {
            'file': 'learned-context.json', 'legacy_file': 'about-lan.md',
            'section_budgets': {'facts': 1800, 'growth': 40, 'relationship': 1500, 'ongoing': 900},
        })
        result, state, _ = add_note(small, 'growth', 'x' * 60)
        self.assertEqual(state, '被拒绝')
        self.assertIn('growth is full', result)
        self.assertIn('of 40 UTF-8 bytes', result)
        self.assertIn('profile_edit', result)
        self.assertEqual(small.read()['growth']['text'], '')
        # Another section with available budget still succeeds.
        _, rel_state, _ = add_note(small, 'relationship', 'Agree to keep things concise.', status='uncertain')
        self.assertEqual(rel_state, '成功')

    def test_replace_only_within_section(self):
        add_note(self.ctx, 'growth', 'growth only')
        ref = note_id(self.ctx, 'facts', 'Lan likes blue.')
        result, state, _ = self.ctx.invoke('profile_edit', {'section': 'growth', 'ops': [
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

    def test_corrupt_file_falls_back_and_logs(self):
        path = self.root / 'test' / 'learned-context.json'
        path.write_text('{not json', encoding='utf-8')
        self.assertIn('Lan likes blue.', self.ctx.context())
        self.assertFalse(self.ctx.status()['available'])
        self.assertTrue((self.root / 'test' / 'peter-page-errors.jsonl').exists())
        with self.assertRaises(Exception):
            self.ctx.read()

    def test_repaired_legacy_profile_is_imported_after_failed_first_read(self):
        role = self.root / 'test'
        path = role / 'learned-context.json'
        saved = self.ctx._empty('Restored facts')
        old_change = {'tool': 'save_facts', 'after': json.dumps(saved)}
        (role / 'learned-context.versions.jsonl').write_text(json.dumps(old_change), encoding='utf-8')
        for broken in ('{"version":', '{"version":0}'):
            path.write_text(broken, encoding='utf-8')
            self.assertEqual(self.ctx.read_version_history(), [old_change])
            self.assertFalse(self.ctx.status()['available'])
        path.write_text(json.dumps(saved), encoding='utf-8')
        reopened = LearnedContext(self.root, 'test', {'file': path.name})
        self.assertEqual(reopened.read()['facts']['text'], 'Restored facts')
        self.assertEqual(reopened.read_version_history(), [old_change])

    def test_empty_ongoing_text_is_rejected(self):
        _, state, _ = self.ctx.invoke('ongoing_update', {'action': 'add', 'text': '  '})
        self.assertEqual(state, '被拒绝')

    def test_a_governed_claim_is_the_same_wording_only(self):
        from veil.brain.learned_context import _matches_governed_claim
        governed = 'Lan likes coffee very much every morning'
        self.assertTrue(_matches_governed_claim('  Lan likes coffee very much every morning. ', governed))
        # Most words overlap, but the meaning is the opposite; it must not be treated as the same claim.
        self.assertFalse(_matches_governed_claim(
            'Lan does not like coffee very much every morning', governed))
        # Nor may a longer sentence merely containing the old words be vetoed.
        self.assertFalse(_matches_governed_claim(
            'She repeated that Lan likes coffee very much every morning', governed))

    def test_unmigrated_history_and_failed_load_leave_no_empty_sqlite_and_preserve_health(self):
        from veil.brain.brain_health import _scan_historical_snapshots
        from veil.core.agent_types import UserError

        role = self.root / 'test'
        role.mkdir(parents=True, exist_ok=True)
        legacy = role / 'learned-context.json'
        versions = role / 'learned-context.versions.jsonl'
        db_file = role / 'learned-context.sqlite3'
        change = {'time': '2026-12-01T10:00:00+08:00', 'tool': 'save_facts', 'after': '{}'}
        versions.write_text(json.dumps(change) + '\n', encoding='utf-8')

        self.assertEqual(self.ctx.read_version_history(), [change])
        self.assertFalse(db_file.exists())

        legacy.write_text('{"version":', encoding='utf-8')
        with self.assertRaises(UserError) as exc:
            self.ctx.read()
        self.assertIn(self.ctx.error_path.name, str(exc.exception))
        self.assertIn('不是合法 JSON', str(exc.exception))
        self.assertFalse(db_file.exists())

        period = {'growth': {}, 'coverage': {}}
        _scan_historical_snapshots(self.root, 'test', role, period, None, None, False)
        self.assertFalse(period['coverage'].get('history_read_failed'))
        self.assertEqual(period['growth']['learned_context_changes'], 1)

    def test_restore_legacy_facts_authorship_degrades_on_sqlite_error(self):
        import sqlite3
        from unittest.mock import patch

        self.ctx.legacy_path.write_text('Legacy paragraph.', encoding='utf-8')
        facts = {'text': 'Legacy paragraph.\n\nNew note.'}
        with patch.object(self.ctx, '_storage', side_effect=sqlite3.OperationalError('database is locked')):
            self.ctx._restore_legacy_facts_authorship(facts)
        self.assertEqual(facts['lan_text'], ['Legacy paragraph.'])
