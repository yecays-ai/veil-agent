"""Ticket 453 hardening: lock re-check inside atomic event bundle and pending stage recovery."""
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_native_memory import fixture_event_append
from veil.brain.event_memory import EventMemory
from test_p6_s2_review_fixes import BrainMemoryFixture


class LengthEmbedder:
    """A vector that depends on the body length, so a wrongly written body is visible in the index."""

    def embed(self, text):
        return [float(len(text) % 97) / 97.0] * 1024


class LockRecheckFixture(BrainMemoryFixture):
    def setUp(self):
        self.memory = self.open_brain()
        self.sidecar = self.memory.sidecar
        self.events = EventMemory(self.memory, settings={'enabled': True})
        self.saved = self.events.record('we walked to the old harbour', 'Old harbour',
                                        at='2026-11-25T10:05:00+08:00')
        self.memory_id = self.saved['memory_id']
        self.event_id = self.saved['event_id']

    def _race(self):
        """Lock the memory after the caller's out-of-transaction check and before the bundle."""
        authority = self.memory.brain_authority
        original = authority.commit_event_bundle

        def racing(*args, **kwargs):
            self.sidecar.set_locked(self.memory_id, True)
            return original(*args, **kwargs)

        return patch.object(authority, 'commit_event_bundle', side_effect=racing)

    def _connection(self):
        connection = sqlite3.connect(str(self.memory.brain_authority.db_path), timeout=30)
        connection.row_factory = sqlite3.Row
        return connection

    def _scalar(self, sql, params=()):
        connection = self._connection()
        try:
            row = connection.execute(sql, params).fetchone()
            return row[0] if row is not None else None
        finally:
            connection.close()


class TestLockedRecordRecheck(LockRecheckFixture):
    def test_a_lock_taken_before_the_bundle_never_overwrites_the_body(self):
        body_before = self.memory.content_for(self.memory_id)
        title_before = self.memory.title_for(self.memory_id)
        versions_before = self._scalar('SELECT COUNT(*) FROM versions')
        vector_before = self._scalar('SELECT vector_sha256 FROM vectors WHERE memory_id=?',
                                     (self.memory_id,))
        self.memory._embedder = LengthEmbedder()
        from veil.brain.storage.brain_authority import ProjectionLocked
        with self._race():
            with self.assertRaises(ProjectionLocked):
                self.events.record('Later she showed me the ferry timetable', 'Old harbour',
                                   at='2026-11-25T11:05:00+08:00', event_id=self.event_id,
                                   source={'kind': 'chat', 'message_ids': ['m-ferry-1']})
        self.assertEqual(self.memory.content_for(self.memory_id), body_before,
                         'a locked memory body must never be overwritten')
        self.assertEqual(self.memory.title_for(self.memory_id), title_before,
                         'a locked body keeps its panel title')
        self.assertEqual(self._scalar('SELECT COUNT(*) FROM versions'), versions_before,
                         'the refused overwrite must not record a version')
        self.assertEqual(self._scalar('SELECT vector_sha256 FROM vectors WHERE memory_id=?',
                                      (self.memory_id,)), vector_before,
                         'the refused overwrite must not re-index the body')
        self.assertEqual(len(self.events.stages(self.event_id)), 1,
                         'refused locked append does not sneak a stage into the locked event')


class TestLockedReviseRecheck(LockRecheckFixture):
    def test_a_lock_taken_before_the_bundle_makes_revise_refuse(self):
        body_before = self.memory.content_for(self.memory_id)
        from veil.brain.memory_native import NativeMemoryTools
        native = NativeMemoryTools(self.memory)
        self.assertEqual(native.invoke('read_memory', {'memory_id': self.memory_id})[1], '成功')
        original = self.memory.brain_authority.call
        def lock_before_write(*args, **kwargs):
            self.sidecar.set_locked(self.memory_id, True)
            return original(*args, **kwargs)
        with patch.object(self.memory.brain_authority, 'call', side_effect=lock_before_write):
            ok = native.invoke('trace_mem', {'bucket_id': self.memory_id,
                'content': 'we walked to the old harbour and saw the ferry timetable', 'title': 'Old harbour'})
        self.assertNotEqual(ok[1], '成功', ok)
        self.assertIn('locked', ok[0])
        self.assertEqual(self.memory.content_for(self.memory_id), body_before)
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM event_ledger "
                                      "WHERE kind='event-revision'"), 0,
                         'a refused revision must not leave a done revision row')


class TestLockedRetryPending(LockRecheckFixture):
    def _journal_pending_stage(self, event):
        stage = {
            'stage_id': 'st-pending-lock', 'event_id': self.event_id,
            'at': '2026-11-25T11:05:00+08:00', 'saved_at': '2026-11-25T11:05:00+08:00',
            'at_known': True, 'text': 'then we talked about the ferry timetable',
            'entities': [], 'facts': {'dates': [], 'numbers': [], 'files': []}, 'why': '',
        }
        fixture_event_append(self.events.memory, 'event-stages',
                             {**stage, 'state': 'pending', 'event_row': event})
        return stage

    def test_a_locked_retry_stays_pending_and_commits_after_unlock(self):
        body_before = self.memory.content_for(self.memory_id)
        event_before = self.events.events()[self.event_id]
        self._journal_pending_stage(event_before)
        self.sidecar.set_locked(self.memory_id, True)
        self.assertEqual(self.events.recover_interrupted(), 0)
        self.assertEqual(len(self.events.pending_stages()), 1,
                         'a locked target must leave the stage retryable, not drop or commit it')
        self.assertEqual(self.memory.content_for(self.memory_id), body_before)
        self.sidecar.set_locked(self.memory_id, False)
        self.assertEqual(self.events.recover_interrupted(), 1)
        self.assertEqual(len(self.events.pending_stages()), 0)
        self.assertEqual(self.events.stages(self.event_id)[-1]['text'],
                         'then we talked about the ferry timetable')
        self.assertIn('ferry timetable', self.memory.content_for(self.memory_id),
                      'the unlocked retry must immediately update the single authoritative body')


class TestLockedRetryPendingBatch(LockRecheckFixture):
    def _journal_pending(self, event_id, event_row, stage_id, at, text):
        stage = {
            'stage_id': stage_id, 'event_id': event_id, 'at': at, 'saved_at': at,
            'at_known': True, 'text': text, 'entities': [],
            'facts': {'dates': [], 'numbers': [], 'files': []}, 'why': '',
        }
        fixture_event_append(self.events.memory, 'event-stages',
                             {**stage, 'state': 'pending', 'event_row': event_row})

    def test_locked_pending_stages_do_not_starve_an_unlocked_one(self):
        other = self.events.record('the locked experience', 'Locked', at='2026-11-25T08:30:00+08:00')
        self.sidecar.set_locked(other['memory_id'], True)
        locked_row = self.events.events()[other['event_id']]
        for index in range(20):
            self._journal_pending(other['event_id'], locked_row, f'st-locked-{index}',
                                  f'2026-11-25T08:{index:02d}:00+08:00',
                                  f'locked pending stage {index}')
        unlocked_row = self.events.events()[self.event_id]
        self._journal_pending(self.event_id, unlocked_row, 'st-unlocked-1',
                              '2026-11-25T11:30:00+08:00', 'unlocked pending stage')
        self.assertEqual(self.events.recover_interrupted(), 1)
        pending_ids = {row.get('stage_id') for row in self.events.pending_stages()}
        self.assertIn('st-locked-0', pending_ids, 'a locked stage stays retryable')
        self.assertEqual(len(pending_ids), 20)
        committed = {stage.get('stage_id') for stage in self.events.stages(self.event_id)}
        self.assertIn('st-unlocked-1', committed,
                      'an unlocked pending stage behind locked ones must still recover')


if __name__ == '__main__':
    unittest.main()
