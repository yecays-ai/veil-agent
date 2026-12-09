"""One process-wide gate for operations that share Windows desktop state."""
import ctypes
import threading
import weakref
from contextlib import contextmanager


_DESKTOP_LOCK = threading.RLock()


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


# Input this program generates (UIA keyboard fallback and other desktop actions) shows up in
# GetLastInputInfo like Lan's own. Each real-clock input tracker registers here so input made by one
# part of VEIL is not mistaken for Lan by another (a glance waiting 2 minutes after Peter typed, or
# Peter's next action refused right after an action went out).
_INPUT_TRACKERS = weakref.WeakSet()
_TRACKERS_LOCK = threading.Lock()


def register_input_tracker(tracker):
    """`tracker` provides note_program_input(), called when another part of VEIL made input."""
    with _TRACKERS_LOCK:
        _INPUT_TRACKERS.add(tracker)


def program_input_made(source):
    with _TRACKERS_LOCK:
        others = [tracker for tracker in _INPUT_TRACKERS if tracker is not source]
    for tracker in others:
        tracker.note_program_input()


# An input the program made still counts as "just now" for a moment before the real clock catches up.
OWN_INPUT_MARGIN_MS = 1500


class IdleClock:
    """How long Lan has been away from the keyboard and mouse, ignoring input this program made."""

    def __init__(self, last_input_ms, now_ms):
        self.last_input_ms, self.now_ms = last_input_ms, now_ms
        self.own_input_until = 0
        self.started_at_ms = self.human_input = now_ms()

    def note_program_input(self):
        self.own_input_until = self.now_ms()

    def mark_own_input(self):
        self.note_program_input()
        program_input_made(self)

    def idle_seconds(self):
        last = self.last_input_ms()
        if last > self.own_input_until + OWN_INPUT_MARGIN_MS:
            self.human_input = max(self.human_input, last)
        return max(0, self.now_ms() - self.human_input) / 1000


    def observed_idle_seconds(self):
        idle = self.idle_seconds()
        return idle if self.human_input != self.started_at_ms else None


def _windows_input_clock():
    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [('cbSize', ctypes.c_uint), ('dwTime', ctypes.c_uint)]

    def last_input_ms():
        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(LASTINPUTINFO)
        ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info))
        return info.dwTime

    def now_ms():
        return ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
    return last_input_ms, now_ms
