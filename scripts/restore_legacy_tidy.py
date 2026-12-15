#!/usr/bin/env python3
"""Standalone recovery utility for legacy desktop_tidy_runs.jsonl records.

After P6 v7 C2 retires the legacy desktop_tidy tool and HTTP route, any previously
executed tidy runs remain on disk in `data/<role>/desktop_tidy_runs.jsonl` (and
`data/<role>/desktop_tidy_trash/<tidy_id>/`). This script inspects those records
and restores moved/trashed files without overwriting existing files. If the result
shows desktop_icon_snapshot_to_restore, restore those positions separately with
the existing restore_desktop_layout tool using that snapshot ID.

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
    except FileNotFoundError:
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


def _plain_path(root: Path, relative: str) -> Path:
    path = Path(relative)
    if not root.is_absolute() or not path.parts or path.anchor or any(
        part == '..' or ':' in part for part in path.parts
    ):
        raise ValueError('Expected a relative file path inside the recorded folder.')
    target = root / path
    if any(_is_link(part) for part in (target, *target.parents)):
        raise ValueError('A file or directory is now a link or junction.')
    return target


def _record_paths(item: dict, folder: Path, trash_base: Path | None) -> tuple[Path, Path]:
    source = _plain_path(folder, item['source'])
    if item.get('action') != 'trash':
        return source, _plain_path(folder, item['destination'])
    if trash_base is None:
        raise ValueError('No valid trash directory for this run.')
    current = _plain_path(trash_base, item['source'])
    if Path(item.get('trash_path') or '') != current:
        raise ValueError('Recorded trash location does not match the run directory.')
    return source, current


def _same_original_link(current: Path, original: Path, fingerprint) -> bool:
    return (os.name != 'nt' and current != original and _matches_file(original, fingerprint)
            and current.samefile(original))


def _move_without_overwrite(source: Path, target: Path, fingerprint):
    if _same_original_link(source, target, fingerprint) and _matches_file(source, fingerprint):
        # A prior POSIX link succeeded, but removing the old name did not.
        source.unlink()
    elif os.name == 'nt':
        os.rename(source, target)
    else:
        os.link(source, target)
        source.unlink()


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


def _reconcile_planned(record: dict, folder_root: Path, trash_base: Path | None) -> tuple[list[dict], list[dict]]:
    moved = [dict(item) for item in (record.get('moved') or [])]
    seen = {str(item.get('source', '')).casefold() for item in (*moved, *(record.get('skipped') or []))}
    conflicts = []
    for entry in record.get('planned_moves') or []:
        src_rel = entry.get('source', '')
        if not src_rel or src_rel.casefold() in seen:
            continue
        expected_fp = entry.get('fingerprint')
        try:
            src_abs, dst_abs = _record_paths(entry, folder_root, trash_base)
            if _matches_file(src_abs, expected_fp) and not (
                _matches_file(dst_abs, expected_fp) and _same_original_link(dst_abs, src_abs, expected_fp)
            ):
                continue
            if not _matches_file(dst_abs, expected_fp):
                raise ValueError('Unrecorded move cannot be verified; file left untouched.')
        except (KeyError, OSError, ValueError) as exc:
            conflicts.append({'source': src_rel, 'destination': entry.get('destination', ''), 'reason': str(exc)})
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

    trash_base = Path(record.get('trash_base') or '')
    permitted_trash = (runs_path.absolute().parent / 'desktop_tidy_trash', folder_root / '.veil-tidy-trash')
    if (trash_base.name != record['tidy_id']
            or trash_base.parent.resolve() not in {path.resolve() for path in permitted_trash}):
        trash_base = None
    moved, wal_conflicts = _reconcile_planned(record, folder_root, trash_base)
    record['moved'] = moved

    restored, already_restored, conflicts, missing = [], [], list(wal_conflicts), []
    # A preview maps each virtually moved file back to its unchanged on-disk path.
    preview_paths: dict[Path, Path | None] = {}
    for item in reversed(moved):
        if item.get('restored'):
            already_restored.append({'source': item['source'], 'destination': item['destination']})
            continue
        try:
            src_abs, cur_abs = _record_paths(item, folder_root, trash_base)
        except (KeyError, OSError, ValueError) as exc:
            conflicts.append({'source': item['source'], 'destination': item['destination'], 'reason': str(exc)})
            continue
        current = preview_paths.get(cur_abs, cur_abs)
        original = preview_paths.get(src_abs, src_abs)
        if current is None or not current.exists():
            if original is not None and _matches_file(original, item.get('fingerprint')):
                if apply:
                    item['restored'] = True
                already_restored.append({'source': item['source'], 'destination': item['destination']})
                continue
            missing.append({'source': item['source'], 'destination': item['destination'], 'reason': 'File missing at current location.'})
            continue
        if _is_link(current) or not current.is_file():
            conflicts.append({'source': item['source'], 'destination': item['destination'], 'reason': 'Current target is not a regular file.'})
            continue
        expected_fp = item.get('fingerprint')
        if expected_fp is not None:
            try:
                actual_fp = _fingerprint(current)
            except OSError as exc:
                conflicts.append({'source': item['source'], 'destination': item['destination'], 'reason': str(exc)})
                continue
            if actual_fp != expected_fp:
                conflicts.append({'source': item['source'], 'destination': item['destination'], 'reason': 'File changed after move; left untouched.'})
                continue
        try:
            if original is not None and (original.exists() or original.is_symlink()) and (
                src_abs == cur_abs or not _same_original_link(current, original, expected_fp)
            ):
                raise ValueError('Original path already exists; not overwritten.')
        except (OSError, ValueError) as exc:
            conflicts.append({'source': item['source'], 'destination': item['destination'], 'reason': str(exc)})
            continue
        if apply:
            try:
                src_abs.parent.mkdir(parents=True, exist_ok=True)
                src_abs, cur_abs = _record_paths(item, folder_root, trash_base)
                _move_without_overwrite(cur_abs, src_abs, expected_fp)
            except (OSError, ValueError) as exc:
                conflicts.append({'source': item['source'], 'destination': item['destination'], 'reason': f'Move failed: {exc}'})
                continue
            item['restored'] = True
        else:
            preview_paths[cur_abs] = None
            preview_paths[src_abs] = current
        restored.append({'source': item['source'], 'destination': item['destination'], 'from': str(cur_abs), 'to': str(src_abs)})

    incomplete = bool(conflicts or missing)
    previous_icons = (record.get('revert') or {}).get('icon_restore')
    snapshot = record.get('icon_snapshot_id') if record.get('folder') == 'desktop' else None
    if apply:
        record['revert'] = {
            'time': _now_iso(),
            'restored': [{'source': r['source'], 'destination': r['destination']} for r in restored],
            'already_restored': already_restored,
            'conflicts': conflicts,
            'missing': missing,
            'complete': not incomplete,
            **({'icon_restore': previous_icons} if previous_icons else {}),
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
        **({'desktop_icon_snapshot_to_restore': snapshot}
           if snapshot and not incomplete and (previous_icons or {}).get('status') != 'success' else {}),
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
