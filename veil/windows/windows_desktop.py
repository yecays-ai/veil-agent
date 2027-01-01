"""Native read-only Windows window discovery, UI Automation and WGC capture primitives."""
import base64
import ctypes
import ctypes.wintypes
import hashlib
import json
import os
import struct
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path, PureWindowsPath

from veil.windows.desktop_access import (
    enumerate_top_level_windows,
    foreground_window_identity,
)
from veil.windows.windows_discovery import (
    BROWSER_PROCESSES,
    PROTECTED_PROCESSES,
    SENSITIVE_WINDOW_TITLE,
    is_file_dialog_control,
    safe_window_capture,
    sensitive_control_label,
)

MAX_TREE_DEPTH, MAX_SCAN_CONTROLS = 32, 2500
MAX_WINDOW_TITLE, MAX_CONTROL_TEXT = 180, 1200
MAX_SCREENSHOT_BYTES, MAX_CAPTURE_PIXELS = 5 * 1024 * 1024, 8_000_000
UIA_SEARCH_TIMEOUT_SECONDS = 2
BLANK_DOMINANT_SHARE, BLANK_SAMPLE_PIXELS = 0.995, 20000
_SHELL_CLASSES = frozenset({'Progman', 'Shell_TrayWnd', 'WorkerW'})
_FRIENDLY_APPS = {
    'codex': 'Codex', 'notepad': 'Notepad', 'code': 'Visual Studio Code', 'devenv': 'Visual Studio',
    'explorer': 'File Explorer', 'chrome': 'Google Chrome', 'msedge': 'Microsoft Edge',
    'firefox': 'Firefox', 'qq': 'QQ',
}

class ObservationError(RuntimeError):
    pass


class ProtectedWindow(ObservationError):
    pass


class ObservationDegraded(ObservationError):
    pass


class InputDesktopLocked(ObservationDegraded):
    pass


class ObservationPaused(ObservationError):
    pass


class WindowsToolResult(str):
    def __new__(cls, text, *, image_data_uri=None, activity_detail=None, fix=None, received=None):
        val = super().__new__(cls, text)
        val.image_data_uri, val.activity_detail, val.fix, val.received = image_data_uri, activity_detail, fix, received
        return val


class ControlReadResult(list):
    def __init__(self, controls, *, truncated=False):
        super().__init__(controls)
        self.truncated = bool(truncated)


def _text(value, maximum=None):
    if value is None:
        return ''
    s = ' '.join(str(value).replace('\x00', '').split())
    return s if maximum is None or len(s) <= maximum else s[:maximum] + '…'


def _safe_attr(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def cancel_synchronous_io(thread):
    """Best-effort CancelSynchronousIo so a wedged UIA RPC thread can unwind."""
    if os.name != 'nt':
        return False
    try:
        k32 = ctypes.windll.kernel32
        k32.OpenThread.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
        k32.OpenThread.restype = ctypes.wintypes.HANDLE
        k32.CancelSynchronousIo.argtypes = [ctypes.wintypes.HANDLE]
        k32.CancelSynchronousIo.restype = ctypes.wintypes.BOOL
        k32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
        k32.CloseHandle.restype = ctypes.wintypes.BOOL
        handle = k32.OpenThread(0x0001, False, thread.native_id)
        if not handle:
            return False
        try:
            return bool(k32.CancelSynchronousIo(handle))
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return False


def _is_protected_window(w):
    return str(w.get('process', '')).casefold() in PROTECTED_PROCESSES or bool(SENSITIVE_WINDOW_TITLE.search(str(w.get('title', ''))))


def _control_labels(control):
    return _text(control.Name), _safe_attr(lambda: _text(control.AutomationId), '')


def _control_identity(window_id, control, path, auto_id, kind, name):
    rt_id = _safe_attr(lambda: list(control.GetRuntimeId()), [])
    key = json.dumps([window_id, list(path), rt_id, auto_id, kind, name], ensure_ascii=False, separators=(',', ':')).encode()
    return 'c-' + hashlib.sha256(key).hexdigest()[:24]


def _control_patterns(control):
    table = (('invoke', 'GetInvokePattern'), ('select', 'GetSelectionItemPattern'), ('toggle', 'GetTogglePattern'),
             ('expand-collapse', 'GetExpandCollapsePattern'), ('value', 'GetValuePattern'))
    return [label for label, method in table if _safe_attr(lambda m=method: getattr(control, m)())]


def capture_looks_blank(colors):
    if not len(colors):
        return True
    step = max(1, len(colors) // BLANK_SAMPLE_PIXELS)
    counts = {}
    samples = [int(v) & 0xFFFFFF for v in colors[::step]]
    for v in samples:
        counts[v] = counts.get(v, 0) + 1
    return len(counts) <= 2 or max(counts.values()) / len(samples) >= BLANK_DOMINANT_SHARE


class WindowsDesktopBackend:
    """pywin32/UIA adapter. All methods run under desktop_access."""

    def _uia(self):
        import uiautomation as auto
        return auto

    @staticmethod
    def _cancelled(stopped):
        if stopped():
            raise ObservationPaused('The autonomous activity was paused.')

    @staticmethod
    def _check_default_desktop():
        if os.name != 'nt':
            raise ObservationError('Windows desktop observation is only available on Windows.')
        import pywintypes
        import win32service
        try:
            desktop = win32service.OpenInputDesktop(0, False, 0x0001)
        except pywintypes.error as exc:
            raise ObservationDegraded('The Windows input desktop is unavailable; observation stopped.') from exc
        try:
            name = win32service.GetUserObjectInformation(desktop, win32service.UOI_NAME)
        except pywintypes.error as exc:
            raise ObservationDegraded('The Windows input desktop could not be verified; observation stopped.') from exc
        finally:
            desktop.CloseDesktop()
        if str(name).casefold() != 'default':
            raise InputDesktopLocked('The computer is on a locked or secure Windows desktop; observation stopped.')

    @staticmethod
    def _process_info(pid):
        import ctypes.wintypes as wt
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenProcess.restype = wt.HANDLE
        k32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
        k32.QueryFullProcessImageNameW.restype = wt.BOOL
        k32.GetProcessTimes.argtypes = [wt.HANDLE, *(ctypes.POINTER(wt.FILETIME),) * 4]
        k32.GetProcessTimes.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        handle = k32.OpenProcess(0x1000, False, pid)
        if not handle:
            return None
        try:
            size = wt.DWORD(2048)
            buf = ctypes.create_unicode_buffer(size.value)
            created, exited, kern, user = (wt.FILETIME() for _ in range(4))
            if not (k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
                    and k32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kern), ctypes.byref(user))):
                return None
            return buf.value, (created.dwHighDateTime << 32) | created.dwLowDateTime
        finally:
            k32.CloseHandle(handle)

    @staticmethod
    def _window_id(pid, hwnd, process_path, created):
        return 'w-' + hashlib.sha256(f'{pid}|{hwnd}|{process_path.casefold()}|{created}'.encode()).hexdigest()[:24]

    @staticmethod
    def _friendly_app(process):
        stem = Path(process).stem.casefold()
        return _FRIENDLY_APPS.get(stem, stem.replace('-', ' ').replace('_', ' ').title() or 'Application')

    def foreground_identity(self):
        identity = foreground_window_identity()
        if identity is None:
            return None
        pid, title, class_name = identity
        info = self._process_info(pid) if pid else None
        return {'pid': pid, 'process': PureWindowsPath(info[0]).name.casefold() if info else '',
                'title': _text(title, MAX_WINDOW_TITLE), 'class_name': class_name}

    def list_windows(self, stopped):
        import win32gui
        self._check_default_desktop()
        return self._windows_from_rows(enumerate_top_level_windows(), int(win32gui.GetForegroundWindow() or 0), stopped)

    def _windows_from_rows(self, rows, foreground, stopped):
        result = []
        for row in rows:
            self._cancelled(stopped)
            cls = _text(row['class_name'], 100)
            title = _text(row['title'])
            if (row['cloaked'] or cls in _SHELL_CLASSES or SENSITIVE_WINDOW_TITLE.search(title)
                    or (not row['minimized'] and row['width'] <= 120 and row['height'] <= 100)):
                continue
            if not title and (cls == '#32770' or row['minimized'] or row['width'] <= 120 or row['height'] <= 100
                              or not row.get('titleless_main')):
                continue
            info = self._process_info(row['pid'])
            if not info:
                continue
            process_path, created = info
            process = PureWindowsPath(process_path).name.casefold()
            if _is_protected_window({'process': process, 'title': title}):
                continue
            is_fg = row['handle'] == foreground
            result.append({
                'id': self._window_id(row['pid'], row['handle'], process_path, created),
                'app': self._friendly_app(process), 'process': process, 'title': title,
                'state': ', '.join(filter(None, ('minimized' if row['minimized'] else 'visible', 'foreground' if is_fg else ''))),
                'foreground': is_fg, 'handle': row['handle'], 'pid': row['pid'],
                'process_path': process_path, 'created': created,
                'width': row['width'], 'height': row['height'], 'class_name': cls,
            })
        return result

    @staticmethod
    @contextmanager
    def _uia_search(auto):
        with auto.UIAutomationInitializerInThread():
            old = getattr(getattr(auto, 'uiautomation', auto), 'TIME_OUT_SECOND', None)
            setter = getattr(auto, 'SetGlobalSearchTimeout', None)
            if callable(setter):
                setter(UIA_SEARCH_TIMEOUT_SECONDS)
            try:
                yield
            finally:
                setter = getattr(auto, 'SetGlobalSearchTimeout', None)
                if old is not None and callable(setter):
                    setter(old)

    def _revalidate(self, selected, stopped):
        self._cancelled(stopped)
        current = next((i for i in self.list_windows(stopped) if i.get('id') == selected.get('id')), None)
        if current is None or current.get('handle') != selected.get('handle'):
            raise ObservationError('The selected window changed or closed. List windows again before observing it.')
        return current

    @staticmethod
    def _check_password(control, error):
        try:
            is_pw = bool(control.IsPassword)
        except ProtectedWindow:
            raise
        except Exception as exc:
            raise ObservationError(error) from exc
        if is_pw:
            raise ProtectedWindow('A password field was detected.')

    def read_controls(self, selected, stopped):
        current = self._revalidate(selected, stopped)
        auto = self._uia()
        self._check_default_desktop()
        controls = []
        keep_types = {'ButtonControl', 'EditControl', 'DocumentControl', 'ListControl', 'ListItemControl',
                      'ComboBoxControl', 'CheckBoxControl', 'RadioButtonControl', 'TabItemControl'}
        with self._uia_search(auto):
            root = auto.ControlFromHandle(current['handle'])
            if not root:
                raise ObservationError('The selected window no longer has a readable UI Automation root.')
            pending, incomplete = [(root, (), None, False)], False
            for count in range(1, MAX_SCAN_CONTROLS + 1):
                if not pending:
                    break
                self._cancelled(stopped)
                control, path, parent_type, sens_parent = pending.pop()
                try:
                    kind = str(control.ControlTypeName or '')
                    if kind in ('EditControl', 'DocumentControl'):
                        self._check_password(control, 'An input field could not be checked safely.')
                    name, auto_id = _control_labels(control)
                    sensitive = sensitive_control_label(control, name, auto_id)
                    sens_input = sens_parent or (sensitive and kind in ('EditControl', 'DocumentControl'))
                    if not bool(control.IsOffscreen):
                        item = {'control_id': _control_identity(current['id'], control, path, auto_id, kind, name), 'type': kind[:80],
                                'name': '' if sens_parent else _text(name, 240), 'automation_id': _text(auto_id, 160), 'parent_type': parent_type,
                                'enabled': bool(control.IsEnabled), 'offscreen': False}
                        if kind in ('EditControl', 'DocumentControl') and (ro := _safe_attr(lambda c=control: bool(c.IsReadOnly))) is not None:
                            item['read_only'] = ro
                        if kind in ('ListItemControl', 'TabItemControl', 'RadioButtonControl') and (sel := _safe_attr(lambda c=control: bool(c.IsSelected))) is not None:
                            item['selected'] = sel
                        if kind in ('ButtonControl', 'EditControl', 'DocumentControl', 'ListItemControl', 'TabItemControl') and (foc := _safe_attr(lambda c=control: bool(c.HasKeyboardFocus))) is not None:
                            item['focused'] = foc
                        value = self._control_value(control, kind) if not sens_input else ''
                        if sens_input or (sensitive and value):
                            item['sensitive_input'] = True
                        elif value:
                            item['value'] = _text(value, MAX_CONTROL_TEXT)
                        item['patterns'] = _control_patterns(control)
                        if kind in ('CheckBoxControl', 'RadioButtonControl') and (pat := _safe_attr(lambda c=control: c.GetTogglePattern())):
                            if (st := _safe_attr(lambda p=pat: int(p.ToggleState) == 1)) is not None:
                                item['checked'] = st
                        if sens_input or item['name'] or item.get('value') or kind in keep_types:
                            controls.append(item)
                    children = control.GetChildren()
                    room = MAX_SCAN_CONTROLS - count - len(pending)
                    if len(path) >= MAX_TREE_DEPTH or len(children) > room:
                        incomplete |= bool(children)
                    if len(path) < MAX_TREE_DEPTH:
                        next_sens = sens_parent or (sensitive and kind in ('GroupControl', 'PaneControl'))
                        for i in range(min(room, len(children)) - 1, -1, -1):
                            pending.append((children[i], path + (i,), kind, next_sens))
                except (ProtectedWindow, ObservationPaused, ObservationError):
                    raise
                except Exception:
                    incomplete = True
            return ControlReadResult(controls, truncated=incomplete or bool(pending))

    @staticmethod
    def _control_value(control, kind):
        if kind not in ('EditControl', 'DocumentControl', 'TextControl', 'ListItemControl', 'DataItemControl', 'ComboBoxControl'):
            return ''
        if (pat := _safe_attr(lambda: control.GetValuePattern())):
            if (value := _safe_attr(lambda: pat.Value)) is not None:
                return str(value)
        if kind in ('EditControl', 'DocumentControl'):
            return _safe_attr(lambda: control.GetTextPattern().DocumentRange.GetText(MAX_CONTROL_TEXT + 1))
        return None

    @staticmethod
    @contextmanager
    def _physical_desktop_coordinates():
        # Match DWM's physical-pixel frame with a per-monitor aware Win32 client rect.
        setter = ctypes.windll.user32.SetThreadDpiAwarenessContext
        setter.argtypes, setter.restype = (ctypes.c_void_p,), ctypes.c_void_p
        previous = setter(ctypes.c_void_p(-4))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        if not previous:
            raise ObservationError('Windows did not provide a physical-pixel coordinate context.')
        try:
            yield
        finally:
            setter(previous)

    @classmethod
    def _visual_geometry(cls, selected):
        import ctypes.wintypes as wt

        import win32gui
        hwnd = selected['handle']
        if (not selected.get('foreground') or selected.get('process') in BROWSER_PROCESSES
                or is_file_dialog_control({}, selected)):
            raise ObservationError('Visual clicks require a foreground non-browser app window, not a system dialog.')
        rect = wt.RECT()
        dwm = ctypes.windll.dwmapi.DwmGetWindowAttribute
        dwm.argtypes, dwm.restype = (wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD), ctypes.c_long
        get_dpi = ctypes.windll.user32.GetDpiForWindow
        get_dpi.argtypes, get_dpi.restype = (wt.HWND,), wt.UINT
        with cls._physical_desktop_coordinates():
            if dwm(hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)) != 0 or not (dpi := get_dpi(hwnd)):
                raise ObservationError('Windows did not provide the visible frame bounds.')
            left, top, right, bottom = win32gui.GetClientRect(hwnd)
            client = (*win32gui.ClientToScreen(hwnd, (left, top)), *win32gui.ClientToScreen(hwnd, (right, bottom)))
        return (rect.left, rect.top, rect.right, rect.bottom), client, dpi

    @staticmethod
    def _visual_frame_id(selected, geometry):
        # This token identifies the coordinate space, never the window's pixel contents.
        return hashlib.sha256(repr((selected['id'], geometry)).encode('ascii')).hexdigest()[:24]

    def capture_window(self, selected, stopped, *, allow_browser=False, visual_geometry=False, capture_if=None):
        current = self._revalidate(selected, stopped)
        self._check_default_desktop()
        self._cancelled(stopped)
        # Resolve screen coordinates first, then read the current UIA tree at the acquisition boundary.
        geometry = _safe_attr(lambda: self._visual_geometry(current)) if visual_geometry and os.name == 'nt' else None
        controls = self.read_controls(current, stopped)
        if capture_if is not None and not capture_if(controls):
            return None
        if not allow_browser and current.get('process') in BROWSER_PROCESSES:
            raise ObservationError('A browser window is not captured as a visual fallback.')
        if current.get('state') and 'minimized' in current['state']:
            raise ObservationError('The selected window is minimized; it was not activated for capture.')
        if current.get('width', 0) * current.get('height', 0) > MAX_CAPTURE_PIXELS:
            raise ObservationError('The selected window is too large for a bounded screenshot.')
        if current['title'] != selected['title'] or not safe_window_capture(controls):
            raise ObservationError('Protected or incomplete window controls; no screenshot was taken.')
        self._cancelled(stopped)
        image = self._capture_window_png(current['handle'])
        self._cancelled(stopped)
        after = self._revalidate(current, stopped)
        if after['title'] != current['title']:
            raise ObservationError('The page changed during capture; no screenshot was attached.')
        if ((frame := getattr(image, 'screenshot_frame', None)) and geometry is not None
                and geometry == _safe_attr(lambda: self._visual_geometry(after))):
            (left, top, right, bottom), (cl, ct, cr, cb), _ = geometry
            if (frame['width'], frame['height']) == (right - left, bottom - top):
                frame['frame_id'] = self._visual_frame_id(current, geometry)
                frame['client_rect'] = [cl - left, ct - top, cr - left, cb - top]
        return image

    @staticmethod
    def _capture_window_raw_png(handle):
        import numpy as np
        from PIL import Image
        try:
            from wgcapture import WGCaptureError, capture_screen
        except ImportError as exc:
            raise ObservationError('Windows window-capture component is not installed.') from exc
        try:
            rgba = capture_screen(handle, timeout=2.0, cursor=False, border=True)
        except WGCaptureError as exc:
            raise ObservationError(f'Windows window capture failed: {exc}') from exc
        h, w = rgba.shape[:2]
        if not h or not w or h * w > MAX_CAPTURE_PIXELS:
            raise ObservationError('The window frame was empty or too large.')
        stride = max(1, int((h * w / BLANK_SAMPLE_PIXELS) ** 0.5))
        if capture_looks_blank(np.ascontiguousarray(rgba[::stride, ::stride]).view(np.uint32).ravel()):
            raise ObservationError('The selected window returned a blank or black frame.')
        encoded = BytesIO()
        Image.fromarray(rgba).convert('RGB').save(encoded, 'PNG')
        if encoded.tell() > MAX_SCREENSHOT_BYTES:
            raise ObservationError('The encoded window frame exceeded 5 MiB.')
        return encoded.getvalue()

    @classmethod
    def _capture_window_png(cls, handle):
        png = cls._capture_window_raw_png(handle)
        width, height = struct.unpack_from('>II', png, 16)  # IHDR of the PNG we just encoded.
        image = WindowsToolResult('data:image/png;base64,' + base64.b64encode(png).decode('ascii'))
        image.screenshot_frame = {'width': width, 'height': height, 'origin': 'top-left', 'space': 'image_pixels'}
        return image
