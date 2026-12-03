"""Ticket 478: A-05 recovery loop, fact-aware quote gate and durable pending state."""
import json
import unittest

from test_experience_memory import Fixture, row, long_talk, DAY1

FACT = 'I rebuilt 238 memory vectors for PR #469 and fixed 412-我看完了.txt; hybrid experience matching now works.'
NARRATIVE = 'she said that she wanted to change the whole memory system tonight'


class FakeEvents:
    """Minimal existing EventMemory surface for the update recovery path."""
    def __init__(self):
        self.last_revise_status = ''
        self.revise_calls = 0
        self.text = ''

    def event_for_memory(self, memory_id):
        return 'e1'

    def events(self):
        return {'e1': {'event_id': 'e1', 'memory_id': 'm1', 'status': 'open'}}

    def stages(self, event_id=None):
        return []

    def revise(self, event_id, text, title='', seen=None, why=''):
        self.revise_calls += 1
        if self.revise_calls == 1:
            self.last_revise_status = 'fact_mismatch'
            return False
        self.last_revise_status = ''
        self.text = text
        return True

    def missing_facts(self, memory_id, text):
        return ['PR #469']


class A05RecoveryTests(Fixture):
    def fixes(self, *pairs):
        self.replies.append(json.dumps({'fixes': [{'ref': ref, 'text': text} for ref, text in pairs]},
                                       ensure_ascii=False))
    def long_english(self, text):
        self.add([row(DAY1, '10:00', 'user', text + ' ' + 'filler ' * 600, 'u0')])

    def test_facts_filenames_numbers_and_technical_terms_are_not_rejected(self):
        self.long_english(FACT)
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply([{'title': 'tech facts', 'text': FACT}])
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(list(self.ombre.items.values())[0]['content'], FACT)
        self.assertEqual(self.feature.recovery_summary()['total'], 0)

    def test_a_secret_draft_is_still_rejected_and_queued(self):
        secret_draft = 'She sent api_key: sk-testsecret1234567890 in chat.'
        self.long_english(NARRATIVE)
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply([{'title': 'secret', 'text': secret_draft}])
        self.fixes(('d0', secret_draft))
        self.fixes(('d0', secret_draft))
        self.assertEqual(self.feature.run_if_due(), 'skipped')
        summary = self.feature.recovery_summary()
        self.assertEqual(summary['needs-review'], 1)
        self.assertEqual(summary['items'][0]['kind'], 'entry')
        self.assertIn('secret-like', self.store.read('fake/experience-memory-failures.jsonl')[-1]['problem'])

    def test_rejected_entry_survives_checkpoint_without_bypassing_quality_gate(self):
        secret_draft = 'She sent api_key: sk-testsecret1234567890 in chat.'
        self.long_english(NARRATIVE)
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply([{'title': 'secret', 'text': secret_draft}])
        self.fixes(('d0', secret_draft))
        self.fixes(('d0', secret_draft))
        self.assertEqual(self.feature.run_if_due(), 'skipped')
        checkpoint = [r for r in self.store.read('fake/experience-memory.jsonl')
                      if r.get('kind') == 'checkpoint'][-1]
        self.assertEqual(len(checkpoint['unfixed']), 1)
        # A restarted process reads the same durable ledger but must not persist the rejected text.
        restarted = self.make()
        self.assertEqual(restarted.run_if_due(force=True), 'not_due')
        self.assertEqual(len(self.ombre.items), 0)
        self.assertEqual(restarted.recovery_summary()['needs-review'], 1)
        self.assertEqual(restarted.run_if_due(force=True), 'not_due')

    def test_valid_later_entry_keeps_original_index_when_earlier_entry_is_rejected(self):
        secret_draft = 'She sent api_key: sk-testsecret1234567890 in chat.'
        self.long_english(NARRATIVE)
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply([{'title': 'secret', 'text': secret_draft},
                    {'title': 'valid', 'text': 'A separate concise experience.'}])
        self.fixes(('d0', secret_draft))
        self.fixes(('d0', secret_draft))
        self.assertEqual(self.feature.run_if_due(), 'written')
        entries = [row for row in self.store.read('fake/experience-memory.jsonl') if row.get('kind') == 'entry']
        self.assertEqual(entries[0]['entry_index'], 1)
        self.assertEqual(self.feature.recovery_summary()['needs-review'], 1)

    def test_ring_eviction_keeps_legacy_draft_in_the_ledger(self):
        self.store.append('fake/experience-memory-failures.jsonl', {
            'time': f'{DAY1}T09:00:00+08:00', 'stage': 'fix', 'what': 'unfixed_draft',
            'kind': 'entry', 'title': 'legacy', 'draft': 'a legacy draft', 'problem': 'word for word',
        })
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual(self.feature.recovery_summary()['needs-source'], 1)
        for number in range(25):
            self.feature._record_failure('fix', 'unfixed_draft', kind='entry', title=f'e{number}',
                                         draft=f'draft {number}', problem='word for word')
        self.assertEqual(len(self.store.read('fake/experience-memory-failures.jsonl')), 20)
        self.assertEqual(self.feature.recovery_summary()['needs-source'], 1)

    def test_unreadable_is_repaired_once_then_saved(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.replies += ['not json', json.dumps({'entries': [{'title': 'new', 'text': '一段新的记忆。'}]},
                                                ensure_ascii=False)]
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(len(self.requests), 2)
        repair = '\n'.join(str(message.get('content') or '') for message in self.requests[1])
        self.assertIn('Previous invalid reply:', repair)
        self.assertIn('Required top-level JSON key(s): entries, updates.', repair)
        self.assertEqual(self.feature.status()['last']['kind'], 'checkpoint')
        self.assertEqual(self.store.read('fake/experience-memory-failures.jsonl')[0]['what'], 'unreadable')

    def test_unreadable_repair_is_bounded(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.replies += ['not json', 'still not json']
        with self.assertRaises(Exception):
            self.feature.run_if_due()
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.store.read('fake/experience-memory-failures.jsonl')[-1]['format_retried'], 1)

    def test_update_pending_review_is_visible_and_not_announced_as_entry_pending(self):
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'update-pending-review', 'memory_id': 'm-update',
            'source_key': 'chat:old', 'covers': ['2026-11-12T10:00+08:00', '2026-11-12T11:00+08:00'],
            'draft': 'a rewrite that dropped a fact', 'time': f'{DAY1}T12:00:00+08:00',
        })
        summary = self.feature.recovery_summary()
        self.assertEqual(summary['needs-review'], 1)
        self.assertEqual(summary['items'][0]['kind'], 'update')
        # A pending review must not block a normal due tidy or be reported as an entry queue.
        self.add(long_talk(DAY1))
        self.reply([{'title': 'new', 'text': '一段新的记忆。'}])
        self.assertEqual(self.feature.run_if_due(force=True), 'written')
        self.assertEqual(len(self.ombre.items), 1)


    def test_fact_mismatch_gets_one_repair_then_recovery(self):
        self.ombre.items['m1'] = {'title': 'old', 'content': 'old'}
        self.ombre.title_for = lambda memory_id: 'old title'
        events = FakeEvents()
        self.feature.events = events
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'manual-review',
            'source_key': 'chat:facts',
            'covers': ['2026-11-12T10:00+08:00', '2026-11-12T11:00+08:00'],
            'message_ids': ['m-a'],
            'items': [{
                'ref': 'update:m1', 'kind': 'update', 'id': 'm1',
                'seen': 'old', 'draft': 'old without the number', 'problem': 'fact_mismatch',
            }],
            'time': f'{DAY1}T12:00:00+08:00',
        })
        self.replies.append(json.dumps({'fixes': [{'ref': 'r0', 'text': 'old with PR #469 kept'}]},
                                       ensure_ascii=False))
        self.assertEqual(self.feature.run_if_due(force=True), 'written')
        self.assertEqual(events.revise_calls, 2)
        self.assertEqual(events.text, 'old with PR #469 kept')
        self.assertEqual(self.feature.recovery_summary()['recovered'], 1)


if __name__ == '__main__':
    unittest.main()
