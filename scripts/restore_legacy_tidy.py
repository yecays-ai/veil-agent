#!/usr/bin/env python3
"""Standalone recovery utility for legacy desktop_tidy_runs.jsonl records.

After P6 v7 C2 retires the legacy desktop_tidy tool and HTTP route, any previously
executed tidy runs remain on disk in `data/<role>/desktop_tidy_runs.jsonl` (and
`data/<role>/desktop_tidy_trash/<tidy_id>/`). This script inspects those records
and restores moved/trashed files safely without overwriting existing files.

Usage:
  python scripts/restore_legacy_tidy.py --role peter --list
  python scripts/restore_legacy_tidy.py --role peter --latest --dry-run
  python scripts/restore_legacy_tidy.py --role peter --tidy-id tidy-... --apply
  python scripts/restore_legacy_tidy.py --runs-path /path/to/desktop_tidy_runs.jsonl --latest --apply
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import stat
import sys


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _is_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
    )


def _fingerprint(path: Path) -> list[int]:
    st = path.stat()
    return [int(st.st_size), int(st.st_mtime_ns), int(getattr(st, 'st_ino', 0))]


def _matches_file(path: Path, expected) -> bool:
    try:
        return expected is not None and path.is_file() and _fingerprint(path) == expected
    except OSError:
        return False


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except ValueError:
        return False


def _prune_empty_parents(start_dir: Path, stop_root: Path) -> None:
    cur = start_dir
    stop_resolved = stop_root.resolve(strict=False)
    while True:
        try:
            resolved = cur.resolve(strict=False)
            if resolved == stop_resolved:
                break
            resolved.relative_to(stop_resolved)
        except ValueError:
            break
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def load_runs(runs_path: Path) -> list[dict]:
    if not runs_path.exists():
        return []
    rows = []
    for raw in runs_path.read_text(encoding='utf-8').split('\n'):
        line = raw.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get('tidy_id'):
            rows.append(row)
    return rows


def save_runs(runs_path: Path, rows: list[dict]) -> None:
    runs_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = runs_path.with_suffix('.jsonl.tmp')
    content = '\n'.join(json.dumps(row, ensure_ascii=False) for row in rows)
    if content:
        content += '\n'
    tmp.write_text(content, encoding='utf-8')
    os.replace(tmp, runs_path)


def has_pending_items(row: dict) -> bool:
    status = row.get('status')
    if status in ('doing', 'partial_save_error', 'reverted_partial'):
        return True
    moved = row.get('moved') or []
    return any(not item.get('restored') for item in moved)


def _reconcile_planned(record: dict, folder_root: Path) -> tuple[list[dict], list[dict]]:
    moved = [dict(item) for item in (record.get('moved') or [])]
    seen = {str(item.get('source', '')).casefold() for item in (*moved, *(record.get('skipped') or []))}
    conflicts = []
    for entry in record.get('planned_moves') or []:
        src_rel = entry.get('source', '')
        if not src_rel or src_rel.casefold() in seen:
            continue
        expected_fp = entry.get('fingerprint')
        src_abs = folder_root.joinpath(*src_rel.split('/'))
        if _is_within(src_abs, folder_root) and _matches_file(src_abs, expected_fp):
            continue
        is_trash = entry.get('action') == 'trash' and entry.get('trash_path')
        dst_abs = Path(entry['trash_path']) if is_trash else folder_root.joinpath(*entry['destination'].split('/'))
        if not dst_abs.is_file() or _is_link(dst_abs):
            conflicts.append({
                'source': src_rel,
                'destination': entry.get('destination', ''),
                'reason': 'Unrecorded move cannot be verified at original or target path; skipped.',
            })
            continue
        if expected_fp is not None:
            try:
                actual_fp = _fingerprint(dst_abs)
            except OSError as exc:
                conflicts.append({'source': src_rel, 'destination': entry.get('destination', ''), 'reason': str(exc)})
                continue
            if actual_fp != expected_fp:
                conflicts.append({
                    'source': src_rel,
                    'destination': entry.get('destination', ''),
                    'reason': 'Target file changed after move; left untouched.',
                })
                continue
        moved.append({
            'source': src_rel,
            'destination': entry.get('destination', ''),
            'action': entry.get('action', 'move'),
            'trash_path': entry.get('trash_path', ''),
            'fingerprint': expected_fp,
            'restored': False,
            'recovered_from_wal': True,
        })
        seen.add(src_rel.casefold())
    return moved, conflicts


def restore_run(runs_path: Path, *, tidy_id: str = '', apply: bool = False) -> dict:
    """Inspect or restore one legacy desktop_tidy run without overwriting existing files."""
    rows = load_runs(runs_path)
    if not rows:
        return {'ok': False, 'error': f'No legacy tidy records found in {runs_path}.'}

    target_idx = None
    if tidy_id:
        for idx, row in enumerate(rows):
            if row.get('tidy_id') == tidy_id:
                target_idx = idx
                break
        if target_idx is None:
            return {'ok': False, 'error': f'Legacy tidy run not found: {tidy_id}'}
    else:
        for idx in range(len(rows) - 1, -1, -1):
            if has_pending_items(rows[idx]):
                target_idx = idx
                break
        if target_idx is None:
            target_idx = len(rows) - 1

    record = dict(rows[target_idx])
    folder_root_raw = record.get('folder_root')
    if not folder_root_raw:
        return {'ok': False, 'error': f'Record {record["tidy_id"]} has no folder_root.'}
    folder_root = Path(folder_root_raw)
    if not folder_root.exists() or not folder_root.is_dir():
        return {'ok': False, 'error': f'Original folder does not exist: {folder_root}'}

    moved, wal_conflicts = _reconcile_planned(record, folder_root)
    record['moved'] = moved
    trash_stop = Path(record['trash_base']).parent if record.get('trash_base') else None

    restored, already_restored, conflicts, missing = [], [], list(wal_conflicts), []
    for item in reversed(moved):
        if item.get('restored'):
            already_restored.append({'source': item['source'], 'destination': item['destination']})
            continue
        src_parts = item['source'].split('/')
        src_abs = folder_root.joinpath(*src_parts)
        if not _is_within(src_abs, folder_root):
            conflicts.append({'source': item['source'], 'destination': item['destination'], 'reason': 'Source escapes folder_root.'})
            continue
        is_trash = item.get('action') == 'trash' and item.get('trash_path')
        cur_abs = Path(item['trash_path']) if is_trash else folder_root.joinpath(*item['destination'].split('/'))
        if not is_trash and not _is_within(cur_abs, folder_root):
            conflicts.append({'source': item['source'], 'destination': item['destination'], 'reason': 'Target escapes folder_root.'})
            continue
        if not cur_abs.exists():
            if _matches_file(src_abs, item.get('fingerprint')):
                if apply:
                    item['restored'] = True
                already_restored.append({'source': item['source'], 'destination': item['destination']})
                continue
            missing.append({'source': item['source'], 'destination': item['destination'], 'reason': 'File missing at current location.'})
            continue
        if _is_link(cur_abs) or not cur_abs.is_file():
            conflicts.append({'source': item['source'], 'destination': item['destination'], 'reason': 'Current target is not a regular file.'})
            continue
        expected_fp = item.get('fingerprint')
        if expected_fp is not None:
            try:
                actual_fp = _fingerprint(cur_abs)
            except OSError as exc:
                conflicts.append({'source': item['source'], 'destination': item['destination'], 'reason': str(exc)})
                continue
            if actual_fp != expected_fp:
                conflicts.append({'source': item['source'], 'destination': item['destination'], 'reason': 'File changed after move; left untouched.'})
                continue
        if src_abs.exists() or src_abs.is_symlink():
            conflicts.append({'source': item['source'], 'destination': item['destination'], 'reason': 'Original path already exists; not overwritten.'})
            continue
        if apply:
            try:
                src_abs.parent.mkdir(parents=True, exist_ok=True)
                os.rename(cur_abs, src_abs)
            except OSError as exc:
                conflicts.append({'source': item['source'], 'destination': item['destination'], 'reason': f'Move failed: {exc}'})
                continue
            item['restored'] = True
            if is_trash and trash_stop is not None:
                _prune_empty_parents(cur_abs.parent, trash_stop)
        restored.append({'source': item['source'], 'destination': item['destination'], 'from': str(cur_abs), 'to': str(src_abs)})

    incomplete = bool(conflicts or missing)
    if apply:
        record['revert'] = {
            'time': _now_iso(),
            'restored': [{'source': r['source'], 'destination': r['destination']} for r in restored],
            'already_restored': already_restored,
            'conflicts': conflicts,
            'missing': missing,
            'complete': not incomplete,
        }
        record['status'] = 'reverted_partial' if incomplete else 'reverted'
        rows[target_idx] = record
        save_runs(runs_path, rows)

    return {
        'ok': not incomplete,
        'partial': incomplete and bool(restored or already_restored),
        'applied': apply,
        'tidy_id': record['tidy_id'],
        'folder_root': str(folder_root),
        'restored': restored,
        'already_restored': already_restored,
        'conflicts': conflicts,
        'missing': missing,
    }


def _resolve_runs_path(args) -> Path:
    if args.runs_path:
        return Path(args.runs_path)
    return Path(args.data_dir) / args.role / 'desktop_tidy_runs.jsonl'


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Inspect and restore legacy VEIL desktop_tidy runs.')
    parser.add_argument('--runs-path', help='Explicit path to desktop_tidy_runs.jsonl.')
    parser.add_argument('--data-dir', default='data', help='VEIL data directory (default: data).')
    parser.add_argument('--role', default='peter', help='Character/role id (default: peter).')
    parser.add_argument('--list', action='store_true', dest='list_only', help='List legacy tidy runs.')
    parser.add_argument('--tidy-id', default='', help='Exact tidy_id to inspect or restore.')
    parser.add_argument('--latest', action='store_true', help='Target the latest revertible run.')
    parser.add_argument('--apply', action='store_true', help='Actually move files back (default is dry-run).')
    parser.add_argument('--dry-run', action='store_true', help='Preview without changing any files.')
    args = parser.parse_args(argv)

    runs_path = _resolve_runs_path(args)
    if args.list_only:
        rows = load_runs(runs_path)
        if not rows:
            print(f'No legacy tidy records found at {runs_path}')
            return 0
        for row in reversed(rows):
            moved = row.get('moved') or []
            pending = sum(1 for item in moved if not item.get('restored'))
            flag = 'REVERTIBLE' if has_pending_items(row) else 'done'
            print(f"{row['tidy_id']}  {row.get('time', '')}  status={row.get('status', '')}  "
                  f"moved={len(moved)}  pending={pending}  [{flag}]  {row.get('summary', '')}")
        return 0

    if not args.tidy_id and not args.latest:
        parser.error('Specify --list, --tidy-id <id>, or --latest.')
    result = restore_run(runs_path, tidy_id=args.tidy_id, apply=bool(args.apply and not args.dry_run))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get('ok') else 1


if __name__ == '__main__':
    sys.exit(main())
