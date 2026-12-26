"""Persist local JSONL records, total cost entries and reconcile damaged ledgers.

During recovery, a line that cannot be trusted is moved to an evidence file, never
counted as zero cost and never dropped; while cost evidence is unverified the budget refuses to
start new paid requests (see ``Budget``)."""

import base64
import json
import os
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path

from veil.core.agent_types import UserError, now
from veil.core.runtime_env import lock_file
from veil.paths import atomic_write_bytes

UNVERIFIED_MARKER = 'costs-unverified.json'
UNVERIFIED_EVIDENCE = 'costs-unverified.jsonl'
COST_EVENT_TYPES = ('reserve', 'dispatch', 'settle')
NOT_SENT_ACCOUNTINGS = frozenset({'interrupted-not-sent', 'preflight-cancelled', 'embedding-not-sent', 'request-not-sent'})

LEDGER_UNREADABLE = ('花费账本无法核对，已停止；请保留 data 文件夹，关闭 VEIL 后运行 '
                     '.venv\\Scripts\\python.exe -m veil.system.data_repair diagnose --file data\\costs.jsonl 查看。')

PROBLEM_TEXT = {
    'invalid-json': '这一行不是有效的 JSON',
    'torn-tail': '文件最后一行写到一半就中断了（没有换行结尾，也不是完整记录）',
    'bad-utf8': '这一行含有无法解码的字节',
    'not-an-object': '这一行是有效 JSON，但不是一条记录',
    'unknown-type': '费用记录的类型无法识别',
    'missing-id': '费用记录缺少请求标识（id）',
    'invalid-amount': '费用记录的金额无效',
    'invalid-period': '费用记录缺少有效的日期（period）',
    'no-newline': '最后一行是完整记录，只是少了换行结尾（安全，补上换行即可）',
}


def synchronized(fn):
    @wraps(fn)
    def locked(self, *args, **kwargs):
        with self.mutex:
            return fn(self, *args, **kwargs)
    return locked


def _ps_literal(value):
    """A PowerShell single-quoted literal: `$name` and `$(...)` are not expanded."""
    return "'" + str(value).replace("'", "''") + "'"


class Store:
    def __init__(self, root):
        self.mutex = threading.RLock()
        self.root = Path(root)
        marker = self.root.parent / '.veil-restore-incomplete.json'
        if marker.exists():
            raise UserError(self._incomplete_restore_message(marker))
        self.root.mkdir(parents=True, exist_ok=True)

    def _repair_hint(self, path):
        return ('请保留 data 文件夹；先完全关闭 VEIL，再运行 '
                f'.venv\\Scripts\\python.exe -m veil.system.data_repair diagnose --file {_ps_literal(path)} 查看，'
                '确认后运行同一命令的 repair 修复（会先保存原文件，不删除任何东西）。')

    def _damaged_message(self, path):
        return '本机账本损坏，已停止；不要手动删除记录。' + self._repair_hint(path)

    @staticmethod
    def _incomplete_restore_message(marker):
        """Say exactly what state the folder is in and what to run next."""
        try:
            info = json.loads(marker.read_text(encoding='utf-8'))
            info = info if isinstance(info, dict) else {}
        except (OSError, ValueError, UnicodeError):
            info = {}
        original = info.get('original_safety_copy') or info.get('safety_copy')
        backup = info.get('backup')
        lines = ['检测到未完成的备份恢复，已停止使用此数据目录（里面可能是半恢复的数据）。']
        if original:
            lines.append(f'你原来的数据保存在：{original}。请不要删除它。')
        if backup:
            lines.append('重新完成恢复：先完全关闭 VEIL，再在项目目录运行 '
                         f'.venv\\Scripts\\python.exe backup_restore.py restore --backup {_ps_literal(backup)} '
                         f'--target {_ps_literal(marker.parent)} --replace')
        lines.append('详见 docs/backup-and-restore.md。')
        return '\n'.join(lines)

    @synchronized
    def read(self, name):
        path = self.root / name
        if not path.exists():
            return []
        try:
            with path.open(encoding='utf-8') as handle:
                return [json.loads(line) for line in handle if line.strip()]
        except (ValueError, UnicodeError) as exc:
            raise UserError(self._damaged_message(path)) from exc

    @synchronized
    def read_incremental(self, name):
        state, extra = self.incremental_state(name)
        return state['rows'] + extra if state else []

    @synchronized
    def incremental_state(self, name):
        """(state, unterminated_extra_rows). `state['rows']` grows by append only while `state['gen']`
        stays the same; a new `gen` means the file was replaced or rewritten and was parsed again.
        Same records as `read`, but only bytes appended since the last call are parsed.

        For append-only ledgers that are read on every request. The cache is dropped and the file is
        parsed from the start whenever it was replaced, truncated or rewritten (checked by file identity
        and by fingerprints of its first and last bytes), so external repair/restore tools stay safe."""
        path = self.root / name
        cache = self.__dict__.setdefault('_incremental', {})
        if not path.exists():
            cache.pop(name, None)
            return None, []
        try:
            with path.open('rb') as handle:
                stat = os.fstat(handle.fileno())
                state = cache.get(name)
                if state is not None:
                    size = stat.st_size
                    ok = (state['id'] == (stat.st_dev, stat.st_ino) and size >= state['offset']
                          # same length but touched since we last looked: edited in place
                          and not (size == state['offset'] and stat.st_mtime_ns != state['mtime']))
                    if ok and state['offset']:
                        handle.seek(0)
                        ok = handle.read(min(64, state['offset'])) == state['head']
                        if ok:
                            handle.seek(max(0, state['offset'] - 64))
                            ok = handle.read(min(64, state['offset'])) == state['tail']
                    if not ok:
                        state = None
                if state is None:
                    state = {'id': (stat.st_dev, stat.st_ino), 'offset': 0, 'rows': [], 'head': b'', 'tail': b'',
                             'gen': object()}
                handle.seek(state['offset'])
                chunk = handle.read()
            complete, _, partial = chunk.rpartition(b'\n')
            new_rows = [json.loads(line.decode('utf-8')) for line in complete.split(b'\n') if line.strip()]
            extra = []
            if partial.strip():
                extra = [json.loads(partial.decode('utf-8'))]  # unterminated last row: valid JSON is read, torn is damage
            consumed = len(complete) + 1 if b'\n' in chunk else 0
            if consumed:
                state['rows'].extend(new_rows)
                state['offset'] += consumed
                with path.open('rb') as handle:
                    handle.seek(0)
                    state['head'] = handle.read(min(64, state['offset']))
                    handle.seek(max(0, state['offset'] - 64))
                    state['tail'] = handle.read(min(64, state['offset']))
            state['mtime'] = os.stat(path).st_mtime_ns
            cache[name] = state
            return state, extra
        except (ValueError, UnicodeError) as exc:
            cache.pop(name, None)
            raise UserError(self._damaged_message(path)) from exc

    @synchronized
    def read_tail(self, name, limit):
        """Read and parse only the last `limit` JSONL records from an append-only ledger."""
        if type(limit) is not int or limit <= 0:
            raise ValueError('positive record limit required')
        path = self.root / name
        if not path.exists():
            return []
        records, carry = [], b''
        try:
            with path.open('rb') as handle:
                remaining = handle.seek(0, os.SEEK_END)
                while remaining:
                    start = max(0, remaining - 64 * 1024)
                    handle.seek(start)
                    pieces = (handle.read(remaining - start) + carry).split(b'\n')
                    carry = pieces[0]
                    records = [line for line in pieces[1:] if line.strip()] + records
                    remaining = start
                    if len(records) >= limit:
                        break
            if remaining == 0 and carry.strip():
                records.insert(0, carry)
            records = records[-limit:]
            return [json.loads(line.decode('utf-8')) for line in records]
        except (ValueError, UnicodeError) as exc:
            raise UserError(self._damaged_message(path)) from exc

    @synchronized
    def append(self, name, event):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        # Refuse to append to a torn final record rather than hiding corruption.
        if path.exists() and path.stat().st_size:
            with path.open('rb') as handle:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b'\n':
                    raise UserError('账本末行不完整，已停止；' + self._repair_hint(path))
        data = (json.dumps({'time': now(), **event}, ensure_ascii=False) + '\n').encode('utf-8')
        with path.open('ab', buffering=0) as handle:
            if handle.write(data) != len(data):
                raise UserError('记录未完整保存，已停止。')
            os.fsync(handle.fileno())

    @synchronized
    def remove_records(self, name, indexes, *, preserve_before=0):
        """Atomically remove selected JSONL rows while preserving every other row byte for byte."""
        path = self.root / name
        if not path.exists():
            raise UserError('聊天记录已变化，请重新打开菜单后再试。')
        lines = path.read_bytes().splitlines(keepends=True)
        record_lines = [line_index for line_index, line in enumerate(lines) if line.strip()]
        selected = sorted(set(indexes))
        if not selected or any(index < 0 or index >= len(record_lines) for index in selected):
            raise UserError('找不到这条消息，请重新打开菜单后再试。')
        removed = []
        for index in selected:
            try:
                removed.append(json.loads(lines[record_lines[index]]))
            except (ValueError, UnicodeError) as exc:
                raise UserError('聊天记录无法读取，已停止；请保留 data 文件夹。') from exc
        selected_lines = {record_lines[index] for index in selected}
        # Archived chat rows keep their positions for the existing session cursor.
        # Only identity/time remain; the deleted message and all its payload are removed.
        tombstones = {record_lines[index]: (json.dumps({
            'deleted': True, **{k: row[k] for k in ('message_id', 'time') if k in row}
        }, ensure_ascii=False) + '\n').encode('utf-8')
            for index, row in zip(selected, removed) if index < preserve_before}
        replacement = path.with_suffix('.tmp')
        try:
            with replacement.open('wb', buffering=0) as handle:
                kept = b''.join(tombstones.get(index, line) for index, line in enumerate(lines)
                                if index not in selected_lines or index in tombstones)
                if handle.write(kept) != len(kept):
                    raise OSError('short chat rewrite')
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(replacement, path)
        finally:
            replacement.unlink(missing_ok=True)
        return removed

    @synchronized
    def update_record(self, name, index, event, *, append=None):
        """Replace a JSONL row, optionally committing a receipt in the same write."""
        path = self.root / name
        if not path.exists():
            raise UserError('聊天记录已变化，请重新打开菜单后再试。')
        lines = path.read_bytes().splitlines(keepends=True)
        record_lines = [line_index for line_index, line in enumerate(lines) if line.strip()]
        if index < 0 or index >= len(record_lines):
            raise UserError('找不到这条消息，请重新打开菜单后再试。')
        if append is not None and lines and not lines[-1].endswith(b'\n'):
            raise UserError('账本末行不完整，已停止；' + self._repair_hint(path))
        target_line = record_lines[index]
        try:
            previous = json.loads(lines[target_line])
        except (ValueError, UnicodeError) as exc:
            raise UserError('聊天记录无法读取，已停止；请保留 data 文件夹。') from exc
        replacement = path.with_suffix('.tmp')
        updated = (json.dumps({**previous, **event}, ensure_ascii=False) + '\n').encode('utf-8')
        try:
            with replacement.open('wb', buffering=0) as handle:
                for row_index, line in enumerate(lines):
                    data = updated if row_index == target_line else line
                    if handle.write(data) != len(data):
                        raise OSError('short chat rewrite')
                if append is not None:
                    data = (json.dumps({'time': now(), **append}, ensure_ascii=False) + '\n').encode('utf-8')
                    if handle.write(data) != len(data):
                        raise OSError('short chat receipt')
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(replacement, path)
        finally:
            replacement.unlink(missing_ok=True)
        return previous

    @synchronized
    def replace(self, name, event):
        """Atomically keep only this one record (for state snapshots, not ledgers)."""
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (json.dumps({'time': now(), **event}, ensure_ascii=False) + '\n').encode('utf-8')
        temporary = path.with_suffix(path.suffix + '.tmp')
        with temporary.open('wb', buffering=0) as handle:
            if handle.write(data) != len(data):
                raise UserError('记录未完整保存，已停止。')
            os.fsync(handle.fileno())
        os.replace(temporary, path)

    @contextmanager
    def lock(self):
        # OS advisory lock is released even after a crash; shared by all roles.
        with (self.root / 'session.lock').open('a+b') as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b'0')
                handle.flush()
            try:
                lock_file(handle)
            except OSError as exc:
                raise UserError('已有聊天窗口在运行，请先关闭那个窗口。') from exc
            yield


class LedgerTotals:
    """Running cost totals over the append-only ledger, updated from newly appended rows only.

    Gives exactly what a full pass over all rows gives (a later row with the same id replaces an
    earlier one, an unsettled reservation counts as pending, a settled one counts by its period)."""

    def __init__(self):
        self.gen, self.seen = None, 0
        self.reserves, self.settles, self.dispatches = {}, {}, {}
        self.wake_requests = {}  # (character, wake_id) -> request IDs
        self.day, self.month = {}, {}          # settled spend by 'YYYY-MM-DD' / 'YYYY-MM'
        self.pending = Decimal(0)
        self.cat_day, self.cat_pending = {}, {}  # (category, character[, date]) -> Decimal
        self.bad_ids = {}                        # reservation id -> autonomy/glance category with no valid character

    @staticmethod
    def _bump(table, key, amount):
        table[key] = table.get(key, Decimal(0)) + amount

    def _apply(self, key, sign):
        reserve = self.reserves.get(key)
        if reserve is None:
            return
        settled = self.settles.get(key)
        amount = Decimal((settled or reserve)['amount'])
        if not amount.is_finite() or amount < 0:
            raise ValueError('invalid amount')
        amount *= sign
        category, character = reserve.get('category'), reserve.get('character')
        categories = {category, reserve.get('module_category')} - {None}
        valid_character = isinstance(character, str) and bool(character)
        if category in ('autonomy', 'glance') and not valid_character:
            if sign > 0:
                self.bad_ids[key] = category
            else:
                self.bad_ids.pop(key, None)
        if settled is None:
            self.pending += amount
            if valid_character:
                for bucket in categories:
                    self._bump(self.cat_pending, (bucket, character), amount)
        else:
            self._bump(self.day, reserve['period'][:10], amount)
            self._bump(self.month, reserve['period'][:7], amount)
            if valid_character:
                for bucket in categories:
                    self._bump(self.cat_day, (bucket, character, reserve['period'][:10]), amount)

    def update(self, state):
        if state is None:
            self.__init__()
            return
        try:
            if state['gen'] is not self.gen:
                self.__init__()
                self.gen = state['gen']
            rows = state['rows']
            for row in rows[self.seen:]:
                kind = row['type']
                if kind == 'reserve' or kind == 'settle':
                    key = row['id']
                    self._apply(key, -1)
                    if kind == 'reserve':
                        old = self.reserves.get(key)
                        if old and old.get('wake_id'):
                            self.wake_requests[old['character'], old['wake_id']].discard(key)
                        if row.get('wake_id'):
                            self.wake_requests.setdefault((row['character'], row['wake_id']), set()).add(key)
                        self.reserves[key] = row
                    else:
                        self.settles[key] = row
                    self._apply(key, 1)
                elif kind == 'dispatch':
                    key, claim = row['id'], row.get('grant_claim')
                    if claim:
                        self.dispatches[key] = frozenset(self.dispatches.get(key, ())) | {claim}
                    else:
                        self.dispatches.setdefault(key, ())
                else:
                    raise ValueError('unknown cost event')
                self.seen += 1
        except (KeyError, ValueError, TypeError, ArithmeticError):
            self.__init__()  # recompute from scratch next time; the caller reports the damage
            raise


class Line:
    """One physical line of a JSONL file, kept verbatim."""

    def __init__(self, number, offset, raw, row, problem):
        self.number, self.offset, self.raw, self.row, self.problem = number, offset, raw, row, problem

    @property
    def preview(self):
        return self.raw[:100].decode('utf-8', errors='backslashreplace').rstrip('\r\n')


def read_lines(raw):
    """Split bytes into Lines. Blank lines are skipped (the app ignores them too)."""
    lines, offset, number = [], 0, 0
    chunks = raw.splitlines(keepends=True)
    for index, chunk in enumerate(chunks):
        number += 1
        start, offset = offset, offset + len(chunk)
        if not chunk.strip():
            continue
        is_last = index == len(chunks) - 1
        unterminated = not chunk.endswith((b'\n', b'\r'))
        row, problem = None, None
        try:
            row = json.loads(chunk.decode('utf-8'))
        except UnicodeDecodeError:
            problem = 'bad-utf8'
        except ValueError:
            problem = 'torn-tail' if is_last and unterminated else 'invalid-json'
        else:
            if not isinstance(row, dict):
                row, problem = None, 'not-an-object'
            elif is_last and unterminated:
                problem = 'no-newline'
        lines.append(Line(number, start, chunk, row, problem))
    return lines


def _decimal(value):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return amount if amount.is_finite() and amount >= 0 else None


_PERIOD_START = re.compile(r'^\d{4}-\d{2}-\d{2}')


def _valid_period(value):
    """Budget buckets by the first 10 / 7 characters, so they must be a real YYYY-MM-DD date."""
    if not isinstance(value, str) or not _PERIOD_START.match(value):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def check_cost_row(row):
    """The reason Budget would refuse this ledger row, or None."""
    if row.get('type') not in COST_EVENT_TYPES:
        return 'unknown-type'
    if not isinstance(row.get('id'), str) or not row['id']:
        return 'missing-id'
    if row['type'] in ('reserve', 'settle') and _decimal(row.get('amount')) is None:
        return 'invalid-amount'
    if row['type'] == 'reserve' and not _valid_period(row.get('period')):
        return 'invalid-period'
    return None


def find_problems(lines, *, cost_ledger=False):
    """Every line that needs attention, as (Line, problem). 'no-newline' is a fix, not a loss."""
    found = []
    for line in lines:
        problem = line.problem if line.problem != 'no-newline' else None
        if problem is None and cost_ledger and line.row is not None:
            problem = check_cost_row(line.row)
        if problem is None:
            problem = line.problem  # a clean row that only lacks its newline
        if problem:
            found.append((line, problem))
    return found


def _stamp():
    return datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')


def terminated_line(raw):
    return raw if raw.endswith((b'\n', b'\r')) or not raw else raw + b'\n'


def _same(left, right):
    """A ledger row is append-only, so the same step must be identical in every field."""
    return left == right


def _evidence_row(kind, line=None, **fields):
    row = {'kind': kind, **fields}
    if line is not None:
        row['line_number'] = line.number
        row['raw_b64'] = base64.b64encode(line.raw).decode('ascii')
        row['preview'] = line.preview
    return row


class MergeResult:
    def __init__(self, merged, new_requests, completed, evidence):
        self.merged = merged              # bytes: the reconciled ledger
        self.new_requests = new_requests  # requests that only the current ledger knew
        self.completed = completed        # lifecycle steps (dispatch/settle) carried over
        self.evidence = evidence          # unverifiable items, to be kept as evidence

    @property
    def unverified(self):
        return bool(self.evidence)


def merge_cost_ledgers(backup_raw, current_raw):
    """Keep the backup ledger and add what only the newer current ledger knows.

    Reconciled per request id and per lifecycle step, so one request keeps all of its
    reserve / dispatch / settle rows. A step both ledgers have but with different
    content is a conflict: the backup row stays and the other version goes to evidence."""
    backup_lines = read_lines(backup_raw)
    known, evidence = {}, []
    for line in backup_lines:
        if line.row is None or check_cost_row(line.row) is not None:
            continue
        key = (line.row['id'], line.row['type'])
        if key in known and not _same(known[key], line.row):
            evidence.append(_evidence_row('backup-duplicate-conflict', line, id=key[0], type=key[1],
                                          detail='the backup ledger repeats this step with different content'))
        known[key] = line.row
    backup_ids = {key[0] for key in known}
    merged = [terminated_line(backup_raw)]
    new_ids, completed, seen = set(), 0, {}
    for line in read_lines(current_raw):
        problem = line.problem if line.problem != 'no-newline' else None
        if problem is None and line.row is not None:
            problem = check_cost_row(line.row)
        if problem:
            evidence.append(_evidence_row('unreadable-current-line', line, problem=problem))
            continue
        row = line.row
        key = (row['id'], row['type'])
        if key in seen:
            if not _same(seen[key], row):
                evidence.append(_evidence_row('conflict', line, id=row['id'], type=row['type'],
                                              detail='current ledger repeats this step with different content'))
            continue
        seen[key] = row
        if key in known:
            if not _same(known[key], row):
                evidence.append(_evidence_row('conflict', line, id=row['id'], type=row['type'],
                                              kept=known[key], detail='backup and current ledger disagree'))
            continue
        merged.append(terminated_line(line.raw))
        if row['id'] in backup_ids:
            completed += 1
        else:
            new_ids.add(row['id'])
    return MergeResult(b''.join(merged), len(new_ids), completed, evidence)


def validate_cost_ledger(raw):
    """Raise ValueError unless the ledger is fully readable the way Budget reads it."""
    for line in read_lines(raw):
        problem = line.problem if line.problem != 'no-newline' else None
        if problem is None and line.row is not None:
            problem = check_cost_row(line.row)
        if problem:
            raise ValueError(f'line {line.number}: {problem}')


# ---- the "costs are unverified" state ---------------------------------------------------

def marker_path(data_dir):
    return os.path.join(str(data_dir), UNVERIFIED_MARKER)


def is_unverified(data_dir):
    return os.path.lexists(marker_path(data_dir))


def read_marker(data_dir):
    try:
        with open(marker_path(data_dir), encoding='utf-8') as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {'items': []}
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {'items': [], 'unreadable': True}


def _evidence_key(row):
    return json.dumps({k: v for k, v in row.items() if k != 'recorded'}, sort_keys=True, ensure_ascii=False)


def append_evidence(data_dir, rows, name=UNVERIFIED_EVIDENCE):
    """Append evidence rows not already recorded (one JSON object per line) and fsync.

    Returns how many rows were new, so re-running a reconciliation never duplicates evidence."""
    path = os.path.join(str(data_dir), name)
    existing, tail_open = set(), False
    try:
        with open(path, 'rb') as handle:
            content = handle.read()
            tail_open = bool(content) and not content.endswith((b'\n', b'\r'))
            for raw in content.splitlines():
                try:
                    existing.add(_evidence_key(json.loads(raw.decode('utf-8'))))
                except (ValueError, UnicodeDecodeError, AttributeError):
                    continue
    except FileNotFoundError:
        pass
    fresh = []
    for row in rows:
        key = _evidence_key(row)
        if key not in existing:
            existing.add(key)
            fresh.append(row)
    if fresh:
        payload = b''.join((json.dumps(row, ensure_ascii=False) + '\n').encode('utf-8') for row in fresh)
        if tail_open:
            payload = b'\n' + payload  # never glue a new row onto an unterminated last line
        with open(path, 'ab', buffering=0) as handle:
            handle.write(payload)
            os.fsync(handle.fileno())
    return len(fresh)


def mark_unverified(data_dir, kind, count, evidence_file, **details):
    """Block paid requests until a person has checked these items against the provider bills.

    An unreadable existing marker is never overwritten: it keeps blocking and must be
    recovered explicitly."""
    previous = read_marker(data_dir) or {}
    if previous.get('unreadable'):
        return
    items = [item for item in previous.get('items', []) if isinstance(item, dict)]
    items.append({'kind': kind, 'count': count, 'evidence': evidence_file,
                  'recorded': datetime.now(timezone.utc).isoformat(), **details})
    payload = {
        'status': 'unverified-costs',
        'created': previous.get('created') or datetime.now(timezone.utc).isoformat(),
        'items': items,
    }
    atomic_write_bytes(Path(marker_path(data_dir)), (json.dumps(payload, ensure_ascii=False, indent=2) + '\n').encode('utf-8'),
                       mode=None, sync_parent=False)


def _carry_evidence_file(source_data, target_data, name):
    """Copy an evidence file across byte for byte; lines the target lacks are appended verbatim."""
    if not isinstance(name, str) or not name or name != os.path.basename(name):
        return
    source = os.path.join(str(source_data), name)
    target = os.path.join(str(target_data), name)
    if os.path.islink(source):
        raise ValueError('the evidence file in the source is a symbolic link')
    if not os.path.isfile(source):
        return
    if os.path.islink(target):
        raise ValueError('the evidence file in the target is a symbolic link')
    with open(source, 'rb') as handle:
        source_lines = [line for line in handle.read().splitlines(keepends=True) if line.strip()]
    existing, existing_raw = set(), b''
    if os.path.exists(target):
        with open(target, 'rb') as handle:
            existing_raw = handle.read()
        existing = {line.rstrip(b'\r\n') for line in existing_raw.splitlines(keepends=True)}
    fresh = [terminated_line(line) for line in source_lines if line.rstrip(b'\r\n') not in existing]
    if fresh:
        with open(target, 'ab', buffering=0) as handle:
            if existing_raw and not existing_raw.endswith((b'\n', b'\r')):
                handle.write(b'\n')  # never glue new evidence onto an unterminated last line
            handle.write(b''.join(fresh))
            os.fsync(handle.fileno())


def carry_unverified(source_data, target_data):
    """A restore must never lift the pause: keep an unverified state the old data already had."""
    source_marker = marker_path(source_data)
    if not os.path.lexists(source_marker):
        return False
    if os.path.islink(source_marker) or not os.path.isfile(source_marker):
        raise ValueError('the unverified-costs marker is not a regular file')
    # The standard evidence file always travels with the pause, whatever the marker says.
    _carry_evidence_file(source_data, target_data, UNVERIFIED_EVIDENCE)
    carried = read_marker(source_data)
    items = [item for item in (carried or {}).get('items', []) if isinstance(item, dict)]
    if carried and not carried.get('unreadable') and items:
        for item in items:
            _carry_evidence_file(source_data, target_data, item.get('evidence'))
            mark_unverified(target_data, item.get('kind', 'carried'), item.get('count', 0),
                            item.get('evidence'),
                            **{k: v for k, v in item.items() if k not in ('kind', 'count', 'evidence', 'recorded')})
    elif not os.path.lexists(marker_path(target_data)):
        with open(source_marker, 'rb') as src, open(marker_path(target_data), 'wb') as dst:
            dst.write(src.read())
            dst.flush()
            os.fsync(dst.fileno())
    return True


def archive_marker(data_dir):
    """Called once a person confirmed the costs. Keeps the marker file as a record."""
    source = marker_path(data_dir)
    target = os.path.join(str(data_dir), f'costs-unverified.verified-{_stamp()}.json')
    os.replace(source, target)
    return target
