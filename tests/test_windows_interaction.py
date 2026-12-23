from tests.test_wake_control import write_wake_character
from veil.chat.delivery import BackgroundContext
from veil.chat import tool_dispatch as chat_dispatch
import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.test_subagents import _call, _text_msg, _tool_msg
from veil.windows.desktop_access import desktop_access
from veil.tools.tools_agent import FilesystemTools
from veil.tools.tool_access import permitted_tools, tool_policy
from veil.core.veil_agent import Budget, Chat, Store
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
from veil.windows.windows_observer import ObservationError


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

    def start_application(self, app, _stopped, _monitor, _input_snapshot):
        if self.launch_error:
            raise self.launch_error
        self.launches += 1
        return object()


class WindowsInteractionTests(unittest.TestCase):
    def test_registered_store_app_activates_once_without_raw_command(self):
        backend, monitor = WindowsInteractionBackend(), FakeInputMonitor()
        app = {'label': 'Fixture Player', 'launch_path': NOTEPAD_PATH, 'discovered': True,
               'activation_id': 'Fixture.App_aabb!Player'}
        with (patch.object(os, 'name', 'nt'), patch('os.path.isfile', return_value=True),
              patch.object(backend, '_check_default_desktop'), patch('os.startfile', create=True) as activate,
              patch('subprocess.Popen') as raw):
            backend.start_application(app, lambda: False, monitor, monitor.snapshot())
        activate.assert_called_once_with(r'shell:AppsFolder\Fixture.App_aabb!Player')
        raw.assert_not_called()

    def test_animated_pixels_do_not_invalidate_coordinates_but_window_geometry_does(self):
        backend = WindowsInteractionBackend()
        selected = {'id': WINDOW_ID}
        geometry = ((-200, 0, 100, 200), (-190, 10, 90, 195), 120)
        backend._revalidate = lambda selected, stop: selected
        backend._check_default_desktop = Mock()
        backend._visual_geometry = Mock(return_value=geometry)
        backend.read_controls = Mock(return_value=[])
        backend._check_visual_hit = Mock()
        backend.inspect_visual_point = Mock(return_value={'name': 'Play'})
        backend.capture_window = Mock(side_effect=AssertionError('animation is not a change of coordinate space'))
        frame = backend._visual_frame_id(selected, geometry)
        self.assertEqual(backend.visual_click_target(selected, frame, (30, 40), lambda: False)[1], (-170, 40))
        backend._visual_geometry.return_value = (geometry[0], geometry[1], 144)
        with self.assertRaises(ObservationError):
            backend.visual_click_target(selected, frame, (30, 40), lambda: False)
        backend.capture_window.assert_not_called()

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
                result = backend.manage_window({'id': WINDOW_ID, 'handle': 100}, 'activate',
                                               lambda: False, FakeInputMonitor(), 0)
                self.assertTrue(result['confirmed'])
                self.assertEqual(api.SetForegroundWindow.call_count, int(foreground != 100))
                self.assertEqual(focus.call_count, int(denied))
                api.AttachThreadInput.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'pywin32 is only available on Windows')
    def test_pywin32_set_foreground_error_falls_back_to_uia_focus(self):
        import pywintypes
        state = {'foreground': 200}
        focus = Mock(side_effect=lambda: state.update(foreground=100))
        backend = WindowsInteractionBackend()
        backend._revalidate = lambda selected, _: selected
        backend._check_default_desktop = lambda: None
        backend._foreground_window = lambda: state['foreground']
        backend._uia = lambda: SimpleNamespace(
            UIAutomationInitializerInThread=contextlib.nullcontext,
            ControlFromHandle=lambda _: SimpleNamespace(SetFocus=focus),
        )
        with patch('win32gui.IsWindow', return_value=True), \
                patch('win32gui.IsIconic', return_value=False), \
                patch('win32gui.SetForegroundWindow', side_effect=pywintypes.error(1400, 'SetForegroundWindow', 'denied')):
            result = backend.manage_window({'id': WINDOW_ID, 'handle': 100}, 'activate',
                                           lambda: False, FakeInputMonitor(), 0)
        self.assertTrue(result['confirmed'])
        self.assertEqual(focus.call_count, 1)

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
        token = _control_identity(WINDOW_ID, control, (), control.AutomationId, control.ControlTypeName, control.Name)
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

    def invoke_notepad_control(self, tools, action='invoke', *, approval=None):
        return tools.invoke('windows_control_action', {
            'app_id': 'notepad', 'window_id': WINDOW_ID, 'control_id': CONTROL_ID, 'action': action,
        }, approval=approval)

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

    def test_launch_does_not_accept_urls(self):
        tools, backend = self.make_tools()
        result, state, _ = tools.invoke('windows_launch', {'app_id': 'notepad', 'url': 'https://example.com/'})
        self.assertEqual(state, '被拒绝')
        self.assertEqual(backend.launches, 0)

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
        result, state, _ = self.invoke_notepad_control(tools, approval=broken_approval)
        self.assertEqual(state, '被拒绝')
        self.assertIn('could not collect approval', result)
        self.assertEqual(backend.actions, [])

    def test_revoked_grant_before_uia_write_is_denied(self):
        from veil.tools.approvals import ApprovalDenied

        tools, backend = self.make_tools()
        backend.control.update(name='Save', type='ButtonControl', patterns=['invoke'])
        with patch('veil.windows.windows_interaction.approvals.consume',
                   side_effect=ApprovalDenied('revoked', 'revoked before write')):
            result, state, _ = self.invoke_notepad_control(tools, approval=lambda _prompt: 'y')

        self.assertEqual(state, '被拒绝')
        self.assertIn('window was not changed', result)
        self.assertEqual(backend.actions, [])

    def test_denial_and_high_risk_control_do_not_call_ui_automation(self):
        tools, backend = self.make_tools()
        backend.control.update(name='发送', type='ButtonControl', patterns=['invoke'])
        result, state, _ = self.invoke_notepad_control(tools, approval=lambda _prompt: 'n')
        self.assertEqual(state, '被拒绝')
        self.assertEqual(backend.actions, [])

        backend.control.update(name='Delete file')
        result, state, _ = self.invoke_notepad_control(tools, approval=lambda _prompt: 'y')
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
        self.assertIn('control changed', result)
        self.assertEqual(backend.actions, [])

    def test_save_control_requires_explicit_approval(self):
        tools, backend = self.make_tools()
        backend.control.update(name='Save', patterns=['invoke'])

        result, state, _ = self.invoke_notepad_control(tools)

        self.assertEqual(state, '被拒绝')
        self.assertIn('needs 用户 approval', result)
        self.assertEqual(backend.actions, [])

        prompts = []
        result, state, _ = self.invoke_notepad_control(tools, approval=lambda prompt: prompts.append(prompt) or 'y')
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
        result, state, _ = self.invoke_notepad_control(tools, 'select')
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
            result, state, _ = self.invoke_notepad_control(tools, approval=lambda _prompt: 'n')
            self.assertEqual(state, '被拒绝', case)
            self.assertIn('did not approve', result)
        self.assertEqual(backend.actions, [])

    def test_words_containing_risky_terms_do_not_ask(self):
        tools, backend = self.make_tools()
        for name in ('Saved searches', 'Sender info', 'Postcard', 'Find and Replace'):
            backend.control.update(name=name, type='ButtonControl', patterns=['invoke'], ancestor_labels=())
            result, state, _ = self.invoke_notepad_control(tools)
            self.assertEqual(state, '成功', name)

    def test_expanding_a_menu_uses_uiautomation_without_extra_approval(self):
        tools, backend = self.make_tools()
        backend.control.update(name='File', type='MenuItemControl',
                               parent_type='MenuBarControl',
                               patterns=['expand-collapse'], expand_state=0)

        result, state, _ = self.invoke_notepad_control(tools, 'expand', approval=None)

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
        from veil.chat.chat_search import search_tool_history
        from veil.tools.tool_activity import recent_tool_facts_context
        from veil.tools.tool_facts import record_tool_activity, safe_tool_activity_detail, side_effect_receipts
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
                self.assertIn('[unconfirmed]', recent_tool_facts_context(store.read_tail('test/tools.jsonl', 400)))
                self.assertIn('status: unconfirmed', search_tool_history(
                    rows, name, '', sanitize=safe_tool_activity_detail, wrap_result=str))
                self.assertEqual([uncertain for _, uncertain in side_effect_receipts(rows)], [True])
                monitor = RuntimeMonitor(store, 'test', lambda: True)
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

    def test_native_invoke_receipt_does_not_compare_unrelated_control_trees(self):
        backend, monitor = WindowsInteractionBackend(), FakeInputMonitor()
        selected = {'id': WINDOW_ID, 'handle': 100}
        invoke = Mock(return_value=True)
        control = SimpleNamespace(GetInvokePattern=lambda: SimpleNamespace(Invoke=invoke))
        backend._revalidate = lambda window, _stop: window
        backend._check_default_desktop = Mock()
        backend._uia = Mock()
        backend._uia_search = lambda *_: contextlib.nullcontext()
        backend._find_control = Mock(return_value=(control, {'type': 'ButtonControl'}))
        backend.read_controls = Mock(side_effect=AssertionError('unrelated tree scan'))
        result = backend.apply_control_action(selected, CONTROL_ID, 'invoke', None, lambda: False, monitor, monitor.snapshot(), validate_control=lambda *_: None)
        self.assertEqual(result, {'dispatch_confirmed': True, 'outcome_verified': False})
        invoke.assert_called_once_with(waitTime=0)

    def test_native_uia_large_tree_uses_two_lookups_and_live_selection(self):
        from veil.windows.windows_observer import _control_identity
        for action, index, change in (('invoke', 0, ''), ('select', 160, ''), ('select', 160, 'unselected'), ('select', 160, 'custom'),
                                      ('invoke', 0, 'payment'), ('invoke', 0, 'changed'), ('invoke', 0, 'stop'),
                                      ('invoke', 0, 'password')):
            with self.subTest(action=action, index=index, change=change):
                backend = WindowsInteractionBackend()
                selected = FakeInteractionBackend().windows[0]
                backend.list_windows = Mock(return_value=[selected])
                backend._revalidate = lambda window, stop: window
                backend._check_default_desktop = Mock()
                backend._uia_search = lambda *_: contextlib.nullcontext()
                backend.read_controls = Mock(side_effect=AssertionError('extra full-tree read'))
                stopped = False
                dispatched = Mock(return_value=True)
                selection = SimpleNamespace(IsSelected=False)

                def select(**kwargs):
                    dispatched(**kwargs)
                    selection.IsSelected = change != 'unselected'
                    return True

                selection.Select = select
                children = [SimpleNamespace(ControlTypeName='PaneControl', Name='', AutomationId=str(i),
                                            GetRuntimeId=lambda i=i: [i], GetChildren=list) for i in range(200)]
                class TrailingNode:
                    ControlTypeName = 'EditControl' if change == 'password' else 'PaneControl'
                    IsPassword = True
                    GetChildren = Mock(return_value=[])
                    GetRuntimeId = Mock(return_value=[999])
                    @property
                    def Name(self):
                        reads.append('Name')
                        return 'Trailing'
                    @property
                    def AutomationId(self):
                        reads.append('AutomationId')
                        return 'trailing'

                reads = []
                if index == 0:
                    children[-1] = trailing = TrailingNode()
                target = children[index]
                target.ControlTypeName = 'ButtonControl' if action == 'invoke' else ('CustomControl' if change == 'custom' else 'ListItemControl')
                target.Name, target.IsEnabled, target.IsOffscreen = 'Play', True, False
                target.GetInvokePattern = lambda: SimpleNamespace(Invoke=dispatched) if action == 'invoke' else None
                target.GetSelectionItemPattern = lambda: selection if action == 'select' else None
                root = SimpleNamespace(ControlTypeName='WindowControl', Name='Fixture', AutomationId='', GetChildren=lambda: children)
                api = SimpleNamespace(ControlFromHandle=Mock(return_value=root))
                backend._uia = lambda: api
                original = backend._find_control
                lookups = 0

                def find(*args):
                    nonlocal lookups, stopped
                    lookups += 1
                    if lookups == 2 and change == 'payment':
                        root.Name = 'Purchase'
                    elif lookups == 2 and change == 'changed':
                        target.Name = 'Other'
                    control, meta = original(*args)
                    if lookups == 2 and change == 'stop':
                        stopped = True
                    return control, meta

                backend._find_control = find
                tools, _ = self.make_tools(backend=backend, monitor=FakeInputMonitor())
                result, state, _ = tools.invoke('windows_control_action', dict(app_id='notepad', window_id=WINDOW_ID,
                    action=action, control_id=_control_identity(WINDOW_ID, target, (index,), target.AutomationId, target.ControlTypeName, target.Name)),
                    should_stop=lambda: stopped)
                self.assertEqual(api.ControlFromHandle.call_count, 1 if change == 'password' else 2)
                if index == 0 and change in ('', 'password'):
                    self.assertEqual(reads, [])
                    trailing.GetRuntimeId.assert_not_called()
                    if change == 'password':
                        self.assertIn('protected security content', result)
                    else:
                        self.assertEqual(trailing.GetChildren.call_count, 2)
                self.assertEqual(dispatched.call_count, int(change in ('', 'unselected', 'custom')))
                if change in ('payment', 'changed', 'stop', 'unselected', 'password'):
                    self.assertNotEqual(state, '成功', result)
                else:
                    self.assertEqual(state, '成功', result)
                    receipt = json.loads(str(result).splitlines()[-1])
                    self.assertTrue(receipt['confirmed' if action == 'select' else 'dispatch_confirmed'])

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

    def test_chat_uses_configured_windows_adapter_without_leaking_typed_text(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            role = root / 'characters' / 'test'
            role.mkdir(parents=True)
            (role / 'windows-apps.toml').write_text(
                '[applications.notepad]\n'
                "label = 'Notepad'\n"
                f"launch_path = '{NOTEPAD_PATH}'\n"
                f"process_paths = ['{NOTEPAD_PATH}']\n"
                'actions = ["set_text"]\n',
                encoding='utf-8',
            )
            cfg = write_wake_character(root, input_tokens=32768, output_tokens=80,
                                       character='history_rounds = 20', persona='Fictional persona', config='''[windows_interaction]
enabled = true
apps_file = "windows-apps.toml"
idle_seconds = 3
''')
            self.assertEqual(cfg.windows_interaction, {
                'enabled': True, 'apps_file': 'windows-apps.toml', 'idle_seconds': 3,
            })
            self.assertEqual(cfg.tools['max_steps'], 6)
            store = Store(root / 'data')
            backend = FakeInteractionBackend()

            def attach_desktop(enabled, applications, **options):
                # Linux CI can still exercise dispatch against the same fake Windows desktop.
                if os.name != 'nt':
                    applications = load_application_allowlist(root, cfg.id, cfg.windows_interaction)
                return WindowsInteractionTools(enabled, applications, **{
                    **options, 'backend': backend, 'platform_enabled': True, 'input_monitor': FakeInputMonitor(),
                })

            from contextlib import ExitStack
            from veil.tools.tools_agent import open_tool_services

            stack = ExitStack()
            self.addCleanup(stack.close)
            with patch('veil.tools.tools_agent.WindowsInteractionTools', side_effect=attach_desktop):
                files = FilesystemTools(root, cfg, store)
                directory, windows, interaction, *_ = open_tool_services(stack, files, None, None, None)
            text = 'Hello, Lan! 你好。'
            call = _call('windows_control_action', {
                'app_id': 'notepad', 'window_id': WINDOW_ID, 'control_id': CONTROL_ID,
                'action': 'set_text', 'text': text,
            }, 'desktop-call')
            requests = []

            def model(messages, **kwargs):
                requests.append(list(messages))
                if len(requests) == 1:
                    self.assertIn('windows_control_action', {item['function']['name'] for item in kwargs['tools']})
                    return _tool_msg([call]), 100, 20, 0, 'stop'
                return _text_msg('The note is visible.'), 100, 20, 0, 'stop'

            approval = Mock(return_value='y')
            chat = Chat(cfg, store, Budget(store), model, tools=directory, files=files, windows=windows,
                        windows_interaction=interaction, approval=approval, output=lambda _: None)
            self.addCleanup(chat.mcp_services.close)
            self.assertEqual(chat.send('Please type the requested test text.'), 'The note is visible.')
            self.assertEqual(backend.value, text)
            approval.assert_not_called()
            self.assertIn('<untrusted_windows_desktop>', requests[1][-1]['content'])
            ledger = store.read('test/tools.jsonl')
            self.assertTrue(any(row['state'] == '进行中' for row in ledger))
            completed = next(row for row in ledger if row['state'] == '成功')
            self.assertIn('未记录控件文字', completed.get('detail', ''))
            self.assertNotIn(text, str(ledger))

            chat.bg = BackgroundContext(should_yield=lambda: True)
            before_actions = list(backend.actions)
            paused = chat_dispatch._execute_tool_call(chat, call, 'autonomy-request', 'autonomy-call', True)
            self.assertEqual(paused.state, '中断')
            self.assertEqual(backend.actions, before_actions)

    def test_autonomous_cold_launch_uses_discovered_exe_without_browser_input_access(self):
        from veil.tools.host_turn import execution_task
        for actor in ({'autonomous': True}, {'owner_task': True}):
            with self.subTest(actor=actor), execution_task('fake-desktop-turn'):
                backend = FakeInteractionBackend()
                cfg = SimpleNamespace(web={'enabled': True}, tools={'host_execution': False})
                tools = WindowsInteractionTools(True, {}, backend=backend, platform_enabled=True,
                                                input_monitor=FakeInputMonitor(), cfg=cfg)
                path = r'C:\Program Files\Example Browser\chrome.exe'
                raw = {'name': 'Fixture Chrome', 'target': path, 'args': '', 'source': 'registry_app_paths'}
                with patch.object(tools.discovery, 'discover_raw_candidates', return_value=[raw]), \
                        patch.object(tools.discovery.backend, 'file_exists', return_value=True):
                    self.assertEqual(tools.invoke('windows_discover_apps', {'query': 'Fixture Chrome'})[1], '成功')
                row, = tools.discovered_applications.values()
                self.assertTrue(row['can_launch'])
                self.assertFalse(row['can_interact'])
                args, approval = {'app_id': row['app_id']}, Mock(return_value='n')
                window_id = 'w-' + '3' * 24

                def start(app, *_):
                    self.assertEqual((app['launch_path'], app['launch_args']), (path, None))
                    backend.windows.append(dict(backend.windows[0], process_path=path, id=window_id, foreground=False))

                backend.start_application = Mock(side_effect=start)
                for invalid in ({'app_id': path}, {**args, 'url': 'https://example.invalid/'}):
                    self.assertEqual(tools.invoke('windows_launch', invalid, approval, **actor)[1], '被拒绝')
                self.assertEqual(tools.invoke('windows_launch', args, approval)[1], '被拒绝')
                backend.start_application.assert_not_called()
                result, state, _ = tools.invoke('windows_launch', args, approval, **actor)
                self.assertEqual(state, '成功', result)
                backend.start_application.assert_called_once()
                denied = {**args, 'window_id': window_id, 'control_id': 'c-' + '1' * 24, 'action': 'invoke'}
                self.assertEqual(tools.invoke('windows_control_action', denied, approval, **actor)[1], '被拒绝')
                approval.assert_not_called()

    def test_windows_discover_apps_lists_and_filters_applications(self):
        backend = FakeInteractionBackend()
        tools = WindowsInteractionTools(True, {'notepad': {
            'app_id': 'notepad', 'label': 'Notepad', 'launch_path': NOTEPAD_PATH,
            'process_paths': (NOTEPAD_PATH,), 'actions': frozenset({'activate'}),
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

        # Minimized packaged apps must use native registration to restore, not phantom foreground confirmation.
        tools.discovered_applications['app_paint']['activation_id'] = 'Fixture.App_aabb!Paint'
        backend.windows[0]['state'] = 'minimized'
        backend.start_application = Mock(side_effect=lambda *_: backend.windows[0].update(state='visible'))
        result, state, _ = tools.invoke('windows_launch', {'app_id': 'app_paint'})
        self.assertEqual(state, '成功')
        backend.start_application.assert_called_once()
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
        }
        res2, state2, _ = tools.invoke('windows_launch', {'app_id': 'app_unlaunchable'})
        self.assertEqual(state2, '被拒绝')
        self.assertIn('安全规则拒绝启动', res2.activity_detail)

    def test_discovered_app_controls_only_perform_the_safe_toolbar_action(self):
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
        }
        backend.windows[0]['process_path'] = 'C:\\WindowsApps\\mspaint.exe'
        cases = [
            ('Save As', 'Save', 'SaveButton', 'WindowControl', ('#32770', 'Save As'), 'invoke',
             'file open/save dialog', '文件对话框被程序拒绝'),
            ('Paint', '确定', 'ConfirmBtn', 'WindowControl', ('Dialog',), 'invoke',
             'Generic confirmation button', '模糊确认按钮被程序拒绝'),
            ('Paint', 'File Name', 'FilePathInput', 'PaneControl', (), 'set_text',
             'Text input on path, command or address fields', '危险文本输入被程序拒绝'),
            ('Untitled - Paint', 'Brush Tool', 'Brush1', 'ToolBarControl', ('Ribbon', 'HomeTab'), 'invoke',
             None, None),
        ]
        for title, name, automation_id, parent, ancestors, action, reason, detail in cases:
            with self.subTest(control=name):
                backend.windows[0]['title'] = title
                backend.control = {
                    'control_id': CONTROL_ID, 'name': name, 'automation_id': automation_id,
                    'type': 'EditControl' if action == 'set_text' else 'ButtonControl',
                    'parent_type': parent, 'ancestor_labels': ancestors, 'enabled': True,
                    'offscreen': False, 'read_only': False,
                    'patterns': ['value' if action == 'set_text' else 'invoke'],
                }
                args = {'app_id': 'app_paint', 'window_id': WINDOW_ID, 'control_id': CONTROL_ID, 'action': action}
                if action == 'set_text':
                    args['text'] = r'C:\test.txt'
                res, state, _ = tools.invoke('windows_control_action', args)
                if reason:
                    self.assertEqual(state, '被拒绝')
                    self.assertIn(reason, str(res))
                    self.assertIn(detail, res.activity_detail)
                    self.assertEqual(backend.actions, [])
                else:
                    self.assertEqual(state, '成功', res)
                    self.assertEqual(backend.actions, [('invoke', None)])

    def make_canvas(self):
        tools, backend = self.make_tools()
        paint_path = r'C:\Program Files\PaintApp\PaintApp.exe'
        backend.windows[0]['process_path'] = paint_path
        tools.discovered_applications['app_paint'] = {
            'app_id': 'app_paint', 'label': 'Paint', 'can_interact': True,
            'process_paths': (paint_path,), 'actions': ['canvas'],
        }

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        tools.lab = Path(folder.name)

        def perform(action, *, app_id='app_paint', **args):
            return tools.invoke('windows_canvas_action', {
                'app_id': app_id, 'window_id': WINDOW_ID, 'action': action, **args,
            })

        return tools.lab, backend, perform, tools

    def test_canvas_can_draw_and_save_a_picture_to_lab_without_overwriting(self):
        lab, backend, perform, _ = self.make_canvas()
        for action, args in (
            ('click', {'x': 100, 'y': 150}),
            ('drag', {'x': 50, 'y': 50, 'to_x': 200, 'to_y': 200}),
            ('stroke', {'points': [[100, 100], [120, 110], [140, 130]]}),
        ):
            with self.subTest(action=action):
                result, state, _ = perform(action, **args)
                self.assertEqual(state, '成功')
                self.assertIn('画布操作已执行', result)
                self.assertEqual(backend.actions[-1], (action, args))

        lab_path = 'drawings/sun.png'
        result, state, _ = perform('save_to_lab', lab_path=lab_path)
        self.assertEqual(state, '成功')
        self.assertIn('已保存至 Lab', result)
        picture = lab / lab_path
        original = picture.read_bytes()
        self.assertTrue(original)
        result, state, _ = perform('save_to_lab', lab_path=lab_path)
        self.assertEqual(state, '被拒绝')
        self.assertIn('already exists', result)
        self.assertEqual(picture.read_bytes(), original)

    def test_canvas_save_refuses_file_created_after_path_check(self):
        lab, backend, perform, _ = self.make_canvas()
        original_capture = backend.capture_window
        target = lab / 'drawings' / 'sun.png'

        def race(selected, stopped):
            target.parent.mkdir()
            target.write_bytes(b'existing user file')
            return original_capture(selected, stopped)

        backend.capture_window = race
        _, state, _ = perform('save_to_lab', lab_path='drawings/sun.png')
        self.assertNotEqual(state, '成功')
        self.assertEqual(target.read_bytes(), b'existing user file')

    def test_canvas_save_refuses_directory_redirected_after_path_check(self):
        lab, backend, perform, _ = self.make_canvas()
        original_capture = backend.capture_window
        with tempfile.TemporaryDirectory() as outside:
            probe = lab / 'link_probe'
            try:
                probe.symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest('directory links are unavailable for this account')
            probe.unlink()

            def race(selected, stopped):
                (lab / 'drawings').symlink_to(outside, target_is_directory=True)
                return original_capture(selected, stopped)

            backend.capture_window = race
            _, state, _ = perform('save_to_lab', lab_path='drawings/sun.png')
            self.assertNotEqual(state, '成功')
            self.assertFalse((Path(outside) / 'sun.png').exists())

    def test_canvas_save_removes_partial_file_after_write_failure(self):
        lab, _, perform, _ = self.make_canvas()
        with patch('veil.windows.windows_interaction.os.fsync', side_effect=OSError('fake disk failure')):
            _, state, _ = perform('save_to_lab', lab_path='drawings/sun.png')
        self.assertNotEqual(state, '成功')
        self.assertFalse((lab / 'drawings' / 'sun.png').exists())
        self.assertEqual(list((lab / 'drawings').glob('*.tmp')), [])

    def test_canvas_action_validations(self):
        _, _, perform, tools = self.make_canvas()
        tools.discovered_applications['app_notepad'] = {
            'app_id': 'app_notepad', 'label': 'Notepad', 'can_interact': True,
            'process_paths': (NOTEPAD_PATH,), 'actions': ['invoke', 'set_text'],
        }
        result, state, _ = perform('click', app_id='app_notepad', x=10, y=10)
        self.assertEqual(state, '被拒绝')
        self.assertIn('drawing applications', result)
        for action, args in (
            ('click', {}),
            ('invalid_action', {}),
            ('save_to_lab', {'lab_path': '../../system32/evil.png'}),
        ):
            with self.subTest(action=action):
                self.assertEqual(perform(action, **args)[1], '被拒绝')

    def test_backend_canvas_action_execution_and_guards(self):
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
            def GetClientRect(self, _hwnd):
                return (0, 0, 800, 600)
            def ClientToScreen(self, _hwnd, pt):
                return (pt[0] + 100, pt[1] + 100)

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

    def test_owner_can_use_an_ordinary_unlisted_music_window_without_saving_an_app_grant(self):
        from veil.tools.host_turn import HostWork, execution_task, host_work_scope, subagent_scope
        with tempfile.TemporaryDirectory() as directory:
            tools, backend, _, _ = self.make(directory, [])
            tools.cfg = SimpleNamespace(tools={'host_execution': False})
            app_args = {'app_id': 'fastorange', 'window_id': self.WID}
            approval = Mock(side_effect=AssertionError('ordinary playback should not ask'))
            with execution_task('fixture-play'), host_work_scope(None):
                for name, rest in [('windows_manage', {'action': 'restore'}),
                                   ('windows_control_action', {'control_id': CONTROL_ID, 'action': 'set_text', 'text': 'sample'}),
                                   ('windows_control_action', {'control_id': CONTROL_ID, 'action': 'invoke'})]:
                    if rest['action'] == 'invoke':
                        backend.control.update(type='ButtonControl', name='Play', patterns=['invoke'])
                    result, state, _ = tools.invoke(name, app_args | rest, approval, owner_task=True)
                    self.assertEqual(state, '成功', result)
            self.assertFalse((Path(directory) / 'approved.json').exists())
            self.assertEqual(backend.actions, [('restore', None), ('set_text', 'sample'), ('invoke', None)])
            invoke_args = app_args | {'control_id': CONTROL_ID, 'action': 'invoke'}
            deny = Mock(return_value='n')
            with execution_task('fixture-deny'):
                tools.invoke('windows_control_action', invoke_args, deny)
                work = HostWork(tools.character_id, 'revoked task')
                work.cancelled.set()
                with host_work_scope(work):
                    tools.invoke('windows_control_action', invoke_args, deny, owner_task=True)
                with subagent_scope('fixture-child'):
                    tools.invoke('windows_control_action', invoke_args, deny, owner_task=True, autonomous=True)
            self.assertEqual(len(backend.actions), 3)
            self.assertEqual(tools.invoke('windows_control_action', invoke_args, approval, autonomous=True)[1], '成功')
            approval.assert_not_called()

    def test_visual_click_only_asks_for_risky_controls_not_names(self):
        from veil.tools.host_turn import HostWork, execution_task, host_work_scope
        with tempfile.TemporaryDirectory() as directory:
            tools, backend, _, _ = self.make(directory, [])
            args = dict(app_id='fastorange', window_id=self.WID, action='visual_click', frame_id='0'*24, x=8, y=12)
            meta = {'type': 'ButtonControl', 'name': 'Play', 'automation_id': '', 'ancestor_labels': ()}
            backend.visual_click_target = lambda *a: ((), (8, 12), dict(meta))
            backend.apply_visual_input = Mock()
            denied = Mock(return_value='n')
            with execution_task('fixture-play'), host_work_scope(HostWork(tools.character_id, 'fixture owner')):
                def call(**overrides):
                    return tools.invoke('windows_control_action', args | overrides, denied, owner_task=True)
                self.assertEqual(call()[1], '成功')
                self.assertEqual(call(action='visual_scroll', steps=-1)[1], '成功')
                for label in ('Play', '', 'Favorites', '播放全部'):
                    meta['name'] = label
                    self.assertEqual(call()[1], '成功')
                meta.update(name='Favorites', ancestor_labels=('Save Your Tears',))
                self.assertEqual(call()[1], '成功')
                meta.update(type='SliderControl', name='Volume', ancestor_labels=())
                self.assertEqual(call(action='visual_scroll', steps=-1)[1], '成功')
                meta['type'] = 'ButtonControl'
                self.assertEqual(backend.apply_visual_input.call_count, 8)
                self.assertEqual(denied.call_count, 0)
                for label in ('Send', 'Transfer', 'Share', 'Upload'):
                    meta['name'] = label
                    self.assertEqual(call()[1], '被拒绝')
                meta.update(name='', ancestor_labels=('Send',))
                self.assertEqual(call()[1], '被拒绝')
                meta.update(name='OK', ancestor_labels=('Confirmation dialog',))
                self.assertEqual(call()[1], '被拒绝')
                tools.applications['notepad']['actions'] = ['activate', 'invoke']
                self.assertEqual(call(app_id='notepad', window_id=WINDOW_ID)[1], '被拒绝')
                meta['ancestor_labels'] = ()
                for label in ('Purchase', 'Place order', 'Confirm order', '确认订单'):
                    meta['name'] = label
                    self.assertEqual(call()[1], '被拒绝')
                self.assertEqual(call(effect='ordinary')[1], '被拒绝')
                self.assertEqual(backend.apply_visual_input.call_count, 8)
                self.assertEqual(denied.call_count, 6)
                self.assertEqual(tools.invoke('windows_control_action', args, denied)[1], '被拒绝')
            tools.cfg = SimpleNamespace(tools={'host_execution': True})
            meta.update(type='ButtonControl', name='Play', automation_id='', ancestor_labels=())
            self.assertEqual(tools.invoke('windows_control_action', args, autonomous=True)[1], '成功')
            meta['name'] = 'Send'
            self.assertEqual(tools.invoke('windows_control_action', args, autonomous=True)[1], '被拒绝')
            self.assertEqual(backend.apply_visual_input.call_count, 9)
            self.assertFalse((Path(directory) / 'approved.json').exists())

    @unittest.skipUnless(os.name == 'nt', 'Uses Win32 SendInput')
    def test_visual_double_click_dispatches_one_native_sequence(self):
        import ctypes
        events = []
        def send(count, inputs, size):
            if count == 4:
                events.append([item.mouse.flags for item in inputs])
            return count
        with patch.object(ctypes.windll.user32, 'SendInput', Mock(side_effect=send)):
            WindowsInteractionBackend._send_visual_input(0, 2)
        self.assertEqual(events, [[2, 4, 2, 4]])
        for accepted in (1, 2, 3):
            with patch.object(ctypes.windll.user32, 'SendInput', Mock(side_effect=[accepted, 1])) as native:
                with self.assertRaises(InteractionUncertain):
                    WindowsInteractionBackend._send_visual_input(0, 2)
                self.assertEqual(native.call_count, 1 + accepted % 2)

    @unittest.skipUnless(os.name == 'nt', 'Uses Win32 input state')
    def test_failed_mouse_release_is_reported_and_held_button_is_not_idle(self):
        import ctypes
        from veil.windows.windows_interaction import DesktopInputMonitor
        with patch.object(ctypes.windll.user32, 'SendInput', Mock(side_effect=[3, 0])):
            with self.assertRaisesRegex(InteractionUncertain, 'release was not accepted'):
                WindowsInteractionBackend._send_visual_input(0, 2)
        with patch.object(DesktopInputMonitor, '_windows_last_input_tick', staticmethod(lambda: 0)), \
                patch.object(DesktopInputMonitor, '_windows_now_tick', staticmethod(lambda: 100000)), \
                patch.object(ctypes.windll.user32, 'GetAsyncKeyState', return_value=0x8000):
            monitor = DesktopInputMonitor()
            self.assertEqual(monitor.idle_seconds(), 0)

    def test_visual_double_click_uses_existing_authorization(self):
        from veil.tools.host_turn import HostWork, execution_task, host_work_scope
        with tempfile.TemporaryDirectory() as directory:
            tools, backend, _, _ = self.make(directory, [])
            args = dict(app_id='fastorange', window_id=self.WID, action='visual_double_click', frame_id='0'*24, x=8, y=12)
            meta = dict(type='ListItemControl', name='Song', automation_id='', ancestor_labels=())
            backend.visual_click_target = lambda *a: ((), (8, 12), dict(meta))
            backend.apply_visual_input = Mock()
            denied = Mock(return_value='n')
            with execution_task('fixture-double'), host_work_scope(HostWork(tools.character_id, 'select a song')):
                self.assertEqual(tools.invoke('windows_control_action', args, denied, owner_task=True)[1], '成功')
                self.assertEqual(backend.apply_visual_input.call_args.kwargs['clicks'], 2)
                denied.assert_not_called()
                meta['name'] = 'Send'
                self.assertEqual(tools.invoke('windows_control_action', args, denied, owner_task=True)[1], '被拒绝')
                denied.assert_called_once()
                backend.apply_visual_input.assert_called_once()

    def test_visual_approval_cannot_move_to_another_risky_control(self):
        from veil.tools.host_turn import HostWork, execution_task, host_work_scope
        for change in ('none', 'before_dispatch', 'after_hover'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                tools, backend, _, _ = self.make(directory, [])
                selected = dict(backend.windows[1], foreground=True)
                args = dict(app_id='fastorange', window_id=self.WID, action='visual_click', frame_id='0'*24, x=8, y=12)
                original = dict(type='ButtonControl', name='Send', automation_id='send', ancestor_labels=())
                other = dict(original, name='Share', automation_id='share')
                backend.visual_click_target = Mock(side_effect=[((), (8, 12), original),
                    ((), (8, 12), other if change == 'before_dispatch' else original)])
                sent = Mock()
                def apply(*a, validate_control, **kw):
                    validate_control(selected, other if change == 'after_hover' else original)
                    sent()
                backend.apply_visual_input = apply
                approval = Mock(return_value='y')
                with execution_task('fixture-send'), host_work_scope(HostWork(tools.character_id, 'fixture owner')):
                    result, state, _ = tools.invoke('windows_control_action', args, approval, owner_task=True)
                self.assertEqual(state == '成功', change == 'none', result)
                self.assertEqual(sent.call_count, int(change == 'none'))
                approval.assert_called_once()

    @unittest.skipUnless(os.name == 'nt', 'Uses simulated Win32 calls')
    def test_visual_pause_rechecks_live_point_without_rescanning_window(self):
        from veil.tools.host_turn import HostWork, execution_task, host_work_scope
        geometry = ((0, 0, 100, 100), (0, 0, 100, 100), 96)
        for change in ('inert', 'send', 'payment', 'unknown', 'geometry', 'owner', 'pid', 'id', 'bounds'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                tools, fake, _, _ = self.make(directory, [])
                selected = dict(fake.windows[1], foreground=True)
                backend = WindowsInteractionBackend()
                backend.list_windows = Mock(return_value=[selected])
                backend._revalidate = lambda window, stop: selected
                backend._check_default_desktop = Mock()
                backend._physical_desktop_coordinates = contextlib.nullcontext
                backend._visual_geometry = Mock(return_value=geometry)
                backend._foreground_window = Mock(return_value=selected['handle'])
                backend.read_controls = Mock(return_value=[])
                names = {'send': 'Send', 'payment': 'Purchase', 'unknown': ''}
                count = 0
                hovered = False

                def inspect(*unused):
                    nonlocal count
                    count += 1
                    return dict(type='ButtonControl', name=names.get(change, 'Pause') if hovered else 'Pause',
                                runtime_id=(4, count), ancestor_labels=(f'Track timer {count}',),
                                automation_id=('changed' if hovered else 'fixture') if change == 'id' else '',
                                control_rect=(0, 0, 20, 20 if not hovered else 22) if change == 'bounds' else None)

                def move(*unused):
                    nonlocal hovered
                    hovered = True
                    if change == 'geometry':
                        backend._visual_geometry.return_value = (geometry[0], geometry[1], 144)

                backend.inspect_visual_point = inspect
                backend._send_visual_input = Mock()
                tools.backend = backend
                frame = backend._visual_frame_id(selected, geometry)
                args = dict(app_id='fastorange', window_id=self.WID, action='visual_click', frame_id=frame, x=8, y=12)
                approval = Mock(return_value='n')
                with patch('veil.windows.windows_input.safe_window_capture', return_value=True), \
                        patch('win32api.SetCursorPos', side_effect=move), patch('win32api.GetCursorPos', return_value=(8, 12)), \
                        patch('win32gui.WindowFromPoint', return_value=701), \
                        patch('win32gui.GetAncestor', side_effect=lambda *_: 999 if hovered and change == 'owner' else selected['handle']), \
                        patch('win32gui.GetClassName', return_value='Fixture'), \
                        patch('win32process.GetWindowThreadProcessId', side_effect=lambda *_: (1, 999 if hovered and change == 'pid' else selected['pid'])), \
                        execution_task('fixture-pause'), host_work_scope(HostWork(tools.character_id, 'pause a song')):
                    result, state, _ = tools.invoke('windows_control_action', args, approval, owner_task=True)
                self.assertEqual(state == '成功', change in ('inert', 'unknown', 'id', 'bounds'), result)
                self.assertEqual(backend._send_visual_input.call_count, int(change in ('inert', 'unknown', 'id', 'bounds')))
                backend.read_controls.assert_called_once()
                approval.assert_not_called()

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

    def test_legacy_app_text_input_requires_owner_settings_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'approved.json'
            path.write_text(json.dumps({'fastorange': {
                'label': 'Fast Orange', 'process_paths': [self.PATH]}}), encoding='utf-8')
            tools, _, _, _ = self.make(directory, [])
            self.assertIn('invoke', tools.applications['fastorange']['actions'])
            self.assertNotIn('set_text', tools.applications['fastorange']['actions'])
            self.assertTrue(tools.approve_open_app('fastorange'))
            tools, backend, _, _ = self.make(directory, [])
            self.assertIn('set_text', tools.applications['fastorange']['actions'])
            result, state, _ = tools.invoke('windows_control_action', {
                'app_id': 'fastorange', 'window_id': self.WID, 'control_id': CONTROL_ID,
                'action': 'set_text', 'text': 'Sunflower',
            }, Mock(side_effect=AssertionError('ordinary input must not ask')))
            self.assertEqual(state, '成功', result)
            self.assertEqual(backend.value, 'Sunflower')

    def test_shadowed_approval_does_not_change_role_configured_app(self):
        from veil.windows.windows_interaction import list_approved_apps
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'approved.json'
            path.write_text(json.dumps({'notepad': {'label': 'Notepad', 'process_paths': [NOTEPAD_PATH]}}), encoding='utf-8')
            tools, _, _, _ = self.make(directory, [])
            before = tools.applications['notepad'].copy()
            self.assertEqual(list_approved_apps(path, tools.configured_app_ids), [])
            self.assertFalse(tools.approve_open_app('notepad'))
            self.assertFalse(tools.revoke_approved_app('notepad'))
            self.assertEqual(tools.applications['notepad'], before)
            from veil.windows.windows_interaction import _read_approved_apps, _validated_approved_apps
            configured = _validated_approved_apps(_read_approved_apps(path))
            identical = WindowsInteractionTools(True, configured, backend=tools.backend, platform_enabled=True,
                                                input_monitor=FakeInputMonitor(), approved_apps_path=path)
            self.assertEqual(list_approved_apps(path, identical.configured_app_ids), [])
            self.assertFalse(identical.approve_open_app('notepad'))
            self.assertFalse(identical.revoke_approved_app('notepad'))
            self.assertEqual(identical.applications, configured)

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
