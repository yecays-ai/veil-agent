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
        try:
            return len([line for line in self.profile.versions.read_text(encoding='utf-8').splitlines()
                        if line.strip()])
        except FileNotFoundError:
            return 0

    def write(self, name, args, operation_id='op', profile=None):
        target = profile or self.profile
        return target.invoke(name, dict(args), operation_id=operation_id)

    def test_dream_retry_returns_same_result_and_writes_once(self):
        args = ('facts', '', 'Lan likes blue.')
        first = self.profile.rewrite_dream_section(*args, idempotency_key='blue')
        self.assertEqual(first[1], '成功', first)
        versions = self.versions_count()
        body = self.profile.path.read_bytes()
        second = self.profile.rewrite_dream_section(*args, idempotency_key='blue')
        self.assertEqual(first, second)
        self.assertEqual(body, self.profile.path.read_bytes())
        self.assertEqual(versions, self.versions_count())
        self.assertEqual('Lan likes blue.', self.profile.read()['facts']['text'])

    def test_replayed_capacity_receipt_reflects_a_later_write_without_rewriting(self):
        self.profile.section_budgets['ongoing'] = 350
        args = {'action': 'add', 'text': 'Original fact.'}
        first = self.write('ongoing_update', args, 'original')
        self.assertNotIn('bytes remain', first[0])
        self.write('ongoing_update', {'action': 'add', 'text': 'X' * 300}, 'other')
        before = self.profile.path.read_bytes()
        replay = self.write('ongoing_update', args, 'original')
        self.assertIn('36 UTF-8 bytes remain', replay[0])
        self.assertEqual(self.profile.path.read_bytes(), before)

    def test_dream_replace_retry_after_old_text_is_gone(self):
        self.profile.rewrite_dream_section('growth', '', 'Old note.')
        args = ('growth', 'Old note.', 'New note.')
        first = self.profile.rewrite_dream_section(*args, idempotency_key='replace')
        self.assertEqual(first[1], '成功', first)
        versions = self.versions_count()
        second = self.reopen().rewrite_dream_section(*args, idempotency_key='replace')
        self.assertEqual(first, second)
        self.assertEqual(versions, self.versions_count())
        self.assertEqual('New note.', self.profile.read()['growth']['text'])

    def test_ongoing_add_retry_returns_same_item_id_and_one_row(self):
        args = {'action': 'add', 'text': 'Buy stamps.'}
        first = self.write('ongoing_update', args, 'stamps')
        second = self.write('ongoing_update', args, 'stamps')
        self.assertEqual(first, second)
        items = self.profile.read()['ongoing']['items']
        self.assertEqual(1, len(items))
        self.assertIn(items[0]['id'], first[0])

    def test_same_todo_text_with_a_new_operation_creates_another_item(self):
        args = {'action': 'add', 'text': 'Buy stamps.'}
        first = self.write('ongoing_update', args, 'stamps-1')
        second = self.write('ongoing_update', args, 'stamps-2')
        self.assertEqual('成功', first[1])
        self.assertEqual('成功', second[1])
        self.assertNotEqual(first[0], second[0])
        items = self.profile.read()['ongoing']['items']
        self.assertEqual(2, len(items))
        self.assertEqual({'Buy stamps.'}, {row['text'] for row in items})
        self.assertEqual(2, len({row['id'] for row in items}))

    def test_same_paragraph_on_distinct_manual_edits_can_be_added_twice(self):
        args = {'section': 'facts', 'ops': [{'op': 'add', 'text': 'Lan likes blue.'}]}
        for _ in range(2):
            self.assertEqual('成功', self.profile.invoke('profile_edit', args)[1])
        self.assertEqual(2, self.profile.read()['facts']['text'].count('Lan likes blue.'))

    def test_repeated_relationship_add_does_not_duplicate_or_write_a_version(self):
        self.profile.root.joinpath('chat.jsonl').write_text(
            json.dumps({'id': 'u1', 'role': 'user', 'content': '周末不发消息。'},
                       ensure_ascii=False) + '\n', encoding='utf-8')
        args = {'section': 'relationship', 'ops': [{'op': 'add', 'text': '周末不发消息。',
                'status': 'confirmed', 'sources': ['chat:u1']}]}
        first = self.profile.invoke('profile_edit', args)
        self.assertEqual(first[1], '成功', first)
        versions = self.versions_count()
        second = self.reopen().invoke('profile_edit', args)
        self.assertEqual(second[1], '被拒绝', second)
        self.assertEqual(versions, self.versions_count())
        self.assertEqual(1, len(self.profile.read()['relationship']['items']))

    def test_retry_after_lost_response_and_process_restart(self):
        self.profile.read()
        args = ('facts', '', 'A quiet morning walk.')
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
        self.assertEqual(versions, self.versions_count())
        self.assertEqual('A quiet morning walk.', restarted.read()['facts']['text'])

    def test_concurrent_retries_write_one_row_and_one_version(self):
        args = {'action': 'add', 'text': 'Water the plants.'}
        results = []
        errors = []

        def worker():
            try:
                results.append(self.profile.invoke('ongoing_update', dict(args), operation_id='plants'))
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

    def test_explicit_key_cannot_be_reused_for_different_arguments(self):
        first = self.profile.rewrite_dream_section('facts', '', 'A.', idempotency_key='op-1')
        self.assertEqual('成功', first[1])
        second = self.profile.rewrite_dream_section('facts', '', 'B.', idempotency_key='op-1')
        self.assertEqual('被拒绝', second[1])
        self.assertIn('幂等键', second[0])
        self.assertEqual('A.', self.profile.read()['facts']['text'])

    def _ongoing_id(self):
        return self.profile.read()['ongoing']['items'][-1]['id']

    def test_complete_reopen_complete_does_not_replay_the_first_receipt(self):
        self.write('ongoing_update', {'action': 'add', 'text': 'Buy stamps.'}, 'add-stamps')
        item_id = self._ongoing_id()
        done = {'action': 'complete', 'id': item_id}
        first = self.write('ongoing_update', done, 'complete-stamps')
        self.assertEqual('成功', first[1])
        reopened = self.write('ongoing_update', {'action': 'reopen', 'id': item_id}, 'reopen-stamps')
        self.assertEqual('成功', reopened[1])
        self.assertEqual('active', self.profile.read()['ongoing']['items'][0]['status'])
        versions = self.versions_count()
        second = self.write('ongoing_update', done, 'complete-stamps')
        self.assertEqual('成功', second[1])
        self.assertEqual('completed', self.profile.read()['ongoing']['items'][0]['status'])
        self.assertGreater(self.versions_count(), versions)
        versions = self.versions_count()
        replay = self.write('ongoing_update', done, 'complete-stamps')
        self.assertEqual(second, replay)
        self.assertEqual(versions, self.versions_count())

    def test_readd_after_complete_is_a_new_item(self):
        args = {'action': 'add', 'text': 'Buy stamps.'}
        self.profile.invoke('ongoing_update', dict(args))
        item_id = self._ongoing_id()
        self.profile.invoke('ongoing_update', {'action': 'complete', 'id': item_id})
        again = self.profile.invoke('ongoing_update', dict(args))
        self.assertEqual('成功', again[1])
        items = self.profile.read()['ongoing']['items']
        self.assertEqual(2, len(items))
        self.assertEqual({'completed', 'active'}, {row['status'] for row in items})

    def test_ongoing_add_retry_survives_an_unrelated_edit(self):
        self.write('ongoing_update', {'action': 'add', 'text': 'Task A.'}, 'task-a')
        ref = self._ongoing_id()
        args = {'action': 'add', 'text': 'Task B.'}
        first = self.write('ongoing_update', args, 'task-b')
        self.assertEqual('成功', first[1])
        edited = self.write('ongoing_update', {'action': 'update', 'id': ref, 'text': 'Task C.'}, 'edit-a')
        self.assertEqual('成功', edited[1])
        versions = self.versions_count()
        body = self.profile.path.read_bytes()
        second = self.write('ongoing_update', args, 'task-b')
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
        result = self.profile.invoke('profile_edit', {'section': 'relationship', 'ops': [
            {'op': 'add', 'text': text, 'status': 'confirmed', 'sources': ['chat:uA']},
        ]})
        self.assertEqual(result[1], '成功', result)
        raw, _, _ = self.profile.invoke('profile_manifest', {'section': 'relationship'})
        ref = json.loads(raw)['sections']['relationship']['entries'][0]['id']
        args = {'section': 'relationship', 'ops': [
            {'op': 'replace', 'id': ref, 'text': text, 'status': 'confirmed', 'sources': ['chat:uB']},
        ]}
        result = self.profile.invoke('profile_edit', args)
        self.assertEqual(result[1], '成功', result)
        versions = self.versions_count()
        self.assertEqual('被拒绝', self.profile.invoke('profile_edit', args)[1])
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
            self.assertEqual('成功', self.write('ongoing_update', {'action': 'add', 'text': 'First.'}, 'keep-me')[1])
            self.write('ongoing_update', {'action': 'add', 'text': 'Second.'}, 'k2')
            self.write('ongoing_update', {'action': 'add', 'text': 'Third.'}, 'k3')
            versions = self.versions_count()
            again = self.write('ongoing_update', {'action': 'add', 'text': 'First.'}, 'keep-me')
        self.assertEqual('被拒绝', again[1])
        self.assertIn('过期', again[0])
        self.assertEqual(versions, self.versions_count())
        self.assertEqual(1, [row['text'] for row in self.profile.read()['ongoing']['items']].count('First.'))


if __name__ == '__main__':
    unittest.main()
