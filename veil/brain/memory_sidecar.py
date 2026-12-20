"""Read materialized memory flags; all writes stay with Brain's writer."""
from contextlib import closing

from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.brain_read import BrainRead

class Sidecar:
    def __init__(self, store, role_id, clock):
        self.store, self.role_id = store, role_id
        self.db = store.root / role_id / 'brain.db'

    def _add(self, memory_id, kind, **fields):
        from veil.brain.storage.brain_writer import connect_write, save_sidecar

        with write_lock(self.store, self.role_id):
            with closing(connect_write(self.db)) as connection:
                save_sidecar(connection, {'memory_id': memory_id, 'kind': kind, **fields})

    def get(self, memory_id):
        with BrainRead(self.db) as reader:
            return reader.state(memory_id)

    def locked(self, memory_id):
        return self.get(memory_id)['locked']

    def set_locked(self, memory_id, locked):
        self._add(memory_id, 'lock' if locked else 'unlock')

    def seen(self, memory_id):
        self._add(memory_id, 'seen')

    def link(self, memory_id, to):
        self._add(memory_id, 'link', to=to)
