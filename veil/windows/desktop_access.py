"""One process-wide gate and thin pywin32 helpers for Windows desktop state."""
from contextlib import contextmanager
import os
from pathlib import Path
import stat
import threading
import weakref


_DESKTOP_LOCK = threading.RLock()
DWMWA_CLOAKED = 14


class DesktopBusy(RuntimeError):
    pass


@contextmanager
def desktop_access(timeout=0):
    """Serialize UIA reads with other foreground and clipboard work."""
    if not _DESKTOP_LOCK.acquire(timeout=max(0, float(timeout))):
        raise DesktopBusy('The Windows desktop resource is busy.')
    try:
        yield
    finally:
        _DESKTOP_LOCK.release()


_INPUT_TRACKERS = weakref.WeakSet()
_TRACKERS_LOCK = threading.Lock()
OWN_INPUT_MARGIN_MS = 1500


def register_input_tracker(tracker):
    """`tracker` provides note_program_input(), called when another part of VEIL made input."""
    with _TRACKERS_LOCK:
        _INPUT_TRACKERS.add(tracker)


def program_input_made(source):
    with _TRACKERS_LOCK:
        others = [tracker for tracker in _INPUT_TRACKERS if tracker is not source]
    for tracker in others:
        tracker.note_program_input()


def tick_delta(later, earlier):
    return (int(later) - int(earlier)) & 0xFFFFFFFF


def tick_is_after(candidate, reference):
    return 0 < tick_delta(candidate, reference) < 0x80000000


class IdleClock:
    """How long the user has been away from keyboard and mouse, ignoring input this program made."""

    def __init__(self, last_input_ms, now_ms):
        self.last_input_ms, self.now_ms = last_input_ms, now_ms
        self.own_input_until = None
        self.started_at_ms = self.human_input = int(now_ms()) & 0xFFFFFFFF

    def note_program_input(self):
        self.own_input_until = int(self.now_ms()) & 0xFFFFFFFF

    def idle_seconds(self):
        now_ms = int(self.now_ms()) & 0xFFFFFFFF
        last = int(self.last_input_ms()) & 0xFFFFFFFF
        reference = (self.human_input if self.own_input_until is None
                     else (self.own_input_until + OWN_INPUT_MARGIN_MS) & 0xFFFFFFFF)
        if tick_is_after(last, reference):
            self.human_input = last
            self.own_input_until = None
        delta = tick_delta(now_ms, self.human_input)
        return 0.0 if delta >= 0x80000000 else delta / 1000

    def observed_idle_seconds(self):
        idle = self.idle_seconds()
        return idle if self.human_input != self.started_at_ms else None


def _windows_input_clock():
    import win32api
    return (lambda: int(win32api.GetLastInputInfo()) & 0xFFFFFFFF,
            lambda: int(win32api.GetTickCount()) & 0xFFFFFFFF)


def pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == 'nt':
        import pywintypes
        import win32api
        import win32process
        try:
            handle = win32api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        except pywintypes.error:
            return False
        try:
            return win32process.GetExitCodeProcess(handle) == 259  # STILL_ACTIVE
        except pywintypes.error:
            return False
        finally:
            win32api.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _window_identity(hwnd):
    import win32gui
    import win32process
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    return int(pid), win32gui.GetWindowText(hwnd), win32gui.GetClassName(hwnd)


def enumerate_top_level_windows():
    """Visible top-level windows in z-order (front to back), from Win32 only."""
    import ctypes
    from ctypes import wintypes
    import win32gui

    try:
        dwmapi = ctypes.windll.dwmapi
        dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
    except (AttributeError, OSError):
        dwmapi = None

    rows = []

    def visit(hwnd, _param):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            pid, title, class_name = _window_identity(hwnd)
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            cloaked = 0
            if dwmapi is not None:
                value = ctypes.c_int(0)
                if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value)) == 0:
                    cloaked = int(value.value)
            rows.append({
                'handle': int(hwnd), 'pid': pid, 'title': title, 'class_name': class_name,
                'minimized': bool(win32gui.IsIconic(hwnd)),
                'width': max(0, right - left), 'height': max(0, bottom - top), 'cloaked': cloaked,
            })
        except Exception:
            return True
        return True

    win32gui.EnumWindows(visit, None)
    return rows


def foreground_window_identity():
    import pywintypes
    import win32gui
    handle = win32gui.GetForegroundWindow()
    if not handle:
        return None
    try:
        return _window_identity(handle)
    except pywintypes.error:
        return None


_USER_FOLDER_IDS = {
    'desktop': 'FOLDERID_Desktop',
    'documents': 'FOLDERID_Documents',
    'pictures': 'FOLDERID_Pictures',
    'downloads': 'FOLDERID_Downloads',
}


def known_user_folder(name):
    """The real (possibly OneDrive-redirected) Windows user folder."""
    if os.name == 'nt':
        import pywintypes
        from win32com.shell import shell
        try:
            return Path(shell.SHGetKnownFolderPath(getattr(shell, _USER_FOLDER_IDS[name])))
        except pywintypes.com_error as exc:
            raise OSError(f'Windows could not locate {name}.') from exc
    return Path.home() / name.title()


def desktop_item_names(limit=40, *, folder_for=None):
    """Names (never contents) of what sits on the user's Desktop, for a glance at the bare desktop."""
    try:
        base = folder_for('desktop') if callable(folder_for) else known_user_folder('desktop')
        entries = sorted(base.iterdir(), key=lambda entry: entry.stat().st_mtime, reverse=True)
    except OSError:
        return None
    names = []
    for entry in entries:
        try:
            hidden = getattr(entry.stat(), 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_HIDDEN', 2)
        except OSError:
            continue
        if hidden or entry.name.startswith('.') or entry.name.casefold() == 'desktop.ini':
            continue
        names.append(entry.name + ('/' if entry.is_dir() else ''))
    return names[:limit], len(names) > limit
