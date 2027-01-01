"""Windows actions and one-time approvals."""
import contextlib
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.windows_interaction_fixture import (
    CONTROL_ID,
    WINDOW_ID,
    FakeInputMonitor,
    FakeInteractionBackend,
)
from veil.windows.windows_input import InteractionUncertain, WindowsInteractionBackend
from veil.windows.windows_interaction import (
    WindowsInteractionTools,
)


class WindowsActionTests(unittest.TestCase):
    PATH = 'c:\\profiles\\appdata\\local\\apps\\2.0\\ab\\cd\\ef\\fast..tion_1\\fastorange.exe'
    WID = 'w-' + '4' * 24

    def make(self, directory, answers):
        backend = FakeInteractionBackend(FakeInputMonitor())
        backend.windows.append({'id': self.WID, 'handle': 101, 'pid': 201, 'created': 301,
                                'process_path': self.PATH, 'process': 'fastorange.exe', 'app': 'FastOrange',
                                'title': '', 'state': 'visible', 'foreground': False})
        tools = WindowsInteractionTools(True, backend=backend, platform_enabled=True, input_monitor=FakeInputMonitor())
        asked = []
        def approval(prompt):
            asked.append(prompt)
            return answers.pop(0)
        return tools, backend, approval, asked

    def test_owner_can_use_an_ordinary_unlisted_music_window_without_saving_an_app_grant(self):
        from veil.tools.host_turn import (
            HostWork,
            execution_task,
            host_work_scope,
            subagent_scope,
        )
        with tempfile.TemporaryDirectory() as directory:
            tools, backend, _, _ = self.make(directory, [])
            tools.cfg = SimpleNamespace(tools={'host_execution': False})
            app_args = {'app_id': 'fastorange', 'window_id': self.WID}
            approval = Mock(side_effect=AssertionError('ordinary playback should not ask'))
            tools.observer = Mock()
            tools.observer.append_action_state.return_value = None
            with execution_task('fixture-play'), host_work_scope(None):
                for name, rest in [('herd_window', {'action': 'restore'}),
                                   ('poke_control', {'control_id': CONTROL_ID, 'action': 'set_text', 'text': 'sample'}),
                                   ('poke_control', {'control_id': CONTROL_ID, 'action': 'invoke'})]:
                    if rest['action'] == 'invoke':
                        backend.control.update(type='ButtonControl', name='Play', patterns=['invoke'])
                    result, state, _ = tools.invoke(name, dict(app_args, observe='force') | rest, approval)
                    self.assertEqual(state, '成功', result)
                    tools.observer.append_action_state.assert_called_once()
                    self.assertEqual(tools.observer.append_action_state.call_args.args[2], 'force')
                    tools.observer.reset_mock()
            self.assertFalse((Path(directory) / 'approved.json').exists())
            self.assertEqual(backend.actions, [('restore', None), ('set_text', 'sample'), ('invoke', None)])
            invoke_args = app_args | {'control_id': CONTROL_ID, 'action': 'invoke'}
            deny = Mock(return_value='n')
            with execution_task('fixture-deny'):
                self.assertEqual(tools.invoke('poke_control', invoke_args, deny)[1], '成功')
                deny.assert_not_called()
                work = HostWork(tools.character_id, 'revoked task')
                work.cancelled.set()
                with host_work_scope(work):
                    tools.invoke('poke_control', invoke_args, deny)
                with subagent_scope('fixture-child'):
                    tools.invoke('poke_control', invoke_args, deny)
            self.assertEqual(len(backend.actions), 4)
            self.assertEqual(tools.invoke('poke_control', invoke_args, approval)[1], '成功')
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
                    return tools.invoke('poke_control', args | overrides, denied)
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
                self.assertEqual(call(app_id='notepad', window_id=WINDOW_ID)[1], '被拒绝')
                meta['ancestor_labels'] = ()
                for label in ('Purchase', 'Place order', 'Confirm order', '确认订单'):
                    meta['name'] = label
                    self.assertEqual(call()[1], '被拒绝')
                self.assertEqual(call(effect='ordinary')[1], '被拒绝')
                self.assertEqual(backend.apply_visual_input.call_count, 8)
                self.assertEqual(denied.call_count, 11)
                self.assertEqual(tools.invoke('poke_control', args, denied)[1], '被拒绝')
            tools.cfg = SimpleNamespace(tools={'host_execution': True})
            meta.update(type='ButtonControl', name='Play', automation_id='', ancestor_labels=())
            self.assertEqual(tools.invoke('poke_control', args)[1], '成功')
            meta['name'] = 'Send'
            self.assertEqual(tools.invoke('poke_control', args)[1], '被拒绝')
            self.assertEqual(backend.apply_visual_input.call_count, 9)
            self.assertFalse((Path(directory) / 'approved.json').exists())

    @unittest.skipUnless(os.name == 'nt', 'Uses Win32 SendInput')
    def test_visual_confirmation_shows_consequence_and_cancel_does_not_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            tools, backend, _, _ = self.make(directory, [])
            args = dict(app_id='fastorange', window_id=self.WID, action='visual_click', frame_id='0'*24, x=8, y=12)
            meta = {'type': 'ButtonControl', 'name': '确认', 'automation_id': 'confirm'}
            backend.visual_click_target = lambda *a: ((), (8, 12), dict(meta))
            backend.apply_visual_input = Mock()
            deny = Mock(return_value='n')
            for title in ('删除文件', '订单明细' * 200 + '支付订单 ¥12,345.67，付款后不可撤销'):
                backend.windows[1]['title'] = title
                self.assertEqual(tools.invoke('poke_control', args, deny)[1], '被拒绝')
                self.assertIn(title, deny.call_args.args[0])
            backend.windows[1]['title'] = '另存为'
            meta.update(name='取消', help_text='取消保存', automation_id='cancel')
            self.assertEqual(tools.invoke('poke_control', args, deny)[1], '成功')
            backend.apply_visual_input.assert_called_once()
            self.assertEqual(deny.call_count, 2)

    @unittest.skipUnless(os.name == 'nt', 'Uses Win32 SendInput')
    def test_visual_double_click_dispatches_one_native_sequence(self):
        import ctypes
        events = []
        def send(count, inputs, size):
            if count == 4:
                events.append([item.mouse.flags for item in inputs])
            return count
        with patch.object(ctypes, 'WinDLL', return_value=SimpleNamespace(SendInput=Mock(side_effect=send))):
            WindowsInteractionBackend._send_visual_input(0, 2)
        self.assertEqual(events, [[2, 4, 2, 4]])
        for accepted in (1, 2, 3):
            with patch.object(ctypes, 'WinDLL', return_value=SimpleNamespace(SendInput=Mock(side_effect=[accepted, 1]))) as loader:
                with self.assertRaises(InteractionUncertain):
                    WindowsInteractionBackend._send_visual_input(0, 2)
                self.assertEqual(loader.return_value.SendInput.call_count, 1 + accepted % 2)

    @unittest.skipUnless(os.name == 'nt', 'Uses Win32 input state')
    def test_failed_mouse_release_is_reported_and_held_button_is_not_idle(self):
        import ctypes

        from veil.windows.windows_interaction import DesktopInputMonitor
        with patch.object(ctypes, 'WinDLL', return_value=SimpleNamespace(SendInput=Mock(side_effect=[3, 0]))):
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
                self.assertEqual(tools.invoke('poke_control', args, denied)[1], '成功')
                self.assertEqual(backend.apply_visual_input.call_args.kwargs['clicks'], 2)
                denied.assert_not_called()
                meta['name'] = 'Send'
                self.assertEqual(tools.invoke('poke_control', args, denied)[1], '被拒绝')
                denied.assert_called_once()
                backend.apply_visual_input.assert_called_once()

    def test_visual_approval_cannot_move_to_another_risky_control(self):
        from veil.tools import approvals
        from veil.tools.host_turn import HostWork, execution_task, host_work_scope
        for change in ('none', 'before_dispatch', 'after_hover', 'amount_after_hover'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                tools, backend, _, _ = self.make(directory, [])
                selected = dict(backend.windows[1], foreground=True)
                args = dict(app_id='fastorange', window_id=self.WID, action='visual_click', frame_id='0'*24, x=8, y=12)
                original = dict(type='ButtonControl', name='Pay', automation_id='pay', ancestor_labels=(), details=('Total $88',))
                other = dict(original, name='Share', automation_id='share')
                updated_amount = dict(original, details=('Total $888',))
                backend.visual_click_target = Mock(side_effect=[((), (8, 12), original),
                    ((), (8, 12), other if change == 'before_dispatch' else original)])
                sent = Mock()
                def apply(*a, validate_control, **kw):
                    fresh = {'after_hover': other, 'amount_after_hover': updated_amount}.get(change, original)
                    validate_control(selected, fresh)
                    sent()
                backend.apply_visual_input = apply
                approval = Mock(return_value='y')
                with execution_task('fixture-send'), host_work_scope(HostWork(tools.character_id, 'fixture owner')), \
                     patch('veil.windows.windows_interaction.approvals.consume', wraps=approvals.consume) as consume:
                    result, state, _ = tools.invoke('poke_control', args, approval)
                self.assertEqual(state == '成功', change == 'none', result)
                self.assertEqual(sent.call_count, int(change == 'none'))
                approval.assert_called_once()
                self.assertEqual(consume.call_count, int(change == 'none'))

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
                    result, state, _ = tools.invoke('poke_control', args, approval)
                self.assertEqual(state == '成功', change in ('inert', 'unknown', 'id', 'bounds'), result)
                self.assertEqual(backend._send_visual_input.call_count, int(change in ('inert', 'unknown', 'id', 'bounds')))
                backend.read_controls.assert_called_once()
                approval.assert_not_called()

    def test_sensitive_action_on_open_window_requires_a_fresh_decision(self):
        with tempfile.TemporaryDirectory() as directory:
            tools, backend, approve, asked = self.make(directory, ['n', 'y', 'n'])
            backend.control.update(type='ButtonControl', name='Send', patterns=['invoke'])
            app_id = tools.candidate_for_window(backend.windows[1])['app_id']
            args = dict(app_id=app_id, window_id=self.WID, control_id=CONTROL_ID, action='invoke')
            for expected in ('被拒绝', '成功', '被拒绝'):
                result, state, _ = tools.invoke('poke_control', args, approve)
                self.assertEqual(state, expected, result)
            self.assertEqual(backend.actions, [('invoke', None)])
            self.assertEqual(len(asked), 3)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_stop_while_permission_card_is_open_prevents_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            tools, backend, _, _ = self.make(directory, [])
            backend.control.update(type='ButtonControl', name='Send', patterns=['invoke'])
            stopped = False

            def approve(prompt):
                nonlocal stopped
                stopped = True
                return 'y'

            args = dict(app_id='fastorange', window_id=self.WID, control_id=CONTROL_ID, action='invoke')
            _, state, _ = tools.invoke('poke_control', args, approve, should_stop=lambda: stopped)
            self.assertEqual(state, '已停止')
            self.assertEqual(backend.actions, [])

    def test_autonomous_sensitive_action_uses_live_card_and_stops_on_user_input(self):
        from threading import Event

        from veil.chat.tool_dispatch import _tool_approval

        hub = Mock()
        hub.is_user_composing.return_value = False
        hub.approval.side_effect = lambda prompt, should_stop: 'cancel' if should_stop() else 'y'
        bg = SimpleNamespace(is_glance=False, should_yield=None, approval=Mock())
        chat = SimpleNamespace(bg=bg, turn=SimpleNamespace(dream=False), user_stop=Event(),
                               autonomy_controller=SimpleNamespace(hub=hub))
        approve, stop = _tool_approval(chat, 'poke_control', True)
        self.assertEqual(approve('Send?'), 'y')
        hub.is_user_composing.return_value = True
        self.assertEqual(approve('Send again?'), 'cancel')
        hub.background_state.request_interrupt.assert_called_once()
        bg.approval.assert_not_called()
        chat.bg = None
        self.assertTrue(stop())

    def test_window_without_ascii_executable_name_uses_its_observed_id(self):
        with tempfile.TemporaryDirectory() as directory:
            tools, backend, _, _ = self.make(directory, [])
            window = backend.windows[1]
            window['process_path'] = r'C:\Program Files\绘图\绘图.exe'
            observed = tools.candidate_for_window(window)
            args = dict(app_id=observed['app_id'], window_id=window['id'], action='restore')
            result, state, _ = tools.invoke('herd_window', args)
            self.assertEqual(state, '成功', result)
            self.assertEqual(backend.actions, [('restore', None)])

    def test_open_portable_windows_use_the_same_actions_without_app_registration(self):
        for folder in ('Desktop', 'Downloads'):
            with self.subTest(folder=folder), tempfile.TemporaryDirectory() as directory:
                tools, backend, _, _ = self.make(directory, [])
                window = backend.windows[1]
                window['process_path'] = rf'C:\FixtureHome\{folder}\PortablePlayer\player.exe'
                observed = tools.candidate_for_window(window)
                result, state, _ = tools.invoke('herd_window', {
                    'app_id': observed['app_id'], 'window_id': window['id'], 'action': 'restore'})
                self.assertEqual(state, '成功', result)
                self.assertEqual(backend.actions, [('restore', None)])
