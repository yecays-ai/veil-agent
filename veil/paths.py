"""Single source of truth for repository and runtime root paths."""
from __future__ import annotations

import base64
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def file_identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def check_unchanged(target, expected):
    if file_identity(target.lstat()) != file_identity(expected):
        raise OSError(f'File changed during the operation; read it again: {target}')


def is_reparse_or_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
    )


def path_key(path):
    value = os.path.normcase(os.path.normpath(str(path)))
    if os.name == 'nt':
        value = value.removeprefix('\\\\?\\').removeprefix('\\\\.\\')
    return value.rstrip('\\/')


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



def sync_directory(path):
    if os.name == 'nt':
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write_bytes(path, content, mode=0o600, *, sync_parent=True, expected=None, replace=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None and expected is None and os.name != 'nt':
        tmp = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
        stream = tmp.open('xb')  # Ordinary files inherit the process umask.
    else:
        descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.', suffix='.tmp')
        tmp = Path(name)
        stream = os.fdopen(descriptor, 'wb')
    try:
        with stream:
            if mode is not None and expected is None:
                os.chmod(tmp, mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if expected is not None:
            if os.name != 'nt':
                tmp.chmod(stat.S_IMODE(expected.st_mode))
            check_unchanged(path, expected)
            os.replace(tmp, path)
        elif replace:
            os.replace(tmp, path)
        elif os.name == 'nt':
            os.rename(tmp, path)  # Windows rename refuses an existing destination.
        else:
            os.link(tmp, path)
            tmp.unlink()
        if sync_parent:
            sync_directory(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def snapshot_base64(path):
    try:
        return base64.b64encode(path.read_bytes()).decode('ascii')
    except FileNotFoundError:
        return None
