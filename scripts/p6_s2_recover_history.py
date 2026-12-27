#!/usr/bin/env python3
"""Historical failure audit and idempotent recovery tool for P6-S2."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from veil.brain.content_safety import contains_secret  # noqa: E402
from veil.brain.recent_experiences import readable_chat_text, recovery_counts, recovery_items  # noqa: E402
from veil.brain.storage import brain_events, brain_writer  # noqa: E402
from veil.brain.storage.brain_lock import write_lock  # noqa: E402
from veil.brain.storage.brain_migrate import pending_review  # noqa: E402
from veil.brain.storage.brain_read import connect_readonly  # noqa: E402
from veil.brain.storage.primitives import ACTIVE_MEMORY_SQL, event_clock_time, sha256_hex  # noqa: E402
from veil.core.veil_agent import Store  # noqa: E402


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _read_jsonl(path: Path, *, strict: bool = False) -> list[dict[str, Any]]:
    """Rows of a JSONL file, split on physical newlines only.

    A JSON string may legally contain U+2028; str.splitlines() would split such a record and the
    fragments would be dropped, so only '\n' separates records (P6-S2 review). `strict` refuses to
    continue when a record cannot be parsed: a recovery must stop rather than commit an incomplete
    slice that a rerun could never complete.
    """
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    text = path.read_text(encoding='utf-8')
    for number, raw in enumerate(text.split('\n'), start=1):
        raw = raw.rstrip('\r').strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
        except Exception as exc:
            if strict:
                raise ValueError(
                    f'{path.name} line {number} is not valid JSON; refusing a partial recovery') from exc
            continue
        if isinstance(item, dict):
            rows.append(item)
        elif strict:
            raise ValueError(f'{path.name} line {number} is not an object; refusing a partial recovery')
    return rows


def _parse_time(value: Any, label: str = 'time') -> datetime:
    """A timezone-aware instant; a value without an offset is read as local time."""
    text = str(value or '').strip()
    if not text:
        raise ValueError(f'{label} is empty; an ISO timestamp is required')
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError as exc:
        raise ValueError(f'{label} is not an ISO timestamp: {text!r}') from exc
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _normalise_time(value: Any) -> str:
    """Canonical form of a boundary so equivalent instants share one recovery key."""
    text = str(value or '').strip()
    if not text:
        return ''
    try:
        parsed = _parse_time(text)
    except ValueError:
        return text
    return parsed.astimezone(timezone.utc).isoformat(timespec='microseconds')


def make_recovery_source_key(memory_id: str, from_time: str, to_time: str) -> str:
    return _legacy_recovery_key(memory_id, _normalise_time(from_time), _normalise_time(to_time))


def _legacy_recovery_key(memory_id, from_time, to_time):
    digest = sha256_hex(f'{memory_id}|{from_time}|{to_time}')[:12]
    return f'p6-s2-recover:{memory_id}:{digest}'


def _review_counts(rows):
    reviews = (pending_review(row) if row.get('kind') == 'update-pending-review' else row for row in rows)
    return recovery_counts(recovery_items(reviews))


def audit_recovery(role_dir: str | Path) -> dict[str, Any]:
    return _review_counts(_read_jsonl(Path(role_dir) / 'experience-memory.jsonl'))


def audit_failures(role_dir: str | Path) -> dict[str, Any]:
    """Audit historical unfixed_draft and update-conflict batches in role_dir."""
    role = Path(role_dir)
    failures = _read_jsonl(role / 'experience-memory-failures.jsonl')
    exp_rows = _read_jsonl(role / 'experience-memory.jsonl')
    recovered_keys = {
        str(r.get('source_key') or '')
        for r in exp_rows
        if r.get('kind') == 'p6-s2-recovery' and r.get('source_key')
    }

    unfixed: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    for item in failures:
        reason = str(item.get('what') or item.get('reason') or '')
        kind = str(item.get('kind') or '')
        if reason == 'unfixed_draft' or kind == 'unfixed_draft' or item.get('dropped'):
            target = str(item.get('id') or item.get('update') or item.get('memory_id') or '')
            covers = item.get('covers') or []
            if isinstance(covers, dict):
                covers = [covers.get('from'), covers.get('to')]
            covers = [str(value) for value in covers if value]
            from_t = covers[0] if covers else str(item.get('from_time') or '')
            to_t = covers[-1] if len(covers) >= 2 else str(item.get('to_time') or from_t)
            skey = make_recovery_source_key(target, from_t, to_t) if target and from_t else ''
            unfixed.append({
                'ts': item.get('time') or item.get('ts'),
                'reason': reason or kind,
                'target_memory_id': target,
                'covers': covers,
                'pos': item.get('pos'),
                'source_key': skey,
                'already_recovered': skey in recovered_keys if skey else False,
            })
        elif 'conflict' in reason or 'conflict' in kind:
            conflicts.append({
                'ts': item.get('time') or item.get('ts'),
                'reason': reason or kind,
                'target_memory_id': item.get('id') or item.get('update') or item.get('memory_id'),
                'covers': item.get('covers'),
            })
    for item in exp_rows:
        if 'conflict' not in str(item.get('kind') or ''):
            continue
        conflicts.append({
            'ts': item.get('time') or item.get('ts'),
            'reason': item.get('kind'),
            'target_memory_id': item.get('memory_id'),
            'covers': item.get('covers'),
            'source_key': item.get('source_key'),
        })
    return {
        'total_failure_rows': len(failures),
        'unfixed_draft_count': len(unfixed),
        'unfixed_drafts': unfixed,
        'conflict_count': len(conflicts),
        'conflicts': conflicts,
        'recovery': _review_counts(exp_rows),
    }


def _load_chat_slice(chat_path: Path, from_time: str, to_time: str) -> list[dict[str, Any]]:
    """Messages inside the inclusive window, compared as instants rather than as strings.

    ``04:00:00+00:00`` and ``12:00:00+08:00`` are the same moment; a string comparison would keep one
    out of a ``11:00+08:00``..``13:00+08:00`` window (P6-S2 review). A timestamp that cannot be parsed
    (or is missing) refuses the batch instead of silently shrinking it (ticket 453).
    """
    start = _parse_time(from_time, '--from-time')
    end = _parse_time(to_time, '--to-time')
    if end < start:
        raise ValueError('--to-time is earlier than --from-time')
    rows: list[dict[str, Any]] = []
    for item in _read_jsonl(chat_path, strict=True):
        raw = item.get('ts') or item.get('time') or item.get('created_at')
        if not raw:
            # Ticket 453: a message that cannot be placed in the window must refuse the batch. Dropping
            # it while still committing the source_key made the loss permanent (a rerun said
            # already_recovered), so a recovery can only commit a slice it can prove complete.
            raise ValueError('a chat message has no timestamp; refusing a partial recovery')
        try:
            stamp = _parse_time(raw, 'message time')
        except ValueError as exc:
            raise ValueError(
                f'message time {raw!r} is not an ISO timestamp; refusing a partial recovery') from exc
        if start <= stamp <= end:
            mid = item.get('message_id') or item.get('id')
            text = readable_chat_text({**item, 'role': item.get('role', 'user'),
                                       'content': item.get('content') or item.get('text')}, mid)
            if isinstance(text, str) and text.strip():
                rows.append({**item, 'content': text.strip()})
    return rows


def _append_jsonl_checked(path: Path, row: dict[str, Any]) -> None:
    """Append one JSONL record while preserving line boundaries and refusing torn tails."""
    newline_prefix = b''
    if path.exists() and path.stat().st_size:
        raw = path.read_bytes()
        if raw.strip():
            lines = [ln for ln in raw.splitlines() if ln.strip()]
            try:
                json.loads(lines[-1].decode('utf-8'))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ValueError(f'corrupted trailing JSONL record in {path}') from exc
            if not raw.endswith(b'\n'):
                newline_prefix = b'\n'
    payload = newline_prefix + (json.dumps(row, ensure_ascii=False) + '\n').encode('utf-8')
    with path.open('ab') as handle:
        handle.write(payload)


def _ensure_external_marker(role: Path, row: dict[str, Any]) -> None:
    path = role / 'experience-memory.jsonl'
    existing = _read_jsonl(path)
    source_key = row.get('source_key')
    if any(item.get('kind') == 'p6-s2-recovery' and item.get('source_key') == source_key
           for item in existing):
        return
    _append_jsonl_checked(path, row)



def recover_slice(
    role_dir: str | Path,
    db_path: str | Path,
    *,
    memory_id: str,
    from_time: str,
    to_time: str,
    draft_text: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Idempotently append a dropped slice to its event story and projection."""
    role, db = Path(role_dir), Path(db_path)
    if not db.is_file():
        raise FileNotFoundError(db)
    key = make_recovery_source_key(memory_id, from_time, to_time)
    legacy = _legacy_recovery_key(memory_id, from_time, to_time)
    marker = {'ts': _now_iso(), 'kind': 'p6-s2-recovery', 'memory_id': memory_id,
              'source_key': key, 'covers': [from_time, to_time]}
    lock = nullcontext() if dry_run else write_lock(Store(role.parent), role.name)
    with lock:
        with closing(connect_readonly(db, timeout=30) if dry_run else sqlite3.connect(db, timeout=30)) as conn, conn:
            if not dry_run:
                brain_writer.ensure_schema(conn)
                brain_events.ensure_schema(conn)
            conn.execute('BEGIN' if dry_run else 'BEGIN IMMEDIATE')
            # Repair a missing marker even after the original chat has been archived.
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='experience_recoveries'").fetchone():
                found = conn.execute('SELECT event_id,stage_id FROM experience_recoveries WHERE source_key IN (?,?)',
                                     (key, legacy)).fetchone()
                if found:
                    marker.update(event_id=found[0], stage_id=found[1])
                    if not dry_run:
                        _ensure_external_marker(role, marker)
                    return {'status': 'already_recovered', **marker}

            messages = _load_chat_slice(role / 'chat.jsonl', from_time, to_time)
            summary = (draft_text or '').strip() or '\n'.join(
                f"{m.get('role', 'user')}: {m['content']}" for m in messages)
            if not summary:
                return {'status': 'no_messages', 'memory_id': memory_id, 'source_key': key}
            if contains_secret(summary, *(m['content'] for m in messages)):
                raise ValueError('recovery contains sensitive content')
            mem = conn.execute(f'SELECT body FROM memories m WHERE id=? AND {ACTIVE_MEMORY_SQL}', (memory_id,)).fetchone()
            if mem is None:
                return {'status': 'target_missing', 'memory_id': memory_id, 'source_key': key}
            events = brain_events.read_rows(conn, 'events', memory_id=memory_id)
            if not events:
                return {'status': 'event_missing', 'memory_id': memory_id, 'source_key': key}
            event, = events
            eid = event['event_id']
            if conn.execute('SELECT 1 FROM sidecar_state WHERE memory_id=? AND locked', (memory_id,)).fetchone():
                return {'status': 'target_locked', 'memory_id': memory_id, 'event_id': eid, 'source_key': key}
            ids = [str(mid) for m in messages if (mid := m.get('message_id') or m.get('id')) is not None]
            sid = 'st-' + sha256_hex(key)[:12]
            marker.update(event_id=eid, stage_id=sid, message_count=len(messages))
            brain_writer.verify_trusted_digest(conn)
            if dry_run:
                return {'status': 'would_recover', **marker, 'message_ids': ids,
                        'preserves_existing_story': True, 'story_append': summary}

            def append(text):
                return '\n\n'.join(filter(None, ((text or '').rstrip(), summary)))

            conn.execute('INSERT INTO experience_recoveries(source_key,memory_id,event_id,stage_id,created_at) '
                         'VALUES(?,?,?,?,?)', (key, memory_id, eid, sid, marker['ts']))
            brain_writer.apply_update_memory(conn, memory_id, {'body': append(mem[0])}, state='pending',
                                             archive_body=event.get('story'), event_id=eid,
                                             operation_reason=f'p6-s2-recover:{from_time}..{to_time}')
            brain_events.upsert_stage(conn, {
                'stage_id': sid, 'event_id': eid, 'at': to_time, 'saved_at': marker['ts'],
                'state': 'committed', 'text': summary, 'source_key': key,
                'source': {'type': 'p6-s2-recovery', 'from_time': from_time, 'to_time': to_time, 'message_ids': ids},
            }, commit=False, ensure=False)
            count, = conn.execute("SELECT count(*) FROM event_stages WHERE event_id=? AND state='committed'", (eid,)).fetchone()
            event.update(stage_count=count, story=append(event.get('story')), last_saved_at=marker['ts'])
            for field, pick in (('first_at', min), ('last_at', max)):
                previous = event.get(field)
                if not event_clock_time(previous) or pick(previous, to_time, key=event_clock_time) == to_time:
                    event[field], event[field + '_known'] = to_time, True
            if event.get('story_source') != 'panel':
                event['story_source'] = 'p6-s2-recovery'
            event['story_coverage'] = [*(event.get('story_coverage') or []), sid]
            brain_events.upsert_event(conn, event, commit=False, ensure=False)
            brain_events.append_ledger(conn, 'stage-evidence', {
                'at': marker['ts'], 'event_id': eid, 'stage_id': sid, 'memory_id': memory_id,
                'source_key': key, 'message_ids': ids, 'evidence': [{'kind': 'chat', 'message_id': mid} for mid in ids],
            })
            start, = conn.execute('SELECT COALESCE(MAX(ord), -1) + 1 FROM quotes WHERE memory_id=?', (memory_id,)).fetchone()
            quotes = (m['content'] for m in messages if m.get('role') == 'user')
            conn.executemany("INSERT INTO quotes(memory_id,ord,speaker,text) VALUES(?,?,'user',?)",
                             ((memory_id, i, text) for i, text in enumerate(quotes, start)))
            brain_writer.apply_digest(conn)
        _ensure_external_marker(role, marker)
    return {'status': 'recovered', **marker}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='P6-S2 historical failure audit & idempotent recovery')
    parser.add_argument('--role-dir', required=True)
    parser.add_argument('--db-path', default=None)
    parser.add_argument('--audit', action='store_true')
    parser.add_argument('--recover', action='store_true')
    parser.add_argument('--memory-id', default=None)
    parser.add_argument('--from-time', default=None)
    parser.add_argument('--to-time', default=None)
    parser.add_argument('--draft-file', default=None)
    parser.add_argument('--apply', action='store_true', help='Actually write changes (default is dry-run)')
    args = parser.parse_args(argv)

    if args.audit:
        print(json.dumps(audit_failures(args.role_dir), ensure_ascii=False, indent=2))
        return 0
    if args.recover:
        if not (args.memory_id and args.from_time and args.to_time):
            parser.error('--recover requires --memory-id, --from-time, and --to-time')
        db_path = args.db_path or str(Path(args.role_dir) / 'brain.db')
        draft = Path(args.draft_file).read_text(encoding='utf-8') if args.draft_file else None
        res = recover_slice(
            args.role_dir,
            db_path,
            memory_id=args.memory_id,
            from_time=args.from_time,
            to_time=args.to_time,
            draft_text=draft,
            dry_run=not args.apply,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    parser.print_help()
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
