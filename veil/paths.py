"""Single source of truth for repository and runtime root paths."""
from __future__ import annotations

import base64
import os
from pathlib import Path
import re
import tempfile

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def lab_name_problem(name):
    """Use Windows filename rules on every platform, including config names."""
    if not isinstance(name, str) or not name or name in ('.', '..'):
        return 'Names must be a single file or folder name.'
    if any(ord(c) < 32 or c in '<>:"|?*/\\' for c in name) or name.endswith((' ', '.')):
        return 'Names cannot contain Windows-invalid characters or end with a space or period.'
    stem = name.split('.')[0].upper()
    if stem in {'CON', 'PRN', 'AUX', 'NUL', 'CONIN$', 'CONOUT$'} or re.fullmatch(r'(COM|LPT)[1-9¹²³]', stem):
        return 'This is a reserved Windows name.'
    return None


def repo_path(*parts: str) -> Path:
    """Resolve a path relative to the repository root."""
    return PROJECT_ROOT.joinpath(*parts)


def sync_directory(path):
    if os.name == 'nt':
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write_bytes(path, content, mode=0o600, *, sync_parent=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.', suffix='.tmp')
    tmp = Path(name)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            os.chmod(tmp, mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        if sync_parent:
            sync_directory(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def snapshot_base64(path):
    try:
        return base64.b64encode(path.read_bytes()).decode('ascii')
    except FileNotFoundError:
        return None
