"""Read and manage the role-local history of P7 experience feedback."""
from __future__ import annotations

from glob import escape
import hashlib
import json
import os
import re
import threading
import uuid
import weakref
from datetime import datetime
from pathlib import Path

from veil.brain.content_safety import contains_secret as _contains_secret
from veil.brain.storage.brain_lock import write_lock


FEEDBACK_FILENAME = 'experience-feedback.jsonl'
FEEDBACK_SCHEMA_VERSION = 'p7.feedback.v1'
FEEDBACK_TOMBSTONES = frozenset({'feedback_removed', 'feedback_restored', 'feedback_purged'})
VALID_EVIDENCE_REF_RE = re.compile(r'^(memory|event|chat|autonomy|tool|long_task|ongoing):[A-Za-z0-9._:@+-]{1,120}$')

def _now():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _sanitize_text(value, limit=300):
    text = ''.join(ch for ch in str(value or '') if ch in '\n\t' or ord(ch) >= 32).strip()
    if not text:
        return ''
    if _contains_secret(text):
        return '[redacted]'
    return text[:limit]


def make_idem_key(request_id, exp_id, event_type, result_id):
    return f'{str(request_id or "").strip()}|{str(exp_id or "").strip()}|{str(event_type or "").strip()}|{str(result_id or "").strip()}'


def purge_targets(rows, role=None):
    """The original feedback ID is the authority, scoped to one role when known."""
    return {row['removed_event_id']: row for row in rows
            if row.get('event_type') == 'feedback_purged' and row.get('removed_event_id')
            and (role is None or row.get('role') == role)}


def purge_reference(row, ids):
    return row.get('event_type') != 'feedback_purged' and (
        row.get('event_id') in ids or row.get('removed_event_id') in ids)


def prune_feedback_state(state, ids):
    """Remove only projections covered by the existing online feedback deletion contract."""
    if not isinstance(state, dict):
        raise ValueError('invalid consolidation state')
    changed = False
    for key in ('processed_feedback_ids', 'analyzed_feedback_ids'):
        mapping = state.get(key)
        if isinstance(mapping, dict):
            for event_id in ids & mapping.keys():
                del mapping[event_id]
                changed = True
    pending = state.get('pending_commit')
    sent = pending.get('sent_batch') if isinstance(pending, dict) else None
    if isinstance(sent, dict) and isinstance(sent.get('feedback_items'), list):
        original = sent['feedback_items']
        kept = [row for row in original if not isinstance(row, dict) or row.get('event_id') not in ids]
        if len(kept) != len(original):
            sent['feedback_items'] = kept
            changed = True
    return changed


def feedback_snapshot(raw, markers, *, carry_markers=False):
    """Rewrite only exact feedback records, preserving every unrelated original line."""
    lines, rows = [], []
    for line in raw.split(b'\n'):
        if not line.strip():
            continue
        item = json.loads(line.decode('utf-8'))
        if not isinstance(item, dict):
            raise ValueError('invalid feedback row')
        lines.append(line)
        rows.append(item)
    existing = purge_targets(rows)
    removed = [line for line, row in zip(lines, rows) if purge_reference(row, markers)]
    missing = markers.keys() - existing.keys()
    if not removed and not (carry_markers and missing):
        return raw
    kept = [line for line, row in zip(lines, rows) if not purge_reference(row, markers)]
    kept.extend(json.dumps(markers[key], ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                for key in sorted(missing) if carry_markers or removed)
    return b''.join(line + b'\n' for line in kept)


def _read_jsonl_safe(path: Path, *, strict=False):
    """Read complete JSON object lines, ignoring any truncated trailing crash fragment."""
    if not strict and not path.is_file():
        return []
    rows = []
    try:
        with path.open('r', encoding='utf-8', errors='strict' if strict else 'replace') as handle:
            for raw in handle:
                line = raw.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    if strict:
                        raise
                    continue
                if isinstance(item, dict):
                    rows.append(item)
                elif strict:
                    raise ValueError('invalid feedback row')
    except OSError:
        if strict:
            raise
        return []
    return rows


class ExperienceFeedbackLedger:
    """Atomic, idempotent, crash-recoverable feedback ledger per role."""

    _ROLE_LOCKS = weakref.WeakValueDictionary()
    _ROLE_LOCKS_MUTEX = threading.Lock()

    def __init__(self, store, role, *, now_fn=None):
        self.store = store
        self.role = str(role)
        self._now = now_fn or _now
        lock_key = (os.path.normcase(os.path.abspath(str(store.root))), self.role)
        with self._ROLE_LOCKS_MUTEX:
            self._mutex = self._ROLE_LOCKS.setdefault(lock_key, threading.RLock())

    @property
    def role_dir(self) -> Path:
        return Path(self.store.root) / self.role

    @property
    def path(self) -> Path:
        return self.role_dir / FEEDBACK_FILENAME

    def read_all(self, *, strict=False):
        with self._mutex:
            return _read_jsonl_safe(self.path, strict=strict)

    @staticmethod
    def _removal_state(rows):
        """Map removed event_id -> latest action ('removed' or 'restored')."""
        state = {}
        for row in rows or ():
            kind = str(row.get('event_type') or '')
            target = str(row.get('removed_event_id') or '')
            if not target:
                continue
            if kind in ('feedback_removed', 'feedback_purged'):
                state[target] = 'removed'
            elif kind == 'feedback_restored':
                state[target] = 'restored'
        return state

    def read_active_rows(self):
        """Feedback rows that still participate in statistics; removals are append-only tombstones."""
        rows = self.read_all()
        state = self._removal_state(rows)
        return [row for row in rows
                if row.get('event_type') not in ('feedback_removed', 'feedback_purged', 'feedback_restored')
                and state.get(str(row.get('event_id') or ''), 'active') != 'removed']

    def remove_events(self, event_ids, *, action='remove', note=''):
        """Append a tombstone (remove) or a restore record for existing feedback events."""
        if action not in ('remove', 'restore'):
            return []
        wanted = [str(item) for item in (event_ids or ()) if item]
        if not wanted:
            return []
        with write_lock(self.store, self.role), self._mutex:
            rows = _read_jsonl_safe(self.path)
            by_id = {str(row.get('event_id') or ''): row for row in rows}
            state = self._removal_state(rows)
            stamp = self._now()
            records = []
            for event_id in dict.fromkeys(wanted):
                row = by_id.get(event_id)
                removed = state.get(event_id) == 'removed'
                if row is None or row.get('event_type') in FEEDBACK_TOMBSTONES or removed == (action == 'remove'):
                    continue
                exp_id = str(row.get('exp_id') or '')
                event_type = 'feedback_removed' if action == 'remove' else 'feedback_restored'
                result_id = f'{action}:{event_id}:{uuid.uuid4().hex[:10]}'
                idem_key = make_idem_key('', exp_id, event_type, result_id)
                records.append({
                    'schema_version': FEEDBACK_SCHEMA_VERSION, 'role': self.role,
                    'request_id': '', 'exp_id': exp_id, 'event_type': event_type,
                    'result_id': result_id, 'idem_key': idem_key, 'at': stamp,
                    'event_id': 'fb-' + hashlib.sha256(idem_key.encode('utf-8')).hexdigest()[:16],
                    'removed_event_id': event_id,
                    'removed_event_type': str(row.get('event_type') or ''),
                    'actor': 'lan', 'note': _sanitize_text(note, 200),
                })
            if not records:
                return []
            data = ''.join(json.dumps(item, ensure_ascii=False, separators=(',', ':')) + '\n'
                           for item in records).encode('utf-8')
            with self.path.open('a+b') as handle:
                if handle.seek(0, os.SEEK_END):
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b'\n':
                        handle.write(b'\n')
                handle.write(data)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            return records

    def purge_events(self, event_ids, *, note=''):
        """Permanently remove feedback rows and rewrite the ledger atomically.

        A `feedback_purged` marker (no original content) remains so backup restore and later
        syncs cannot resurrect the deleted rows.
        """
        wanted = {str(item) for item in (event_ids or ()) if item}
        if not wanted:
            return []
        self.role_dir.mkdir(parents=True, exist_ok=True)
        markers = []
        with write_lock(self.store, self.role), self._mutex:
            rows = _read_jsonl_safe(self.path, strict=self.path.exists())
            targets = [row for row in rows if str(row.get('event_id') or '') in wanted
                       and row.get('event_type') not in FEEDBACK_TOMBSTONES]
            if not targets:
                return []
            target_ids = {str(row.get('event_id') or '') for row in targets}
            keep = [row for row in rows if not purge_reference(row, target_ids)]
            stamp = self._now()
            for row in targets:
                event_id = str(row.get('event_id') or '')
                markers.append({
                    'schema_version': FEEDBACK_SCHEMA_VERSION,
                    'event_id': 'fb-purge-' + hashlib.sha256(event_id.encode('utf-8')).hexdigest()[:16],
                    'idem_key': make_idem_key('', str(row.get('exp_id') or ''), 'feedback_purged', event_id),
                    'at': stamp, 'role': self.role, 'request_id': '',
                    'exp_id': str(row.get('exp_id') or ''),
                    'event_type': 'feedback_purged',
                    'result_id': f'purge:{event_id}',
                    'removed_event_id': event_id,
                    'removed_event_type': str(row.get('event_type') or ''),
                    'actor': 'lan',
                    'note': _sanitize_text(note, 200),
                })
            text = ''.join(json.dumps(item, ensure_ascii=False, separators=(',', ':')) + '\n'
                           for item in [*keep, *markers])
            temporary = self.path.with_name(f'.{self.path.name}.purge-{uuid.uuid4().hex}')
            with temporary.open('w', encoding='utf-8') as handle:
                handle.write(text)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(temporary, self.path)
        return markers

def _copy_kind(path):
    if path.is_symlink():
        return None
    if path.is_file() and _archive_member(path.name, canonical=False):
        return 'restore-file'
    if not path.is_dir():
        return None
    if (path / 'manifest.json').is_file() or path.name.startswith('VEIL-Agent-Backup-'):
        return 'cold'
    if (path / 'bundle-manifest.json').is_file():
        return 'bundle'
    if ('.before-restore-' in path.name or path.name.startswith('.veil-restore-stage-')
            or (path.name.startswith('.veil-backup-') and path.name.endswith('.tmp'))):
        return 'restore-tree'
    return None


_STATE_FILE = 'cognitive-consolidation-state.json'
_ARCHIVE_SUFFIXES = ('.pre-restore.', '.pre-restore-', '.restore-', '.purge-')
_OUTSIDE = ['手工复制与外部导出', '不可访问的介质', '云端版本和底层存储快照']


def _archive_member(name, canonical=True):
    for filename in (FEEDBACK_FILENAME, _STATE_FILE):
        if canonical and name == filename:
            return filename
        if name == filename + '.tmp' or any(name.lstrip('.').startswith(filename + suffix)
                                               for suffix in _ARCHIVE_SUFFIXES):
            return filename
    return None


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _members(path):
    from veil.system.backup_restore import BackupError, _sha256

    members = {}
    if path.is_symlink() or not path.exists():
        raise BackupError('备份缺失或为链接。')
    for item in sorted(path.rglob('*')) if path.is_dir() else [path]:
        key = item.relative_to(path).as_posix() if path.is_dir() else '.'
        if item.is_symlink() or not (item.is_file() or item.is_dir()):
            raise BackupError('备份含链接或不支持的文件类型。')
        if item.is_dir():
            members[key] = None
        else:
            stat = item.stat()
            if stat.st_nlink != 1:
                raise BackupError('备份含硬链接，无法确认其余副本。')
            members[key] = {'size': stat.st_size, 'sha256': _sha256(item)}
    return members


def _contents(path, kind, role, markers):
    from veil.brain.storage import brain_backup
    from veil.system import backup_restore as cold

    members = _members(path)
    source = _digest(members)
    manifest = None
    if kind == 'cold':
        manifest = cold.verify_backup(path)
    elif kind == 'bundle':
        manifest, _, _, _ = brain_backup.verify_bundle(path)
        feedback = path / FEEDBACK_FILENAME
        roles = ({row.get('role') for row in _read_jsonl_safe(feedback, strict=True)}
                 if feedback.is_file() else set())
        roles.discard(None)
        declared = manifest.get('role_id')
        if not declared and len(roles) != 1:
            raise cold.BackupError('旧 Brain bundle 无法核实角色。')
        if len(roles) > 1 or (declared and roles and roles != {declared}):
            raise cold.BackupError('Brain bundle 角色归属不一致。')
        if (declared or next(iter(roles))) != role:
            return members, {}, source, manifest.get('generation')

    changes = {}
    for name, entry in members.items():
        if entry is None:
            continue
        relative = Path(name)
        if kind == 'restore-file':
            filename = _archive_member(path.name, canonical=False)
        elif kind == 'bundle':
            filename = _archive_member(relative.name) if len(relative.parts) == 1 else None
        else:
            parent = relative.parent.as_posix()
            filename = (_archive_member(relative.name) if
                        parent in (f'data/{role}', f'payload/data/{role}') else None)
        if not filename:
            continue
        raw = (path if name == '.' else path / name).read_bytes()
        if filename == FEEDBACK_FILENAME:
            revised = feedback_snapshot(raw, markers)
        else:
            state = json.loads(raw.decode('utf-8'))
            revised = (json.dumps(state, ensure_ascii=False, indent=2).encode() + b'\n'
                       if prune_feedback_state(state, markers.keys()) else raw)
        if raw != revised:
            changes[name] = revised

    generation = (manifest or {}).get('generation')
    if changes and manifest is not None:
        generation = _digest([source, role, sorted(markers)])[:32]
        manifest['generation'] = generation
        manifest['sanitized_from'] = source
        if kind == 'cold':
            for entry in manifest['files']:
                if entry['path'] in changes:
                    raw = changes[entry['path']]
                    entry.update(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
            name = cold.MANIFEST_NAME
        else:
            for key, raw in changes.items():
                if key in manifest['companions']:
                    manifest['companions'][key] = {'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
            name = 'bundle-manifest.json'
        changes[name] = json.dumps(manifest, ensure_ascii=False, indent=2).encode() + b'\n'
        if kind == 'cold':
            digest = hashlib.sha256(changes[name]).hexdigest()
            changes[cold.MANIFEST_HASH_NAME] = f'{digest}  {name}\n'.encode('ascii')
    return members, changes, source, generation


_WORK_COPY = re.compile(r'^\.(.+)\.veil-feedback-([0-9a-f]{32})\.(building|stage|original|erasing)$')


def feedback_copy_held(path):
    candidate = Path(path)
    return any(match and match[3] in ('original', 'erasing')
               for name in (*candidate.parts, *candidate.resolve().parts)
               if (match := _WORK_COPY.fullmatch(name)))


def _backup_paths(scopes, role_dir):
    from veil.system.backup_restore import BackupError

    paths, work, skipped = set(), {}, 0

    def collect(candidate):
        match = _WORK_COPY.fullmatch(candidate.name)
        if match:
            original = candidate.with_name(match[1])
            work.setdefault(original, set()).add(match[2])
            paths.add(original)
            return True
        if _copy_kind(candidate):
            paths.add(candidate)
            return True
        return False

    for scope in scopes:
        supplied = Path(scope).expanduser().absolute()
        if any(parent.is_symlink() for parent in (supplied, *supplied.parents)):
            raise BackupError('所选本机范围不能是链接。')
        path = supplied.resolve()
        if not path.exists() or collect(path):
            if not path.exists():
                paths.add(path)
            # An explicitly selected copy may have moved aside during a previous apply.
            for sibling in path.parent.glob(f'.{escape(path.name)}.veil-feedback-*'):
                collect(sibling)
            continue
        if not path.is_dir():
            skipped += 1
            continue
        for child in path.iterdir():
            if not collect(child):
                skipped += 1
    for candidate in role_dir.iterdir():
        if _WORK_COPY.fullmatch(candidate.name) or (candidate.is_file() and
                                                   _archive_member(candidate.name, canonical=False)):
            collect(candidate)
    ordered = sorted(paths)
    if any(root in path.parents for root in ordered for path in ordered):
        raise BackupError('所选备份相互包含，请选择不重叠的范围。')
    return ordered, skipped, work


def _backup_markers(root, role, ids):
    from veil.system.backup_restore import BackupError

    if not re.fullmatch(r'[A-Za-z0-9_-]+', role) or not ids:
        raise BackupError('请指定角色和已在线永久删除的反馈 ID。')
    role_dir = root / 'data' / role
    feedback = role_dir / FEEDBACK_FILENAME
    if any(path.is_symlink() for path in (root / 'data', role_dir, feedback)):
        raise BackupError('在线删除记录位置不能是链接。')
    rows = _read_jsonl_safe(feedback, strict=True)
    markers = purge_targets(rows, role)
    if not set(ids) <= markers.keys() or any(purge_reference(row, ids) for row in rows):
        raise BackupError('指定反馈缺少在线删除证据，或原记录仍在。')
    return role_dir, {key: markers[key] for key in sorted(set(ids))}


def discard_purged_feedback(state, ledger):
    # A consolidation request sent before deletion can finish afterwards. Tombstones
    # still win over its pending batch and over older state merged from disk.
    prune_feedback_state(state, purge_targets(ledger.read_all()).keys())
    return state


def _feedback_projection_pending(role_dir, markers):
    from veil.system.backup_restore import BackupError

    state = role_dir / _STATE_FILE
    if state.is_symlink():
        raise BackupError('在线派生状态位置不能是链接。')
    return ((role_dir / 'experience-feedback-sync-pending.json').exists()
            or (state.is_file()
                and prune_feedback_state(json.loads(state.read_text(encoding='utf-8')), markers.keys())))


def _feedback_approval(plan):
    from veil.system.backup_restore import BackupError

    if not isinstance(plan, dict):
        raise BackupError('计划格式无效。')
    approval = plan.get('approval')
    if not approval or _digest({key: value for key, value in plan.items() if key != 'approval'}) != approval:
        raise BackupError('计划校验未通过。')
    return approval


def feedback_backup_plan(root, role, ids, scopes, previous=None):
    from veil.system.backup_restore import BackupError

    role_dir, markers = _backup_markers(root, role, ids)
    paths, skipped, work = _backup_paths(scopes, role_dir)
    projection_pending = _feedback_projection_pending(role_dir, markers)
    carried = {}
    if previous is not None:
        token = _feedback_approval(previous)[:32]
        if (previous['role_root'] != _digest(str(root)) or previous['role'] != role
                or previous['objects'] != sorted(markers) or previous['deletions'] != _digest(markers)):
            raise BackupError('旧计划针对不同角色、反馈或删除证据。')
        carried = {item['location']: {**item, 'work_id': item.get('work_id', token)}
                   for item in previous['copies'] if item.get('affected')}
    report = {'role': role, 'objects': sorted(markers), 'role_root': _digest(str(root)),
              'deletions': _digest(markers), 'copies': [], 'unrecognized': skipped,
              'out_of_scope': _OUTSIDE, 'online': '删除记录已核实',
              'projection_pending': projection_pending}
    for index, path in enumerate(paths, 1):
        kind = _copy_kind(path)
        item = {'alias': f'copy-{index}', 'location': _digest(str(path)), 'format': kind}
        if path in work:
            prior = carried.get(item['location'])
            if prior and work[path] == {prior['work_id']}:
                try:
                    _approved_copies([path], {'copies': [prior], 'approval': previous['approval']},
                                     'plan')
                    item = {**prior, 'alias': item['alias']}
                except (BackupError, OSError, ValueError):
                    item['blocked'] = '已暂停的副本代次发生变化，需要核实'
            else:
                item.update(blocked='存在未完成的旧计划，请带上原计划重新清点', pending_plans=sorted(work[path]))
            report['copies'].append(item)
            continue
        try:
            if kind is None or path in (root, role_dir, role_dir / FEEDBACK_FILENAME):
                raise BackupError('不支持或无法访问。')
            members, changes, source, generation = _contents(path, kind, role, markers)
            after = dict(members)
            after.update({name: {'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
                          for name, raw in changes.items()})
            item.update(before=source, after=_digest(after), generation=generation,
                        affected=bool(changes), files=len(changes))
            if changes:
                item['original_entries'] = sorted(_digest([name, entry]) for name, entry in members.items())
        except (BackupError, OSError, ValueError, RuntimeError) as exc:
            item['blocked'] = ('访问失败' if isinstance(exc, OSError) else
                               '格式、角色归属或校验未通过' if kind else '副本无法读取或格式不受支持')
        report['copies'].append(item)
    report['steps'] = [
        '保留无关文件，按反馈 ID 重写受影响的账本与派生引用，并验证新备份可恢复',
        '替换后保留旧原件，直到另行确认 ERASE',
        '最终清除只覆盖该计划内经校验的旧原件',
    ]
    report['approval'] = _digest(report)
    return report


def _sync_backup_directory(directory):
    if os.name != 'nt':
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _rewrite_copy(path, staged, item, role, markers):
    import shutil
    from veil.brain.storage import brain_backup
    from veil.system import backup_restore as cold

    members, changes, source, _ = _contents(path, item['format'], role, markers)
    if source != item['before'] or not changes:
        raise cold.BackupError('已批准的来源已变更。')
    size = sum(entry['size'] for entry in members.values() if entry)
    # Cold restore holds its own staging and final files at the same time.
    multiplier = {'cold': 3, 'bundle': 2}.get(item['format'], 1)
    cold._check_free_space(path.parent, size * multiplier)

    # A named stage is published only after the complete result verifies. The
    # reserved build name lets a restarted apply reclaim a copy interrupted earlier.
    building = staged.with_suffix('.building')
    building.mkdir()
    try:
        # The directory already contains the source name; do not repeat it
        # for cold copies, which can exceed Windows MAX_PATH during staging.
        candidate = building / ("copy" if item["format"] == "cold" else path.name)

        def copy_file(src, dst):
            key = Path(src).relative_to(path).as_posix() if path.is_dir() else '.'
            if key in changes:
                Path(dst).write_bytes(changes[key])
                shutil.copystat(src, dst)
            else:
                shutil.copy2(src, dst)
            with Path(dst).open('r+b') as handle:
                os.fsync(handle.fileno())

        if path.is_dir():
            shutil.copytree(path, candidate, symlinks=True, copy_function=copy_file)
        else:
            copy_file(path, candidate)
        if _digest(_members(candidate)) != item['after']:
            raise cold.BackupError('净化结果或未授权数据与计划不符。')
        if item['format'] == 'cold':
            restored = building / 'verify'
            cold.restore_backup(candidate, restored, desktop_dir=None)
            for db in (restored / 'data').glob('*/brain.db'):
                check = brain_backup.snapshot(db)
                if check['quick_check'] != 'ok' or (check['stored_digest'] and not check['digest_ok']):
                    raise cold.BackupError('隔离恢复后的 Brain 数据库校验失败。')
        elif item['format'] == 'bundle':
            brain_backup.restore_bundle(candidate, building / 'verified-restore')
        if _digest(_members(path)) != item['before']:
            raise cold.BackupError('准备期间来源已变更。')
        for current, _, _ in os.walk(candidate, topdown=False):
            _sync_backup_directory(current)
        os.replace(candidate, staged)
        _sync_backup_directory(staged.parent)
    finally:
        shutil.rmtree(building)


def _original_remaining(path, item):
    # Each unlink is atomic. An interrupted deletion can leave a subset of
    # entries, but no entry may be new or have changed content.
    approved = set(item.get('original_entries') or ())
    return all(_digest([name, entry]) in approved for name, entry in _members(path).items())


def _approved_copies(paths, plan, phase):
    from veil.system.backup_restore import BackupError

    items = plan['copies']
    if [_digest(str(path)) for path in paths] != [item['location'] for item in items]:
        raise BackupError('当前副本集合与计划不同，请重新核实。')
    results = []
    for path, item in zip(paths, items):
        work_id = item.get('work_id', plan['approval'][:32])
        if not isinstance(work_id, str) or not re.fullmatch(r'[0-9a-f]{32}', work_id):
            raise BackupError('计划中的暂存标识无效。')
        suffix = '.veil-feedback-' + work_id
        staged, original, erasing = (path.with_name('.' + path.name + suffix + '.' + kind)
                                     for kind in ('stage', 'original', 'erasing'))
        existing = {p: _digest(_members(p)) for p in (path, staged, original)
                    if os.path.lexists(p)}
        before, after = item['before'], item['after']
        current = existing.get(path)
        if ((staged in existing and existing[staged] != after)
                or (original in existing and existing[original] != before)
                or current not in (before, after, None)):
            raise BackupError(f"{item['alias']} 校验变化，停止并保留现场。")
        if erasing.is_symlink() or (erasing.exists() and
                                  (original.exists() or current != after
                                   or not _original_remaining(erasing, item))):
            raise BackupError(f"{item['alias']} 旧副本清除状态待核实。")
        if current is None and not (item['affected'] and original.exists() and staged.exists()):
            raise BackupError(f"{item['alias']} 缺少来源或已校验暂存。")
        building = staged.with_suffix('.building')
        if building.is_symlink() or (building.exists() and not building.is_dir()):
            raise BackupError(f"{item['alias']} 的临时构建位置不是普通目录。")
        if phase == 'finalize' and (current != after or staged.exists() or building.exists()):
            raise BackupError(f"{item['alias']} 尚未安装已验证的净化副本。")
        results.append((path, staged, original, erasing, item, current))
    return results


def execute_feedback_backup_plan(root, plan, scopes, phase, confirm):
    """A signed-off scope plus on-disk verified generations are enough to resume either phase."""
    import shutil
    from veil.system import backup_restore as cold

    approval = _feedback_approval(plan)
    if phase not in ('apply', 'finalize'):
        raise cold.BackupError('计划或阶段无效。')
    items = plan['copies']
    if (not items or plan.get('projection_pending') or any(item.get('blocked') for item in items)
            or not any(item['format'] in ('cold', 'bundle') for item in items)):
        raise cold.BackupError('需先处理受阻副本，并至少保留一份可校验的备份。')
    verb = 'REWRITE' if phase == 'apply' else 'ERASE'
    token = f'{verb} {approval}'
    action = '替换净化副本并保留旧原件' if phase == 'apply' else '不可逆地清除已核对的旧原件'
    if confirm(f'{action}。请输入 {verb} 和你已审核的计划中的 approval 值：') != token:
        raise cold.BackupError('未授权该阶段，未写入。')

    with cold._cold_lock(root, create_session=True):
        role, ids = plan['role'], plan['objects']
        role_dir, markers = _backup_markers(root, role, ids)
        if plan['role_root'] != _digest(str(root)) or plan['deletions'] != _digest(markers):
            raise cold.BackupError('在线角色位置或删除证据已经改变。')
        if _feedback_projection_pending(role_dir, markers):
            raise cold.BackupError('请先完成在线反馈派生状态的同步。')
        paths, skipped, work = _backup_paths(scopes, role_dir)
        approved_work = {item['location']: item.get('work_id', approval[:32]) for item in items}
        if any(tokens != {approved_work.get(_digest(str(path)))} for path, tokens in work.items()):
            raise cold.BackupError('本机范围存在另一份待完成的授权计划。')
        if skipped != plan['unrecognized']:
            raise cold.BackupError('当前不可识别项数量变动，请重新清点。')
        copies = _approved_copies(paths, plan, phase)
        if phase == 'finalize':
            for path, _, _, _, item, _ in copies:
                _, changes, _, _ = _contents(path, item['format'], role, markers)
                if changes:
                    raise cold.BackupError(f"{item['alias']} 仍包含计划内目标，已停止清除。")
        for path, staged, original, erasing, item, current in copies:
            if not item['affected']:
                continue
            building = staged.with_suffix('.building')
            if phase == 'apply' and building.exists():
                # The working name is bound to this exact approved plan. A
                # complete proposed stage or old original still verifies above.
                shutil.rmtree(building)
            if phase == 'apply' and current != item['after']:
                if current == item['before']:
                    if not staged.exists():
                        _rewrite_copy(path, staged, item, role, markers)
                    if original.exists() or _digest(_members(path)) != item['before']:
                        raise cold.BackupError('替换前来源变化，已停止。')
                    os.replace(path, original)
                    _sync_backup_directory(path.parent)
                os.replace(staged, path)
                _sync_backup_directory(path.parent)
            elif phase == 'finalize':
                if original.exists():
                    if _digest(_members(path)) != item['after'] or _digest(_members(original)) != item['before']:
                        raise cold.BackupError('清除前代次或哈希变化，已停止。')
                    os.replace(original, erasing)
                    _sync_backup_directory(original.parent)
                if erasing.exists() and not _original_remaining(erasing, item):
                    raise cold.BackupError('清除中的旧副本内容已变化，保留现场。')
                if erasing.is_dir():
                    shutil.rmtree(erasing)
                elif erasing.exists():
                    erasing.unlink()
                _sync_backup_directory(erasing.parent)
        paths, current_skipped, _ = _backup_paths(scopes, role_dir)
        if current_skipped != skipped:
            raise cold.BackupError('清除过程中发现范围变化，请重新核实剩余副本。')
        checked = _approved_copies(paths, plan, 'finalize')
        remaining = sum(original.exists() or erasing.exists() for _, _, original, erasing, _, _ in checked)
        return {'approval': approval, 'objects': ids, 'copies': len(copies), 'originals_remaining': remaining,
                'status': '替换已验证，旧副本等待单独清除' if remaining else
                          '计划内副本已净化，已批准的旧副本均已清除' if phase == 'finalize' else '计划范围无旧原件',
                'unrecognized': skipped, 'out_of_scope': _OUTSIDE}


def apply_restore_feedback_tombstones(stage, sources, manifest, *, replace):
    """Reconcile verified cold-restore staging, carrying forward role-local deletions."""
    from veil.system.backup_restore import BackupError, _sha256

    data = stage / 'data'
    if not data.is_dir():
        return False
    entries = {entry['path']: entry for entry in manifest['files']}
    changed = False
    role_dirs = {path.name for path in data.iterdir() if path.is_dir()}
    if replace:
        for origin in sources:
            source_data = Path(origin) / 'data'
            if source_data.is_dir():
                role_dirs.update(path.name for path in source_data.iterdir() if path.is_dir())
    for role_name in sorted(role_dirs):
        role = data / role_name
        markers = {}
        journal = role / FEEDBACK_FILENAME
        for origin in [*sources, stage]:
            old_role = Path(origin) / 'data' / role.name
            feedback = old_role / FEEDBACK_FILENAME
            if any(path.is_symlink() for path in (Path(origin), old_role.parent, old_role, feedback)):
                raise BackupError('恢复的反馈删除依据含链接。')
            if feedback.is_file():
                markers.update(purge_targets(_read_jsonl_safe(feedback, strict=True), role.name))
        if not markers:
            continue
        if not role.exists():
            role.mkdir()
            manifest['directories'].append('payload/' + role.relative_to(stage).as_posix())
        files = {file for file in role.iterdir() if file.is_file() and _archive_member(file.name)}
        if replace:
            files.add(journal)
        for file in sorted(files):
            raw = file.read_bytes() if file.exists() else b''
            if _archive_member(file.name) == FEEDBACK_FILENAME:
                revised = feedback_snapshot(raw, markers, carry_markers=file == journal)
            else:
                state = json.loads(raw.decode('utf-8'))
                revised = (json.dumps(state, ensure_ascii=False, indent=2).encode() + b'\n'
                           if prune_feedback_state(state, markers.keys()) else raw)
            if revised == raw:
                continue
            file.write_bytes(revised)
            name = 'payload/' + file.relative_to(stage).as_posix()
            if name not in entries:
                entries[name] = {'path': name}
                manifest['files'].append(entries[name])
            entries[name].update(size=file.stat().st_size, sha256=_sha256(file))
            changed = True
    return changed
