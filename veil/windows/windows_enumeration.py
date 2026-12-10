"""Win32 top-level window enumeration for read-only observation.

Ticket 406: the UIA3 desktop tree is unreliable on this machine, so window discovery never
asks UI Automation for the desktop children. Ticket 480 keeps this pure Win32 step in its own
module so the observer can add the foreground fallback without growing past the repo limit.
"""

DWMWA_CLOAKED = 14


def enumerate_top_level_windows():
    """Visible top-level windows in z-order (front to back), from Win32 only.

    Ticket 406: the UIA3 desktop tree is unreliable on this machine (it returns zero or one
    element), so window discovery no longer asks UI Automation for the desktop's children.
    Every later step still reads the chosen window through UI Automation by its HWND.
    """
    import ctypes.wintypes

    user32 = ctypes.windll.user32
    user32.IsWindowVisible.argtypes = [ctypes.wintypes.HWND]
    user32.IsWindowVisible.restype = ctypes.wintypes.BOOL
    user32.IsIconic.argtypes = [ctypes.wintypes.HWND]
    user32.IsIconic.restype = ctypes.wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [ctypes.wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.LPWSTR,
                                      ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.LPWSTR,
                                     ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [ctypes.wintypes.HWND,
                                                ctypes.POINTER(ctypes.wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = ctypes.wintypes.DWORD
    user32.GetWindowRect.argtypes = [ctypes.wintypes.HWND,
                                     ctypes.POINTER(ctypes.wintypes.RECT)]
    user32.GetWindowRect.restype = ctypes.wintypes.BOOL
    user32.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL,
                                                      ctypes.wintypes.HWND,
                                                      ctypes.wintypes.LPARAM),
                                   ctypes.wintypes.LPARAM]
    user32.EnumWindows.restype = ctypes.wintypes.BOOL
    try:
        dwmapi = ctypes.windll.dwmapi
        dwmapi.DwmGetWindowAttribute.argtypes = [ctypes.wintypes.HWND,
                                                 ctypes.wintypes.DWORD,
                                                 ctypes.c_void_p,
                                                 ctypes.wintypes.DWORD]
        dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
    except Exception:
        dwmapi = None

    rows = []

    def visit(hwnd, _param):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            title = ''
            if length > 0:
                buffer = ctypes.create_unicode_buffer(length + 1)
                if user32.GetWindowTextW(hwnd, buffer, length + 1):
                    title = buffer.value
            class_buffer = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, class_buffer, 128)
            pid = ctypes.wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            rect = ctypes.wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            cloaked = 0
            if dwmapi is not None:
                value = ctypes.c_int(0)
                if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(value),
                                                ctypes.sizeof(value)) == 0:
                    cloaked = int(value.value)
            rows.append({
                'handle': int(hwnd),
                'pid': int(pid.value),
                'title': title,
                'class_name': class_buffer.value,
                'minimized': bool(user32.IsIconic(hwnd)),
                'width': max(0, int(rect.right) - int(rect.left)),
                'height': max(0, int(rect.bottom) - int(rect.top)),
                'cloaked': cloaked,
            })
        except Exception:
            return True
        return True

    user32.EnumWindows(ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, ctypes.wintypes.HWND,
                                          ctypes.wintypes.LPARAM)(visit), 0)
    return rows
