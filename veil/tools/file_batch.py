"""Generic fixed-plan per-file batch move/trash engine with single-use approval and crash-safe revert.

Design constraints:
- Reuses existing single-use approvals (`uses=1`) over one fixed, fully displayed per-file list.
- Same-volume atomic move only (`os.rename`); on failure, stops in place without copy+delete.
- Write-ahead log persists the full `planned_moves` (with source fingerprints) BEFORE moving any file.
- Revert reconciles both recorded `moved` items AND unrecorded `planned_moves` on disk (recovering
  from crashes or mid-run log-save failures), never overwrites a new file at the original path,
  and never reports full success when conflicts or missing files remain.
"""
from datetime import datetime
import errno
import json
import os
from pathlib import Path
import uuid

from veil.core.agent_types import identity_text
from veil.tools import approvals
from veil.tools.desktop_files import (
    _RESERVED,
    _SENSITIVE_EXTENSIONS,
    _SENSITIVE_NAME,
    _is_link,
)

MAX_MOVES_PER_PLAN = 25


def _now_iso():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def file_fingerprint(path: Path):
    st = path.stat()
    return [int(st.st_size), int(st.st_mtime_ns), int(getattr(st, 'st_ino', 0))]


def matches_file(path: Path, fingerprint):
    try:
        return fingerprint is not None and path.is_file() and file_fingerprint(path) == fingerprint
    except OSError:
        return False


def clean_rel_parts(raw):
    if not isinstance(raw, str):
        return None, '路径必须是字符串。'
    text = raw.strip().replace('\\', '/')
    if not text:
        return None, '路径不能为空。'
    if text.startswith('/') or ':' in text:
        return None, f'不允许绝对路径或盘符：{raw}'
    parts = [p for p in text.split('/') if p]
    if not parts:
        return None, '路径不能为空。'
    for part in parts:
        if part in ('.', '..'):
            return None, f'路径不能包含 . 或 ..：{raw}'
        if part.rstrip(' .').upper() in _RESERVED:
            return None, f'包含 Windows 保留名称：{part}'
        if any(ch in part for ch in '<>:"|?*'):
            return None, f'路径包含非法字符：{part}'
    return parts, None


def is_sensitive_path(parts):
    for part in parts:
        if part.startswith('.'):
            return True
        if _SENSITIVE_NAME.search(part):
            return True
    suffix = Path(parts[-1]).suffix.casefold()
    if suffix in _SENSITIVE_EXTENSIONS:
        return True
    return False


def has_symlink_ancestor(root: Path, parts):
    current = root
    if _is_link(current):
        return True
    for part in parts:
        current = current / part
        if current.exists() or current.is_symlink():
            if _is_link(current):
                return True
    return False


def is_within(path: Path, root: Path):
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except ValueError:
        return False


def check_path_boundary(root: Path, rel_parts):
    """Re-verify right before an actual move that neither root nor any ancestor is a link/junction and path stays inside root."""
    # Walk up from root to the nearest existing directory to ensure neither root nor its existing parents are links/junctions.
    cur = root
    while True:
        if cur.exists() or cur.is_symlink():
            if _is_link(cur):
                return f'根目录已成为符号链接/联接，已停止：{cur}'
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    if (root.exists() or root.is_symlink()) and has_symlink_ancestor(root, rel_parts):
        return f'路径包含符号链接或联接，已拒绝：{"/".join(rel_parts)}'
    target = root.joinpath(*rel_parts)
    if not is_within(target, root):
        return f'路径已越出允许目录范围：{"/".join(rel_parts)}'
    return None


def same_volume(path_a: Path, path_b: Path):
    """Best-effort check whether two paths live on the same volume/drive."""
    a_res = path_a.resolve(strict=False)
    b_res = path_b.resolve(strict=False)
    if os.name == 'nt':
        return a_res.drive.casefold() == b_res.drive.casefold()
    try:
        return a_res.stat().st_dev == b_res.stat().st_dev
    except OSError:
        return True


def same_volume_move(src: Path, dst: Path):
    """Same-volume move only via os.rename. Never falls back to copy+delete; leaves src in place on failure."""
    if dst.exists() or dst.is_symlink():
        raise FileExistsError(f'目标位置已存在：{dst}')
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(src, dst)
    except OSError as exc:
        if getattr(exc, 'errno', None) == errno.EXDEV or getattr(exc, 'winerror', None) == 17:
            raise OSError(f'跨盘移动不支持（首版仅同盘移动，源文件已停在原处）：{src} -> {dst}') from exc
        raise


def prune_empty_parents(start_dir: Path, stop_root: Path):
    cur = start_dir
    stop_resolved = stop_root.resolve(strict=False)
    while True:
        try:
            if cur.resolve(strict=False) == stop_resolved:
                break
            cur.resolve(strict=False).relative_to(stop_resolved)
        except ValueError:
            break
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def format_plan_prompt(folder_label, summary, canonical_moves, cfg=None):
    move_count = sum(1 for item in canonical_moves if item['action'] == 'move')
    trash_count = sum(1 for item in canonical_moves if item['action'] == 'trash')
    header = f'{{character_name}} 想整理 {folder_label}（共 {len(canonical_moves)} 项：移动 {move_count}，移入回收目录 {trash_count}）'
    if summary:
        header += f'：{summary}'
    lines = [identity_text(header, cfg), '完整清单如下（逐项固定，审批后新增或被修改的文件不会动）：']
    for idx, item in enumerate(canonical_moves, 1):
        if item['action'] == 'trash':
            lines.append(f'  {idx}. [移入回收目录] {item["source"]} -> {item["trash_path"]}')
        else:
            lines.append(f'  {idx}. [移动] {item["source"]} -> {item["destination"]}')
    lines.append('只批准这一次。整理后可凭整理编号要求撤回，原处有新文件时不会覆盖。')
    lines.append('同意按这份固定清单执行吗？y/N ')
    return '\n'.join(lines)


class FileBatchExecutor:
    """Reusable fixed-plan per-file executor with write-ahead persistence and crash-safe revert."""

    def __init__(self, *, runs_path=None, trash_root=None, cfg=None, id_prefix='batch', op_name='file_batch_apply'):
        self.runs_path = Path(runs_path) if runs_path else None
        self.trash_root = Path(trash_root) if trash_root else None
        self.cfg = cfg
        self.id_prefix = id_prefix
        self.op_name = op_name

    def load_runs(self):
        if not self.runs_path or not self.runs_path.exists():
            return []
        rows = []
        for line in self.runs_path.read_text(encoding='utf-8').split('\n'):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                if isinstance(row, dict) and row.get('tidy_id'):
                    rows.append(row)
            except json.JSONDecodeError:
                continue
        return rows

    def save_runs(self, rows):
        if not self.runs_path:
            return
        self.runs_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.runs_path.with_suffix('.jsonl.tmp')
        content = '\n'.join(json.dumps(row, ensure_ascii=False) for row in rows)
        if content:
            content += '\n'
        tmp.write_text(content, encoding='utf-8')
        os.replace(tmp, self.runs_path)

    def upsert_run(self, record):
        rows = self.load_runs()
        for idx, row in enumerate(rows):
            if row.get('tidy_id') == record['tidy_id']:
                rows[idx] = record
                self.save_runs(rows)
                return
        rows.append(record)
        self.save_runs(rows)

    def list_runs(self, limit=20):
        rows = self.load_runs()
        return list(reversed(rows[-max(1, int(limit)):]))

    def resolve_trash_base(self, folder_root: Path, run_id: str):
        """Prefer configured trash_root when on the same volume; otherwise use same-volume folder trash."""
        if self.trash_root is not None and same_volume(folder_root, self.trash_root):
            return self.trash_root / run_id
        return folder_root / '.veil-tidy-trash' / run_id

    def validate_plan(self, folder_root: Path, raw_moves):
        if folder_root is None or not folder_root.exists() or not folder_root.is_dir():
            return None, None, '目标目录不存在。'
        if not isinstance(raw_moves, list) or not raw_moves:
            return None, None, 'moves 必须是非空数组，逐项写清 source 与 destination/action。'
        if len(raw_moves) > MAX_MOVES_PER_PLAN:
            return None, None, f'单次整理清单最多 {MAX_MOVES_PER_PLAN} 项（确保审批卡完整展示每一项），请分批提交。'

        canonical = []
        fingerprints = {}
        seen_sources = set()
        seen_destinations = set()

        for idx, item in enumerate(raw_moves, 1):
            if not isinstance(item, dict):
                return None, None, f'第 {idx} 项格式无效。'
            action = item.get('action') or 'move'
            if action not in ('move', 'trash'):
                return None, None, f'第 {idx} 项 action 无效：{action}（仅支持 move 或 trash）。'

            src_parts, err = clean_rel_parts(item.get('source'))
            if err:
                return None, None, f'第 {idx} 项 source 无效：{err}'
            if is_sensitive_path(src_parts):
                return None, None, f'第 {idx} 项涉及敏感/隐藏文件，已拒绝：{item.get("source")}'
            if has_symlink_ancestor(folder_root, src_parts):
                return None, None, f'第 {idx} 项包含符号链接，已拒绝：{item.get("source")}'

            src_rel = '/'.join(src_parts)
            src_key = src_rel.casefold()
            if src_key in seen_sources:
                return None, None, f'清单中存在重复 source：{src_rel}'
            seen_sources.add(src_key)

            src_abs = folder_root.joinpath(*src_parts)
            if not is_within(src_abs, folder_root):
                return None, None, f'第 {idx} 项越界：{src_rel}'
            if not src_abs.exists():
                return None, None, f'第 {idx} 项源文件不存在：{src_rel}'
            if src_abs.is_dir() or not src_abs.is_file():
                return None, None, (
                    f'第 {idx} 项是目录而非普通文件：{src_rel}。'
                    '固定清单仅支持逐文件操作（防止审批后目录内新增文件被一并搬走），请先列出其中文件再逐项提交。'
                )

            fingerprints[src_rel] = file_fingerprint(src_abs)

            if action == 'move':
                dst_parts, err = clean_rel_parts(item.get('destination'))
                if err:
                    return None, None, f'第 {idx} 项 destination 无效：{err}'
                if is_sensitive_path(dst_parts):
                    return None, None, f'第 {idx} 项目标路径涉及敏感/隐藏名称，已拒绝：{item.get("destination")}'
                if has_symlink_ancestor(folder_root, dst_parts):
                    return None, None, f'第 {idx} 项目标路径包含符号链接，已拒绝：{item.get("destination")}'
                dst_rel = '/'.join(dst_parts)
                dst_key = dst_rel.casefold()
                if dst_key == src_key:
                    return None, None, f'第 {idx} 项 source 与 destination 相同：{src_rel}'
                if dst_key in seen_destinations:
                    return None, None, f'清单中存在重复 destination：{dst_rel}'
                dst_abs = folder_root.joinpath(*dst_parts)
                if not is_within(dst_abs, folder_root):
                    return None, None, f'第 {idx} 项目标越界：{dst_rel}'
                seen_destinations.add(dst_key)
                canonical.append({'source': src_rel, 'destination': dst_rel, 'action': 'move'})
            else:
                canonical.append({'source': src_rel, 'destination': f'trash/{src_rel}', 'action': 'trash'})

        return canonical, fingerprints, None

    def apply(self, *, folder_label, folder_root: Path, raw_moves, summary='', approval=input,
              should_stop=None, before_move_hook=None, prompt_builder=None, owns_trash=None):
        """Approve once (uses=1) over the fixed list, write-ahead log, and execute same-volume moves."""
        canonical_moves, fingerprints, err = self.validate_plan(folder_root, raw_moves)
        if err:
            return None, '被拒绝', err

        run_id = f'{self.id_prefix}-{datetime.now().strftime("%Y%m%d-%H%M%S")}-{uuid.uuid4().hex[:6]}'
        trash_base = self.resolve_trash_base(folder_root, run_id)
        planned_entries = [
            {**item, 'fingerprint': fingerprints[item['source']],
             'trash_path': str(trash_base / item['source']) if item['action'] == 'trash' else ''}
            for item in canonical_moves
        ]
        scope = {'op': self.op_name, 'folder': folder_label, 'moves': canonical_moves}
        short_summary = summary or f'整理 {folder_label}（共 {len(canonical_moves)} 项）'
        prompt = (prompt_builder(folder_label, summary, canonical_moves, self.cfg)
                  if callable(prompt_builder)
                  else format_plan_prompt(f"{folder_label}（{folder_root}）", summary, planned_entries, self.cfg))
        denied_msg = '{user_name} 没有批准这份固定文件清单，未改动任何文件。'

        owned_trash_only = callable(owns_trash) and all(
            item['action'] == 'trash' and owns_trash(folder_label, item['source']) for item in canonical_moves)
        if not owned_trash_only:
            grant = approvals.ask_now(
                approval,
                kind='action',
                summary=short_summary,
                scope=scope,
                should_stop=should_stop,
                prompt=prompt,
            )
            if grant.status != approvals.STATUS_APPROVED:
                return None, '被拒绝', approvals.refusal_text(grant.reason, self.cfg, denied_text=denied_msg)
            try:
                approvals.consume(grant, expected_kind='action', expected_scope=scope, should_stop=should_stop)
            except approvals.ApprovalDenied as exc:
                return None, '被拒绝', approvals.refusal_text(exc.reason, self.cfg, denied_text=denied_msg)

        extra_meta = {}
        if callable(before_move_hook):
            extra_meta = before_move_hook(run_id) or {}

        moved = []
        skipped = []
        record = {
            'tidy_id': run_id,
            'execution_task_id': approvals.current_execution_task(),
            'status': 'doing',
            'time': _now_iso(),
            'folder': folder_label,
            'folder_root': str(folder_root),
            'trash_base': str(trash_base),
            'summary': short_summary,
            'planned_moves': planned_entries,
            'moved': moved,
            'skipped': skipped,
            'revert': None,
            **extra_meta,
        }

        # Write-ahead BEFORE moving any file so crashes or mid-run save errors remain fully revertible.
        try:
            self.upsert_run(record)
        except Exception as exc:
            return None, '出错', f'无法保存操作记录，已中止搬运（未改动任何文件）：{exc}'

        persist_error = ''
        for idx, entry in enumerate(planned_entries):
            if should_stop and should_stop():
                skipped.append({
                    'source': entry['source'],
                    'destination': entry['destination'],
                    'action': entry['action'],
                    'reason': '任务已停止，未执行该项。',
                })
                continue

            src_parts = entry['source'].split('/')
            src_abs = folder_root.joinpath(*src_parts)
            if owned_trash_only and not owns_trash(folder_label, entry['source']):
                skipped.append({'source': entry['source'], 'action': entry['action'],
                                'destination': entry['destination'], 'reason': '文件身份已变，未搬运。'})
                continue
            if entry['action'] == 'trash':
                dst_root = trash_base
                dst_parts = src_parts
                dst_abs = Path(entry['trash_path'])
            else:
                dst_root = folder_root
                dst_parts = entry['destination'].split('/')
                dst_abs = folder_root.joinpath(*dst_parts)

            # Re-verify directory boundary & reparse points right before actual move (TOCTOU junction guard).
            boundary_err = check_path_boundary(folder_root, src_parts) or check_path_boundary(dst_root, dst_parts)
            if boundary_err:
                skipped.append({
                    'source': entry['source'],
                    'destination': entry['destination'],
                    'action': entry['action'],
                    'reason': f'目录边界校验未通过，已停止搬运：{boundary_err}',
                })
                continue

            if not src_abs.exists():
                skipped.append({
                    'source': entry['source'],
                    'destination': entry['destination'],
                    'action': entry['action'],
                    'reason': '源文件已不存在。',
                })
                continue
            if _is_link(src_abs) or not src_abs.is_file():
                skipped.append({
                    'source': entry['source'],
                    'destination': entry['destination'],
                    'action': entry['action'],
                    'reason': '源文件已不再是普通文件，已跳过。',
                })
                continue
            try:
                if file_fingerprint(src_abs) != entry['fingerprint']:
                    skipped.append({
                        'source': entry['source'],
                        'destination': entry['destination'],
                        'action': entry['action'],
                        'reason': '审批后文件内容或状态已变化，已跳过（请重新确认后再整理）。',
                    })
                    continue
            except OSError as exc:
                skipped.append({
                    'source': entry['source'],
                    'destination': entry['destination'],
                    'action': entry['action'],
                    'reason': f'无法校验文件状态：{exc}',
                })
                continue
            if dst_abs.exists() or dst_abs.is_symlink():
                skipped.append({
                    'source': entry['source'],
                    'destination': entry['destination'],
                    'action': entry['action'],
                    'reason': '目标位置已有文件，未覆盖。',
                })
                continue

            try:
                size = src_abs.stat().st_size
                same_volume_move(src_abs, dst_abs)
            except Exception as exc:
                skipped.append({
                    'source': entry['source'],
                    'destination': entry['destination'],
                    'action': entry['action'],
                    'reason': f'移动失败（源文件保留在原处）：{exc}',
                })
                continue

            moved.append({
                'source': entry['source'],
                'destination': entry['destination'],
                'action': entry['action'],
                'trash_path': entry['trash_path'],
                'fingerprint': entry['fingerprint'],
                'size': size,
                'restored': False,
            })

            try:
                self.upsert_run(record)
            except Exception as exc:
                persist_error = str(exc)
                for rem in planned_entries[idx + 1:]:
                    skipped.append({
                        'source': rem['source'],
                        'destination': rem['destination'],
                        'action': rem['action'],
                        'reason': '因记录保存失败，已停止后续搬运。',
                    })
                break

        record['status'] = 'partial_save_error' if persist_error else 'done' if moved else 'no_moves'
        if not persist_error:
            try:
                self.upsert_run(record)
            except Exception as exc:
                persist_error = str(exc)

        record['_persist_error'] = persist_error
        return record, ('成功' if moved and not persist_error else '出错'), ''

    def _reconcile_unrecorded_moves(self, record, folder_root: Path):
        """Recover files moved on disk before a crash/log-save failure; flag modified targets as conflicts."""
        moved = record.setdefault('moved', [])
        recorded_sources = {item['source'].casefold() for item in [*moved, *record.get('skipped', [])]}
        unverified_conflicts = []
        for entry in record.get('planned_moves') or []:
            src_rel = entry.get('source', '')
            if not src_rel or src_rel.casefold() in recorded_sources:
                continue
            expected_fp = entry.get('fingerprint')
            src_parts = src_rel.split('/')
            if not check_path_boundary(folder_root, src_parts) and matches_file(
                    folder_root.joinpath(*src_parts), expected_fp):
                continue
            trash = entry.get('action') == 'trash' and entry.get('trash_path')
            dst_root = Path(record['trash_base']) if trash else folder_root
            dst_parts = src_parts if trash else entry['destination'].split('/')
            dst_abs = dst_root.joinpath(*dst_parts)
            if check_path_boundary(dst_root, dst_parts) or not dst_abs.is_file():
                unverified_conflicts.append({
                    'source': src_rel,
                    'destination': entry['destination'],
                    'reason': '无法在原位置或目标位置确认原件，未移动任何文件。',
                })
                continue
            if expected_fp is not None:
                try:
                    actual_fp = file_fingerprint(dst_abs)
                except OSError as exc:
                    unverified_conflicts.append({
                        'source': src_rel,
                        'destination': entry['destination'],
                        'reason': f'无法核对目标位置文件身份，已留在原处：{exc}',
                    })
                    continue
                if actual_fp != expected_fp:
                    # Target exists at planned destination but no longer matches the original moved file.
                    # Never silently skip (which would report false success) and never move an unverified file back.
                    unverified_conflicts.append({
                        'source': src_rel,
                        'destination': entry['destination'],
                        'reason': '目标位置文件已被修改或替换，无法确认是当时搬运的原件，已留在原处未搬回。',
                    })
                    continue
            moved.append({
                'source': src_rel,
                'destination': entry['destination'],
                'action': entry.get('action', 'move'),
                'trash_path': entry.get('trash_path', ''),
                'fingerprint': expected_fp,
                'size': dst_abs.stat().st_size,
                'restored': False,
                'recovered_from_wal': True,
            })
            recorded_sources.add(src_rel.casefold())
        return unverified_conflicts

    def revert(self, *, run_id='', folder_resolver=None, after_files_restored_hook=None):
        """Restore files first (including crash-recovered WAL items), never overwriting conflicts."""
        rows = self.load_runs()
        if not rows:
            return None, '出错', '暂无可撤回的操作记录。'

        target_idx = None
        if run_id:
            for idx, row in enumerate(rows):
                if row.get('tidy_id') == run_id:
                    target_idx = idx
                    break
            if target_idx is None:
                return None, '出错', f'未找到记录：{run_id}。'
        else:
            target_idx = len(rows) - 1

        record = rows[target_idx]
        folder = record.get('folder', 'desktop')
        folder_root = (Path(record['folder_root']) if record.get('folder_root')
                       else (folder_resolver(folder) if callable(folder_resolver) else None))
        if folder_root is None or not folder_root.exists():
            return None, '出错', f'找不到原目录：{folder}，无法撤回。'

        # Reconcile any files moved on disk before a crash or mid-run save failure.
        wal_conflicts = self._reconcile_unrecorded_moves(record, folder_root)

        restored = []
        conflicts = list(wal_conflicts)
        missing = []
        already_restored = []
        trash_stop = Path(record['trash_base']).parent if record.get('trash_base') else self.trash_root

        for item in reversed(record.get('moved') or []):
            if item.get('restored'):
                already_restored.append({'source': item['source'], 'destination': item['destination']})
                continue

            src_parts = item['source'].split('/')
            src_abs = folder_root.joinpath(*src_parts)
            if item.get('action') == 'trash' and item.get('trash_path'):
                cur_root = Path(record['trash_base']) if record.get('trash_base') else Path(item['trash_path']).parent
                cur_parts = src_parts
                cur_abs = Path(item['trash_path'])
            else:
                cur_root = folder_root
                cur_parts = item['destination'].split('/')
                cur_abs = folder_root.joinpath(*cur_parts)

            # Re-verify directory boundary & reparse points right before restoring (TOCTOU junction guard).
            boundary_err = check_path_boundary(cur_root, cur_parts) or check_path_boundary(folder_root, src_parts)
            if boundary_err:
                conflicts.append({
                    'source': item['source'],
                    'destination': item['destination'],
                    'reason': f'目录边界校验未通过，已留在原处未搬回：{boundary_err}',
                })
                continue

            if not cur_abs.exists():
                if matches_file(src_abs, item.get('fingerprint')):
                    item['restored'] = True
                    already_restored.append({'source': item['source'], 'destination': item['destination']})
                    continue
                missing.append({
                    'source': item['source'],
                    'destination': item['destination'],
                    'reason': '现位置文件已不存在（可能已被手动移走或删除）。',
                })
                continue

            if _is_link(cur_abs) or not cur_abs.is_file():
                conflicts.append({
                    'source': item['source'],
                    'destination': item['destination'],
                    'reason': '目标位置不再是普通文件，已留在原处未搬回。',
                })
                continue

            expected_fp = item.get('fingerprint')
            if expected_fp is not None:
                try:
                    actual_fp = file_fingerprint(cur_abs)
                except OSError as exc:
                    conflicts.append({
                        'source': item['source'],
                        'destination': item['destination'],
                        'reason': f'无法核对目标位置文件身份，已留在原处：{exc}',
                    })
                    continue
                if actual_fp != expected_fp:
                    conflicts.append({
                        'source': item['source'],
                        'destination': item['destination'],
                        'reason': '目标位置文件已被修改或替换，无法确认是当时搬运的原件，已留在原处未搬回。',
                    })
                    continue

            if src_abs.exists() or src_abs.is_symlink():
                conflicts.append({
                    'source': item['source'],
                    'destination': item['destination'],
                    'reason': '原位置已有新文件，未覆盖。',
                })
                continue

            try:
                same_volume_move(cur_abs, src_abs)
            except Exception as exc:
                conflicts.append({
                    'source': item['source'],
                    'destination': item['destination'],
                    'reason': f'移回失败（保留在现位置）：{exc}',
                })
                continue

            item['restored'] = True
            restored.append({'source': item['source'], 'destination': item['destination']})
            if item.get('action') == 'trash' and trash_stop is not None:
                prune_empty_parents(cur_abs.parent, trash_stop)

        has_incomplete = bool(conflicts or missing)
        previous = record.get('revert') or {}
        icon_restore = previous.get('icon_restore')
        if not has_incomplete and record.get('moved') and callable(after_files_restored_hook) and (
                not icon_restore or icon_restore.get('status') != 'success'):
            icon_restore = (after_files_restored_hook(record) or {}).get('icon_restore')
        has_incomplete |= bool(icon_restore and icon_restore.get('status') != 'success')
        revert_info = {
            'time': _now_iso(),
            'restored': restored,
            'already_restored': already_restored,
            'conflicts': conflicts,
            'missing': missing,
            'complete': not has_incomplete,
            **({'icon_restore': icon_restore} if icon_restore else {}),
        }
        record['revert'] = revert_info
        record['status'] = 'reverted_partial' if has_incomplete else 'reverted'
        rows[target_idx] = record

        persist_error = ''
        try:
            self.save_runs(rows)
        except Exception as exc:
            persist_error = str(exc)

        if persist_error:
            state = '出错'
        elif has_incomplete:
            state = '部分撤回'
        else:
            state = '成功'

        record['_persist_error'] = persist_error
        return record, state, ''
