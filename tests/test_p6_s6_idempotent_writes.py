"""Ticket 461: S6 gate — persisted idempotency for cognition and ongoing writes."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from veil.brain import learned_context as lc_mod
from veil.brain.learned_context import LearnedContext


class IdempotentWriteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.profile = self.reopen()
        self.profile.root.mkdir()

    def reopen(self):
        return LearnedContext(self.root, 'fake', {'file': 'learned-context.json'})

    def versions_count(self):
        if not self.profile.path.exists():
            return 0
        with self.profile._storage() as db:
            return db.execute('SELECT COUNT(*) FROM revisions WHERE change IS NOT NULL').fetchone()[0]

    def write(self, name, args, operation_id='op', profile=None):
        target = profile or self.profile
        return target.invoke(name, dict(args), operation_id=operation_id)

    def test_replayed_capacity_receipt_reflects_a_later_write_without_rewriting(self):
        self.profile.section_budgets['ongoing'] = 350
        args = {'action': 'add', 'text': 'Original fact.'}
        first = self.write('ongoing', args, 'original')
        self.assertNotIn('bytes remain', first[0])
        key, legacy_fingerprint = self.profile._operation_identity('ongoing_update', args, 'original')
        self.assertEqual(self.profile.read()['idempotency'][key]['args'], legacy_fingerprint)
        self.write('ongoing', {'action': 'add', 'text': 'X' * 300}, 'other')
        before = self.profile.path.read_bytes()
        replay = self.write('ongoing', args, 'original')
        self.assertIn('36 UTF-8 bytes remain', replay[0])
        self.assertEqual(self.profile.path.read_bytes(), before)

    def test_repeated_relationship_add_does_not_duplicate_or_write_a_version(self):
        self.profile.root.joinpath('chat.jsonl').write_text(
            json.dumps({'id': 'u1', 'role': 'user', 'content': '周末不发消息。'},
                       ensure_ascii=False) + '\n', encoding='utf-8')
        args = {'section': 'relationship', 'ops': [{'op': 'add', 'text': '周末不发消息。',
                'status': 'confirmed', 'sources': ['chat:u1']}]}
        first = self.profile.invoke('jot_about_lan', args)
        self.assertEqual(first[1], '成功', first)
        versions = self.versions_count()
        second = self.reopen().invoke('jot_about_lan', args)
        self.assertEqual(second[1], '被拒绝', second)
        self.assertEqual(versions, self.versions_count())
        self.assertEqual(1, len(self.profile.read()['relationship']['items']))

    def test_dream_replace_replays_after_commit_and_restart_but_refuses_a_different_edit(self):
        self.profile.rewrite_dream_section('facts', '', 'Old note.')
        args = ('facts', 'Old note.', 'A quiet morning walk.')
        real_commit = self.profile._commit_with_version

        def commit_then_lose_response(*a, **kw):
            real_commit(*a, **kw)
            raise ConnectionError('response lost after commit')

        with patch.object(self.profile, '_commit_with_version', side_effect=commit_then_lose_response):
            with self.assertRaises(ConnectionError):
                self.profile.rewrite_dream_section(*args, idempotency_key='walk')
        versions = self.versions_count()
        restarted = self.reopen()
        replay = restarted.rewrite_dream_section(*args, idempotency_key='walk')
        self.assertEqual('成功', replay[1])
        self.assertEqual(restarted.rewrite_dream_section(*args, idempotency_key='walk'), replay)
        bad = restarted.rewrite_dream_section('facts', '', 'Different.', idempotency_key='walk')
        self.assertEqual('被拒绝', bad[1])
        self.assertIn('幂等键', bad[0])
        self.assertEqual(versions, self.versions_count())
        self.assertEqual('A quiet morning walk.', restarted.read()['facts']['text'])

    def test_concurrent_retries_write_one_row_and_one_version(self):
        args = {'action': 'add', 'text': 'Water the plants.'}
        results = []
        errors = []

        def worker():
            try:
                results.append(self.profile.invoke('ongoing', dict(args), operation_id='plants'))
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertFalse(errors)
        self.assertEqual(1, len({row for row in results}))
        self.assertEqual(1, len(self.profile.read()['ongoing']['items']))
        self.assertEqual(2, self.versions_count())  # migration + one add

    def _ongoing_id(self):
        return self.profile.read()['ongoing']['items'][-1]['id']

    def test_complete_reopen_complete_does_not_replay_the_first_receipt(self):
        self.write('ongoing', {'action': 'add', 'text': 'Buy stamps.'}, 'add-stamps')
        item_id = self._ongoing_id()
        done = {'action': 'complete', 'id': item_id}
        first = self.write('ongoing', done, 'complete-stamps')
        self.assertEqual('成功', first[1])
        reopened = self.write('ongoing', {'action': 'reopen', 'id': item_id}, 'reopen-stamps')
        self.assertEqual('成功', reopened[1])
        self.assertEqual('active', self.profile.read()['ongoing']['items'][0]['status'])
        versions = self.versions_count()
        second = self.write('ongoing', done, 'complete-stamps')
        self.assertEqual('成功', second[1])
        self.assertEqual('completed', self.profile.read()['ongoing']['items'][0]['status'])
        self.assertGreater(self.versions_count(), versions)
        versions = self.versions_count()
        replay = self.write('ongoing', done, 'complete-stamps')
        self.assertEqual(second, replay)
        self.assertEqual(versions, self.versions_count())

    def test_same_text_can_be_added_under_a_new_identity_and_after_completion(self):
        add = {'action': 'add', 'text': 'Buy stamps.'}
        first, second = (self.write('ongoing', add, key) for key in ('paper', 'parcel'))
        self.assertEqual((first[1], second[1]), ('成功', '成功'))
        self.assertNotEqual(first[0], second[0])
        original = self.profile.read()['ongoing']['items'][0]['id']
        self.profile.invoke('ongoing', {'action': 'complete', 'id': original})
        self.assertEqual('成功', self.profile.invoke('ongoing', add)[1])
        items = self.profile.read()['ongoing']['items']
        self.assertEqual(3, len({row['id'] for row in items}))
        self.assertCountEqual(['completed', 'active', 'active'], [row['status'] for row in items])
        self.assertEqual({'Buy stamps.'}, {row['text'] for row in items})

    def test_ongoing_add_retry_survives_an_unrelated_edit(self):
        self.write('ongoing', {'action': 'add', 'text': 'Task A.'}, 'task-a')
        ref = self._ongoing_id()
        args = {'action': 'add', 'text': 'Task B.'}
        first = self.write('ongoing', args, 'task-b')
        self.assertEqual('成功', first[1])
        edited = self.write('ongoing', {'action': 'update', 'id': ref, 'text': 'Task C.'}, 'edit-a')
        self.assertEqual('成功', edited[1])
        versions = self.versions_count()
        body = self.profile.path.read_bytes()
        second = self.write('ongoing', args, 'task-b')
        self.assertEqual(first, second)
        self.assertEqual(body, self.profile.path.read_bytes())
        self.assertEqual(versions, self.versions_count())
        self.assertCountEqual(['Task B.', 'Task C.'], [row['text'] for row in self.profile.read()['ongoing']['items']])

    def test_relationship_source_change_uses_current_entry_id(self):
        self.profile.root.joinpath('chat.jsonl').write_text(
            json.dumps({'id': 'uA', 'role': 'user', 'content': '周末不发消息。'}, ensure_ascii=False) + '\n'
            + json.dumps({'id': 'uB', 'role': 'user', 'content': '周末不发消息。'}, ensure_ascii=False) + '\n',
            encoding='utf-8')
        text = '周末不发消息。'
        result = self.profile.invoke('jot_about_lan', {'section': 'relationship', 'ops': [
            {'op': 'add', 'text': text, 'status': 'confirmed', 'sources': ['chat:uA']},
        ]})
        self.assertEqual(result[1], '成功', result)
        raw, _, _ = self.profile.invoke('profile_sheet', {'section': 'relationship'})
        ref = json.loads(raw)['sections']['relationship']['entries'][0]['id']
        args = {'section': 'relationship', 'ops': [
            {'op': 'replace', 'id': ref, 'text': text, 'status': 'confirmed', 'sources': ['chat:uB']},
        ]}
        result = self.profile.invoke('jot_about_lan', args)
        self.assertEqual(result[1], '成功', result)
        versions = self.versions_count()
        self.assertEqual('被拒绝', self.profile.invoke('jot_about_lan', args)[1])
        self.assertEqual(versions, self.versions_count())
        active = [row for row in self.profile.read()['relationship']['items'] if row['status'] != 'outdated']
        self.assertEqual(1, len(active))
        self.assertIn('chat:uB', active[0]['sources'])

    def test_expired_explicit_key_is_rejected_instead_of_rewriting(self):
        with patch.object(lc_mod, 'EXPLICIT_IDEMPOTENCY_LIMIT', 2):
            run = self.profile.rewrite_dream_section
            self.assertEqual('成功', run('facts', '', 'First.', idempotency_key='keep-me')[1])
            self.assertEqual('成功', run('facts', 'First.', 'Second.', idempotency_key='k2')[1])
            self.assertEqual('成功', run('facts', 'Second.', 'Third.', idempotency_key='k3')[1])
            versions = self.versions_count()
            again = run('facts', '', 'First.', idempotency_key='keep-me')
        self.assertEqual('被拒绝', again[1])
        self.assertIn('过期', again[0])
        self.assertEqual(versions, self.versions_count())
        self.assertEqual('Third.', self.profile.read()['facts']['text'])

    def test_expired_call_identity_is_rejected_instead_of_rewriting(self):
        with patch.object(lc_mod, 'EXPLICIT_IDEMPOTENCY_LIMIT', 2):
            self.assertEqual('成功', self.write('ongoing', {'action': 'add', 'text': 'First.'}, 'keep-me')[1])
            self.write('ongoing', {'action': 'add', 'text': 'Second.'}, 'k2')
            self.write('ongoing', {'action': 'add', 'text': 'Third.'}, 'k3')
            versions = self.versions_count()
            again = self.write('ongoing', {'action': 'add', 'text': 'First.'}, 'keep-me')
        self.assertEqual('被拒绝', again[1])
        self.assertIn('过期', again[0])
        self.assertEqual(versions, self.versions_count())
        self.assertEqual(1, [row['text'] for row in self.profile.read()['ongoing']['items']].count('First.'))


if __name__ == '__main__':
    unittest.main()
