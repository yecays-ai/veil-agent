"""Isolated Windows input and desktop fixtures shared by tool-path tests."""
import contextlib

from veil.windows.windows_desktop import ObservationError
from veil.windows.windows_input import InteractionPaused

WINDOW_ID = 'w-' + '1' * 24
CONTROL_ID = 'c-' + '2' * 24
NOTEPAD_PATH = r'C:\Windows\System32\notepad.exe'


class FakeInputMonitor:
    def __init__(self, idle=True):
        self.idle = idle
        self.version = 0
        self.input_during_idle_check = False

    def require_idle(self, _minimum_seconds):
        if self.input_during_idle_check:
            self.version += 1
            self.input_during_idle_check = False
        if not self.idle:
            raise InteractionPaused('Recent human input has priority.')

    def idle_seconds(self):
        if getattr(self, 'idle_sequence', None):
            return self.idle_sequence.pop(0)
        return 10 if self.idle else 0

    def snapshot(self):
        return self.version

    def changed_since(self, snapshot):
        return self.version != snapshot

    @contextlib.contextmanager
    def own_input(self):
        yield


class FakeInteractionBackend:
    def __init__(self, monitor=None):
        self.monitor = monitor
        self.windows = [{
            'id': WINDOW_ID,
            'handle': 100,
            'pid': 200,
            'created': 300,
            'process_path': NOTEPAD_PATH,
            'process': 'notepad.exe',
            'title': 'Untitled - Notepad',
            'state': 'visible, foreground',
            'foreground': True,
        }]
        self.control = {
            'control_id': CONTROL_ID,
            'type': 'EditControl',
            'name': 'Text Editor',
            'automation_id': 'TextBox',
            'parent_type': 'WindowControl',
            'ancestor_labels': (),
            'enabled': True,
            'offscreen': False,
            'read_only': False,
            'patterns': ['value'],
        }
        self.value = ''
        self.launches = 0
        self.actions = []
        self.confirm_action = True
        self.raise_on_action = None
        self.on_action = None
        self.list_error = None
        self.inspect_calls = 0
        self.after_approval_control = None
        self.launch_error = None

    def _check_default_desktop(self):
        pass

    def list_windows(self, _stopped):
        if self.list_error:
            raise self.list_error
        return [dict(window) for window in self.windows]

    def inspect_control(self, _selected, control_id, _stopped):
        if control_id != CONTROL_ID:
            raise ObservationError('stale control')
        self.inspect_calls += 1
        if self.inspect_calls > 1 and self.after_approval_control is not None:
            return dict(self.after_approval_control)
        return dict(self.control)

    def apply_control_action(self, _selected, control_id, action, text, _stopped,
                             _monitor, _input_snapshot, *, validate_control=None):
        meta = self.inspect_control(_selected, control_id, _stopped)
        if validate_control:
            validate_control(_selected, meta, _stopped)
        self.actions.append((action, text))
        if self.on_action:
            self.on_action()
        if self.raise_on_action:
            raise self.raise_on_action
        if action == 'set_text':
            self.value = text
        if action == 'invoke' and self.confirm_action:
            return {'dispatch_confirmed': True, 'outcome_verified': False}
        return {'confirmed': self.confirm_action, 'verification': 'fake_readback'}

    def manage_window(self, _selected, action, _stopped, _monitor, _input_snapshot):
        self.actions.append((action, None))
        return {'confirmed': True, 'verification': 'fake_window_state'}

    def frame_geometry(self, _selected, frame_id):
        if frame_id != 'b' * 24:
            raise ObservationError('The observed window changed; observe it again.')
        return (0, 0, 800, 600), (0, 0, 800, 600), 96

    def canvas_target(self, _selected, _point, _stopped):
        return {}

    def apply_canvas_action(self, _selected, action, paths, _stopped, _monitor, _input_snapshot, *, targets, frame_id):
        self.actions.append((action, paths))
        if self.on_action:
            self.on_action()
        if self.raise_on_action:
            raise self.raise_on_action
        return {'confirmed': self.confirm_action, 'action': action}

    def capture_window(self, _selected, _stopped):
        # 1x1 transparent PNG data URI
        return 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII='

    def start_application(self, app, _stopped, _monitor, _input_snapshot):
        if self.launch_error:
            raise self.launch_error
        self.launches += 1
        return object()
