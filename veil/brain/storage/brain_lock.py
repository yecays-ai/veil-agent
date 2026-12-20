"""Cross-process lock shared by Brain writes and freeze/unfreeze."""
from __future__ import annotations

import contextlib
import os
from pathlib import Path

from veil.core.runtime_env import lock_file

LOCK_TIMEOUT_SECONDS = 120.0

@contextlib.contextmanager
def write_lock(store, role, timeout=None):
    """Acquire the role write lock.

    ``timeout`` bounds how long a caller may wait.  It defaults to the historical
    120 s ceiling so backup/restore keeps waiting for an in-flight writer; read
    paths that must not block chat pass a small budget and treat ``TimeoutError``
    as "unavailable" (fail closed) instead of stalling the turn.
    """
    path = Path(store.root) / role / 'brain-write.lock'
    path.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), 'r+b') as handle:
        try:
            lock_file(handle, timeout=LOCK_TIMEOUT_SECONDS if timeout is None else timeout)
        except TimeoutError as exc:
            raise TimeoutError('brain write lock is busy') from exc
        yield
