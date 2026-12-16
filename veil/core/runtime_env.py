"""Where the running instance reads its secrets from.

The repository root is the production instance. An acceptance/test instance started with
``--config-root`` must read that directory's own ``.env`` (or none at all), never fall back to the
production keys next to the code. ``Character.root`` carries the config root for that purpose.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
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


@contextmanager
def exclusive_file_lock(path):
    """Serialize updates to a local file across processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open('a+b')
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b'0')
            handle.flush()
            os.fsync(handle.fileno())
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            handle.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
