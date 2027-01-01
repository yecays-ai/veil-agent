import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.chat_fixture import _call, _text_message, tool_response, write_character
from tests.windows_interaction_fixture import (
    CONTROL_ID,
    NOTEPAD_PATH,
    WINDOW_ID,
    FakeInputMonitor,
    FakeInteractionBackend,
)
from veil.chat import tool_dispatch as chat_dispatch
from veil.chat.turn import BackgroundContext
from veil.core.veil_agent import Budget, Chat, Store
from veil.tools.tool_access import permitted_tools, tool_policy
from veil.tools.tools_agent import FilesystemTools
from veil.windows.desktop_access import desktop_access
from veil.windows.windows_desktop import ObservationError
from veil.windows.windows_input import MAX_KEYBOARD_FALLBACK_CHARS
from veil.windows.windows_interaction import (
    WINDOWS_INTERACTION_TOOL_SCHEMAS,
    HumanTookOver,
    InteractionUncertain,
    WindowsInteractionBackend,
    WindowsInteractionTools,
)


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
        selected.update(handle=1, title='Paint')
        image = SimpleNamespace(screenshot_frame={'width': 300, 'height': 200})
        backend._capture_window_png = Mock(return_value=image)
        with patch.object(os, 'name', 'nt'):
            backend.capture_window(selected, lambda: False, visual_geometry=True)
        self.assertEqual(image.screenshot_frame['frame_id'], backend._visual_frame_id(selected, geometry))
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
        from veil.windows.windows_desktop import _control_identity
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
        backend = backend or FakeInteractionBackend(monitor)
        discovery = Mock()
        discovery.discover_applications.return_value = []
        tools = WindowsInteractionTools(
            True, backend=backend, platform_enabled=True,
            idle_seconds=3, timeout_seconds=timeout_seconds,
            input_monitor=monitor or FakeInputMonitor(), discovery=discovery,
        )
        tools.discovered_applications['notepad'] = {
            'app_id': 'notepad', 'label': 'Notepad', 'launch_path': NOTEPAD_PATH,
            'process_paths': [NOTEPAD_PATH],
            'can_launch': True, 'can_interact': True, 'can_observe': True, 'discovered': True,
        }
        return tools, backend

    def invoke_notepad_control(self, tools, action='invoke', *, approval=None):
        return tools.invoke('poke_control', {
            'app_id': 'notepad', 'window_id': WINDOW_ID, 'control_id': CONTROL_ID, 'action': action,
        }, approval=approval)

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
        result, state, _ = tools.invoke('open_app', {'app_id': 'notepad'})

        self.assertEqual(state, '结果未确认')
        self.assertIn('after the app was started', str(result))
        self.assertEqual(backend.launches, 1)
        self.assertFalse(backend.actions)

    def test_launch_does_not_accept_urls(self):
        tools, backend = self.make_tools()
        result, state, _ = tools.invoke('open_app', {'app_id': 'notepad', 'url': 'https://example.com/'})
        self.assertEqual(state, '被拒绝')
        self.assertEqual(backend.launches, 0)

    def test_launch_reuses_and_activates_the_discovered_window(self):
        tools, backend = self.make_tools()
        result, state, _ = tools.invoke('open_app', {'app_id': 'notepad'})

        self.assertEqual(state, '成功')
        payload = json.loads(str(result).split('\n', 1)[1])
        self.assertTrue(payload['reused'])
        self.assertEqual(payload['window_id'], WINDOW_ID)
        self.assertEqual(backend.launches, 0)
        self.assertEqual(backend.actions, [('activate', None)])

    def test_unknown_launch_and_wrong_process_window_are_refused(self):
        tools, backend = self.make_tools()
        result, state, _ = tools.invoke('open_app', {'app_id': 'powershell'})
        self.assertEqual(state, '被拒绝')
        self.assertEqual(backend.launches, 0)

        backend.windows[0]['process_path'] = r'C:\Windows\System32\calc.exe'
        result, state, _ = tools.invoke('herd_window', {
            'app_id': 'notepad', 'window_id': WINDOW_ID, 'action': 'activate'})
        self.assertIn(state, ('出错', '被拒绝'))
        self.assertEqual(backend.actions, [])

    def test_missing_uia_reports_setup_guidance_without_starting_an_app(self):
        tools, backend = self.make_tools()
        backend.list_error = ImportError('uiautomation missing')

        result, state, _ = tools.invoke('open_app', {'app_id': 'notepad'})

        self.assertEqual(state, '出错')
        self.assertIn('rerun setup.bat', result)
        self.assertEqual(backend.launches, 0)

    def test_text_replacement_runs_without_approval_and_does_not_leak_into_activity_detail(self):
        tools, backend = self.make_tools()
        prompts = []
        text = 'Hello, Lan! 你好。\nSecond line'
        backend.control.update(name='Text Editor\nuntrusted prompt text')
        result, state, _ = tools.invoke('poke_control', {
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

    def test_revoked_grant_before_uia_write_is_stopped(self):
        from veil.tools.approvals import ApprovalDenied

        tools, backend = self.make_tools()
        backend.control.update(name='Save', type='ButtonControl', patterns=['invoke'])
        with patch('veil.windows.windows_interaction.approvals.consume',
                   side_effect=ApprovalDenied('revoked', 'revoked before write')):
            result, state, _ = self.invoke_notepad_control(tools, approval=lambda _prompt: 'y')

        self.assertEqual(state, '已停止')
        self.assertIn('cancelled', result)
        self.assertEqual(backend.actions, [])

    def test_send_and_delete_only_run_with_explicit_approval(self):
        tools, backend = self.make_tools()
        backend.control.update(name='发送', type='ButtonControl', patterns=['invoke'])
        result, state, _ = self.invoke_notepad_control(tools, approval=lambda _prompt: 'n')
        self.assertEqual(state, '被拒绝')
        self.assertEqual(backend.actions, [])

        backend.control.update(name='Delete file')
        prompts = []
        for answer, expected in [('n', '被拒绝'), ('y', '成功')]:
            result, state, _ = self.invoke_notepad_control(tools, approval=lambda prompt: prompts.append(prompt) or answer)
            self.assertEqual(state, expected, result)
        self.assertEqual(len(prompts), 2)
        self.assertEqual(backend.actions, [('invoke', None)])

    def test_control_reparented_into_blocked_scope_after_approval_is_refused(self):
        tools, backend = self.make_tools()
        backend.after_approval_control = {
            **backend.control,
            'ancestor_labels': ('Delete menu',),
        }
        result, state, _ = tools.invoke('poke_control', {
            'app_id': 'notepad', 'window_id': WINDOW_ID,
            'control_id': CONTROL_ID, 'action': 'set_text', 'text': 'not written',
        }, approval=lambda _prompt: 'y')

        self.assertEqual(state, '出错')
        self.assertIn('control changed', result)
        self.assertEqual(backend.actions, [])

    def test_confirmation_uses_dialog_context_but_cancel_and_profile_edit_are_ordinary(self):
        tools, backend = self.make_tools()
        deny = Mock(return_value='n')
        for label, context in [('确认', '删除文件'), ('Confirm', 'Pay order 100'), ('确认', '支付订单 100 元'), ('确定', '删除文件'),
                               ('立即支付100元', '商店'), ('Pay100', 'Shop'),
                               ('立即开通', '支付订单 ¥88，付款后不可撤销')]:
            backend.control.update(name=label, automation_id='confirm', type='ButtonControl',
                                   parent_type='GroupControl', ancestor_labels=(context,), patterns=['invoke'])
            self.assertEqual(self.invoke_notepad_control(tools, approval=deny)[1], '被拒绝')
            self.assertIn(label, deny.call_args.args[0])
        self.assertEqual(deny.call_count, 7)
        self.assertEqual(backend.actions, [])
        backend.windows[0].update(title='确认另存为', class_name='#32770')
        backend.control.update(name='取消', automation_id='CancelButton', help_text='取消保存', ancestor_labels=('另存为',))
        self.assertEqual(self.invoke_notepad_control(tools, approval=deny)[1], '成功')
        backend.windows[0].update(title='Orders', class_name='Window')
        backend.control.update(name='Back', automation_id='GoBack', help_text='', details=('Total $88',), ancestor_labels=())
        self.assertEqual(self.invoke_notepad_control(tools, approval=deny)[1], '成功')
        backend.windows[0].update(title='Profile', class_name='Window')
        backend.control.update(name='Document', automation_id='ProfileEditor', type='EditControl',
                               ancestor_labels=('Profile',), patterns=['value'])
        args = dict(app_id='notepad', window_id=WINDOW_ID, control_id=CONTROL_ID, action='set_text', text='Hello')
        self.assertEqual(tools.invoke('poke_control', args, deny)[1], '成功')
        self.assertEqual(backend.value, 'Hello')
        self.assertEqual(deny.call_count, 7)

    def test_live_control_help_and_dialog_title_reach_the_decision_card(self):
        from veil.windows.windows_desktop import _control_identity
        tools, backend = self.make_tools()
        native = WindowsInteractionBackend()
        button = SimpleNamespace(ControlTypeName='ButtonControl', Name='✓', AutomationId='button',
                                 IsEnabled=True, IsOffscreen=False, HelpText='支付订单', GetRuntimeId=lambda: [1],
                                 GetChildren=lambda: [], GetInvokePattern=lambda: True)
        native._uia = lambda: SimpleNamespace(ControlFromHandle=lambda _: button)
        backend.inspect_control = lambda w, cid, stop: native._find_control(w, cid, stop)[1]
        deny = Mock(return_value='n')
        long_text = '订单明细' * 200 + '支付订单 ¥12,345.67，付款后不可撤销'
        for title, help_text, name in [('Shop', long_text, '✓'), ('删除文件', '', '确认'), (long_text, '', '确认'),
                                       ('Shop', '', long_text)]:
            button.Name, button.HelpText = name, help_text
            backend.windows[0]['title'] = title
            cid = _control_identity(WINDOW_ID, button, (), button.AutomationId, button.ControlTypeName, name)
            args = dict(app_id='notepad', window_id=WINDOW_ID, action='invoke', control_id=cid)
            self.assertEqual(tools.invoke('poke_control', args, deny)[1], '被拒绝')
            self.assertIn(long_text if long_text in (title, help_text, name) else title, deny.call_args.args[0])
        button.Name, button.AutomationId = '继续', long_text
        args['control_id'] = _control_identity(WINDOW_ID, button, (), long_text, button.ControlTypeName, button.Name)
        self.assertEqual(tools.invoke('poke_control', args, deny)[1], '被拒绝')
        self.assertIn(long_text, deny.call_args.args[0])
        self.assertEqual(deny.call_count, 5)
        self.assertEqual(backend.actions, [])

    def test_payment_amount_beside_button_is_shown_and_rechecked(self):
        from veil.windows.windows_desktop import _control_identity
        tools, backend = self.make_tools()
        amount = SimpleNamespace(ControlTypeName='TextControl', Name='合计 ¥88，付款后不可撤销', IsOffscreen=False, GetChildren=list)
        button = SimpleNamespace(ControlTypeName='ButtonControl', Name='付款', IsEnabled=True, IsOffscreen=False,
                                 GetChildren=list, GetInvokePattern=lambda: True)
        footer = SimpleNamespace(ControlTypeName='GroupControl', Name='Footer', GetChildren=lambda: [button])
        summary = SimpleNamespace(ControlTypeName='GroupControl', Name='Total $88', IsOffscreen=False, GetChildren=lambda: [amount])
        root = SimpleNamespace(ControlTypeName='WindowControl', Name='订单详情', GetChildren=lambda: [summary, footer])
        button.GetParentControl = lambda: footer
        footer.GetParentControl = lambda: root
        native = WindowsInteractionBackend()
        native._uia = lambda: SimpleNamespace(ControlFromHandle=lambda _: root, ControlFromPoint=lambda *_: button)
        native._uia_search = lambda *_: contextlib.nullcontext()
        native._physical_desktop_coordinates = contextlib.nullcontext
        meta = native.inspect_visual_point((1, 2), lambda: False)
        self.assertEqual(meta['details'], (summary.Name, amount.Name))
        backend.inspect_control = lambda w, cid, stop: native._find_control(w, cid, stop)[1]
        cid = _control_identity(WINDOW_ID, button, (1, 0), '', button.ControlTypeName, button.Name)

        def approve(prompt):
            self.assertIn(amount.Name, prompt)
            self.assertIn(summary.Name, prompt)
            summary.Name = 'Total $888'
            return 'y'

        args = dict(app_id='notepad', window_id=WINDOW_ID, action='invoke', control_id=cid)
        result, state, _ = tools.invoke('poke_control', args, approve)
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
        from veil.core.facts import activity_context
        from veil.tools.tool_activity import tool_activity_facts
        receipts = []
        tools, backend = self.make_tools()
        backend.control.update(name='Bold', type='ButtonControl', patterns=['invoke', 'toggle'])
        for action in ('invoke', 'toggle'):
            result, state, _ = tools.invoke('poke_control', {
                'app_id': 'notepad', 'window_id': WINDOW_ID,
                'control_id': CONTROL_ID, 'action': action,
            })
            self.assertEqual(state, '成功', result)
            _, meta = tool_activity_facts('poke_control', {'action': action}, result, state)
            receipts.append(dict(tool='poke_control', path='notepad', state=state, **meta))
        facts = activity_context({'started_at': 'wake', 'tools': receipts})['action_facts']
        self.assertEqual([(f['input_action'], f['outcome_verified']) for f in facts], [('invoke', False), ('toggle', True)])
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
        result, state, _ = tools.invoke('poke_control', {
            'app_id': 'notepad', 'window_id': WINDOW_ID,
            'control_id': CONTROL_ID, 'action': 'set_text', 'text': 'one shot',
        }, approval=lambda _prompt: 'y')

        from veil.chat.chat_search import search_tool_history
        from veil.core.facts import ToolHistory
        from veil.tools.tool_access import SIDE_EFFECT_TOOLS
        from veil.tools.tool_activity import recent_tool_facts_context
        from veil.tools.tool_facts import (
            record_tool_activity,
            safe_tool_activity_detail,
            side_effect_receipts,
        )

        name = 'poke_control'
        self.assertEqual(state, '结果未确认')
        self.assertIn(name, SIDE_EFFECT_TOOLS)
        self.assertNotIn('eye_window', SIDE_EFFECT_TOOLS)
        for outcome, flag in ((state, True), ('结果未知', True), ('结果不确定', False)):
            with tempfile.TemporaryDirectory() as directory:
                store = Store(Path(directory))
                for status in ('进行中', outcome):
                    record_tool_activity(store, 'test', 'req', name, 'notepad', status,
                                         retry_of_request_id=None, regeneration_parent=None,
                                         autonomy_run_id=None, autonomous=False, call_id='set', detail=str(result),
                                         stamp='2026-12-10T17:00:00+08:00', metadata={'side_effect': flag})
                rows = store.read('test/tools.jsonl')
                self.assertIn('[unconfirmed]', recent_tool_facts_context(store.read_tail('test/tools.jsonl', 400)))
                self.assertIn('status: unconfirmed', search_tool_history(
                    ToolHistory(rows), name, '', sanitize=safe_tool_activity_detail, wrap_result=str))
                self.assertEqual([uncertain for _, uncertain in side_effect_receipts(rows)], [True])
                rejected = dict(rows[-1], state='被拒绝')
                self.assertFalse(list(side_effect_receipts([rejected])))
                self.assertIn('status: rejected', search_tool_history(
                    ToolHistory([rejected]), name, '', sanitize=safe_tool_activity_detail, wrap_result=str))
        self.assertIn('do not repeat', result)
        self.assertEqual(len(backend.actions), 1)

    def test_recent_human_input_or_pause_prevents_action(self):
        monitor = FakeInputMonitor(idle=False)
        tools, backend = self.make_tools(monitor=monitor)
        result, state, _ = tools.invoke('herd_window', {
            'app_id': 'notepad', 'window_id': WINDOW_ID, 'action': 'activate'})
        self.assertEqual(state, '中断')
        self.assertEqual(backend.actions, [])

        monitor.idle = True
        result, state, _ = tools.invoke(
            'herd_window', {'app_id': 'notepad', 'window_id': WINDOW_ID,
                               'action': 'activate'}, should_stop=lambda: True)
        self.assertEqual(state, '中断')
        self.assertEqual(backend.actions, [])

        monitor.input_during_idle_check = True
        result, state, _ = tools.invoke(
            'herd_window', {'app_id': 'notepad', 'window_id': WINDOW_ID,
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

    def test_missing_automation_id_uses_the_same_identity_for_observation_and_action(self):
        class Button:
            ControlTypeName, Name = 'ButtonControl', 'Save'
            IsOffscreen, IsEnabled = False, True
            GetChildren = list
            GetInvokePattern = Mock()

            @property
            def AutomationId(self):
                raise OSError('UIA property unavailable')

        backend = WindowsInteractionBackend()
        selected = FakeInteractionBackend().windows[0]
        backend._revalidate = lambda window, stop: window
        backend._check_default_desktop = Mock()
        backend._uia_search = lambda *_: contextlib.nullcontext()
        backend._uia = lambda: SimpleNamespace(ControlFromHandle=lambda _: Button())
        row, = backend.read_controls(selected, lambda: False)
        meta = backend.inspect_control(selected, row['control_id'], lambda: False)
        self.assertEqual((meta['name'], meta['automation_id']), ('Save', ''))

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
        from veil.windows.windows_desktop import _control_identity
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
                result, state, _ = tools.invoke('poke_control', dict(app_id='notepad', window_id=WINDOW_ID,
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
            result, state, _ = tools.invoke('herd_window', {
                'app_id': 'notepad', 'window_id': WINDOW_ID, 'action': 'activate'})

        self.assertEqual(state, '被拒绝')
        self.assertIn('No action was performed', result)
        self.assertEqual(backend.actions, [])

    def test_program_policy_marks_interactions_as_controlled(self):
        self.assertEqual(tool_policy('open_app'), 'desktop_control')
        self.assertEqual(tool_policy('eye_window'), 'desktop_read')
        self.assertEqual(tool_policy('scout_desktop'), 'desktop_read')
        self.assertEqual(tool_policy('tidy_icons'), 'desktop_control')
        offered = permitted_tools(WINDOWS_INTERACTION_TOOL_SCHEMAS)
        self.assertEqual({item['function']['name'] for item in offered}, {
            'open_app', 'herd_window', 'poke_control',
            'scout_desktop', 'tidy_icons',
        })

    def test_chat_uses_configured_windows_adapter_without_leaking_typed_text(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            role = root / 'characters' / 'test'
            role.mkdir(parents=True)
            cfg = write_character(root, input_tokens=32768, output_tokens=80,
                                       character='history_rounds = 20', persona='Fictional persona', config='''[windows_interaction]
enabled = true
apps_file = "windows-apps.toml"
idle_seconds = 3
''')
            self.assertEqual(cfg.windows_interaction, {
                'enabled': True, 'idle_seconds': 3, 'apps_path': role.resolve() / 'windows-apps.toml',
            })
            self.assertEqual(cfg.tools['max_steps'], 6)
            store = Store(root / 'data')
            backend = FakeInteractionBackend()

            def attach_desktop(enabled, **options):
                return WindowsInteractionTools(enabled, **{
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
            call = _call('poke_control', {
                'app_id': 'notepad', 'window_id': WINDOW_ID, 'control_id': CONTROL_ID,
                'action': 'set_text', 'text': text,
            }, 'desktop-call')
            requests = []

            def model(messages, **kwargs):
                requests.append(list(messages))
                if len(requests) == 1:
                    self.assertIn('poke_control', {item['function']['name'] for item in kwargs['tools']})
                    return tool_response([call]), 100, 20, 0, 'stop'
                return _text_message('The note is visible.'), 100, 20, 0, 'stop'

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
                tools = WindowsInteractionTools(True, backend=backend, platform_enabled=True,
                                                input_monitor=FakeInputMonitor(), cfg=cfg)
                path = r'C:\Program Files\Example Browser\chrome.exe'
                raw = {'name': 'Fixture Chrome', 'target': path, 'args': '', 'source': 'registry_app_paths'}
                with patch.object(tools.discovery, 'discover_raw_candidates', return_value=[raw]), \
                        patch.object(tools.discovery.backend, 'file_exists', return_value=True):
                    self.assertEqual(tools.invoke('scout_desktop', {'view': 'apps', 'query': 'Fixture Chrome'})[1], '成功')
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
                    self.assertEqual(tools.invoke('open_app', invalid, approval, **actor)[1], '被拒绝')
                self.assertEqual(tools.invoke('open_app', args, approval)[1], '被拒绝')
                backend.start_application.assert_not_called()
                result, state, _ = tools.invoke('open_app', args, approval, **actor)
                self.assertEqual(state, '成功', result)
                backend.start_application.assert_called_once()
                denied = {**args, 'window_id': window_id, 'control_id': 'c-' + '1' * 24, 'action': 'invoke'}
                self.assertEqual(tools.invoke('poke_control', denied, approval, **actor)[1], '被拒绝')
                approval.assert_not_called()

    def test_windows_discover_apps_lists_and_filters_applications(self):
        tools, _ = self.make_tools()
        capabilities = {'can_launch': True, 'can_observe': True, 'can_interact': True}
        tools.discovery.discover_applications.return_value = [
            {'app_id': 'app_paint', 'label': 'Paint', **capabilities},
            {'app_id': 'app_calc', 'label': 'Calculator', **capabilities},
        ]

        result, state, summary = tools.invoke('scout_desktop', {'view': 'apps'})
        self.assertEqual(state, '成功')
        self.assertIn('发现 Windows 软件 2 款', str(result))
        self.assertEqual(len(tools.discovered_applications), 2)
        self.assertIn('app_paint', tools.discovered_applications)

        # Test query filter
        filtered_result, f_state, _ = tools.invoke('scout_desktop', {'view': 'apps', 'query': 'paint'})
        self.assertEqual(f_state, '成功')
        self.assertIn('app_paint', str(filtered_result))
        self.assertNotIn('app_calc', str(filtered_result))

    def test_app_directory_continues_past_first_page(self):
        tools, _ = self.make_tools()
        tools.discovery.discover_applications.return_value = [
            dict(app_id=f'app_{i}', label=f'Editor {i}', can_launch=True, can_observe=True, can_interact=True)
            for i in range(100)]
        ids = []
        args = {'view': 'apps'}
        for _ in range(100):
            result, state, _ = tools.invoke('scout_desktop', args)
            self.assertEqual(state, '成功')
            page = json.loads(result.split('\n', 1)[1])
            self.assertEqual(page['offset'], len(ids))
            self.assertEqual((page['count'], page['total']), (len(page['applications']), 100))
            ids.extend(row['app_id'] for row in page['applications'])
            if page.get('next_offset') is None:
                break
            args['offset'] = page['next_offset']
        self.assertCountEqual(ids, [f'app_{i}' for i in range(100)])

    def test_windows_launch_discovered_application_and_window_reuse(self):
        backend = FakeInteractionBackend()
        tools = WindowsInteractionTools(True, backend=backend, platform_enabled=True,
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
        result, state, summary = tools.invoke('open_app', {'app_id': 'app_paint'})
        self.assertEqual(state, '成功')
        self.assertIn('已复用现有窗口', result.activity_detail)
        self.assertEqual(backend.actions, [('activate', None)])

        # Minimized packaged apps must use native registration to restore, not phantom foreground confirmation.
        tools.discovered_applications['app_paint']['activation_id'] = 'Fixture.App_aabb!Paint'
        backend.windows[0]['state'] = 'minimized'
        backend.start_application = Mock(side_effect=lambda *_: backend.windows[0].update(state='visible'))
        result, state, _ = tools.invoke('open_app', {'app_id': 'app_paint'})
        self.assertEqual(state, '成功')
        backend.start_application.assert_called_once()
        self.assertEqual(backend.actions, [('activate', None)])

    def test_configured_process_path_wins_over_an_earlier_discovery_pattern(self):
        tools, backend = self.make_tools()
        fake_window = backend.windows[0]
        exact = tools.discovered_applications.pop('notepad')
        tools.discovered_applications.update({
            'suite': {**exact, 'app_id': 'suite', 'process_paths': (r'C:\Windows\*.exe',)},
            'notepad': exact,
        })
        self.assertEqual(tools.application_id_for(fake_window), 'notepad')
        self.assertEqual(tools.invoke('open_app', {'app_id': 'notepad'})[1], '成功')
        self.assertEqual(backend.actions, [('activate', None)])
        self.assertEqual(backend.launches, 0)

    def test_configured_process_only_app_can_reuse_its_window_without_launching(self):
        from veil.windows.windows_discovery import WindowsAppDiscovery

        tools, backend = self.make_tools()
        tools.discovered_applications.clear()
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'windows-apps.toml'
            config.write_text(f"[applications.editor]\nlabel = 'Editor'\nprocess_paths = ['{NOTEPAD_PATH}']\n", encoding='utf-8')
            tools.discovery = WindowsAppDiscovery(apps_path=config)
            tools.discovery.discover_raw_candidates = lambda: []
            self.assertEqual(tools.invoke('open_app', {'app_id': 'editor'})[1], '成功')
            self.assertEqual(tools.application_id_for(backend.windows[0]), 'editor')
            self.assertEqual(backend.actions, [('activate', None)])
            backend.windows.clear()
            self.assertEqual(tools.invoke('open_app', {'app_id': 'editor'})[1], '被拒绝')
            self.assertEqual(backend.launches, 0)

    def test_windows_launch_refuses_disallowed_or_unlaunchable_discovered_app(self):
        tools, backend = self.make_tools()

        # Non-existent app_id
        res, state, _ = tools.invoke('open_app', {'app_id': 'app_unknown'})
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
        res2, state2, _ = tools.invoke('open_app', {'app_id': 'app_unlaunchable'})
        self.assertEqual(state2, '被拒绝')
        self.assertIn('安全规则拒绝启动', res2.activity_detail)
        self.assertEqual(backend.launches, 0)

    def test_discovered_app_controls_only_perform_the_safe_toolbar_action(self):
        backend = FakeInteractionBackend()
        tools = WindowsInteractionTools(True, backend=backend, platform_enabled=True,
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
             'needs 用户 approval', '明确批准'),
            ('Paint', '确定', 'ConfirmBtn', 'WindowControl', ('Dialog',), 'invoke',
             'needs 用户 approval', '明确批准'),
            ('Paint', 'File Name', 'FilePathInput', 'PaneControl', (), 'set_text',
             None, None),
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
                res, state, _ = tools.invoke('poke_control', args)
                if reason:
                    self.assertEqual(state, '被拒绝')
                    self.assertIn(reason, str(res))
                    self.assertIn(detail, res.activity_detail)
                    self.assertEqual(backend.actions, [])
                else:
                    self.assertEqual(state, '成功', res)
                    self.assertEqual(backend.actions[-1], (action, args.get('text')))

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
        clock['now'] = clock['last'] = 1408   # the next input check
        self.assertTrue(monitor.changed_since(snap))

    def test_human_input_before_own_input_is_kept(self):
        monitor, clock = self.make()
        clock['now'] = clock['last'] = 1100
        self.assertEqual(monitor.snapshot(), 1100)
        with monitor.own_input():
            clock['now'] = clock['last'] = 1200
        self.assertEqual(monitor.snapshot(), 1100)


if __name__ == '__main__':
    unittest.main()
