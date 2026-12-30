"""Windows persistent app permissions and approval-bound actions."""
import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.windows_interaction_fixture import (
    CONTROL_ID,
    NOTEPAD_PATH,
    WINDOW_ID,
    FakeInputMonitor,
    FakeInteractionBackend,
)
from veil.windows.windows_desktop import ObservationError
from veil.windows.windows_input import InteractionUncertain, WindowsInteractionBackend
from veil.windows.windows_interaction import (
    WindowsInteractionTools,
    validate_applications,
)


class OptionalLaunchPathTests(unittest.TestCase):
    def test_app_without_launch_path_is_allowed_but_cannot_be_started(self):
        apps = validate_applications({'fastorange': {
            'label': 'FastOrange', 'actions': ['invoke'],
            'process_paths': ['C:\\Profiles\\AppData\\Local\\Apps\\2.0\\*\\*\\fast*\\FastOrange.exe']}})
        self.assertIsNone(apps['fastorange']['launch_path'])
        with self.assertRaises(ObservationError):
            WindowsInteractionBackend().start_application(apps['fastorange'], lambda: False, None, None)


class ApprovedAppCardTests(unittest.TestCase):
    PATH = 'c:\\profiles\\appdata\\local\\apps\\2.0\\ab\\cd\\ef\\fast..tion_1\\fastorange.exe'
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
                    result, state, _ = tools.invoke(name, dict(app_args, observe='force') | rest, approval, owner_task=True)
                    self.assertEqual(state, '成功', result)
                    tools.observer.append_action_state.assert_called_once()
                    self.assertEqual(tools.observer.append_action_state.call_args.args[2], 'force')
                    tools.observer.reset_mock()
            self.assertFalse((Path(directory) / 'approved.json').exists())
            self.assertEqual(backend.actions, [('restore', None), ('set_text', 'sample'), ('invoke', None)])
            invoke_args = app_args | {'control_id': CONTROL_ID, 'action': 'invoke'}
            deny = Mock(return_value='n')
            with execution_task('fixture-deny'):
                tools.invoke('poke_control', invoke_args, deny)
                work = HostWork(tools.character_id, 'revoked task')
                work.cancelled.set()
                with host_work_scope(work):
                    tools.invoke('poke_control', invoke_args, deny, owner_task=True)
                with subagent_scope('fixture-child'):
                    tools.invoke('poke_control', invoke_args, deny, owner_task=True, autonomous=True)
            self.assertEqual(len(backend.actions), 3)
            self.assertEqual(tools.invoke('poke_control', invoke_args, approval, autonomous=True)[1], '成功')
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
                    return tools.invoke('poke_control', args | overrides, denied, owner_task=True)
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
                self.assertEqual(tools.invoke('poke_control', args, denied)[1], '被拒绝')
            tools.cfg = SimpleNamespace(tools={'host_execution': True})
            meta.update(type='ButtonControl', name='Play', automation_id='', ancestor_labels=())
            self.assertEqual(tools.invoke('poke_control', args, autonomous=True)[1], '成功')
            meta['name'] = 'Send'
            self.assertEqual(tools.invoke('poke_control', args, autonomous=True)[1], '被拒绝')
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
                self.assertEqual(tools.invoke('poke_control', args, denied, owner_task=True)[1], '成功')
                self.assertEqual(backend.apply_visual_input.call_args.kwargs['clicks'], 2)
                denied.assert_not_called()
                meta['name'] = 'Send'
                self.assertEqual(tools.invoke('poke_control', args, denied, owner_task=True)[1], '被拒绝')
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
                    result, state, _ = tools.invoke('poke_control', args, approval, owner_task=True)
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
                    result, state, _ = tools.invoke('poke_control', args, approval, owner_task=True)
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
                             'c:\\profiles\\appdata\\local\\apps\\2.0\\*\\fastorange.exe')
            args = {'app_id': 'fastorange', 'window_id': self.WID, 'action': 'activate'}
            _result, state, _ = tools.invoke('herd_window', args, approval)
            self.assertEqual(state, '成功')
            self.assertEqual(len(asked), 1)
            self.assertIn('fastorange', (Path(directory) / 'approved.json').read_text(encoding='utf-8'))
            _result, state, _ = tools.invoke('herd_window', args, approval)
            self.assertEqual(len(asked), 1, 'approved apps must not ask again')
            again, _b, approval2, asked2 = self.make(directory, [])
            self.assertIn('fastorange', again.applications)
            _result, state, _ = again.invoke('herd_window', args, approval2)
            self.assertEqual((state, asked2), ('成功', []))

    def test_declining_stores_nothing_and_blocked_apps_are_never_offered(self):
        with tempfile.TemporaryDirectory() as directory:
            tools, backend, approval, asked = self.make(directory, ['n'])
            args = {'app_id': 'fastorange', 'window_id': self.WID, 'action': 'activate'}
            _result, state, _ = tools.invoke('herd_window', args, approval)
            self.assertEqual(state, '被拒绝')
            self.assertFalse((Path(directory) / 'approved.json').exists())
            backend.windows[1]['process_path'] = 'c:\\windows\\system32\\cmd.exe'
            self.assertIsNone(tools.candidate_for_window(backend.windows[1]))

    def test_settings_page_can_list_and_revoke_approved_apps(self):
        from veil.windows.windows_interaction import (
            list_approved_apps,
            remove_approved_app,
        )
        with tempfile.TemporaryDirectory() as directory:
            tools, _backend, approval, _asked = self.make(directory, ['y'])
            tools.invoke('herd_window', {'app_id': 'fastorange', 'window_id': self.WID, 'action': 'activate'}, approval)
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
            result, state, _ = tools.invoke('poke_control', {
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
            from veil.windows.windows_interaction import (
                _read_approved_apps,
                _validated_approved_apps,
            )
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
                _result, state, _ = tools.invoke('herd_window', args, approval)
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
