"""Process-local transactions for the role capability manifest."""
import json
import os
import threading
from datetime import datetime, timezone
from veil.core.agent_types import UserError
from functools import wraps
from pathlib import Path


_locks = {}
_registry_lock = threading.Lock()


def capability_lock(path):
    # Shared by FilesystemTools instances and NativeMemoryTools for this file.
    key = os.path.normcase(str(Path(path).resolve()))
    with _registry_lock:
        return _locks.setdefault(key, threading.RLock())


def capability_transaction(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        path = getattr(self, 'cap_path', None)
        if path is None:
            return method(self, *args, **kwargs)
        # Do not call Hub/approval/model callbacks while holding this lock.
        with capability_lock(path):
            return method(self, *args, **kwargs)
    return locked


def save_capabilities(path, row):
    """Caller holds capability_lock across read, mutation, save and publication."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.json.tmp')
    with temporary.open('w', encoding='utf-8', newline='\n') as handle:
        handle.write(json.dumps(row, ensure_ascii=False, indent=2))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def local_stamp(at):
    """Ticket 129: records are stored in UTC; Peter reads them in local time so a new entry never looks old."""
    try:
        moment = datetime.fromisoformat(at)
    except (TypeError, ValueError):
        return at
    if moment.tzinfo is None:
        return at
    return moment.astimezone().strftime('%Y-%m-%d %H:%M local time')


def capability_record(path):
    try:
        row = json.loads(path.read_text(encoding='utf-8'))
        updates = row.get('capability_updates', []) if isinstance(row, dict) else []
        if not isinstance(updates, list):
            return None
        lines = [f'{local_stamp(item["at"])}: {item["text"]}' for item in updates
                 if isinstance(item, dict) and isinstance(item.get('at'), str)
                 and isinstance(item.get('text'), str)]
        return ('CAPABILITY RECORD (program-maintained; use it when asked what changed, do not claim an '
                'unlisted permission).\n' + '\n'.join(lines)) if lines else None
    except (OSError, ValueError, TypeError, KeyError):
        return None


def record_update(row, event):
    if not isinstance(event, str) or not event:
        return
    updates = row.get('capability_updates')
    updates = updates if isinstance(updates, list) else []
    if not updates or not isinstance(updates[-1], dict) or updates[-1].get('text') != event:
        updates = [*updates[-20:], {'at': datetime.now(timezone.utc).isoformat(), 'text': event}]
    row['capability_updates'] = updates


def record_capability_change(path, event, *, failure_context=None):
    """Add one dated entry to the capability record Peter can look up on demand."""
    with capability_lock(path):
        try:
            row = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
            if not isinstance(row, dict):
                raise ValueError('invalid capability record')
            record_update(row, event)
            save_capabilities(path, row)
        except Exception as exc:
            detail = f'，{failure_context}' if failure_context else ''
            raise UserError(f'能力清单无法更新{detail}；请保留 data 文件夹。') from exc
