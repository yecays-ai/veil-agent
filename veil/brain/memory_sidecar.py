"""Read materialized memory flags; all writes stay with Brain's writer."""
from contextlib import closing
from datetime import datetime
import sqlite3

from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.brain_read import BrainRead

SOURCES_KEPT = 20


class Sidecar:
    def __init__(self, store, role_id, clock):
        self.store, self.role_id = store, role_id
        self.db = store.root / role_id / 'brain.db'

    def _add(self, memory_id, kind, **fields):
        from veil.brain.storage.brain_writer import connect_write, save_sidecar

        with write_lock(self.store, self.role_id):
            with closing(connect_write(self.db)) as connection:
                save_sidecar(connection, {'memory_id': memory_id, 'kind': kind, **fields})

    def all(self, strict=False):
        try:
            with BrainRead(self.db) as reader:
                return reader.sidecars()
        except sqlite3.Error:
            if strict:
                raise
            return {}

    def get(self, memory_id):
        with BrainRead(self.db) as reader:
            return reader.state(memory_id)

    def locked(self, memory_id):
        return self.get(memory_id)['locked']

    def set_locked(self, memory_id, locked):
        self._add(memory_id, 'lock' if locked else 'unlock')

    def lan_edited(self, memory_id):
        self._add(memory_id, 'lan_edit', time=datetime.now().astimezone().isoformat())

    def peter_changed(self, memory_id):
        """Peter changed a memory Lan had corrected: the page shows it until Lan looks or edits again."""
        if self.get(memory_id)['lan_edited']:
            self._add(memory_id, 'peter_after_lan')

    def seen(self, memory_id):
        self._add(memory_id, 'seen')

    def link(self, memory_id, to):
        self._add(memory_id, 'link', to=to)

    def source(self, memory_id, via):
        self._add(memory_id, 'source', via=via)

    def merged_into(self, memory_id, to):
        self._add(memory_id, 'merged_into', to=to)

    def unarchived(self, memory_id):
        self._add(memory_id, 'unarchived')
