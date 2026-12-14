"""Desktop tidy adapter over the generic FileBatchExecutor: adds desktop folder resolution, icon snapshots, and display."""
from types import SimpleNamespace
from threading import Lock

from veil.core.agent_types import identity_text
from veil.tools.desktop_files import (
    DESKTOP_FILE_READ_TOOL_NAMES, DESKTOP_FILE_TOOL_NAMES, READ_FOLDER_IDS,
    DesktopFileReadTools, DesktopFileTools, _known_folder,
)
from veil.tools.file_batch import FileBatchExecutor, MAX_MOVES_PER_PLAN

DESKTOP_TIDY_TOOL_NAMES = frozenset({'desktop_tidy_apply', 'desktop_tidy_revert'})

DESKTOP_TIDY_TOOL_SCHEMAS = [
    SimpleNamespace(
        name='desktop_tidy_apply',
        description=(
            'Organize files in a Windows user folder (default desktop) using one fixed per-file move/trash list '
            f'(up to {MAX_MOVES_PER_PLAN} files per plan; same-volume move only; directories are not moved as a whole). '
            'Scan with desktop_list if available; otherwise use only exact paths supplied by the user. '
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
            'Revert a previous desktop_tidy_apply run: restores files first (including crash-recovered moves) '
            'without overwriting any new file at the original path, then restores the desktop icon snapshot.'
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


def _format_apply_result(record):
    persist_error = record.get('_persist_error', '')
    moved = record.get('moved') or []
    skipped = record.get('skipped') or []
    outcome = '桌面整理已中止' if persist_error else '桌面整理已完成' if moved else '桌面整理未搬运任何文件'
    lines = [f'{outcome}（tidy_id: {record["tidy_id"]}，目录：{record["folder"]}）。']
    lines.append(f'已搬运 {len(moved)} 项，跳过 {len(skipped)} 项。')
    if persist_error:
        lines.append(f'警告：记录保存失败，已停止后续搬运：{persist_error}')
    if moved:
        lines.append('搬运明细：')
        for item in moved:
            tag = '[回收目录]' if item['action'] == 'trash' else '[移动]'
            lines.append(f'- {tag} {item["source"]} -> {item["destination"]}')
    if skipped:
        lines.append('跳过明细：')
        for item in skipped:
            lines.append(f'- {item["source"]}：{item["reason"]}')
    if record.get('icon_snapshot_id'):
        lines.append(f'已记录整理前桌面图标快照：{record["icon_snapshot_id"]}。')
    elif record.get('icon_snapshot_note'):
        lines.append(f'图标快照提示：{record["icon_snapshot_note"]}')
    return '\n'.join(lines)


def _format_revert_result(record):
    tidy_id = record['tidy_id']
    revert_info = record.get('revert') or {}
    persist_error = record.get('_persist_error', '')
    restored = revert_info.get('restored') or []
    conflicts = revert_info.get('conflicts') or []
    missing = revert_info.get('missing') or []
    already = revert_info.get('already_restored') or []
    heading = (
        f'桌面整理部分撤回，存在未覆盖冲突或缺失（tidy_id: {tidy_id}）。'
        if not revert_info.get('complete')
        else f'桌面整理撤回完成（tidy_id: {tidy_id}）。'
    )
    lines = [
        heading,
        f'文件撤回：成功还回 {len(restored)} 项'
        + (f'，已撤回跳过 {len(already)} 项' if already else '')
        + (f'，冲突未搬回 {len(conflicts)} 项' if conflicts else '')
        + (f'，现位置缺失 {len(missing)} 项' if missing else '')
        + '。',
    ]
    if persist_error:
        lines.append(f'警告：撤回记录保存失败：{persist_error}')
    if restored:
        lines.append('已还回：')
        for item in restored:
            lines.append(f'- {item["destination"]} -> {item["source"]}')
    if conflicts:
        lines.append('未还回（存在冲突，已留在原处）：')
        for item in conflicts:
            lines.append(f'- {item["source"]}（保留在 {item["destination"]}）：{item["reason"]}')
    if missing:
        lines.append('未还回（现位置文件缺失）：')
        for item in missing:
            lines.append(f'- {item["source"]}：{item["reason"]}')
    icon_restore = revert_info.get('icon_restore')
    if isinstance(icon_restore, dict):
        lines.append(f'图标恢复（{icon_restore.get("status", "")}）：{icon_restore.get("message", "")}')
        skipped_icons = icon_restore.get('skipped_conflicts') or []
        unmatched_icons = icon_restore.get('unmatched') or []
        if skipped_icons:
            names = ', '.join(str(x.get('name') or x) if isinstance(x, dict) else str(x) for x in skipped_icons[:10])
            lines.append(f'- 图标位置冲突未恢复：{names}')
        if unmatched_icons:
            lines.append(f'- 快照中未匹配的图标：{", ".join(str(x) for x in unmatched_icons[:10])}')
    return '\n'.join(lines)


class DesktopTidyTools:
    """Thin desktop adapter: binds folder resolution and desktop icon snapshots onto FileBatchExecutor."""

    def __init__(self, enabled=True, *, folder_for=_known_folder, runs_path=None, trash_root=None,
                 icon_manager_for=None, cfg=None):
        self.enabled = bool(enabled)
        self.folder_for = folder_for
        self.icon_manager_for = icon_manager_for
        self.cfg = cfg
        self._operation_lock = Lock()
        self.executor = FileBatchExecutor(
            runs_path=runs_path,
            trash_root=trash_root,
            cfg=cfg,
            id_prefix='tidy',
            op_name='desktop_tidy_apply',
        )
        self.tools = list(DESKTOP_TIDY_TOOL_SCHEMAS) if self.enabled else []

    def _run(self, operation, **kwargs):
        if not self._operation_lock.acquire(blocking=False):
            return None, '被拒绝', '另一项桌面整理或撤回正在进行。'
        try:
            return operation(**kwargs)
        finally:
            self._operation_lock.release()

    def list_runs(self, limit=20):
        return self.executor.list_runs(limit=limit)

    def _icon_manager(self):
        if callable(self.icon_manager_for):
            try:
                return self.icon_manager_for()
            except Exception:
                return None
        return None

    def apply(self, args, approval=input, *, should_stop=None, owns_trash=None):
        if not self.enabled:
            return '桌面整理工具当前未启用。', '被拒绝', 'desktop_tidy_apply'
        if not isinstance(args, dict):
            return '参数格式无效。', '出错', 'desktop_tidy_apply'
        folder = str(args.get('folder') or 'desktop').strip().lower()
        if folder not in READ_FOLDER_IDS:
            return f'不支持的目录：{folder}（仅支持 {", ".join(sorted(READ_FOLDER_IDS))}）。', '被拒绝', f'desktop_tidy_apply:{folder}'
        folder_root = self.folder_for(folder)
        summary = str(args.get('summary') or '').strip()[:120]

        def snapshot_icons(_run_id):
            if folder != 'desktop':
                return {}
            mgr = self._icon_manager()
            if mgr is None:
                return {}
            try:
                snap = mgr.take_snapshot(trigger='desktop_tidy')
                return {'icon_snapshot_id': snap.get('snapshot_id'), 'icon_snapshot_note': ''}
            except Exception as exc:
                return {'icon_snapshot_id': None, 'icon_snapshot_note': f'未能拍摄桌面图标快照（{exc}），文件整理仍继续。'}

        record, state, err = self._run(self.executor.apply,
            folder_label=folder,
            folder_root=folder_root,
            raw_moves=args.get('moves'),
            summary=summary,
            approval=approval,
            should_stop=should_stop,
            before_move_hook=snapshot_icons,
            owns_trash=owns_trash,
        )
        if record is None:
            return err, state, f'desktop_tidy_apply:{folder}'
        return _format_apply_result(record), state, f'{record["summary"]} ({record["tidy_id"]})'

    def revert(self, args=None, *, should_stop=None):
        if not self.enabled:
            return '桌面整理工具当前未启用。', '被拒绝', 'desktop_tidy_revert'
        tidy_id = (args or {}).get('tidy_id') if isinstance(args, dict) else None
        tidy_id = str(tidy_id).strip() if tidy_id else ''

        def restore_icons(record):
            snap_id = record.get('icon_snapshot_id')
            if not snap_id or record.get('folder') != 'desktop':
                return {}
            mgr = self._icon_manager()
            if mgr is None:
                return {'icon_restore': {
                    'status': 'unavailable',
                    'snapshot_id': snap_id,
                    'message': '桌面图标管理器不可用，未恢复图标坐标。',
                }}
            try:
                return {'icon_restore': mgr.restore_snapshot(snapshot_id=snap_id, should_stop=should_stop)}
            except Exception as exc:
                return {'icon_restore': {'status': 'failed', 'snapshot_id': snap_id, 'message': str(exc)}}

        record, state, err = self._run(self.executor.revert,
            run_id=tidy_id,
            folder_resolver=self.folder_for,
            after_files_restored_hook=restore_icons,
        )
        if record is None:
            return err, state, f'desktop_tidy_revert:{tidy_id}' if tidy_id else 'desktop_tidy_revert'
        return _format_revert_result(record), state, f'撤回 {record.get("summary", record["tidy_id"])} ({record["tidy_id"]})'

    def invoke(self, name, args, approval=input, *, should_stop=None):
        if name == 'desktop_tidy_apply':
            return self.apply(args, approval, should_stop=should_stop)
        if name == 'desktop_tidy_revert':
            return self.revert(args, should_stop=should_stop)
        return f'未知桌面整理工具：{name}', '出错', name



# The public host-file tool combines operations. Existing executors retain their own
# path/ownership checks and the fixed move list is still the only original-file grant.
WINDOWS_FILES_TOOL = 'windows_files'
FOLDED_WINDOWS_FILES = (DESKTOP_FILE_TOOL_NAMES | DESKTOP_TIDY_TOOL_NAMES |
                        DESKTOP_FILE_READ_TOOL_NAMES) - {'desktop_read_image'}


def windows_files_schema():
    text = {'type': 'string'}
    fields = {'type': 'object', 'additionalProperties': False}
    def rows(properties, *required):
        return {'type': 'array', 'maxItems': MAX_MOVES_PER_PLAN,
                'items': {**fields, 'properties': properties, 'required': list(required)}}
    moves = rows({'source': text, 'destination': text, 'action': {'type': 'string', 'enum': ['move', 'trash']}},
                 'source')
    return SimpleNamespace(name=WINDOWS_FILES_TOOL,
        description=('Combine Windows file actions in one authorized folder. Publish copies a workspace artifact. '
                     'New files are direct; moving/trashing originals asks once. Undo takes a tidy ID.'),
        inputSchema={**fields, 'properties': {
            'folder': {'type': 'string', 'enum': sorted(READ_FOLDER_IDS)},
            'list': text, 'find': text, 'read': text, 'offset': {'type': 'integer', 'minimum': 0},
            'scan': {'type': 'integer', 'minimum': 1, 'maximum': 20},
            'create': rows({'path': text, 'content': text, 'replace': {'type': 'boolean'}}, 'path', 'content'),
            'publish': rows({'source': text, 'path': text}, 'source', 'path'),
            'moves': moves, 'undo': text,
        }})


def run_windows_files(manager, args, approval, should_stop):
    """Run a folder batch using the same checks as the native operations."""
    import json
    reads, writes, tidy = manager.desktop_file_reads, manager.desktop_files, manager.desktop_tidy
    if not (reads.enabled and writes.enabled and tidy.enabled):
        return 'Windows file batches are unavailable for this role.', '被拒绝', WINDOWS_FILES_TOOL
    if not isinstance(args, dict) or set(args) - windows_files_schema().inputSchema['properties'].keys():
        return 'Give a Windows folder and the file operations to run.', '被拒绝', WINDOWS_FILES_TOOL
    folder = args.get('folder', 'desktop')
    if (not isinstance(folder, str) or folder not in READ_FOLDER_IDS or set(args) <= {'folder'}
            or ('offset' in args and 'read' not in args)):
        return 'Use an authorized Windows folder and at least one operation.', '被拒绝', WINDOWS_FILES_TOOL
    steps = []
    for key, tool, target in (('list', 'desktop_list', 'path'), ('find', 'desktop_find_file', 'name'),
                              ('read', 'desktop_read_text_file', 'path'), ('scan', 'desktop_list', 'top')):
        if key not in args:
            continue
        params = {target: args[key], 'folder': folder}
        if key == 'list' and params['path'] == '.':
            params['path'] = ''
        if key == 'scan':
            subtree = args.get('list', '')
            params.update(scan='start', path='' if subtree == '.' else subtree)
        if key == 'read' and 'offset' in args:
            params['offset'] = args['offset']
        steps.append((key, reads.invoke, (tool, params)))
    for key, tool in (('create', 'desktop_create_file'), ('publish', None)):
        if key not in args:
            continue
        rows = args[key]
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_MOVES_PER_PLAN:
            return f'{key} must contain a fixed nonempty list.', '被拒绝', WINDOWS_FILES_TOOL
        for row in rows:
            if not isinstance(row, dict) or set(row) - ({'path','content','replace'} if key == 'create' else {'source','path'}):
                return f'Invalid {key} entry.', '被拒绝', WINDOWS_FILES_TOOL
            if key == 'publish':
                steps.append((key, writes.publish, (manager.read_workspace_input, folder, row.get('source'), row.get('path'))))
            else:
                steps.append((key, writes.invoke, (tool, {**row, 'folder': folder})))
    if 'moves' in args:
        steps.append(('moves', tidy.apply, ({'folder': folder, 'moves': args['moves']}, approval)))
    if 'undo' in args:
        if set(args) - {'folder', 'undo'} or not isinstance(args['undo'], str) or not args['undo']:
            return 'Use undo alone, with the exact tidy ID.', '被拒绝', WINDOWS_FILES_TOOL
        return tidy.revert({'tidy_id': args['undo']}, should_stop=should_stop)
    receipts, summary = [], folder + ' files'
    for step, handler, values in steps:
        if should_stop and should_stop():
            receipts.append({'action': step, 'state': '已停止', 'result': 'No further operation ran.'})
            break
        if step == 'moves':
            result, state, target = handler(*values, should_stop=should_stop, owns_trash=writes.owns_file)
        else:
            result, state, target = handler(*values)
        receipts.append({'action': step, 'state': state, 'result': str(result)})
        if step == 'moves':
            summary = target
    states = {receipt['state'] for receipt in receipts}
    state = states.pop() if len(states) == 1 else '部分完成' if states & {'成功', '部分完成'} else '出错'
    return json.dumps(receipts, ensure_ascii=False), state, summary


def bind_desktop_tools(tools, cfg, store, windows_interaction, lab_for, *, windows_enabled):
    role_data = store.root / cfg.id
    files = DesktopFileTools(windows_enabled)
    reads = DesktopFileReadTools((getattr(cfg, 'desktop_file_read', None) or {}).get('enabled', False))
    files.bind_own_work(role_data / 'desktop-created.json', role_data / 'own-work-versions' / 'desktop',
                        lambda: lab / 'trash' if (lab := lab_for()) else None)
    tidy = DesktopTidyTools(windows_enabled, runs_path=role_data / 'desktop_tidy_runs.jsonl',
                            trash_root=role_data / 'desktop_tidy_trash',
                            icon_manager_for=lambda: getattr(windows_interaction, 'desktop_icons_manager', None),
                            cfg=cfg)
    tools.extend([*files.tools, *reads.tools, *tidy.tools])
    if files.enabled and reads.enabled and tidy.enabled:
        tools.append(windows_files_schema())
    return files, reads, tidy


def describe_desktop_tools(names, cfg):
    description = ''
    if WINDOWS_FILES_TOOL in names:
        names = set(names) - FOLDED_WINDOWS_FILES
    if any(name in DESKTOP_FILE_TOOL_NAMES for name in names):
        description += (identity_text("desktop_create_file creates new files in {user_name}'s Desktop, Documents or Pictures "
                        'folder without asking, and can rewrite files you created there; '
                        'desktop_move_to_trash moves those into lab/trash/. These create tools never change {user_name}\'s own files. ', cfg))
    if any(name in DESKTOP_TIDY_TOOL_NAMES for name in names):
        description += (identity_text(
            'desktop_tidy_apply organizes files in {user_name}\'s Desktop/Documents/Pictures/Downloads using one '
            'fixed move/trash list approved once by {user_name}; desktop_tidy_revert safely restores files first '
            '(never overwriting new files at original paths) and then restores the desktop icon snapshot. ',
            cfg,
        ))
    if any(name in DESKTOP_FILE_READ_TOOL_NAMES for name in names):
        description += (identity_text('Read-only access to visible items in {user_name}\'s Windows Desktop, Documents, Downloads '
                        'and Pictures: list folders, find exact filenames, read .txt/.md up to 256 KB, '
                        'read .docx/text PDF up to 5 MB in 12,000-character segments, and view JPG/PNG. '
                        'Hidden, sensitive-looking, unsupported, linked, too-large and out-of-folder paths are refused. ', cfg))
    return description
