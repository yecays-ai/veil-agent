"""One cancellable metadata scan per desktop reader."""
import ctypes
import heapq
import json
import os
import stat
import threading
import uuid
from pathlib import Path


from veil.tools.tool_access import current_execution_task


def list_schema(folders):
    return dict(
        name='desktop_list',
        description=(
            'List visible items, or start a recursive local size scan with scan=start. '
            'Top files and directories are [bytes, path]. Check or stop jobs with long_task_status. Open desktop_files for batch tidy and undo using the returned relative paths.'
        ),
        inputSchema={'type': 'object', 'properties': {
            'folder': {'type': 'string', 'enum': sorted(folders), 'description': 'Defaults to desktop.'},
            'path': {'type': 'string', 'description': 'Relative folder path, empty for root.'},
            'scan': {'type': 'string', 'enum': ['start']},
            'top': {'type': 'integer', 'minimum': 1, 'maximum': 20},
        }, 'additionalProperties': False},
    )


class DesktopScan:
    def __init__(self):
        self.lock = threading.Lock()
        self.worker = None

    def invoke(self, reader, args):
        with self.lock:
            action = args.get('scan')
            if action == 'start':
                if self.worker and self.worker.is_alive():
                    return '已有扫描在运行，请查询或停止任务 ' + self.state['job_id'], '被拒绝', 'scan'
                top = args.get('top', 5)
                folder = args.get('folder', 'desktop')
                if (set(args) - {'scan', 'folder', 'path', 'top'} or type(top) is not int
                        or not 1 <= top <= 20 or not isinstance(folder, str) or folder not in reader.folders):
                    return '扫描范围或数量无效。', '被拒绝', 'scan'
                base = reader.folder_for(folder)
                if base is None or not local_root(base):
                    return '只能扫描本地普通目录。', '被拒绝', folder
                base, target = reader._resolve_folder(args.get('path', ''), base=base.resolve(strict=True), allow_empty=True)
                if target is None:
                    return '无法访问该目录或路径超出范围。', '被拒绝', folder
                self.cancel = threading.Event()
                self.state = dict(job_id=uuid.uuid4().hex[:12], status='running', folder=folder,
                                  execution_task_id=current_execution_task(),
                                  path=target.relative_to(base).as_posix())
                self.worker = threading.Thread(target=self._run, args=(reader, base, target, top), daemon=True)
                self.worker.start()
            elif (action not in ('status', 'stop') or set(args) - {'scan', 'job_id', 'folder'}
                  or not self.worker or args.get('job_id') != self.state['job_id']
                  or ('folder' in args and args['folder'] != self.state['folder'])):
                return '扫描任务不存在或参数无效。', '被拒绝', 'scan'
            elif action == 'stop' and self.state['status'] == 'running':
                self.cancel.set()
                self.state['status'] = 'stopping'
            return self._reply()

    def _reply(self):
        status = self.state['status']
        return json.dumps(self.state, ensure_ascii=False), '出错' if status == 'failed' else '成功', status

    def _run(self, reader, base, target, top):
        try:
            result = measure(reader, base, target, top, self.cancel)
        except Exception as exc:
            result = dict(status='failed', error=type(exc).__name__)
        with self.lock:
            self.state.update(dict(status='stopped') if self.cancel.is_set() else result)


def local_root(base):
    if os.name != 'nt':
        return not base.is_symlink()
    if len(base.drive) != 2 or ctypes.windll.kernel32.GetDriveTypeW(base.anchor) not in (2, 3, 6):
        return False
    return not has_link(base)


def has_link(base):
    # An ancestor can be replaced while a directory waits in the queue.
    if os.name != 'nt':
        return base.is_symlink()
    return any(p.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
               for p in (*reversed(base.parents), base))


def measure(reader, base, target, top, cancel):
    files, directories, missed = [], [], []
    skipped = total = count = 0
    pending = [target]
    sizes = {}

    def skip(reason, path):
        nonlocal skipped
        skipped += 1
        if len(missed) < 6:
            missed.append([reason, path.relative_to(base).as_posix()])

    while pending:
        if cancel.is_set():
            return {}
        folder = pending.pop()
        if folder in sizes:
            size = sizes.pop(folder)
            if folder != target:
                sizes[folder.parent] += size
                rank(directories, size, folder, base, top)
            continue
        try:
            if not folder.is_relative_to(base) or has_link(folder) or folder.resolve(strict=True) != folder:
                skip('linked or outside', folder)
                continue
            with os.scandir(folder) as entries:
                sizes[folder] = 0
                pending.append(folder)
                for entry in entries:
                    if cancel.is_set():
                        return {}
                    path = Path(entry.path)
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if not reader.visible(path):
                            skip('hidden, sensitive or linked', path)
                        elif stat.S_ISDIR(info.st_mode):
                            pending.append(path)
                        elif stat.S_ISREG(info.st_mode):
                            count += 1
                            sizes[folder] += info.st_size
                            total += info.st_size
                            rank(files, info.st_size, path, base, top)
                    except OSError as exc:
                        skip(type(exc).__name__, path)
        except OSError as exc:
            if folder == target:
                raise
            skip(type(exc).__name__, folder)
    return dict(status='partial' if skipped else 'done', bytes=total, count=count,
                files=sorted(files, reverse=True), directories=sorted(directories, reverse=True),
                skipped=skipped, skipped_examples=missed)


def rank(heap, size, path, base, top):
    heapq.heappush(heap, (size, path.relative_to(base).as_posix()))
    if len(heap) > top:
        heapq.heappop(heap)
