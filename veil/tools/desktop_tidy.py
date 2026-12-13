"""Desktop tidy closure: fixed-plan approval, file-only moves, write-ahead logging, and conflict-safe revert."""
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
from types import SimpleNamespace
import uuid

from veil.core.agent_types import identity_text
from veil.tools import approvals
from veil.tools.desktop_files import (
    READ_FOLDER_IDS,
    _RESERVED,
    _SENSITIVE_EXTENSIONS,
    _SENSITIVE_NAME,
    _is_link,
    _known_folder,
)

DESKTOP_TIDY_TOOL_NAMES = frozenset({'desktop_tidy_apply', 'desktop_tidy_revert'})
MAX_MOVES_PER_PLAN = 25

DESKTOP_TIDY_TOOL_SCHEMAS = [
    SimpleNamespace(
        name='desktop_tidy_apply',
        description=(
            'Organize files in a Windows user folder (default desktop) using one fixed per-file move/trash list '
            f'(up to {MAX_MOVES_PER_PLAN} files per plan; directories are not moved as a whole). '
            'First scan with desktop_list, then pass exact source -> destination items. '
            'Lan sees the full list and approves once; files added or changed later are skipped. Supports revert.'
        ),
        inputSchema={
            'type': 'object',
            'properties': {
                'folder': {
                    'type': 'string',
                    'enum': sorted(READ_FOLDER_IDS),
                    'description': 'Target user folder. Defaults to desktop.',
                },
                'summary': {
                    'type': 'string',
                    'description': 'Short human-readable summary of this tidy plan.',
                },
                'moves': {
                    'type': 'array',
                    'minItems': 1,
                    'maxItems': MAX_MOVES_PER_PLAN,
                    'items': {
                        'type': 'object',
                        'properties': {
                            'source': {'type': 'string', 'description': 'Relative file path inside the folder.'},
                            'action': {
                                'type': 'string',
                                'enum': ['move', 'trash'],
                                'description': 'move into a subfolder/new name, or trash into the revertible bin.',
                            },
                            'destination': {
                                'type': 'string',
                                'description': 'Relative target file path inside the folder (required when action=move).',
                            },
                        },
                        'required': ['source'],
                        'additionalProperties': False,
                    },
                },
            },
            'required': ['moves'],
            'additionalProperties': False,
        },
    ),
    SimpleNamespace(
        name='desktop_tidy_revert',
        description=(
            'Revert a previous desktop_tidy_apply run: restores files first without overwriting any new file '
            'at the original path, then restores the desktop icon layout snapshot taken for that run.'
        ),
        inputSchema={
            'type': 'object',
            'properties': {
                'tidy_id': {
                    'type': 'string',
                    'description': 'Optional tidy_id to revert. Defaults to the latest tidy run.',
                },
            },
            'additionalProperties': False,
        },
    ),
]


def _now_iso():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _file_fingerprint(path: Path):
    st = path.stat()
    return (int(st.st_size), int(st.st_mtime_ns), int(getattr(st, 'st_ino', 0)))


def _clean_rel_parts(raw):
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


def _is_sensitive_path(parts):
    for part in parts:
        if part.startswith('.'):
            return True
        if _SENSITIVE_NAME.search(part):
            return True
    suffix = Path(parts[-1]).suffix.casefold()
    if suffix in _SENSITIVE_EXTENSIONS:
        return True
    return False


def _has_symlink_ancestor(root: Path, parts):
    current = root
    if _is_link(current):
        return True
    for part in parts:
        current = current / part
        if current.exists() or current.is_symlink():
            if _is_link(current):
                return True
    return False


def _is_within(path: Path, root: Path):
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except ValueError:
        return False


def _safe_move_file(src: Path, dst: Path):
    """Move a single file without overwriting dst; cleans up partial target on cross-volume failure."""
    if dst.exists() or dst.is_symlink():
        raise FileExistsError(f'目标位置已存在：{dst}')
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(src, dst)
        return
    except OSError:
        # Cross-volume fallback: copy with metadata, remove source; clean up partial dst on error.
        try:
            shutil.copy2(str(src), str(dst))
            os.unlink(src)
        except Exception:
            try:
                if dst.exists() and not dst.is_dir():
                    dst.unlink()
            except OSError:
                pass
            raise


def _prune_empty_parents(start_dir: Path, stop_root: Path):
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


def _format_plan_prompt(folder, summary, canonical_moves, cfg=None):
    move_count = sum(1 for item in canonical_moves if item['action'] == 'move')
    trash_count = sum(1 for item in canonical_moves if item['action'] == 'trash')
    header = f'{{character_name}} 想整理 {folder}（共 {len(canonical_moves)} 项：移动 {move_count}，移入回收目录 {trash_count}）'
    if summary:
        header += f'：{summary}'
    lines = [identity_text(header, cfg), '完整清单如下（逐项固定，审批后新增或被修改的文件不会动）：']
    for idx, item in enumerate(canonical_moves, 1):
        if item['action'] == 'trash':
            lines.append(f'  {idx}. [移入回收目录] {item["source"]}')
        else:
            lines.append(f'  {idx}. [移动] {item["source"]} -> {item["destination"]}')
    lines.append('同意按这份固定清单执行吗？y/N ')
    return '\n'.join(lines)


def _format_apply_result(record, *, persist_error=''):
    lines = [f'桌面整理已完成（tidy_id: {record["tidy_id"]}，目录：{record["folder"]}）。']
    moved = record.get('moved') or []
    skipped = record.get('skipped') or []
    lines.append(f'已搬运 {len(moved)} 项，跳过 {len(skipped)} 项。')
    if persist_error:
        lines.append(f'警告：记录保存失败，已停止后续搬运：{persist_error}')
    if moved:
        lines.append('搬运明细：')
        for item in moved:
            if item['action'] == 'trash':
                lines.append(f'- [回收目录] {item["source"]} -> {item["destination"]}')
            else:
                lines.append(f'- [移动] {item["source"]} -> {item["destination"]}')
    if skipped:
        lines.append('跳过明细：')
        for item in skipped:
            lines.append(f'- {item["source"]}：{item["reason"]}')
    if record.get('icon_snapshot_id'):
        lines.append(f'已记录整理前桌面图标快照：{record["icon_snapshot_id"]}。')
    elif record.get('icon_snapshot_note'):
        lines.append(f'图标快照提示：{record["icon_snapshot_note"]}')
    return '\n'.join(lines)


def _format_revert_result(tidy_id, revert_info, *, persist_error=''):
    restored = revert_info.get('restored') or []
    conflicts = revert_info.get('conflicts') or []
    missing = revert_info.get('missing') or []
    already = revert_info.get('already_restored') or []
    lines = [f'桌面整理撤回完成（tidy_id: {tidy_id}）。']
    lines.append(
        f'文件撤回：成功还回 {len(restored)} 项'
        + (f'，已撤回跳过 {len(already)} 项' if already else '')
        + (f'，原位冲突未覆盖 {len(conflicts)} 项' if conflicts else '')
        + (f'，现位置缺失 {len(missing)} 项' if missing else '')
        + '。'
    )
    if persist_error:
        lines.append(f'警告：撤回记录保存失败：{persist_error}')
    if restored:
        lines.append('已还回：')
        for item in restored:
            lines.append(f'- {item["destination"]} -> {item["source"]}')
    if conflicts:
        lines.append('未还回（原位置已有新文件，未覆盖）：')
        for item in conflicts:
            lines.append(f'- {item["source"]}（保留在 {item["destination"]}）：{item["reason"]}')
    if missing:
        lines.append('未还回（现位置文件缺失）：')
        for item in missing:
            lines.append(f'- {item["source"]}：{item["reason"]}')
    icon_restore = revert_info.get('icon_restore')
    if isinstance(icon_restore, dict):
        status = icon_restore.get('status', '')
        msg = icon_restore.get('message', '')
        lines.append(f'图标恢复（{status}）：{msg}')
        skipped_icons = icon_restore.get('skipped_conflicts') or []
        unmatched_icons = icon_restore.get('unmatched') or []
        if skipped_icons:
            names = ', '.join(str(x.get('name') or x) if isinstance(x, dict) else str(x) for x in skipped_icons[:10])
            lines.append(f'- 图标位置冲突未恢复：{names}')
        if unmatched_icons:
            lines.append(f'- 快照中未匹配的图标：{", ".join(str(x) for x in unmatched_icons[:10])}')
    return '\n'.join(lines)


class DesktopTidyTools:
    """Fixed-plan per-file desktop organization with single-use approval, write-ahead log, and safe revert."""

    def __init__(self, enabled=True, *, folder_for=_known_folder, runs_path=None, trash_root=None,
                 icon_manager_for=None, cfg=None):
        self.enabled = bool(enabled)
        self.folder_for = folder_for
        self.runs_path = Path(runs_path) if runs_path else None
        self.trash_root = Path(trash_root) if trash_root else None
        self.icon_manager_for = icon_manager_for
        self.cfg = cfg
        self.tools = list(DESKTOP_TIDY_TOOL_SCHEMAS) if self.enabled else []

    def bind_storage(self, runs_path, trash_root, icon_manager_for=None):
        self.runs_path = Path(runs_path) if runs_path else None
        self.trash_root = Path(trash_root) if trash_root else None
        if icon_manager_for is not None:
            self.icon_manager_for = icon_manager_for

    def _load_runs(self):
        if not self.runs_path or not self.runs_path.exists():
            return []
        rows = []
        for line in self.runs_path.read_text(encoding='utf-8').splitlines():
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

    def _save_runs(self, rows):
        if not self.runs_path:
            return
        self.runs_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.runs_path.with_suffix('.jsonl.tmp')
        content = '\n'.join(json.dumps(row, ensure_ascii=False) for row in rows)
        if content:
            content += '\n'
        tmp.write_text(content, encoding='utf-8')
        os.replace(tmp, self.runs_path)

    def _upsert_run(self, record):
        rows = self._load_runs()
        for idx, row in enumerate(rows):
            if row.get('tidy_id') == record['tidy_id']:
                rows[idx] = record
                self._save_runs(rows)
                return
        rows.append(record)
        self._save_runs(rows)

    def list_runs(self, limit=20):
        rows = self._load_runs()
        return list(reversed(rows[-max(1, int(limit)):]))

    def _icon_manager(self):
        if callable(self.icon_manager_for):
            try:
                return self.icon_manager_for()
            except Exception:
                return None
        return None

    def _trash_base(self, folder_root: Path, tidy_id: str):
        if self.trash_root is not None:
            return self.trash_root / tidy_id
        return folder_root / '.veil-tidy-trash' / tidy_id

    def _validate_and_build_plan(self, folder, raw_moves):
        if folder not in READ_FOLDER_IDS:
            return None, None, None, f'不支持的目录：{folder}（仅支持 {", ".join(sorted(READ_FOLDER_IDS))}）。'
        folder_root = self.folder_for(folder)
        if folder_root is None or not folder_root.exists() or not folder_root.is_dir():
            return None, None, None, f'找不到目录：{folder}。'
        if not isinstance(raw_moves, list) or not raw_moves:
            return None, None, None, 'moves 必须是非空数组，逐项写清 source 与 destination/action。'
        if len(raw_moves) > MAX_MOVES_PER_PLAN:
            return None, None, None, f'单次整理清单最多 {MAX_MOVES_PER_PLAN} 项（确保审批卡完整展示每一项），请分批提交。'

        canonical = []
        fingerprints = {}
        seen_sources = set()
        seen_destinations = set()

        for idx, item in enumerate(raw_moves, 1):
            if not isinstance(item, dict):
                return None, None, None, f'第 {idx} 项格式无效。'
            action = item.get('action') or 'move'
            if action not in ('move', 'trash'):
                return None, None, None, f'第 {idx} 项 action 无效：{action}（仅支持 move 或 trash）。'

            src_parts, err = _clean_rel_parts(item.get('source'))
            if err:
                return None, None, None, f'第 {idx} 项 source 无效：{err}'
            if _is_sensitive_path(src_parts):
                return None, None, None, f'第 {idx} 项涉及敏感/隐藏文件，已拒绝：{item.get("source")}'
            if _has_symlink_ancestor(folder_root, src_parts):
                return None, None, None, f'第 {idx} 项包含符号链接，已拒绝：{item.get("source")}'

            src_rel = '/'.join(src_parts)
            src_key = src_rel.casefold()
            if src_key in seen_sources:
                return None, None, None, f'清单中存在重复 source：{src_rel}'
            seen_sources.add(src_key)

            src_abs = folder_root.joinpath(*src_parts)
            if not _is_within(src_abs, folder_root):
                return None, None, None, f'第 {idx} 项越界：{src_rel}'
            if not src_abs.exists():
                return None, None, None, f'第 {idx} 项源文件不存在：{src_rel}'
            if src_abs.is_dir() or not src_abs.is_file():
                return None, None, None, (
                    f'第 {idx} 项是目录而非普通文件：{src_rel}。'
                    '单次固定清单仅支持逐文件整理（防止审批后目录内新增文件被一并搬走），请先列出其中文件再逐项提交。'
                )

            fingerprints[src_rel] = _file_fingerprint(src_abs)

            if action == 'move':
                dst_parts, err = _clean_rel_parts(item.get('destination'))
                if err:
                    return None, None, None, f'第 {idx} 项 destination 无效：{err}'
                if _is_sensitive_path(dst_parts):
                    return None, None, None, f'第 {idx} 项目标路径涉及敏感/隐藏名称，已拒绝：{item.get("destination")}'
                if _has_symlink_ancestor(folder_root, dst_parts):
                    return None, None, None, f'第 {idx} 项目标路径包含符号链接，已拒绝：{item.get("destination")}'
                dst_rel = '/'.join(dst_parts)
                dst_key = dst_rel.casefold()
                if dst_key == src_key:
                    return None, None, None, f'第 {idx} 项 source 与 destination 相同：{src_rel}'
                if dst_key in seen_destinations:
                    return None, None, None, f'清单中存在重复 destination：{dst_rel}'
                dst_abs = folder_root.joinpath(*dst_parts)
                if not _is_within(dst_abs, folder_root):
                    return None, None, None, f'第 {idx} 项目标越界：{dst_rel}'
                seen_destinations.add(dst_key)
                canonical.append({'source': src_rel, 'destination': dst_rel, 'action': 'move'})
            else:
                canonical.append({'source': src_rel, 'destination': f'trash/{src_rel}', 'action': 'trash'})

        return folder_root, canonical, fingerprints, None

    def apply(self, args, approval=input, *, should_stop=None):
        if not self.enabled:
            return '桌面整理工具当前未启用。', '被拒绝', 'desktop_tidy_apply'
        if not isinstance(args, dict):
            return '参数格式无效。', '出错', 'desktop_tidy_apply'
        folder = str(args.get('folder') or 'desktop').strip().lower()
        summary = str(args.get('summary') or '').strip()[:120]
        raw_moves = args.get('moves')

        folder_root, canonical_moves, fingerprints, err = self._validate_and_build_plan(folder, raw_moves)
        if err:
            return err, '被拒绝', f'desktop_tidy_apply:{folder}'

        scope = {'op': 'desktop_tidy_apply', 'folder': folder, 'moves': canonical_moves}
        short_summary = summary or f'整理 {folder}（共 {len(canonical_moves)} 项）'
        prompt = _format_plan_prompt(folder, summary, canonical_moves, self.cfg)
        denied_msg = '{user_name} 没有批准这份桌面整理清单，未改动任何文件。'

        grant = approvals.ask_now(
            approval,
            kind='action',
            summary=short_summary,
            scope=scope,
            should_stop=should_stop,
            prompt=prompt,
        )
        if grant.status != approvals.STATUS_APPROVED:
            return approvals.refusal_text(grant.reason, self.cfg, denied_text=denied_msg), '被拒绝', short_summary
        try:
            approvals.consume(grant, expected_kind='action', expected_scope=scope, should_stop=should_stop)
        except approvals.ApprovalDenied as exc:
            return approvals.refusal_text(exc.reason, self.cfg, denied_text=denied_msg), '被拒绝', short_summary

        tidy_id = f'tidy-{datetime.now().strftime("%Y%m%d-%H%M%S")}-{uuid.uuid4().hex[:6]}'
        icon_snapshot_id = None
        icon_snapshot_note = ''
        if folder == 'desktop':
            mgr = self._icon_manager()
            if mgr is not None:
                try:
                    snap = mgr.take_snapshot(trigger='desktop_tidy')
                    icon_snapshot_id = snap.get('snapshot_id')
                except Exception as exc:
                    icon_snapshot_note = f'未能拍摄桌面图标快照（{exc}），文件整理仍继续。'

        moved = []
        skipped = []
        record = {
            'tidy_id': tidy_id,
            'status': 'doing',
            'time': _now_iso(),
            'folder': folder,
            'folder_root': str(folder_root),
            'summary': short_summary,
            'planned_moves': canonical_moves,
            'icon_snapshot_id': icon_snapshot_id,
            'icon_snapshot_note': icon_snapshot_note,
            'moved': moved,
            'skipped': skipped,
            'revert': None,
        }

        # Write-ahead: persist the planned run BEFORE moving any file so crashes still leave a revert record.
        try:
            self._upsert_run(record)
        except Exception as exc:
            return (
                f'无法保存整理记录，已中止搬运（未改动任何文件）：{exc}',
                '出错',
                f'{short_summary} ({tidy_id})',
            )

        trash_base = self._trash_base(folder_root, tidy_id)
        persist_error = ''

        for idx, item in enumerate(canonical_moves):
            if should_stop and should_stop():
                skipped.append({
                    'source': item['source'],
                    'destination': item['destination'],
                    'action': item['action'],
                    'reason': '任务已停止，未执行该项。',
                })
                continue

            src_abs = folder_root.joinpath(*item['source'].split('/'))
            if item['action'] == 'trash':
                dst_abs = trash_base.joinpath(*item['source'].split('/'))
            else:
                dst_abs = folder_root.joinpath(*item['destination'].split('/'))

            if not src_abs.exists():
                skipped.append({
                    'source': item['source'],
                    'destination': item['destination'],
                    'action': item['action'],
                    'reason': '源文件已不存在。',
                })
                continue
            if _is_link(src_abs) or not src_abs.is_file():
                skipped.append({
                    'source': item['source'],
                    'destination': item['destination'],
                    'action': item['action'],
                    'reason': '源文件已不再是普通文件，已跳过。',
                })
                continue
            try:
                if _file_fingerprint(src_abs) != fingerprints[item['source']]:
                    skipped.append({
                        'source': item['source'],
                        'destination': item['destination'],
                        'action': item['action'],
                        'reason': '审批后文件内容或状态已变化，已跳过（请重新确认后再整理）。',
                    })
                    continue
            except OSError as exc:
                skipped.append({
                    'source': item['source'],
                    'destination': item['destination'],
                    'action': item['action'],
                    'reason': f'无法校验文件状态：{exc}',
                })
                continue
            if dst_abs.exists() or dst_abs.is_symlink():
                skipped.append({
                    'source': item['source'],
                    'destination': item['destination'],
                    'action': item['action'],
                    'reason': '目标位置已有文件，未覆盖。',
                })
                continue

            size = 0
            try:
                size = src_abs.stat().st_size
                _safe_move_file(src_abs, dst_abs)
            except Exception as exc:
                skipped.append({
                    'source': item['source'],
                    'destination': item['destination'],
                    'action': item['action'],
                    'reason': f'移动失败：{exc}',
                })
                continue

            moved.append({
                'source': item['source'],
                'destination': item['destination'],
                'action': item['action'],
                'trash_path': str(dst_abs) if item['action'] == 'trash' else '',
                'size': size,
                'restored': False,
            })

            # Persist after every single move so an unexpected crash still keeps all moved items revertible.
            try:
                self._upsert_run(record)
            except Exception as exc:
                persist_error = str(exc)
                for rem in canonical_moves[idx + 1:]:
                    skipped.append({
                        'source': rem['source'],
                        'destination': rem['destination'],
                        'action': rem['action'],
                        'reason': '因记录保存失败，已停止后续搬运。',
                    })
                break

        record['status'] = 'partial_save_error' if persist_error else 'done'
        if not persist_error:
            try:
                self._upsert_run(record)
            except Exception as exc:
                persist_error = str(exc)

        state = '出错' if persist_error else '成功'
        return _format_apply_result(record, persist_error=persist_error), state, f'{short_summary} ({tidy_id})'

    def revert(self, args=None, *, should_stop=None):
        if not self.enabled:
            return '桌面整理工具当前未启用。', '被拒绝', 'desktop_tidy_revert'
        tidy_id = (args or {}).get('tidy_id') if isinstance(args, dict) else None
        tidy_id = str(tidy_id).strip() if tidy_id else ''

        rows = self._load_runs()
        if not rows:
            return '暂无可撤回的桌面整理记录。', '出错', 'desktop_tidy_revert'

        target_idx = None
        if tidy_id:
            for idx, row in enumerate(rows):
                if row.get('tidy_id') == tidy_id:
                    target_idx = idx
                    break
            if target_idx is None:
                return f'未找到整理记录：{tidy_id}。', '出错', f'desktop_tidy_revert:{tidy_id}'
        else:
            target_idx = len(rows) - 1

        record = rows[target_idx]
        tidy_id = record['tidy_id']
        folder = record.get('folder', 'desktop')
        folder_root = Path(record['folder_root']) if record.get('folder_root') else self.folder_for(folder)
        if folder_root is None or not folder_root.exists():
            return f'找不到原目录：{folder}，无法撤回。', '出错', f'desktop_tidy_revert:{tidy_id}'

        restored = []
        conflicts = []
        missing = []
        already_restored = []

        # Step 1: restore files first, in reverse order, never overwriting any new file at source.
        for item in reversed(record.get('moved') or []):
            if item.get('restored'):
                already_restored.append({'source': item['source'], 'destination': item['destination']})
                continue

            src_abs = folder_root.joinpath(*item['source'].split('/'))
            if item.get('action') == 'trash' and item.get('trash_path'):
                cur_abs = Path(item['trash_path'])
            else:
                cur_abs = folder_root.joinpath(*item['destination'].split('/'))

            if not cur_abs.exists():
                missing.append({
                    'source': item['source'],
                    'destination': item['destination'],
                    'reason': '现位置文件已不存在（可能已被手动移走或删除）。',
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
                _safe_move_file(cur_abs, src_abs)
            except Exception as exc:
                conflicts.append({
                    'source': item['source'],
                    'destination': item['destination'],
                    'reason': f'移回失败：{exc}',
                })
                continue

            item['restored'] = True
            restored.append({'source': item['source'], 'destination': item['destination']})
            if item.get('action') == 'move':
                _prune_empty_parents(cur_abs.parent, folder_root)
            elif item.get('action') == 'trash' and self.trash_root is not None:
                _prune_empty_parents(cur_abs.parent, self.trash_root)

        # Step 2: restore desktop icon snapshot taken for this exact run.
        icon_restore = None
        snap_id = record.get('icon_snapshot_id')
        if snap_id and folder == 'desktop':
            mgr = self._icon_manager()
            if mgr is not None:
                try:
                    icon_restore = mgr.restore_snapshot(snapshot_id=snap_id, should_stop=should_stop)
                except Exception as exc:
                    icon_restore = {
                        'status': 'failed',
                        'snapshot_id': snap_id,
                        'message': str(exc),
                    }
            else:
                icon_restore = {
                    'status': 'unavailable',
                    'snapshot_id': snap_id,
                    'message': '桌面图标管理器不可用，未恢复图标坐标。',
                }

        revert_info = {
            'time': _now_iso(),
            'restored': restored,
            'already_restored': already_restored,
            'conflicts': conflicts,
            'missing': missing,
            'icon_restore': icon_restore,
        }
        record['revert'] = revert_info
        rows[target_idx] = record
        persist_error = ''
        try:
            self._save_runs(rows)
        except Exception as exc:
            persist_error = str(exc)

        state = '出错' if persist_error else '成功'
        return _format_revert_result(tidy_id, revert_info, persist_error=persist_error), state, f'撤回 {record.get("summary", tidy_id)} ({tidy_id})'

    def invoke(self, name, args, approval=input, *, should_stop=None):
        if name == 'desktop_tidy_apply':
            return self.apply(args, approval, should_stop=should_stop)
        if name == 'desktop_tidy_revert':
            return self.revert(args, should_stop=should_stop)
        return f'未知桌面整理工具：{name}', '出错', name
