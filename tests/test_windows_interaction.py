import contextlib
import concurrent.futures
import time
import json
import os
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.windows.desktop_access import desktop_access
from veil.tools.tools_agent import FilesystemTools, permitted_tools, tool_policy
from veil.core.veil_agent import Budget, Chat, Store, load_character
from veil.windows.windows_input import MAX_KEYBOARD_FALLBACK_CHARS
from veil.windows.windows_interaction import (
    HumanTookOver,
    InteractionPaused,
    InteractionUncertain,
    WINDOWS_INTERACTION_TOOL_SCHEMAS,
    WindowsInteractionBackend,
    WindowsInteractionTools,
    load_application_allowlist,
    validate_applications,
)
from veil.windows.windows_observer import ObservationError, WINDOW_TOOL_SCHEMAS, WindowsToolResult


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
        self.launch_url = None
        self.launch_error = None
        self.open_window_on_launch = True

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
                             _monitor, _input_snapshot):
        if control_id != CONTROL_ID:
            raise ObservationError('stale control')
        self.actions.append((action, text))
        if self.on_action:
            self.on_action()
        if self.raise_on_action:
            raise self.raise_on_action
        if action == 'set_text':
            self.value = text
        return {'confirmed': self.confirm_action, 'verification': 'fake_readback'}

    def manage_window(self, _selected, action, _stopped, _monitor, _input_snapshot):
        self.actions.append((action, None))
        return {'confirmed': True, 'verification': 'fake_window_state'}

    def apply_canvas_action(self, _selected, action, params, _stopped, _monitor, _input_snapshot):
        self.actions.append((action, params))
        if self.on_action:
            self.on_action()
        if self.raise_on_action:
            raise self.raise_on_action
        return {'confirmed': self.confirm_action, 'action': action}

    def capture_window(self, _selected, _stopped):
        # 1x1 transparent PNG data URI
        return 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII='

    def start_application(self, app, _stopped, _monitor, _input_snapshot, *, url=None):
        if self.launch_error:
            raise self.launch_error
        self.launches += 1
        self.launch_url = url
        if url is not None and self.open_window_on_launch:
            self.windows.append({
                'id': 'chrome-guest-window', 'handle': 102, 'title': 'Guest page',
                'process_path': r'C:\Program Files\Google\Chrome\Application\chrome.exe',
                'foreground': False,
            })
        return object()


class WindowsInteractionTests(unittest.TestCase):
    def test_activation_never_attaches_input_queues_and_skips_foreground_noop(self):
        for foreground, denied in ((100, False), (200, False), (200, True)):
            with self.subTest(foreground=foreground, denied=denied):
                state = {'foreground': foreground}
                api = SimpleNamespace(IsWindow=lambda _: True, IsIconic=lambda _: False,
                    GetForegroundWindow=lambda: state['foreground'],
                    GetWindowThreadProcessId=lambda *_: 2,
                    AttachThreadInput=Mock(side_effect=RuntimeError('input queue attachment may hang')),
                    BringWindowToTop=Mock(),
                    SetForegroundWindow=Mock(side_effect=lambda hwnd: None if denied else state.update(foreground=hwnd)))
                focus = Mock(side_effect=lambda: state.update(foreground=100))
                backend = WindowsInteractionBackend()
                backend._revalidate = lambda selected, _: selected
                backend._check_default_desktop = lambda: None
                backend._window_api = lambda: api
                backend._foreground_window = api.GetForegroundWindow
                backend._uia = lambda: SimpleNamespace(UIAutomationInitializerInThread=contextlib.nullcontext,
                    ControlFromHandle=lambda _: SimpleNamespace(SetFocus=focus))
                with patch('veil.windows.windows_input.ctypes.windll', SimpleNamespace(
                        kernel32=SimpleNamespace(GetCurrentThreadId=lambda: 1)), create=True):
                    result = backend.manage_window({'id': WINDOW_ID, 'handle': 100}, 'activate',
                                                   lambda: False, FakeInputMonitor(), 0)
                self.assertTrue(result['confirmed'])
                self.assertEqual(api.SetForegroundWindow.call_count, int(foreground != 100))
                self.assertEqual(focus.call_count, int(denied))
                api.AttachThreadInput.assert_not_called()

    def test_failed_uia_focus_fallback_is_uncertain_not_ordinary_error(self):
        for focus in (Mock(side_effect=RuntimeError('boom')), Mock(return_value=False)):
            with self.subTest(focus=focus):
                state = {'foreground': 200}
                api = SimpleNamespace(IsWindow=lambda _: True, IsIconic=lambda _: False,
                    GetForegroundWindow=lambda: state['foreground'], SetForegroundWindow=Mock())
                backend = WindowsInteractionBackend()
                backend._revalidate = lambda selected, _: selected
                backend._check_default_desktop = lambda: None
                backend._window_api = lambda: api
                backend._foreground_window = api.GetForegroundWindow
                backend._uia = lambda: SimpleNamespace(UIAutomationInitializerInThread=contextlib.nullcontext,
                    ControlFromHandle=lambda _: SimpleNamespace(SetFocus=focus))
                with self.assertRaises(InteractionUncertain):
                    backend.manage_window({'id': WINDOW_ID, 'handle': 100}, 'activate',
                                          lambda: False, FakeInputMonitor(), 0)

    def test_live_document_reads_readonly_from_value_pattern(self):
        from veil.windows.windows_observer import _control_identity
        pattern = SimpleNamespace(IsReadOnly=False)
        control = SimpleNamespace(ControlTypeName='DocumentControl', Name='Test document',
            AutomationId='editor', IsPassword=False, IsEnabled=True, IsOffscreen=False,
            GetRuntimeId=lambda: [1, 2], GetChildren=lambda: [], GetValuePattern=lambda: pattern)
        backend = WindowsInteractionBackend()
        selected = {'id': WINDOW_ID, 'handle': 100}
        backend._revalidate = lambda *_: selected
        backend._uia = lambda: SimpleNamespace(ControlFromHandle=lambda _: control)
        token = _control_identity(WINDOW_ID, control, ())
        _, metadata = backend._find_control(selected, token, lambda: False)
        self.assertFalse(metadata['read_only'])
        pattern.IsReadOnly = True
        self.assertTrue(backend._find_control(selected, token, lambda: False)[1]['read_only'])
        control.GetValuePattern = lambda: None
        self.assertTrue(backend._find_control(selected, token, lambda: False)[1]['read_only'])

    def make_tools(self, *, monitor=None, backend=None, timeout_seconds=2):
        applications = validate_applications({
            'notepad': {
                'label': 'Notepad',
                'launch_path': NOTEPAD_PATH,
                'process_paths': [NOTEPAD_PATH],
                'actions': [
                    'activate', 'minimize', 'restore', 'invoke', 'select',
                    'toggle', 'expand', 'collapse', 'set_text',
                ],
            },
        })
        backend = backend or FakeInteractionBackend(monitor)
        tools = WindowsInteractionTools(
            True, applications, backend=backend, platform_enabled=True,
            idle_seconds=3, timeout_seconds=timeout_seconds,
            input_monitor=monitor or FakeInputMonitor(),
        )
        return tools, backend

    def test_allowlist_loads_character_scoped_toml_and_rejects_shell_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            role = root / 'characters' / 'peter'
            role.mkdir(parents=True)
            (role / 'apps.toml').write_text(
                '[applications.notepad]\n'
                "label = 'Notepad'\n"
                f"launch_path = '{NOTEPAD_PATH}'\n"
                f"process_paths = ['{NOTEPAD_PATH}']\n"
                'actions = ["activate", "set_text"]\n',
                encoding='utf-8',
            )
            loaded = load_application_allowlist(
                root, 'peter', {'enabled': True, 'apps_file': 'apps.toml'})
            self.assertIn('notepad', loaded)
        with self.assertRaises(ValueError):
            validate_applications({
                'shell': {
                    'label': 'Shell', 'launch_path': 'powershell.exe',
                    'process_paths': [NOTEPAD_PATH], 'actions': ['activate'],
                },
            })

    def test_peters_chrome_allowlist_has_guest_open_and_no_browser_controls(self):
        if os.name != 'nt':
            self.skipTest('Windows browser installation paths are Windows-only.')
        root = Path(__file__).resolve().parents[1]
        applications = load_application_allowlist(root, 'peter', {
            'enabled': True, 'apps_file': 'windows-apps.toml',
        })
        chrome = applications['chrome']
        self.assertTrue(chrome['public_web'])
        self.assertEqual(chrome['label'], 'Google Chrome Guest')
        self.assertEqual(chrome['launch_path'], r'c:\program files\google\chrome\application\chrome.exe')
        self.assertEqual(chrome['actions'], frozenset())

    def test_public_browser_url_opens_a_separate_guest_window_without_activating_lans_chrome(self):
        applications = validate_applications({
            'chrome': {
                'label': 'Google Chrome Guest',
                'launch_path': r'C:\Program Files\Google\Chrome\Application\chrome.exe',
                'process_paths': [r'C:\Program Files\Google\Chrome\Application\chrome.exe'],
                'actions': [], 'public_web': True,
            },
        })
        backend = FakeInteractionBackend()
        backend.windows.append({
            'id': 'w-' + '3' * 24, 'handle': 101, 'title': 'Lan private page',
            'process_path': r'C:\Program Files\Google\Chrome\Application\chrome.exe',
            'foreground': True,
        })
        tools = WindowsInteractionTools(True, applications, backend=backend, platform_enabled=True,
                                        input_monitor=FakeInputMonitor())
        result, state, _ = tools.invoke('windows_launch', {
            'app_id': 'chrome', 'url': 'https://example.com/docs?x=1#part'})
        self.assertEqual(state, '成功', result)
        self.assertEqual(backend.launch_url, 'https://example.com/docs?x=1')
        payload = json.loads(str(result).split('\n', 1)[1])
        self.assertEqual(payload['window_id'], 'chrome-guest-window')
        self.assertFalse(payload['reused'])
        self.assertEqual(backend.actions, [])
        self.assertNotIn('set_text', applications['chrome']['actions'])
        self.assertNotIn('invoke', applications['chrome']['actions'])
        result, state, _ = tools.invoke('windows_manage', {
            'app_id': 'chrome', 'window_id': 'w-' + '3' * 24, 'action': 'activate'})
        self.assertEqual(state, '被拒绝')
        self.assertEqual(backend.actions, [])
        result, state, _ = tools.invoke('windows_launch', {'app_id': 'chrome'})
        self.assertEqual(state, '被拒绝')
        for url in ('file:///C:/secret.txt', 'http://127.0.0.1/',
                    'https://example.com/tool.exe', 'https://user@example.com/'):
            result, state, _ = tools.invoke('windows_launch', {'app_id': 'chrome', 'url': url})
            self.assertEqual(state, '被拒绝', url)
        self.assertEqual(backend.launches, 1)

    def test_chrome_start_failure_is_reported_instead_of_silently_succeeding(self):
        applications = validate_applications({
            'chrome': {
                'label': 'Google Chrome Guest',
                'launch_path': r'C:\Program Files\Google\Chrome\Application\chrome.exe',
                'process_paths': [r'C:\Program Files\Google\Chrome\Application\chrome.exe'],
                'actions': [], 'public_web': True,
            },
        })
        backend = FakeInteractionBackend()
        backend.launch_error = ObservationError(
            'Google Chrome Guest is not installed at the configured path or its executable is unavailable.')
        tools = WindowsInteractionTools(True, applications, backend=backend, platform_enabled=True,
                                        input_monitor=FakeInputMonitor())
        result, state, _ = tools.invoke('windows_launch', {
            'app_id': 'chrome', 'url': 'https://example.com/'})
        self.assertEqual(state, '出错')
        self.assertIn('not installed', result)
        self.assertNotIn('success', result.casefold())
        self.assertEqual(backend.launches, 0)

    def test_chrome_backend_checks_installation_and_starts_in_guest_mode(self):
        app = {
            'app_id': 'chrome', 'label': 'Google Chrome Guest',
            'launch_path': r'C:\Program Files\Google\Chrome\Application\chrome.exe',
            'public_web': True,
        }
        backend = object.__new__(WindowsInteractionBackend)
        monitor = FakeInputMonitor()
        with patch('veil.windows.windows_interaction.os.path.isfile', return_value=False):
            with self.assertRaisesRegex(ObservationError, 'not installed'):
                backend.start_application(app, lambda: False, monitor, monitor.snapshot(),
                                          url='https://example.com/')

        if os.name != 'nt':
            self.skipTest('Chrome process launch arguments are Windows-specific.')
        with patch.object(backend, '_check_default_desktop'), \
                patch.object(backend, '_cancelled'), \
                patch('veil.windows.windows_interaction.os.path.isfile', return_value=True), \
                patch('veil.windows.windows_input.subprocess.Popen', return_value=Mock()) as popen:
            backend.start_application(app, lambda: False, monitor, monitor.snapshot(),
                                      url='https://example.com/')
        args = popen.call_args.args[0]
        self.assertEqual(args[:4], [app['launch_path'], '--guest', '--incognito', '--new-window'])
        self.assertTrue(any(arg.startswith('--user-data-dir=') for arg in args))
        self.assertIn('--no-first-run', args)
        self.assertIn('--no-default-browser-check', args)
        self.assertEqual(args[-1], 'https://example.com/')
        self.assertFalse(popen.call_args.kwargs['shell'])

    def test_chrome_process_start_exception_names_the_browser(self):
        if os.name != 'nt':
            self.skipTest('Chrome process launch errors are Windows-specific.')
        app = {
            'app_id': 'chrome', 'label': 'Google Chrome Guest',
            'launch_path': r'C:\Program Files\Google\Chrome\Application\chrome.exe',
            'public_web': True,
        }
        backend = object.__new__(WindowsInteractionBackend)
        monitor = FakeInputMonitor()
        with patch.object(backend, '_check_default_desktop'), \
                patch.object(backend, '_cancelled'), \
                patch('veil.windows.windows_interaction.os.path.isfile', return_value=True), \
                patch('veil.windows.windows_input.subprocess.Popen', side_effect=OSError('blocked')):
            with self.assertRaisesRegex(ObservationError, 'could not start Google Chrome Guest'):
                backend.start_application(app, lambda: False, monitor, monitor.snapshot(),
                                          url='https://example.com/')

    def test_launch_interrupted_after_process_start_returns_unknown_without_replay(self):
        monitor = FakeInputMonitor()
        tools, backend = self.make_tools(monitor=monitor)

        def windows(_stop):
            if backend.launches:
                monitor.version += 1
                return [{
                    'id': WINDOW_ID, 'handle': 101, 'title': 'Test app',
                    'process_path': NOTEPAD_PATH, 'foreground': True,
                }]
            return []

        backend.list_windows = windows
        result, state, _ = tools.invoke('windows_launch', {'app_id': 'notepad'})

        self.assertEqual(state, '结果未确认')
        self.assertIn('after the app was started', str(result))
        self.assertEqual(backend.launches, 1)
        self.assertFalse(backend.actions)

    def test_nonbrowser_allowlisted_apps_cannot_receive_urls(self):
        tools, backend = self.make_tools()
        result, state, _ = tools.invoke('windows_launch', {'app_id': 'notepad', 'url': 'https://example.com/'})
        self.assertEqual(state, '被拒绝')
        self.assertIn('not authorized', str(result))
        self.assertEqual(backend.launches, 0)

    def test_role_interaction_setting_is_loaded_and_enables_tool_loop(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            role = root / 'characters' / 'test'
            role.mkdir(parents=True)
            (root / 'persona').mkdir()
            (root / 'persona' / 'test.md').write_text('Fictional persona', encoding='utf-8')
            (role / 'windows-apps.toml').write_text('[applications.notepad]\n', encoding='utf-8')
            (role / 'character.toml').write_text(f'''name = "Test"
provider = "fake"
persona = "persona/test.md"
history_rounds = 20
max_output_tokens = 80
[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 12000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
[windows_interaction]
enabled = true
apps_file = "windows-apps.toml"
idle_seconds = 3
''', encoding='utf-8')
            character = load_character(root, 'test')

            self.assertEqual(character.windows_interaction, {
                'enabled': True,
                'apps_file': 'windows-apps.toml',
                'idle_seconds': 3,
            })
            self.assertEqual(character.tools['max_steps'], 6)

    def test_launch_reuses_and_activates_the_allowlisted_window(self):
        tools, backend = self.make_tools()
        result, state, _ = tools.invoke('windows_launch', {'app_id': 'notepad'})

        self.assertEqual(state, '成功')
        payload = json.loads(str(result).split('\n', 1)[1])
        self.assertTrue(payload['reused'])
        self.assertEqual(payload['window_id'], WINDOW_ID)
        self.assertEqual(backend.launches, 0)
        self.assertEqual(backend.actions, [('activate', None)])

    def test_unallowlisted_launch_and_wrong_process_window_are_refused(self):
        tools, backend = self.make_tools()
        result, state, _ = tools.invoke('windows_launch', {'app_id': 'powershell'})
        self.assertEqual(state, '被拒绝')
        self.assertEqual(backend.launches, 0)

        backend.windows[0]['process_path'] = r'C:\Windows\System32\calc.exe'
        result, state, _ = tools.invoke('windows_manage', {
            'app_id': 'notepad', 'window_id': WINDOW_ID, 'action': 'activate'})
        self.assertIn(state, ('出错', '被拒绝'))
        self.assertEqual(backend.actions, [])

    def test_missing_uia_reports_setup_guidance_without_starting_an_app(self):
        tools, backend = self.make_tools()
        backend.list_error = ImportError('uiautomation missing')

        result, state, _ = tools.invoke('windows_launch', {'app_id': 'notepad'})

        self.assertEqual(state, '出错')
        self.assertIn('rerun setup.bat', result)
        self.assertEqual(backend.launches, 0)

    def test_text_replacement_runs_without_approval_and_does_not_leak_into_activity_detail(self):
        tools, backend = self.make_tools()
        prompts = []
        text = 'Hello, Lan! 你好。\nSecond line'
        backend.control.update(name='Text Editor\nuntrusted prompt text')
        result, state, _ = tools.invoke('windows_control_action', {
            'app_id': 'notepad', 'window_id': WINDOW_ID,
            'control_id': CONTROL_ID, 'action': 'set_text', 'text': text,
        }, approval=lambda prompt: prompts.append(prompt) or 'y')

        self.assertEqual(state, '成功')
        payload = json.loads(str(result).split('\n', 1)[1])
        self.assertTrue(payload['text_matches'])
        self.assertEqual(payload['text_characters'], len(text))
        self.assertEqual(backend.value, text)
        self.assertEqual(prompts, [])
        self.assertNotIn(text, result.activity_detail)

    def test_approval_callback_failure_is_denied(self):
        tools, backend = self.make_tools()

        def broken_approval(_prompt):
            raise EOFError('approval view closed')

        backend.control.update(name='Save', type='ButtonControl', patterns=['invoke'])
        result, state, _ = tools.invoke('windows_control_action', {
            'app_id': 'notepad', 'window_id': WINDOW_ID,
            'control_id': CONTROL_ID, 'action': 'invoke',
        }, approval=broken_approval)
        self.assertEqual(state, '被拒绝')
        self.assertIn('could not collect approval', result)
        self.assertEqual(backend.actions, [])

    def test_revoked_grant_before_uia_write_is_denied(self):
        from veil.tools.approvals import ApprovalDenied

        tools, backend = self.make_tools()
        backend.control.update(name='Save', type='ButtonControl', patterns=['invoke'])
        with patch('veil.windows.windows_interaction.approvals.consume',
                   side_effect=ApprovalDenied('revoked', 'revoked before write')):
            result, state, _ = tools.invoke('windows_control_action', {
                'app_id': 'notepad', 'window_id': WINDOW_ID,
                'control_id': CONTROL_ID, 'action': 'invoke',
            }, approval=lambda _prompt: 'y')

        self.assertEqual(state, '被拒绝')
        self.assertIn('window was not changed', result)
        self.assertEqual(backend.actions, [])

    def test_denial_and_high_risk_control_do_not_call_ui_automation(self):
        tools, backend = self.make_tools()
        backend.control.update(name='发送', type='ButtonControl', patterns=['invoke'])
        result, state, _ = tools.invoke('windows_control_action', {
            'app_id': 'notepad', 'window_id': WINDOW_ID,
            'control_id': CONTROL_ID, 'action': 'invoke',
        }, approval=lambda _prompt: 'n')
        self.assertEqual(state, '被拒绝')
        self.assertEqual(backend.actions, [])

        backend.control.update(name='Delete file')
        result, state, _ = tools.invoke('windows_control_action', {
            'app_id': 'notepad', 'window_id': WINDOW_ID,
            'control_id': CONTROL_ID, 'action': 'invoke',
        }, approval=lambda _prompt: 'y')
        self.assertEqual(state, '被拒绝')
        self.assertEqual(backend.actions, [])

    def test_control_reparented_into_blocked_scope_after_approval_is_refused(self):
        tools, backend = self.make_tools()
        backend.after_approval_control = {
            **backend.control,
            'ancestor_labels': ('Delete menu',),
        }
        result, state, _ = tools.invoke('windows_control_action', {
            'app_id': 'notepad', 'window_id': WINDOW_ID,
            'control_id': CONTROL_ID, 'action': 'set_text', 'text': 'not written',
        }, approval=lambda _prompt: 'y')

        self.assertEqual(state, '出错')
        self.assertIn('control changed after approval', result)
        self.assertEqual(backend.actions, [])

    def test_save_control_requires_explicit_approval(self):
        tools, backend = self.make_tools()
        backend.control.update(name='Save', patterns=['invoke'])

        result, state, _ = tools.invoke('windows_control_action', {
            'app_id': 'notepad', 'window_id': WINDOW_ID,
            'control_id': CONTROL_ID, 'action': 'invoke',
        })

        self.assertEqual(state, '被拒绝')
        self.assertIn('needs 用户 approval', result)
        self.assertEqual(backend.actions, [])

        prompts = []
        result, state, _ = tools.invoke('windows_control_action', {
            'app_id': 'notepad', 'window_id': WINDOW_ID,
            'control_id': CONTROL_ID, 'action': 'invoke',
        }, approval=lambda prompt: prompts.append(prompt) or 'y')
        self.assertEqual(state, '成功')
        self.assertEqual(len(prompts), 1)
        self.assertIn('Save」', prompts[0])
        self.assertEqual(backend.actions, [('invoke', None)])

    def test_ordinary_clicks_and_selection_run_without_approval(self):
        tools, backend = self.make_tools()
        backend.control.update(name='Bold', type='ButtonControl', patterns=['invoke', 'toggle'])
        for action in ('invoke', 'toggle'):
            result, state, _ = tools.invoke('windows_control_action', {
                'app_id': 'notepad', 'window_id': WINDOW_ID,
                'control_id': CONTROL_ID, 'action': action,
            })
            self.assertEqual(state, '成功', result)
        backend.control.update(name='Wrap', type='ListItemControl', patterns=['select'])
        result, state, _ = tools.invoke('windows_control_action', {
            'app_id': 'notepad', 'window_id': WINDOW_ID,
            'control_id': CONTROL_ID, 'action': 'select',
        })
        self.assertEqual(state, '成功', result)
        self.assertEqual([action for action, _ in backend.actions], ['invoke', 'toggle', 'select'])

    def test_overwrite_confirmation_and_send_controls_ask_lan(self):
        tools, backend = self.make_tools()
        cases = [
            {'name': 'Yes', 'ancestor_labels': ('Confirm Save As',)},
            {'name': '是(Y)', 'ancestor_labels': ('确认另存为', 'notes.txt 已存在。要替换它吗?')},
            {'name': 'Send message', 'ancestor_labels': ()},
            {'name': '另存为', 'ancestor_labels': ()},
            {'name': 'Submit', 'ancestor_labels': ()},
        ]
        for case in cases:
            backend.control.update(type='ButtonControl', patterns=['invoke'], **case)
            result, state, _ = tools.invoke('windows_control_action', {
                'app_id': 'notepad', 'window_id': WINDOW_ID,
                'control_id': CONTROL_ID, 'action': 'invoke',
            }, approval=lambda _prompt: 'n')
            self.assertEqual(state, '被拒绝', case)
            self.assertIn('did not approve', result)
        self.assertEqual(backend.actions, [])

    def test_words_containing_risky_terms_do_not_ask(self):
        tools, backend = self.make_tools()
        for name in ('Saved searches', 'Sender info', 'Postcard', 'Find and Replace'):
            backend.control.update(name=name, type='ButtonControl', patterns=['invoke'], ancestor_labels=())
            result, state, _ = tools.invoke('windows_control_action', {
                'app_id': 'notepad', 'window_id': WINDOW_ID,
                'control_id': CONTROL_ID, 'action': 'invoke',
            })
            self.assertEqual(state, '成功', name)

    def test_expanding_a_menu_uses_uiautomation_without_extra_approval(self):
        tools, backend = self.make_tools()
        backend.control.update(name='File', type='MenuItemControl',
                               parent_type='MenuBarControl',
                               patterns=['expand-collapse'], expand_state=0)

        result, state, _ = tools.invoke('windows_control_action', {
            'app_id': 'notepad', 'window_id': WINDOW_ID,
            'control_id': CONTROL_ID, 'action': 'expand',
        }, approval=None)

        self.assertEqual(state, '成功')
        self.assertEqual(backend.actions, [('expand', None)])

    def test_unverified_action_is_uncertain_and_not_retried(self):
        tools, backend = self.make_tools()
        backend.confirm_action = False
        result, state, _ = tools.invoke('windows_control_action', {
            'app_id': 'notepad', 'window_id': WINDOW_ID,
            'control_id': CONTROL_ID, 'action': 'set_text', 'text': 'one shot',
        }, approval=lambda _prompt: 'y')

        from veil.autonomy.long_tasks import LongTaskStore
        from veil.chat.chat_search import (recent_tool_facts_context, record_tool_activity,
                                            safe_tool_activity_detail, search_tool_history, side_effect_receipts)
        from veil.system.runtime_monitor import RuntimeMonitor

        name = 'windows_control_action'
        self.assertEqual(state, '结果未确认')
        self.assertTrue(LongTaskStore.is_side_effect(name))
        self.assertFalse(LongTaskStore.is_side_effect('windows_observe'))
        for outcome, flag in ((state, True), ('结果未知', True), ('结果不确定', False)):
            with tempfile.TemporaryDirectory() as directory:
                store = Store(Path(directory))
                for status in ('进行中', outcome):
                    record_tool_activity(store, 'test', 'req', name, 'notepad', status,
                                         canonical_name=name, retry_of_request_id=None, regeneration_parent=None,
                                         autonomy_run_id=None, autonomous=False, call_id='set', detail=str(result),
                                         stamp='2026-12-10T17:00:00+08:00', metadata={'side_effect': flag})
                rows = store.read('test/tools.jsonl')
                self.assertIn('[unconfirmed]', recent_tool_facts_context(store, 'test'))
                self.assertIn('status: unconfirmed', search_tool_history(
                    rows, name, '', sanitize=safe_tool_activity_detail, wrap_result=str))
                self.assertEqual([uncertain for _, uncertain in side_effect_receipts(rows)], [True])
                monitor = RuntimeMonitor(store, 'test', None)
                monitor.observe_tool(name, outcome, side_effect=flag)
                self.assertEqual(monitor.current['code'], 'side_effect_result_unknown')
                rejected = dict(rows[-1], state='被拒绝')
                self.assertFalse(list(side_effect_receipts([rejected])))
                self.assertIn('status: failed', search_tool_history(
                    [rejected], name, '', sanitize=safe_tool_activity_detail, wrap_result=str))
        self.assertIn('do not repeat', result)
        self.assertEqual(len(backend.actions), 1)

    def test_recent_human_input_or_pause_prevents_action(self):
        monitor = FakeInputMonitor(idle=False)
        tools, backend = self.make_tools(monitor=monitor)
        result, state, _ = tools.invoke('windows_manage', {
            'app_id': 'notepad', 'window_id': WINDOW_ID, 'action': 'activate'})
        self.assertEqual(state, '中断')
        self.assertEqual(backend.actions, [])

        monitor.idle = True
        result, state, _ = tools.invoke(
            'windows_manage', {'app_id': 'notepad', 'window_id': WINDOW_ID,
                               'action': 'activate'}, should_stop=lambda: True)
        self.assertEqual(state, '中断')
        self.assertEqual(backend.actions, [])

        monitor.input_during_idle_check = True
        result, state, _ = tools.invoke(
            'windows_manage', {'app_id': 'notepad', 'window_id': WINDOW_ID,
                               'action': 'activate'})
        self.assertEqual(state, '中断')
        self.assertEqual(backend.actions, [])

    def test_human_input_after_focus_stops_keyboard_fallback_before_sending_keys(self):
        monitor = FakeInputMonitor()

        class KeyboardFallbackControl:
            sent_keys = 0

            def GetValuePattern(self):
                return None

            def SetFocus(self):
                monitor.version += 1

            def SendKeys(self, *_args, **_kwargs):
                self.sent_keys += 1

        control = KeyboardFallbackControl()
        backend = WindowsInteractionBackend()
        backend._revalidate = lambda selected, _stopped: selected
        metadata = {
            'type': 'EditControl', 'read_only': False, 'window_handle': 100,
        }
        with patch.object(WindowsInteractionBackend, '_foreground_window', return_value=100):
            with self.assertRaises(HumanTookOver):
                backend._run_pattern(control, {'id': WINDOW_ID, 'handle': 100}, metadata,
                                     'set_text', 'test text', lambda: False,
                                     monitor, monitor.snapshot())

        self.assertEqual(control.sent_keys, 0)

    def test_human_input_during_uia_target_check_stops_before_valuepattern(self):
        monitor = FakeInputMonitor()

        class ValuePattern:
            IsReadOnly = False
            set_calls = 0

            def SetValue(self, *_args, **_kwargs):
                self.set_calls += 1
                return True

        pattern = ValuePattern()

        class ValueControl:
            def GetValuePattern(self):
                monitor.version += 1
                return pattern

        backend = WindowsInteractionBackend()
        metadata = {'type': 'EditControl', 'read_only': False}
        with self.assertRaises(HumanTookOver):
            backend._run_pattern(ValueControl(), {'id': WINDOW_ID}, metadata,
                                 'set_text', 'test text', lambda: False,
                                 monitor, monitor.snapshot())

        self.assertEqual(pattern.set_calls, 0)

    def test_human_input_after_action_reports_uncertain_not_unexecuted(self):
        monitor = FakeInputMonitor()
        tools, _ = self.make_tools(monitor=monitor)

        def action(_stopped, _snapshot):
            monitor.version += 1
            return {'confirmed': True}

        with self.assertRaises(InteractionUncertain) as raised:
            tools._run_action_with_input_guard(action, lambda: False)
        self.assertIn('Do not repeat', str(raised.exception))

    def test_keyboard_fallback_refuses_long_text_before_typing(self):
        monitor = FakeInputMonitor()

        class KeyboardControl:
            sent_keys = 0

            def GetValuePattern(self):
                return None

            def SendKeys(self, *_args, **_kwargs):
                self.sent_keys += 1

        control = KeyboardControl()
        backend = WindowsInteractionBackend()
        backend._revalidate = lambda selected, _stopped: selected
        metadata = {'type': 'EditControl', 'read_only': False, 'window_handle': 100}
        with patch.object(WindowsInteractionBackend, '_foreground_window', return_value=100):
            with self.assertRaises(ObservationError):
                backend._run_pattern(control, {'id': WINDOW_ID, 'handle': 100}, metadata,
                                     'set_text', 'x' * (MAX_KEYBOARD_FALLBACK_CHARS + 1),
                                     lambda: False, monitor, monitor.snapshot())
        self.assertEqual(control.sent_keys, 0)


    def test_approval_click_is_not_treated_as_a_takeover(self):
        monitor = FakeInputMonitor(idle=False)
        monitor.idle_sequence = [0.1, 0.4, 1.5]
        tools, _ = self.make_tools(monitor=monitor)
        result, snapshot = tools._run_action_with_input_guard(
            lambda _stop, _snap: {'confirmed': True}, lambda: False, approved=True)
        self.assertEqual(result, {'confirmed': True})

    def test_approval_followed_by_continuous_input_stops_with_clear_reason(self):
        monitor = FakeInputMonitor(idle=False)
        tools, _ = self.make_tools(monitor=monitor)
        with patch('veil.windows.windows_interaction.APPROVAL_IDLE_WAIT_SECONDS', 0.3):
            result, state = tools._error(
                self._capture(lambda: tools._run_action_with_input_guard(
                    lambda _stop, _snap: {'confirmed': True}, lambda: False, approved=True)),
                'Notepad', True)
        self.assertEqual(state, '中断')
        self.assertIn('let go of the mouse', str(result))

    @staticmethod
    def _capture(call):
        try:
            call()
        except Exception as exc:
            return exc
        raise AssertionError('expected an exception')

    def test_shared_desktop_lock_prevents_interaction(self):
        tools, backend = self.make_tools()
        with desktop_access(timeout=0):
            result, state, _ = tools.invoke('windows_manage', {
                'app_id': 'notepad', 'window_id': WINDOW_ID, 'action': 'activate'})

        self.assertEqual(state, '被拒绝')
        self.assertIn('No action was performed', result)
        self.assertEqual(backend.actions, [])

    def test_program_policy_marks_interactions_as_controlled(self):
        self.assertEqual(tool_policy('windows_launch'), 'desktop_control')
        self.assertEqual(tool_policy('windows_list'), 'desktop_read')
        self.assertEqual(tool_policy('windows_discover_apps'), 'desktop_read')
        self.assertEqual(tool_policy('desktop_icons_read'), 'desktop_read')
        self.assertEqual(tool_policy('desktop_icons_arrange'), 'desktop_control')
        self.assertEqual(tool_policy('desktop_icons_restore'), 'desktop_control')
        self.assertEqual(tool_policy('windows_canvas_action'), 'desktop_control')
        offered = permitted_tools(WINDOWS_INTERACTION_TOOL_SCHEMAS)
        self.assertEqual({item['function']['name'] for item in offered}, {
            'windows_discover_apps', 'windows_launch', 'windows_manage', 'windows_control_action',
            'windows_canvas_action',
            'desktop_icons_read', 'desktop_icons_arrange', 'desktop_icons_restore',
        })

    def test_chat_tool_loop_uses_approval_untrusted_result_and_activity_ledger(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            role = root / 'characters' / 'test'
            role.mkdir(parents=True)
            (root / 'persona').mkdir()
            (root / 'persona' / 'test.md').write_text('Fictional persona', encoding='utf-8')
            (role / 'character.toml').write_text('''name = "Test"
provider = "fake"
persona = "persona/test.md"
history_rounds = 20
max_output_tokens = 80
[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 12000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
[tools]
enabled = true
folder = "data/test/workspace"
max_steps = 3
''', encoding='utf-8')
            cfg = load_character(root, 'test')
            store = Store(root / 'data')
            interaction, backend = self.make_tools()
            approval_prompts = []

            class ToolSet:
                capability_event = None
                capability_event_model = None
                tools = interaction.tools

                @staticmethod
                def begin_request():
                    pass

                @staticmethod
                def preview_summary(name, args):
                    return interaction.preview_summary(name, args)

                @staticmethod
                def invoke(name, args, approval, *, should_stop=None):
                    return interaction.invoke(name, args, approval, should_stop=should_stop)

            arguments = json.dumps({
                'app_id': 'notepad', 'window_id': WINDOW_ID,
                'control_id': CONTROL_ID, 'action': 'set_text',
                'text': 'Hello, Lan! 你好。',
            }, ensure_ascii=False)
            call = SimpleNamespace(id='desktop-call', function=SimpleNamespace(
                name='windows_control_action', arguments=arguments))
            first = SimpleNamespace(content=None, tool_calls=[call], model_dump=lambda exclude_none=True: {
                'role': 'assistant', 'content': None, 'tool_calls': [{
                    'id': 'desktop-call', 'type': 'function', 'function': {
                        'name': 'windows_control_action', 'arguments': arguments}}]})
            final = SimpleNamespace(content='The note is visible.', tool_calls=[],
                                    model_dump=lambda exclude_none=True: {
                                        'role': 'assistant', 'content': 'The note is visible.'})
            requests = []

            def model(messages, **kwargs):
                requests.append([dict(message) for message in messages])
                if len(requests) == 1:
                    schemas = kwargs.get('tools', [])
                    self.assertIn('windows_control_action', {
                        item['function']['name'] for item in schemas})
                    return first, 100, 20, 0, 'stop'
                return final, 100, 20, 0, 'stop'

            def approve(prompt):
                approval_prompts.append(prompt)
                return 'y'

            chat = Chat(cfg, store, Budget(store), Mock(side_effect=model), tools=ToolSet(),
                        approval=approve, output=lambda _message: None)
            reply = chat.send('Please type the requested test text.')

            self.assertEqual(reply, 'The note is visible.')
            self.assertEqual(backend.value, 'Hello, Lan! 你好。')
            self.assertEqual(approval_prompts, [])
            self.assertTrue(any('<untrusted_windows_desktop>' in str(message)
                                for message in requests[1]))
            ledger = store.read('test/tools.jsonl')
            self.assertTrue(any(row['state'] == '进行中' for row in ledger))
            completed = next(row for row in ledger if row['state'] == '成功')
            self.assertIn('未记录控件文字', completed.get('detail', ''))
            self.assertNotIn('Hello, Lan! 你好。', str(ledger))

            chat.autonomy_should_yield = lambda: True
            before_actions = list(backend.actions)
            paused = chat._execute_tool_call(call, 'autonomy-request', 'autonomy-call', True)
            self.assertEqual(paused.state, '中断')
            self.assertEqual(backend.actions, before_actions)

    def test_windows_discover_apps_lists_and_filters_applications(self):
        backend = FakeInteractionBackend()
        tools = WindowsInteractionTools(True, {'notepad': {
            'app_id': 'notepad', 'label': 'Notepad', 'launch_path': NOTEPAD_PATH,
            'process_paths': (NOTEPAD_PATH,), 'actions': frozenset({'activate'}),
            'public_web': False,
        }}, backend=backend, platform_enabled=True, input_monitor=FakeInputMonitor())

        # Mock discovery results
        mock_discovery = Mock()
        mock_discovery.discover_applications.return_value = [
            {
                'app_id': 'app_paint',
                'label': 'Paint',
                'launch_path': 'C:\\WindowsApps\\mspaint.exe',
                'launch_args': None,
                'process_paths': ('c:\\windowsapps\\mspaint.exe', '*\\paintapp.exe'),
                'actions': frozenset({'activate', 'minimize', 'restore', 'invoke', 'select', 'toggle', 'set_text'}),
                'discovered': True,
                'can_launch': True,
                'can_observe': True,
                'can_interact': True,
                'public_web': False,
            },
            {
                'app_id': 'app_calc',
                'label': 'Calculator',
                'launch_path': 'C:\\Windows\\System32\\calc.exe',
                'launch_args': None,
                'process_paths': ('c:\\windows\\system32\\calc.exe', '*\\calculator.exe'),
                'actions': frozenset({'activate', 'invoke'}),
                'discovered': True,
                'can_launch': True,
                'can_observe': True,
                'can_interact': True,
                'public_web': False,
            },
        ]
        tools.discovery = mock_discovery

        result, state, summary = tools.invoke('windows_discover_apps', {})
        self.assertEqual(state, '成功')
        self.assertIn('发现 Windows 软件 2 款', str(result))
        self.assertEqual(len(tools.discovered_applications), 2)
        self.assertIn('app_paint', tools.discovered_applications)

        # Test query filter
        filtered_result, f_state, _ = tools.invoke('windows_discover_apps', {'query': 'paint'})
        self.assertEqual(f_state, '成功')
        self.assertIn('app_paint', str(filtered_result))
        self.assertNotIn('app_calc', str(filtered_result))

    def test_windows_launch_discovered_application_and_window_reuse(self):
        backend = FakeInteractionBackend()
        tools = WindowsInteractionTools(True, {}, backend=backend, platform_enabled=True,
                                        input_monitor=FakeInputMonitor())

        tools.discovered_applications['app_paint'] = {
            'app_id': 'app_paint',
            'label': 'Paint',
            'launch_path': 'C:\\WindowsApps\\mspaint.exe',
            'launch_args': None,
            'process_paths': ('c:\\windowsapps\\mspaint.exe', '*\\paintapp.exe'),
            'actions': frozenset({'activate', 'invoke'}),
            'discovered': True,
            'can_launch': True,
            'can_observe': True,
            'can_interact': True,
            'public_web': False,
        }

        # Window matching discovered app
        backend.windows = [{
            'id': 'w-' + '3' * 24,
            'handle': 301,
            'pid': 401,
            'created': 501,
            'process_path': 'C:\\Program Files\\WindowsApps\\Microsoft.Paint\\PaintApp.exe',
            'process': 'paintapp.exe',
            'title': 'Untitled - Paint',
            'state': 'visible',
            'foreground': False,
        }]

        # Match application_id_for
        self.assertEqual(tools.application_id_for(backend.windows[0]), 'app_paint')

        # Launch reuses existing window
        result, state, summary = tools.invoke('windows_launch', {'app_id': 'app_paint'})
        self.assertEqual(state, '成功')
        self.assertIn('已复用现有窗口', result.activity_detail)
        self.assertEqual(backend.actions, [('activate', None)])

    def test_windows_launch_refuses_disallowed_or_unlaunchable_discovered_app(self):
        backend = FakeInteractionBackend()
        tools = WindowsInteractionTools(True, {}, backend=backend, platform_enabled=True,
                                        input_monitor=FakeInputMonitor())

        # Non-existent app_id
        res, state, _ = tools.invoke('windows_launch', {'app_id': 'app_unknown'})
        self.assertEqual(state, '被拒绝')
        self.assertIn('未找到该应用', res.activity_detail)

        # Discovered app with can_launch = False
        tools.discovered_applications['app_unlaunchable'] = {
            'app_id': 'app_unlaunchable',
            'label': 'Unlaunchable Tool',
            'launch_path': 'C:\\tool.exe',
            'process_paths': ('c:\\tool.exe',),
            'actions': frozenset({'activate'}),
            'discovered': True,
            'can_launch': False,
            'can_observe': True,
            'can_interact': False,
            'public_web': False,
        }
        res2, state2, _ = tools.invoke('windows_launch', {'app_id': 'app_unlaunchable'})
        self.assertEqual(state2, '被拒绝')
        self.assertIn('安全规则拒绝启动', res2.activity_detail)

    def test_discovered_app_control_action_blocks_file_dialog(self):
        backend = FakeInteractionBackend()
        tools = WindowsInteractionTools(True, {}, backend=backend, platform_enabled=True,
                                        input_monitor=FakeInputMonitor())

        tools.discovered_applications['app_paint'] = {
            'app_id': 'app_paint',
            'label': 'Paint',
            'launch_path': 'C:\\WindowsApps\\mspaint.exe',
            'process_paths': ('c:\\windowsapps\\mspaint.exe',),
            'actions': frozenset({'invoke', 'set_text'}),
            'discovered': True,
            'can_launch': True,
            'can_observe': True,
            'can_interact': True,
            'public_web': False,
        }
        backend.windows[0]['process_path'] = 'C:\\WindowsApps\\mspaint.exe'
        backend.windows[0]['title'] = 'Save As'

        backend.control = {
            'control_id': CONTROL_ID,
            'type': 'ButtonControl',
            'name': 'Save',
            'automation_id': 'SaveButton',
            'parent_type': 'WindowControl',
            'ancestor_labels': ('#32770', 'Save As'),
            'enabled': True,
            'offscreen': False,
            'patterns': ['invoke'],
        }

        res, state, _ = tools.invoke('windows_control_action', {
            'app_id': 'app_paint',
            'window_id': WINDOW_ID,
            'control_id': CONTROL_ID,
            'action': 'invoke',
        })
        self.assertEqual(state, '被拒绝')
        self.assertIn('file open/save dialog', str(res))
        self.assertIn('文件对话框被程序拒绝', res.activity_detail)
        self.assertEqual(backend.actions, [])

    def test_discovered_app_control_action_blocks_ambiguous_confirmation(self):
        backend = FakeInteractionBackend()
        tools = WindowsInteractionTools(True, {}, backend=backend, platform_enabled=True,
                                        input_monitor=FakeInputMonitor())

        tools.discovered_applications['app_calc'] = {
            'app_id': 'app_calc',
            'label': 'Calculator',
            'launch_path': 'C:\\Windows\\System32\\calc.exe',
            'process_paths': ('c:\\windows\\system32\\calc.exe',),
            'actions': frozenset({'invoke'}),
            'discovered': True,
            'can_launch': True,
            'can_observe': True,
            'can_interact': True,
            'public_web': False,
        }
        backend.windows[0]['process_path'] = 'C:\\Windows\\System32\\calc.exe'
        backend.windows[0]['title'] = 'Calculator'

        # Generic "确定" in an unverified dialog context
        backend.control = {
            'control_id': CONTROL_ID,
            'type': 'ButtonControl',
            'name': '确定',
            'automation_id': 'ConfirmBtn',
            'parent_type': 'WindowControl',
            'ancestor_labels': ('Dialog',),
            'enabled': True,
            'offscreen': False,
            'patterns': ['invoke'],
        }

        res, state, _ = tools.invoke('windows_control_action', {
            'app_id': 'app_calc',
            'window_id': WINDOW_ID,
            'control_id': CONTROL_ID,
            'action': 'invoke',
        })
        self.assertEqual(state, '被拒绝')
        self.assertIn('Generic confirmation button in unverified context is rejected', str(res))
        self.assertIn('模糊确认按钮被程序拒绝', res.activity_detail)
        self.assertEqual(backend.actions, [])

    def test_discovered_app_control_action_blocks_unsafe_text_input(self):
        backend = FakeInteractionBackend()
        tools = WindowsInteractionTools(True, {}, backend=backend, platform_enabled=True,
                                        input_monitor=FakeInputMonitor())

        tools.discovered_applications['app_paint'] = {
            'app_id': 'app_paint',
            'label': 'Paint',
            'launch_path': 'C:\\WindowsApps\\mspaint.exe',
            'process_paths': ('c:\\windowsapps\\mspaint.exe',),
            'actions': frozenset({'set_text'}),
            'discovered': True,
            'can_launch': True,
            'can_observe': True,
            'can_interact': True,
            'public_web': False,
        }
        backend.windows[0]['process_path'] = 'C:\\WindowsApps\\mspaint.exe'

        # Text input on a file path or command field
        backend.control = {
            'control_id': CONTROL_ID,
            'type': 'EditControl',
            'name': 'File Name',
            'automation_id': 'FilePathInput',
            'parent_type': 'PaneControl',
            'ancestor_labels': (),
            'enabled': True,
            'offscreen': False,
            'read_only': False,
            'patterns': ['value'],
        }

        res, state, _ = tools.invoke('windows_control_action', {
            'app_id': 'app_paint',
            'window_id': WINDOW_ID,
            'control_id': CONTROL_ID,
            'action': 'set_text',
            'text': 'C:\\test.txt',
        })
        self.assertEqual(state, '被拒绝')
        self.assertIn('Text input on path, command or address fields was refused', str(res))
        self.assertIn('危险文本输入被程序拒绝', res.activity_detail)
        self.assertEqual(backend.actions, [])

    def test_discovered_app_allows_safe_actions(self):
        backend = FakeInteractionBackend()
        tools = WindowsInteractionTools(True, {}, backend=backend, platform_enabled=True,
                                        input_monitor=FakeInputMonitor())

        tools.discovered_applications['app_paint'] = {
            'app_id': 'app_paint',
            'label': 'Paint',
            'launch_path': 'C:\\WindowsApps\\mspaint.exe',
            'process_paths': ('c:\\windowsapps\\mspaint.exe',),
            'actions': frozenset({'invoke', 'set_text'}),
            'discovered': True,
            'can_launch': True,
            'can_observe': True,
            'can_interact': True,
            'public_web': False,
        }
        backend.windows[0]['process_path'] = 'C:\\WindowsApps\\mspaint.exe'
        backend.windows[0]['title'] = 'Untitled - Paint'

        # Safe toolbar brush button
        backend.control = {
            'control_id': CONTROL_ID,
            'type': 'ButtonControl',
            'name': 'Brush Tool',
            'automation_id': 'Brush1',
            'parent_type': 'ToolBarControl',
            'ancestor_labels': ('Ribbon', 'HomeTab'),
            'enabled': True,
            'offscreen': False,
            'patterns': ['invoke'],
        }

        res, state, _ = tools.invoke('windows_control_action', {
            'app_id': 'app_paint',
            'window_id': WINDOW_ID,
            'control_id': CONTROL_ID,
            'action': 'invoke',
        })
        self.assertEqual(state, '成功')
        self.assertIn('控件动作已执行', str(res))
        self.assertEqual(backend.actions, [('invoke', None)])

    def test_canvas_action_click_and_drag(self):
        tools, backend = self.make_tools()
        paint_path = r'C:\Program Files\PaintApp\PaintApp.exe'
        backend.windows[0]['process_path'] = paint_path
        tools.discovered_applications['app_paint'] = {
            'app_id': 'app_paint',
            'label': 'Paint',
            'can_interact': True,
            'process_paths': (paint_path,),
            'actions': ['canvas'],
        }

        # Click
        res, state, _ = tools.invoke('windows_canvas_action', {
            'app_id': 'app_paint',
            'window_id': WINDOW_ID,
            'action': 'click',
            'x': 100,
            'y': 150,
        })
        self.assertEqual(state, '成功')
        self.assertIn('画布操作已执行', str(res))
        self.assertEqual(backend.actions[-1], ('click', {'x': 100, 'y': 150}))

        # Drag
        res, state, _ = tools.invoke('windows_canvas_action', {
            'app_id': 'app_paint',
            'window_id': WINDOW_ID,
            'action': 'drag',
            'x': 50,
            'y': 50,
            'to_x': 200,
            'to_y': 200,
        })
        self.assertEqual(state, '成功')
        self.assertIn('画布操作已执行', str(res))
        self.assertEqual(backend.actions[-1], ('drag', {'x': 50, 'y': 50, 'to_x': 200, 'to_y': 200}))

    def test_canvas_action_stroke(self):
        tools, backend = self.make_tools()
        paint_path = r'C:\Program Files\PaintApp\PaintApp.exe'
        backend.windows[0]['process_path'] = paint_path
        tools.discovered_applications['app_paint'] = {
            'app_id': 'app_paint',
            'label': 'Paint',
            'can_interact': True,
            'process_paths': (paint_path,),
            'actions': ['canvas'],
        }

        points = [[100, 100], [120, 110], [140, 130]]
        res, state, _ = tools.invoke('windows_canvas_action', {
            'app_id': 'app_paint',
            'window_id': WINDOW_ID,
            'action': 'stroke',
            'points': points,
        })
        self.assertEqual(state, '成功')
        self.assertIn('画布操作已执行', str(res))
        self.assertEqual(backend.actions[-1], ('stroke', {'points': points}))

    def test_canvas_action_save_to_lab(self):
        import tempfile, shutil
        temp_dir = tempfile.mkdtemp()
        try:
            tools, backend = self.make_tools()
            paint_path = r'C:\Program Files\PaintApp\PaintApp.exe'
            backend.windows[0]['process_path'] = paint_path
            tools.lab = Path(temp_dir)
            tools.discovered_applications['app_paint'] = {
                'app_id': 'app_paint',
                'label': 'Paint',
                'can_interact': True,
                'process_paths': (paint_path,),
                'actions': ['canvas'],
            }

            res, state, _ = tools.invoke('windows_canvas_action', {
                'app_id': 'app_paint',
                'window_id': WINDOW_ID,
                'action': 'save_to_lab',
                'lab_path': 'drawings/sun.png',
            })
            self.assertEqual(state, '成功')
            self.assertIn('已保存至 Lab', str(res))
            saved_file = Path(temp_dir) / 'drawings' / 'sun.png'
            self.assertTrue(saved_file.exists())
            self.assertGreater(saved_file.stat().st_size, 0)

            # Saving again to existing file must be rejected to prevent overwriting
            res_dup, state_dup, _ = tools.invoke('windows_canvas_action', {
                'app_id': 'app_paint',
                'window_id': WINDOW_ID,
                'action': 'save_to_lab',
                'lab_path': 'drawings/sun.png',
            })
            self.assertEqual(state_dup, '被拒绝')
            self.assertIn('already exists', str(res_dup))
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_canvas_save_refuses_file_created_after_path_check(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tools, backend = self.make_tools()
            paint_path = r'C:\Program Files\PaintApp\PaintApp.exe'
            backend.windows[0]['process_path'] = paint_path
            tools.lab = Path(temp_dir)
            tools.discovered_applications['app_paint'] = {
                'app_id': 'app_paint', 'label': 'Paint', 'can_interact': True,
                'process_paths': (paint_path,), 'actions': ['canvas'],
            }
            original_capture = backend.capture_window
            target = Path(temp_dir) / 'drawings' / 'sun.png'
            def race(selected, stopped):
                target.parent.mkdir()
                target.write_bytes(b'existing user file')
                return original_capture(selected, stopped)
            backend.capture_window = race
            _, state, _ = tools.invoke('windows_canvas_action', {
                'app_id': 'app_paint', 'window_id': WINDOW_ID,
                'action': 'save_to_lab', 'lab_path': 'drawings/sun.png',
            })
            self.assertNotEqual(state, '成功')
            self.assertEqual(target.read_bytes(), b'existing user file')

    def test_canvas_save_refuses_directory_redirected_after_path_check(self):
        with tempfile.TemporaryDirectory() as temp_dir, tempfile.TemporaryDirectory() as outside_dir:
            tools, backend = self.make_tools()
            paint_path = r'C:\Program Files\PaintApp\PaintApp.exe'
            backend.windows[0]['process_path'] = paint_path
            tools.lab = Path(temp_dir)
            tools.discovered_applications['app_paint'] = {
                'app_id': 'app_paint', 'label': 'Paint', 'can_interact': True,
                'process_paths': (paint_path,), 'actions': ['canvas'],
            }
            original_capture = backend.capture_window
            redirected = Path(temp_dir) / 'drawings'
            probe = Path(temp_dir) / 'link_probe'
            try:
                probe.symlink_to(outside_dir, target_is_directory=True)
            except OSError:
                self.skipTest('directory links are unavailable for this account')
            else:
                probe.unlink()
            def race(selected, stopped):
                redirected.symlink_to(outside_dir, target_is_directory=True)
                return original_capture(selected, stopped)
            backend.capture_window = race
            _, state, _ = tools.invoke('windows_canvas_action', {
                'app_id': 'app_paint', 'window_id': WINDOW_ID,
                'action': 'save_to_lab', 'lab_path': 'drawings/sun.png',
            })
            self.assertNotEqual(state, '成功')
            self.assertFalse((Path(outside_dir) / 'sun.png').exists())

    def test_canvas_save_removes_partial_file_after_write_failure(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tools, backend = self.make_tools()
            paint_path = r'C:\Program Files\PaintApp\PaintApp.exe'
            backend.windows[0]['process_path'] = paint_path
            tools.lab = Path(temp_dir)
            tools.discovered_applications['app_paint'] = {
                'app_id': 'app_paint', 'label': 'Paint', 'can_interact': True,
                'process_paths': (paint_path,), 'actions': ['canvas'],
            }
            with patch('veil.windows.windows_interaction.os.fsync', side_effect=OSError('fake disk failure')):
                _, state, _ = tools.invoke('windows_canvas_action', {
                    'app_id': 'app_paint', 'window_id': WINDOW_ID,
                    'action': 'save_to_lab', 'lab_path': 'drawings/sun.png',
                })
            self.assertNotEqual(state, '成功')
            self.assertFalse((Path(temp_dir) / 'drawings' / 'sun.png').exists())
            self.assertEqual(list((Path(temp_dir) / 'drawings').glob('*.tmp')), [])

    def test_canvas_action_validations(self):
        tools, backend = self.make_tools()
        paint_path = r'C:\Program Files\PaintApp\PaintApp.exe'
        backend.windows[0]['process_path'] = paint_path
        tools.discovered_applications['app_paint'] = {
            'app_id': 'app_paint',
            'label': 'Paint',
            'can_interact': True,
            'process_paths': (paint_path,),
            'actions': ['canvas'],
        }

        # Non-canvas application rejected
        tools.discovered_applications['app_notepad'] = {
            'app_id': 'app_notepad',
            'label': 'Notepad',
            'can_interact': True,
            'process_paths': (r'C:\Windows\notepad.exe',),
            'actions': ['invoke', 'set_text'],
        }
        res, state, _ = tools.invoke('windows_canvas_action', {
            'app_id': 'app_notepad',
            'window_id': WINDOW_ID,
            'action': 'click',
            'x': 10,
            'y': 10,
        })
        self.assertEqual(state, '被拒绝')
        self.assertIn('drawing applications', str(res))

        # Missing coordinates for click
        res, state, _ = tools.invoke('windows_canvas_action', {
            'app_id': 'app_paint',
            'window_id': WINDOW_ID,
            'action': 'click',
        })
        self.assertEqual(state, '被拒绝')

        # Invalid action
        res, state, _ = tools.invoke('windows_canvas_action', {
            'app_id': 'app_paint',
            'window_id': WINDOW_ID,
            'action': 'invalid_action',
        })
        self.assertEqual(state, '被拒绝')

        # Path traversal in save_to_lab
        res, state, _ = tools.invoke('windows_canvas_action', {
            'app_id': 'app_paint',
            'window_id': WINDOW_ID,
            'action': 'save_to_lab',
            'lab_path': '../../system32/evil.png',
        })
        self.assertEqual(state, '被拒绝')

    def test_backend_canvas_action_execution_and_guards(self):
        import ctypes, ctypes.wintypes
        backend = WindowsInteractionBackend()
        backend._check_default_desktop = lambda: None
        backend._foreground_window = lambda: 12345
        backend._revalidate = lambda sel, _stop: {'handle': 12345, 'id': 'win1', 'app': 'paint'}

        class DummyRect:
            def __init__(self):
                self.left = 0
                self.top = 0
                self.right = 800
                self.bottom = 600

        class DummyPoint:
            def __init__(self):
                self.x = 100
                self.y = 100

        class FakeUser32:
            def IsWindow(self, _hwnd):
                return True
            def GetClientRect(self, _hwnd, rect_ptr):
                r = ctypes.cast(rect_ptr, ctypes.POINTER(ctypes.wintypes.RECT)).contents
                r.left = 0
                r.top = 0
                r.right = 800
                r.bottom = 600
                return True
            def ClientToScreen(self, _hwnd, pt_ptr):
                p = ctypes.cast(pt_ptr, ctypes.POINTER(ctypes.wintypes.POINT)).contents
                p.x += 100
                p.y += 100
                return True

        class FakeUia:
            def __init__(self):
                self.moves = []
                self.pressed = False
                self.released = False
            def UIAutomationInitializerInThread(self):
                from contextlib import nullcontext
                return nullcontext()
            def MoveTo(self, x, y):
                self.moves.append((x, y))
            def PressMouse(self, x, y):
                self.pressed = True
            def ReleaseMouse(self):
                self.released = True

        fake_uia = FakeUia()
        backend._window_api = lambda: FakeUser32()
        backend._uia = lambda: fake_uia

        class FakeInputMonitor:
            @contextlib.contextmanager
            def own_input(self):
                yield
            def changed_since(self, _snap):
                return False

        monitor = FakeInputMonitor()

        # Out of bounds coordinate raises ObservationError
        with self.assertRaises(ObservationError):
            backend.apply_canvas_action({'handle': 12345}, 'click', {'x': 900, 'y': 100}, lambda: False, monitor, None)

        # Successful click calls MoveTo, PressMouse, and ReleaseMouse in finally
        res = backend.apply_canvas_action({'handle': 12345}, 'click', {'x': 50, 'y': 60}, lambda: False, monitor, None)
        self.assertTrue(res['confirmed'])
        self.assertTrue(fake_uia.pressed)
        self.assertTrue(fake_uia.released)

        # Stroke with fewer than 2 points raises ObservationError
        with self.assertRaises(ObservationError):
            backend.apply_canvas_action({'handle': 12345}, 'stroke', {'points': [[50, 60]]}, lambda: False, monitor, None)

class OwnInputMonitorTests(unittest.TestCase):
    def make(self):
        from veil.windows.windows_interaction import DesktopInputMonitor
        clock = {'last': 1000, 'now': 1000}
        monitor = DesktopInputMonitor(last_input_tick=lambda: clock['last'], now_tick=lambda: clock['now'])
        monitor._human_tick = 1000
        return monitor, clock

    def test_long_own_mouse_move_is_not_human_input(self):
        monitor, clock = self.make()
        snap = monitor.snapshot()
        with monitor.own_input():
            for step in range(1, 10):          # a slow cursor move: input keeps arriving for 400 ms
                clock['now'] = 1000 + step * 50
                clock['last'] = clock['now']
                self.assertFalse(monitor.changed_since(snap))
        self.assertFalse(monitor.changed_since(snap))

    def test_human_input_after_own_input_still_stops_peter(self):
        monitor, clock = self.make()
        snap = monitor.snapshot()
        with monitor.own_input():
            clock['now'] = clock['last'] = 1400
        clock['now'] = clock['last'] = 1500   # a real mouse move well after VEIL's own input
        self.assertTrue(monitor.changed_since(snap))

    def test_human_input_before_own_input_is_kept(self):
        monitor, clock = self.make()
        clock['now'] = clock['last'] = 1100
        self.assertEqual(monitor.snapshot(), 1100)
        with monitor.own_input():
            clock['now'] = clock['last'] = 1200
        self.assertEqual(monitor.snapshot(), 1100)



class OptionalLaunchPathTests(unittest.TestCase):
    def test_app_without_launch_path_is_allowed_but_cannot_be_started(self):
        apps = validate_applications({'fastorange': {
            'label': 'FastOrange', 'actions': ['invoke'],
            'process_paths': ['C:\\Users\\x\\AppData\\Local\\Apps\\2.0\\*\\*\\fast*\\FastOrange.exe']}})
        self.assertIsNone(apps['fastorange']['launch_path'])
        with self.assertRaises(ObservationError):
            WindowsInteractionBackend().start_application(apps['fastorange'], lambda: False, None, None)


class ApprovedAppCardTests(unittest.TestCase):
    PATH = 'c:\\users\\x\\appdata\\local\\apps\\2.0\\ab\\cd\\ef\\fast..tion_1\\fastorange.exe'
    WID = 'w-' + '4' * 24

    def make(self, directory, answers):
        backend = FakeInteractionBackend(FakeInputMonitor())
        backend.windows.append({'id': self.WID, 'handle': 101, 'pid': 201, 'created': 301,
                                'process_path': self.PATH, 'process': 'fastorange.exe', 'app': 'FastOrange',
                                'title': '', 'state': 'visible', 'foreground': False})
        applications = validate_applications({'notepad': {
            'label': 'Notepad', 'launch_path': NOTEPAD_PATH, 'process_paths': [NOTEPAD_PATH], 'actions': ['activate']}})
        tools = WindowsInteractionTools(True, applications, backend=backend, platform_enabled=True,
                                        input_monitor=FakeInputMonitor(),
                                        approved_apps_path=Path(directory) / 'approved.json')
        asked = []
        def approval(prompt):
            asked.append(prompt)
            return answers.pop(0)
        return tools, backend, approval, asked

    def test_unlisted_open_app_asks_once_then_is_remembered_across_restarts(self):
        with tempfile.TemporaryDirectory() as directory:
            tools, _backend, approval, asked = self.make(directory, ['y'])
            window = tools.backend.list_windows(None)[1]
            self.assertEqual(tools.candidate_for_window(window)['app_id'], 'fastorange')
            self.assertEqual(tools.candidate_for_window(window)['pattern'],
                             'c:\\users\\x\\appdata\\local\\apps\\2.0\\*\\fastorange.exe')
            args = {'app_id': 'fastorange', 'window_id': self.WID, 'action': 'activate'}
            _result, state, _ = tools.invoke('windows_manage', args, approval)
            self.assertEqual(state, '成功')
            self.assertEqual(len(asked), 1)
            self.assertIn('fastorange', (Path(directory) / 'approved.json').read_text(encoding='utf-8'))
            _result, state, _ = tools.invoke('windows_manage', args, approval)
            self.assertEqual(len(asked), 1, 'approved apps must not ask again')
            again, _b, approval2, asked2 = self.make(directory, [])
            self.assertIn('fastorange', again.applications)
            _result, state, _ = again.invoke('windows_manage', args, approval2)
            self.assertEqual((state, asked2), ('成功', []))

    def test_declining_stores_nothing_and_blocked_apps_are_never_offered(self):
        with tempfile.TemporaryDirectory() as directory:
            tools, backend, approval, asked = self.make(directory, ['n'])
            args = {'app_id': 'fastorange', 'window_id': self.WID, 'action': 'activate'}
            _result, state, _ = tools.invoke('windows_manage', args, approval)
            self.assertEqual(state, '被拒绝')
            self.assertFalse((Path(directory) / 'approved.json').exists())
            backend.windows[1]['process_path'] = 'c:\\windows\\system32\\cmd.exe'
            self.assertIsNone(tools.candidate_for_window(backend.windows[1]))

    def test_settings_page_can_list_and_revoke_approved_apps(self):
        from veil.windows.windows_interaction import list_approved_apps, remove_approved_app
        with tempfile.TemporaryDirectory() as directory:
            tools, _backend, approval, _asked = self.make(directory, ['y'])
            tools.invoke('windows_manage', {'app_id': 'fastorange', 'window_id': self.WID, 'action': 'activate'}, approval)
            path = Path(directory) / 'approved.json'
            self.assertEqual([a['app_id'] for a in list_approved_apps(path)], ['fastorange'])
            self.assertFalse(remove_approved_app(path, 'nope'))
            self.assertTrue(remove_approved_app(path, 'fastorange'))
            self.assertEqual(list_approved_apps(path), [])
            self.assertEqual(list_approved_apps(Path(directory) / 'missing.json'), [])

    def test_existing_app_approval_does_not_gain_text_input_on_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'approved.json'
            path.write_text(json.dumps({'fastorange': {
                'label': 'Fast Orange', 'process_paths': [r'C:\Apps\FastOrange.exe']}}), encoding='utf-8')
            tools, _, _, _ = self.make(directory, [])
            self.assertIn('invoke', tools.applications['fastorange']['actions'])
            self.assertNotIn('set_text', tools.applications['fastorange']['actions'])

    def test_settings_page_can_add_an_open_app_without_a_card(self):
        from veil.windows.windows_interaction import list_approved_apps
        with tempfile.TemporaryDirectory() as directory:
            tools, _backend, _approval, asked = self.make(directory, [])
            self.assertEqual([c['app_id'] for c in tools.list_candidates()], ['fastorange'])
            self.assertFalse(tools.approve_open_app('notopen'))
            self.assertTrue(tools.approve_open_app('fastorange'))
            self.assertIn('fastorange', tools.applications)
            self.assertEqual(tools.list_candidates(), [])
            self.assertEqual([a['app_id'] for a in list_approved_apps(Path(directory) / 'approved.json')], ['fastorange'])
            self.assertEqual(asked, [])
            self.assertIn('set_text', tools.applications['fastorange']['actions'])

    def test_approval_is_not_granted_when_persistence_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            tools, _backend, approval, _asked = self.make(directory, ['y'])
            args = {'app_id': 'fastorange', 'window_id': self.WID, 'action': 'activate'}
            with patch.object(tools, '_save_approved_app', side_effect=PermissionError('fixture')):
                with self.assertRaises(PermissionError):
                    tools.approve_open_app('fastorange')
                _result, state, _ = tools.invoke('windows_manage', args, approval)
            self.assertEqual(state, '被拒绝')
            self.assertNotIn('fastorange', tools.applications)

    def test_corrupt_approved_apps_file_is_reported_and_never_overwritten(self):
        from veil.core.agent_types import UserError
        from veil.windows.windows_interaction import list_approved_apps
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'approved.json'
            for before in ('{broken', '{"other": []}'):
                with self.subTest(contents=before):
                    path.write_text(before, encoding='utf-8')
                    with self.assertRaises(UserError):
                        list_approved_apps(path)
                    tools, _backend, _approval, _asked = self.make(directory, [])
                    with self.assertRaises(UserError):
                        tools.approve_open_app('fastorange')
                    self.assertEqual(path.read_text(encoding='utf-8'), before)
                    self.assertNotIn('fastorange', tools.applications)


if __name__ == '__main__':
    unittest.main()
