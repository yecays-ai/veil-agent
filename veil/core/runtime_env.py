"""Where the running instance reads its secrets from.

The repository root is the production instance. An acceptance/test instance started with
``--config-root`` must read that directory's own ``.env`` (or none at all), never fall back to the
production keys next to the code. ``Character.root`` carries the config root for that purpose.
"""
from __future__ import annotations

import os
import time
from contextlib import contextmanager
from pathlib import Path

from veil.paths import PROJECT_ROOT as ROOT


def config_root(cfg=None):
    """The config root for this instance; the repository root only for a legacy/plain config."""
    root = getattr(cfg, 'root', None) if cfg is not None else None
    if isinstance(root, str) and root.strip():
        return Path(root).resolve()
    return ROOT


def env_file(cfg=None):
    """The only .env file this instance may read for model, embedding and channel keys."""
    return (Path(cfg).resolve() if isinstance(cfg, (str, Path)) else config_root(cfg)) / '.env'


def lock_file(handle, *, timeout=0):
    """Hold the existing process lock until this handle is closed."""
    deadline = None if timeout is None else time.monotonic() + max(0, float(timeout))
    if os.name == 'nt':
        import msvcrt

        import pywintypes
        import win32con
        import win32file

        def attempt():
            try:
                win32file.LockFileEx(msvcrt.get_osfhandle(handle.fileno()),
                                     win32con.LOCKFILE_EXCLUSIVE_LOCK | win32con.LOCKFILE_FAIL_IMMEDIATELY,
                                     1, 0, pywintypes.OVERLAPPED())  # legacy msvcrt byte 0
            except pywintypes.error as exc:
                if exc.winerror != 33:  # ERROR_LOCK_VIOLATION
                    raise OSError(exc.winerror, str(exc)) from exc
                raise BlockingIOError from exc
    else:
        import fcntl
        if timeout is None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            return

        def attempt():
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    while True:
        try:
            attempt()
            return
        except BlockingIOError as exc:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError('File lock is busy') from exc
            time.sleep(0.05)


@contextmanager
def exclusive_file_lock(path):
    """Serialize updates to a local file across processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b'0')
            handle.flush()
            os.fsync(handle.fileno())
        lock_file(handle, timeout=10 if os.name == 'nt' else None)
        try:
            yield
        finally:
            if os.name == 'nt':
                import msvcrt

                import pywintypes
                import win32file
                win32file.UnlockFileEx(msvcrt.get_osfhandle(handle.fileno()), 1, 0, pywintypes.OVERLAPPED())
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
