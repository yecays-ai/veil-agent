"""Windows desktop icon layout observation, safe visual arrangement, and snapshot recovery."""
from __future__ import annotations

from contextlib import contextmanager, suppress
import ctypes
from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from veil.core.agent_types import identity_text
from veil.windows.desktop_access import desktop_access


class DesktopIconsError(Exception):
    pass


class DesktopIconsUnavailable(DesktopIconsError):
    pass


class DesktopIconsLayoutBlocked(DesktopIconsError):
    pass


class DesktopIconsPaused(DesktopIconsError):
    pass


@dataclass
class DesktopIcon:
    icon_id: str
    name: str
    item_type: str
    x: int
    y: int
    target_path: Optional[str] = None
    width: int = 80
    height: int = 80

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DisplayMetrics:
    resolution: Tuple[int, int]
    monitors: List[Dict[str, Any]]
    scale_factor: float = 1.0
    grid_spacing: Tuple[int, int] = (100, 100)
    auto_arrange: bool = False
    align_to_grid: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {**asdict(self), 'resolution': list(self.resolution), 'grid_spacing': list(self.grid_spacing)}


def _slugify_name(name: str) -> str:
    cleaned = re.sub(r'[^a-z0-9_]', '', re.sub(r'[\s\-_\.]+', '_', name.strip().lower())).strip('_')
    if not cleaned:
        return f"item_{hashlib.sha256(name.strip().encode('utf-8')).hexdigest()[:6]}"
    return (cleaned if cleaned[0].isalpha() else f'item_{cleaned}')[:32].rstrip('_')


def generate_icon_id(name: str, item_type: str, existing_ids: Optional[set] = None) -> str:
    base = candidate = f'{_slugify_name(name)}_{item_type}'
    if existing_ids is not None:
        counter = 1
        while candidate in existing_ids:
            candidate = f'{base}_{counter}'
            counter += 1
        existing_ids.add(candidate)
    return candidate


_DESKTOP_ORGANIZER_PROCESSES = frozenset({
    'desktopmgr.exe', 'desktopmgr64.exe', 'tencentdesktop.exe', 'qqdesktop.exe',
    'fences.exe', 'fences3.exe', 'fences4.exe', 'fences5.exe', 'deskgo.exe',
    'deskcover.exe', 'desktopcoral.exe', '360desktop.exe', '360desktopmgr.exe',
})
_SYSTEM_ICON_NAMES = frozenset({'此电脑', '计算机', '回收站', '网络', '控制面板', 'this pc', 'recycle bin'})


def _running_process_names() -> List[str]:
    if os.name != 'nt':
        return []
    import ctypes.wintypes as wt

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [('dwSize', wt.DWORD), ('cntUsage', wt.DWORD), ('th32ProcessID', wt.DWORD),
                    ('th32DefaultHeapID', ctypes.c_size_t), ('th32ModuleID', wt.DWORD),
                    ('cntThreads', wt.DWORD), ('th32ParentProcessID', wt.DWORD),
                    ('pcPriClassBase', ctypes.c_long), ('dwFlags', wt.DWORD), ('szExeFile', ctypes.c_wchar * 260)]

    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        return []
    names: List[str] = []
    try:
        entry = PROCESSENTRY32W(dwSize=ctypes.sizeof(PROCESSENTRY32W))
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            names.append(entry.szExeFile)
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return names


def _in_monitors(x: int, y: int, monitors: Sequence[Dict[str, Any]]) -> bool:
    return any(m['left'] <= x <= m['right'] - 40 and m['top'] <= y <= m['bottom'] - 40 for m in monitors)


class BaseDesktopIconsBackend:
    def get_metrics(self) -> DisplayMetrics:
        raise NotImplementedError

    def get_icons(self) -> List[DesktopIcon]:
        raise NotImplementedError

    def set_icon_positions(self, positions: Sequence[Tuple[str, int, int]]) -> Dict[str, Tuple[int, int]]:
        raise NotImplementedError

    def display_obstructions(self) -> List[str]:
        return []


class FakeDesktopIconsBackend(BaseDesktopIconsBackend):
    def __init__(self, icons: Optional[List[DesktopIcon]] = None, metrics: Optional[DisplayMetrics] = None,
                 auto_arrange: bool = False, obstructions: Optional[List[str]] = None):
        self.obstructions = list(obstructions or [])
        self.metrics = metrics or DisplayMetrics(
            resolution=(1920, 1080),
            monitors=[{'id': 0, 'left': 0, 'top': 0, 'right': 1920, 'bottom': 1080, 'is_primary': True}],
            auto_arrange=auto_arrange,
        )
        defaults = icons or [
            DesktopIcon('icon_recycle_bin_system', '此电脑', 'system', 20, 20),
            DesktopIcon('icon_recycle_bin_2_system', '回收站', 'system', 20, 120),
            DesktopIcon('icon_calculator_shortcut', '计算器', 'shortcut', 20, 220),
            DesktopIcon('icon_paint_shortcut', '画图', 'shortcut', 20, 320),
            DesktopIcon('icon_notes_file', 'notes.txt', 'file', 140, 20),
        ]
        self.icons: Dict[str, DesktopIcon] = {icon.icon_id: icon for icon in defaults}

    def get_metrics(self) -> DisplayMetrics:
        return self.metrics

    def display_obstructions(self) -> List[str]:
        return list(self.obstructions)

    def get_icons(self) -> List[DesktopIcon]:
        return [DesktopIcon(**asdict(icon)) for icon in self.icons.values()]

    def set_icon_positions(self, positions: Sequence[Tuple[str, int, int]]) -> Dict[str, Tuple[int, int]]:
        if self.metrics.auto_arrange:
            raise DesktopIconsLayoutBlocked('Windows 自动排列已启用，无法移动图标。')
        verified: Dict[str, Tuple[int, int]] = {}
        for icon_id, x, y in positions:
            if icon_id in self.icons:
                icon = self.icons[icon_id]
                icon.x, icon.y = int(x), int(y)
                verified[icon_id] = (icon.x, icon.y)
        return verified


class Win32DesktopIconsBackend(BaseDesktopIconsBackend):
    IID_IFolderView = '{CDE725B0-CCC9-4519-917E-325D72FAB4CE}'

    def __init__(self):
        if os.name != 'nt':
            raise DesktopIconsUnavailable('Win32 desktop backend is only available on Windows.')

    def _get_listview_hwnd(self) -> int:
        import win32gui
        defview = win32gui.FindWindowEx(win32gui.FindWindow('Progman', None), 0, 'SHELLDLL_DefView', None)
        workerw = 0
        while not defview and (workerw := win32gui.FindWindowEx(0, workerw, 'WorkerW', None)):
            defview = win32gui.FindWindowEx(workerw, 0, 'SHELLDLL_DefView', None)
        return win32gui.FindWindowEx(defview, 0, 'SysListView32', None) if defview else 0

    def display_obstructions(self) -> List[str]:
        import win32gui
        found: List[str] = []
        with suppress(Exception):
            hwnd = self._get_listview_hwnd()
            if hwnd and not win32gui.IsWindowVisible(hwnd):
                found.append('Windows 桌面图标层当前是隐藏的（桌面图标被关闭或被整理软件接管）。')
        with suppress(Exception):
            hit = sorted({n.lower() for n in _running_process_names()} & _DESKTOP_ORGANIZER_PROCESSES)
            if hit:
                found.append('检测到桌面整理软件正在运行：' + '、'.join(hit) + '。')
        return found

    def get_metrics(self) -> DisplayMetrics:
        import win32api
        import win32gui
        width, height = win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1)
        monitors: List[Dict[str, Any]] = []
        with suppress(Exception):
            monitors = [{'id': i, 'left': l, 'top': t, 'right': r, 'bottom': b, 'is_primary': (l == 0 and t == 0)}
                        for i, (_h, _dc, (l, t, r, b)) in enumerate(win32api.EnumDisplayMonitors())]
        if not monitors:
            monitors = [{'id': 0, 'left': 0, 'top': 0, 'right': width, 'bottom': height, 'is_primary': True}]
        auto_arrange, align_to_grid = False, True
        hwnd = self._get_listview_hwnd()
        if hwnd:
            style = win32gui.GetWindowLong(hwnd, -16)
            auto_arrange = bool(style & 0x0100)  # LVS_AUTOARRANGE
        else:
            try:
                with self._shell_view() as view:
                    flags = int(view.GetCurrentInfo()[1])
            except Exception as exc:
                raise DesktopIconsUnavailable('未能通过 Windows 桌面视图获取布局配置。') from exc
            auto_arrange, align_to_grid = bool(flags & 0x0001), bool(flags & 0x0004)
        scale_factor = 1.0
        with suppress(Exception):
            if dpi := ctypes.windll.user32.GetDpiForSystem():
                scale_factor = round(dpi / 96.0, 2)
        return DisplayMetrics((width, height), monitors, scale_factor=scale_factor,
                              auto_arrange=auto_arrange, align_to_grid=align_to_grid)

    def get_icons(self) -> List[DesktopIcon]:
        for _ in range(3):
            if icons := self._read_via_folder_view():
                return icons
            time.sleep(0.05)
        raise DesktopIconsUnavailable('无法从 Windows Explorer 视图读取桌面图标真实物理坐标。')

    @staticmethod
    @contextmanager
    def _shell_view():
        import pythoncom
        import win32com.client as client
        from win32com.shell import shell, shellcon
        initialized = False
        try:
            with suppress(pythoncom.com_error):
                pythoncom.CoInitialize()
                initialized = True
            windows = client.Dispatch('{9BA05972-F6A8-11CF-A442-00A0C90A8F39}')
            desktop = windows.FindWindowSW(client.VARIANT(pythoncom.VT_I4, shellcon.CSIDL_DESKTOP),
                                           client.VARIANT(pythoncom.VT_EMPTY, None), 0x08, 0, 0x01)
            provider = desktop._oleobj_.QueryInterface(pythoncom.IID_IServiceProvider)
            browser = provider.QueryService(shell.SID_STopLevelBrowser, shell.IID_IShellBrowser)
            yield browser.QueryActiveShellView()
        finally:
            browser = provider = desktop = windows = None
            if initialized:
                with suppress(Exception):
                    pythoncom.CoUninitialize()

    def _items(self, folder):
        from win32com.shell import shell, shellcon
        desktop = shell.SHGetDesktopFolder()
        try:
            seen, items = set(), []
            for index in range(folder.ItemCount(shellcon.SVGIO_ALLVIEW)):
                pidl = folder.Item(index)
                name = desktop.GetDisplayNameOf([pidl], shellcon.SHGDN_NORMAL)
                lower = name.lower()
                kind = 'shortcut' if lower.endswith('.lnk') else 'system' if lower in _SYSTEM_ICON_NAMES else 'folder' if '.' not in lower else 'file'
                items.append((generate_icon_id(name, kind, seen), name, kind, pidl, index))
            return items
        finally:
            desktop = folder = None

    def _read_via_folder_view(self) -> List[DesktopIcon]:
        try:
            with self._shell_view() as view:
                folder = view.QueryInterface(self.IID_IFolderView)
                return [DesktopIcon(icon_id=k, name=n, item_type=t, x=int(xy[0]), y=int(xy[1]))
                        for k, n, t, pidl, _ in self._items(folder) if (xy := folder.GetItemPosition(pidl))]
        except Exception:
            return []

    def set_icon_positions(self, positions: Sequence[Tuple[str, int, int]]) -> Dict[str, Tuple[int, int]]:
        if self.get_metrics().auto_arrange:
            raise DesktopIconsLayoutBlocked('Windows 自动排列已启用，无法移动桌面图标。请在桌面右键菜单中关闭“自动排列图标”。')
        pos_map = {item[0]: (int(item[1]), int(item[2])) for item in positions}
        with self._shell_view() as view:
            folder = view.QueryInterface(self.IID_IFolderView)
            pidl_by_id = {k: pidl for k, _, _, pidl, _ in self._items(folder) if k in pos_map}
            verified: Dict[str, Tuple[int, int]] = {}
            for key, (x, y) in pos_map.items():
                if key not in pidl_by_id:
                    continue
                folder.SelectAndPositionItem(pidl_by_id[key], (x, y), 0)
                ax, ay = folder.GetItemPosition(pidl_by_id[key])
                verified[key] = (int(ax), int(ay))
            return verified


def _restore_plan(current, saved, monitors):
    by_id = {icon.icon_id: icon for icon in current}
    by_name = {icon.name: icon for icon in current}
    exact = by_id.keys() & {icon['icon_id'] for icon in saved}
    targets, unmatched, skipped = {}, [], []
    for item in saved:
        icon = by_id.get(item['icon_id'])
        if icon is None:
            icon = by_name.get(item['name'])
            if icon and icon.icon_id in exact:
                icon = None
        if icon and icon.icon_id not in targets:
            targets[icon.icon_id] = item['x'], item['y']
        else:
            unmatched.append(item['name'])

    fixed = [icon for icon in current if icon.icon_id not in targets]

    def skip(iid, reason):
        x, y = targets.pop(iid)
        fixed.append(by_id[iid])
        skipped.append({'icon_id': iid, 'name': by_id[iid].name, 'reason': f'目标位置 ({x},{y}) {reason}'})

    for iid, (x, y) in list(targets.items()):
        if not _in_monitors(x, y, monitors):
            skip(iid, '超出当前可见显示器区域。')
    # A skipped icon still occupies its old spot. Swaps among movable icons remain valid.
    while fixed:
        obstacle = fixed.pop()
        for iid, (x, y) in list(targets.items()):
            if abs(x - obstacle.x) < 40 and abs(y - obstacle.y) < 40:
                skip(iid, '与留在原位的图标重叠。')
    return [(iid, x, y) for iid, (x, y) in targets.items()], unmatched, skipped


def validate_layout_plan(
    current_icons: Sequence[DesktopIcon], proposed_moves: Sequence[Dict[str, Any]],
    metrics: DisplayMetrics, min_spacing_x: int = 40, min_spacing_y: int = 40,
) -> Tuple[bool, Optional[str]]:
    if metrics.auto_arrange:
        return False, 'Windows 桌面已开启“自动排列图标”，无法自定义位置。'
    existing = {icon.icon_id: icon for icon in current_icons}
    final = {icon.icon_id: (icon.x, icon.y) for icon in current_icons}
    for move in proposed_moves:
        icon_id, x, y = move.get('icon_id'), move.get('x'), move.get('y')
        if not icon_id or icon_id not in existing:
            return False, f'未知图标 ID 或桌面未发现该图标: {icon_id}'
        if type(x) is not int or type(y) is not int:
            return False, f'坐标必须为整数: icon_id={icon_id}, x={x}, y={y}'
        if not _in_monitors(x, y, metrics.monitors):
            return False, f'图标位置超出可见显示器区域: icon_id={icon_id}, x={x}, y={y}'
        final[icon_id] = (x, y)
    pos_list = list(final.items())
    for i, (id_a, (xa, ya)) in enumerate(pos_list):
        for id_b, (xb, yb) in pos_list[i + 1:]:
            if abs(xa - xb) < min_spacing_x and abs(ya - yb) < min_spacing_y:
                return False, f'图标排列存在重叠: “{existing[id_a].name}” ({xa},{ya}) 与 “{existing[id_b].name}” ({xb},{yb}) 距离过近。'
    return True, None


class DesktopIconsManager:
    def __init__(self, store: Any, character_id: str, backend: Optional[BaseDesktopIconsBackend] = None,
                 storage_rel_path: Optional[str] = None, cfg=None):
        self.cfg, self.store, self.character_id = cfg, store, character_id
        self.backend = backend or (Win32DesktopIconsBackend() if os.name == 'nt' else FakeDesktopIconsBackend())
        self.storage_path = storage_rel_path or f'{character_id}/desktop_icon_snapshots.jsonl'

    def read_desktop(self) -> Dict[str, Any]:
        metrics, icons = self.backend.get_metrics(), self.backend.get_icons()
        return {'metrics': metrics.to_dict(), 'icons': [i.to_dict() for i in icons], 'count': len(icons)}

    def take_snapshot(self, trigger: str = 'autonomous_arrange', *, metrics=None, icons=None) -> Dict[str, Any]:
        if self.store is None:
            raise DesktopIconsError('未配置本地存储组件，无法持久化桌面布局快照，拒绝修改。')
        metrics = metrics if metrics is not None else self.backend.get_metrics()
        icons = list(icons) if icons is not None else self.backend.get_icons()
        if not icons:
            raise DesktopIconsError('没有读到桌面图标，无法保存有效的布局快照，已拒绝修改。')
        now_dt = datetime.now().astimezone()
        now_str = now_dt.isoformat()
        digest = hashlib.sha256(f'{now_str}-{len(icons)}'.encode()).hexdigest()[:8]
        snapshot = {
            'snapshot_id': f'snap-{now_dt.strftime("%Y%m%d-%H%M%S")}-{digest}',
            'created_at': now_str, 'trigger': trigger, 'metrics': metrics.to_dict(),
            'icons': [i.to_dict() for i in icons], 'icon_count': len(icons),
        }
        self.store.append(self.storage_path, snapshot)
        return snapshot

    def list_snapshots(self, limit: int = 10) -> List[Dict[str, Any]]:
        return list(reversed(self.store.read(self.storage_path)[-limit:])) if self.store is not None else []

    def _obstructions(self) -> List[str]:
        with suppress(Exception):
            return list(self.backend.display_obstructions())
        return []

    def _visibility_fields(self, obstructions: List[str]) -> Dict[str, Any]:
        if not obstructions:
            return {'visible_on_screen': 'not_checked', 'obstructions': []}
        return {
            'visible_on_screen': False, 'obstructions': obstructions,
            'note': (identity_text('桌面图标层有遮挡，{user_name} 屏幕上可能看不到变化：', self.cfg)
                     + ' '.join(obstructions)
                     + identity_text(' 图标层被隐藏或被整理软件覆盖时，{user_name} 屏幕上看到的图标不会随之移动。请如实告诉 {user_name} 这次移动在她屏幕上可能看不到，不要说“整理好了”。', self.cfg)),
        }

    def _apply_and_verify_moves(self, moves, should_stop, total):
        applied, failed = [], []
        interrupted = uncertain = False
        for item in moves:
            if should_stop and should_stop():
                interrupted = True
                break
            try:
                if item[0] in self.backend.set_icon_positions([item]):
                    applied.append(item)
                else:
                    failed.append({'icon_id': item[0], 'error': '移动时未找到该图标。'})
            except Exception as exc:
                # Explorer can fail between positioning an icon and returning its coordinates.
                failed.append({'icon_id': item[0], 'error': str(exc)})
                uncertain = True
                break
        try:
            positions = {i.icon_id: (i.x, i.y) for i in self.backend.get_icons()}
        except Exception as exc:
            positions = {}
            failed.append({'error': f'图标位置读回失败：{exc}'})
        confirmed = sum(1 for iid, x, y in applied if (actual := positions.get(iid))
                        and abs(actual[0] - x) <= 50 and abs(actual[1] - y) <= 50)
        if confirmed == total:
            status = 'success'
        elif confirmed:
            status = 'partial'
        elif applied or uncertain:
            status = 'unconfirmed'
        else:
            status = 'interrupted' if interrupted else 'failed'
        obstructions = self._obstructions()
        return confirmed, positions, {
            'status': status, 'verified': status == 'success' and not obstructions,
            'interrupted': interrupted, 'failed_moves': failed, **self._visibility_fields(obstructions),
        }

    def arrange_icons(self, moves: Sequence[Dict[str, Any]], should_stop: Optional[Callable[[], bool]] = None,
                      trigger: str = 'autonomous_arrange') -> Dict[str, Any]:
        with desktop_access():
            if should_stop and should_stop():
                raise DesktopIconsPaused('操作前检测到用户活动或暂停信号，未调整图标。')
            metrics = self.backend.get_metrics()
            if metrics.auto_arrange:
                raise DesktopIconsLayoutBlocked('Windows 桌面开启了“自动排列图标”，无法自定义排列。')
            current_icons = self.backend.get_icons()
            ok, reason = validate_layout_plan(current_icons, moves, metrics)
            if not ok:
                raise DesktopIconsError(reason or '图标排列方案未通过安全校验。')
            snapshot = self.take_snapshot(trigger=trigger, metrics=metrics, icons=current_icons)
            positions = [(m['icon_id'], int(m['x']), int(m['y'])) for m in moves]
            moved, actual, result = self._apply_and_verify_moves(positions, should_stop, len(positions))
            return {
                **result, 'snapshot_id': snapshot['snapshot_id'], 'moved_count': moved,
                'total_requested': len(positions),
                'updated_positions': {iid: actual[iid] for iid, _, _ in positions if iid in actual},
            }

    def restore_snapshot(self, snapshot_id: Optional[str] = None, should_stop: Optional[Callable[[], bool]] = None) -> Dict[str, Any]:
        with desktop_access():
            if should_stop and should_stop():
                raise DesktopIconsPaused('恢复操作前检测到用户活动或暂停信号。')
            if self.store is None:
                raise DesktopIconsError('本地数据存储不可用，无法读取快照。')
            metrics = self.backend.get_metrics()
            if metrics.auto_arrange:
                raise DesktopIconsLayoutBlocked('Windows 桌面开启了“自动排列图标”，无法恢复图标位置。')
            snapshots = self.store.read(self.storage_path)
            if not snapshots:
                raise DesktopIconsError('暂无已保存的桌面图标布局快照。')
            if snapshot_id:
                target = next((s for s in snapshots if s.get('snapshot_id') == snapshot_id), None)
            else:
                target = next((s for s in reversed(snapshots) if s.get('trigger') != 'pre_restore'), None)
            if target is None:
                raise DesktopIconsError(f'未找到 ID 为 {snapshot_id} 的布局快照。' if snapshot_id else '未找到整理前的布局快照。')
            current_icons = self.backend.get_icons()
            snapshot_icons = target.get('icons', [])
            valid, unmatched, skipped = _restore_plan(current_icons, snapshot_icons, metrics.monitors)
            if not valid and not skipped:
                return {'status': 'no_match', 'snapshot_id': target['snapshot_id'], 'restored_count': 0,
                        'unmatched': unmatched, 'message': '快照中的图标均未在当前桌面找到（可能已被重命名或移除）。'}
            if not valid:
                return {'status': 'conflict_blocked', 'snapshot_id': target['snapshot_id'], 'restored_count': 0,
                        'skipped_conflicts': skipped, 'unmatched': unmatched,
                        'message': '所有目标位置都已被占用或超出屏幕范围，已取消恢复。'}
            pre = self.take_snapshot(trigger='pre_restore', metrics=metrics, icons=current_icons)
            restored, actual, result = self._apply_and_verify_moves(valid, should_stop, len(snapshot_icons))
            return {
                **result, 'snapshot_id': target['snapshot_id'], 'pre_restore_snapshot_id': pre['snapshot_id'],
                'restored_count': restored, 'total_snapshot_icons': len(snapshot_icons),
                'skipped_conflicts': skipped, 'unmatched': unmatched,
                'positions': {iid: actual[iid] for iid, _, _ in valid if iid in actual},
            }
