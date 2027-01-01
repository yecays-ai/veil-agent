"""Tool-loop and receipt regressions for inline Windows observation."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests.chat_fixture import _call, _text_message, tool_response, write_chat_character
from tests.windows_interaction_fixture import (
    CONTROL_ID,
    NOTEPAD_PATH,
    WINDOW_ID,
    FakeInputMonitor,
    FakeInteractionBackend,
)
from veil.core.veil_agent import Budget, Chat, Store
from veil.tools.tools_agent import FilesystemTools
from veil.windows.windows_interaction import WindowsInteractionTools


class InlineObservationAndEfficiencyTests(unittest.TestCase):
    def _setup_pair(self, *, windows=None, controls=None, discovery_items=()):
        from veil.windows.windows_observer import (
            WindowsObservationTools,
            WindowsToolResult,
        )
        png = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII='
        backend = FakeInteractionBackend()
        if windows is not None:
            backend.windows = windows
        backend.read_controls = lambda selected, _stop: list(controls(selected) if callable(controls) else (controls or [backend.control]))

        def capture(selected, _stop):
            img = WindowsToolResult(png)
            frame = {'width': 320, 'height': 180, 'origin': 'top-left', 'space': 'image_pixels'}
            if selected.get('foreground'):
                frame['frame_id'] = 'a' * 24
            img.screenshot_frame = frame
            return img

        backend.capture_window = capture
        observer = WindowsObservationTools(True, backend=backend, platform_enabled=True, timeout_seconds=2)
        discovery = Mock()
        discovery.discover_applications.return_value = list(discovery_items)
        apps = {'notepad': {'app_id': 'notepad', 'label': 'Notepad', 'launch_path': NOTEPAD_PATH,
                            'process_paths': (NOTEPAD_PATH.lower(),), 'can_launch': True, 'can_interact': True, 'can_observe': True}}
        tools = WindowsInteractionTools(True, backend=backend, platform_enabled=True,
                                        input_monitor=FakeInputMonitor(), discovery=discovery, observer=observer)
        tools.discovered_applications.update(apps)
        observer.application_id_for, observer.candidate_for_window = tools.application_id_for, tools.candidate_for_window
        return tools, observer, backend, discovery, png

    def test_herd_window_activate_with_observe_returns_clickable_frame_and_rejects_minimize(self):
        from veil.windows.windows_observer import observation_image_message
        bg_win = {'id': WINDOW_ID, 'handle': 100, 'pid': 200, 'created': 300, 'app': 'Notepad',
                  'process_path': NOTEPAD_PATH, 'process': 'notepad.exe', 'title': 'notes.txt - Notepad',
                  'state': 'visible', 'foreground': False}
        tools, _, backend, _, png = self._setup_pair(windows=[bg_win], controls=[{'type': 'PaneControl', 'name': 'Mini'}])

        def activate(selected, action, *_):
            if action == 'activate':
                backend.windows[0].update(foreground=True, state='visible, foreground')
            return {'confirmed': True, 'verification': 'foreground_window'}

        backend.manage_window = activate
        res, state, _ = tools.invoke('herd_window', {'app_id': 'notepad', 'window_id': WINDOW_ID,
                                                     'action': 'activate', 'observe': 'force'})
        self.assertEqual(state, '成功', res)
        data = json.loads(res.split('\n', 1)[1])
        self.assertEqual(data['title'], 'notes.txt - Notepad')
        self.assertEqual(data['observation']['screenshot_frame']['frame_id'], 'a' * 24)
        self.assertEqual(observation_image_message(res)['content'][1]['image_url']['url'], png)
        _, bad_state, _ = tools.invoke('herd_window', {'app_id': 'notepad', 'window_id': WINDOW_ID,
                                                       'action': 'minimize', 'observe': 'force'})
        self.assertEqual(bad_state, '被拒绝')

    def test_activation_preserves_control_text_and_continuation(self):
        tools, observer, *_ = self._setup_pair(controls=[{'type': 'EditControl', 'value': '中' * 1200}] * 5)
        tools.max_result_bytes = observer.max_result_bytes = 4096
        result, _, _ = tools.invoke('herd_window', {'app_id': 'notepad', 'window_id': WINDOW_ID,
                                                   'action': 'activate', 'observe': 'auto'})
        page = json.loads(result.split('\n', 1)[1])['observation']
        self.assertTrue(page['controls'][0]['value'])
        self.assertTrue(page['next_offset'])

    def test_task_only_window_returns_frame_and_rejects_a_replaced_control(self):
        from veil.tools.host_turn import HostWork, execution_task, host_work_scope

        tools, observer, backend, _, _ = self._setup_pair()
        backend.windows[0].update(process_path=r'C:\Program Files\FixturePlayer\player.exe',
                                  process='player.exe', title='Player')
        backend.manage_window = Mock(return_value={'confirmed': True, 'verification': 'foreground_window'})
        dispatched = Mock()
        play = dict(type='ButtonControl', name='Play', automation_id='', runtime_id=(1,), ancestor_labels=())
        backend.visual_click_target = lambda sel, fid, pt, stop: ((), pt, play)

        def click(window, *args, validate_control, **kwargs):
            validate_control(window, dict(play, name='Pause', runtime_id=(2,)))
            dispatched()

        backend.apply_visual_input = click
        with execution_task('player'), host_work_scope(HostWork(tools.character_id, 'play music')):
            listing, state, _ = observer.invoke('eye_window', {'view': 'list'})
            self.assertEqual(state, '成功', listing)
            row = json.loads(listing.split('\n', 1)[1])['windows'][0]
            ids = {k: row[k] for k in ('app_id', 'window_id')}
            result, state, _ = tools.invoke('herd_window', dict(ids, action='activate', observe='force'))
            self.assertEqual(state, '成功', result)
            frame = json.loads(result.split('\n', 1)[1])['observation']['screenshot_frame']
            click_args = dict(ids, action='visual_click', frame_id=frame['frame_id'], x=10, y=10)
            result, state, _ = tools.invoke('poke_control', click_args)
            self.assertNotEqual(state, '成功')
            self.assertIn('target changed', result)
            dispatched.assert_not_called()

    def test_open_app_lazy_discovers_and_observes_in_one_call(self):
        calc_wid = 'w-' + '9' * 24
        calc_exe = r'C:\Windows\System32\calc.exe'
        item = {'app_id': 'calculator', 'label': 'Calculator', 'launch_path': calc_exe,
                'process_paths': (calc_exe.lower(),), 'actions': frozenset({'activate', 'invoke'}),
                'discovered': True, 'can_launch': True, 'can_observe': True, 'can_interact': True}
        tools, _, backend, discovery, _ = self._setup_pair(windows=[], discovery_items=[item])
        tools.discovered_applications["other"] = dict(item, app_id="other", process_paths=())
        backend.start_application = Mock(side_effect=lambda *_: backend.windows.append({
            'id': calc_wid, 'handle': 900, 'pid': 900, 'created': 1, 'app': 'Calculator',
            'process_path': calc_exe, 'process': 'calc.exe', 'title': 'Calculator',
            'state': 'visible, foreground', 'foreground': True,
        }))
        res, state, _ = tools.invoke('open_app', {'app_id': 'calculator', 'observe': 'force'})
        self.assertEqual(state, '成功', res)
        discovery.discover_applications.assert_called_once()
        data = json.loads(res.split('\n', 1)[1])
        self.assertEqual((data['window_id'], data['title']), (calc_wid, 'Calculator'))
        self.assertEqual(data['observation']['window_id'], calc_wid)

    def test_poke_control_reports_after_state_and_follows_same_app_window_only(self):
        from veil.tools.host_turn import HostWork, execution_task, host_work_scope
        mini_wid, main_wid, other_wid = 'w-' + 'a' * 24, 'w-' + 'b' * 24, 'w-' + 'c' * 24
        player_exe = r'C:\Program Files\FixturePlayer\player.exe'
        bank_exe = r'C:\Program Files\Other\other.exe'
        mini = {'id': mini_wid, 'handle': 10, 'pid': 10, 'created': 1, 'app': 'Player',
                'process_path': player_exe, 'process': 'player.exe', 'title': 'Mini',
                'state': 'visible, foreground', 'foreground': True}
        tools, _, backend, _, _ = self._setup_pair(
            windows=[mini],
            controls=lambda w: [{'type': 'PaneControl', 'name': w['title']}],
        )
        tools.discovered_applications['player'] = {'app_id': 'player', 'label': 'Player', 'launch_path': None,
                                        'process_paths': (player_exe.lower(),),
                                        'actions': frozenset({'activate', 'invoke'})}
        backend.visual_click_target = lambda sel, fid, pt, _s: ((), pt, {'type': 'ButtonControl', 'name': 'Play', 'automation_id': '', 'ancestor_labels': ()})

        def click_switch(sel, *_a, **_kw):
            if sel['id'] == mini_wid:
                backend.windows[:] = [{'id': main_wid, 'handle': 11, 'pid': 10, 'created': 1, 'app': 'Player',
                                       'process_path': player_exe, 'process': 'player.exe', 'title': 'Track A',
                                       'state': 'visible, foreground', 'foreground': True}]
            elif sel['id'] == main_wid:
                backend.windows[0]['title'] = 'Track B'

        backend.apply_visual_input = click_switch
        with execution_task('play-task'), host_work_scope(HostWork(tools.character_id, 'play music')):
            res1, st1, _ = tools.invoke('poke_control', {
                'app_id': 'player', 'window_id': mini_wid, 'action': 'visual_click',
                'frame_id': 'a' * 24, 'x': 10, 'y': 10, 'observe': 'force',
            })
            self.assertEqual(st1, '成功', res1)
            d1 = json.loads(res1.split('\n', 1)[1])
            self.assertTrue(d1['after']['window_unavailable'])
            self.assertEqual(d1['after']['foreground']['window_id'], main_wid)
            self.assertEqual(d1['observation']['window_id'], main_wid)
            self.assertEqual(d1['observation']['screenshot_frame']['frame_id'], 'a' * 24)

            res2, st2, _ = tools.invoke('poke_control', {
                'app_id': 'player', 'window_id': main_wid, 'action': 'visual_double_click',
                'frame_id': 'a' * 24, 'x': 20, 'y': 20,
            })
            self.assertEqual(st2, '成功', res2)
            d2 = json.loads(res2.split('\n', 1)[1])
            self.assertEqual(d2['after']['window']['title'], 'Track B')
            self.assertTrue(d2['after']['window']['title_changed'])
            self.assertNotIn('observation', d2)

            # Never silently observe an unrelated app or a protected window if foreground switches away.
            def switch_to_other(*_a, **_kw):
                backend.windows[:] = [{'id': other_wid, 'handle': 12, 'pid': 12, 'created': 1, 'app': 'Other',
                                       'process_path': bank_exe, 'process': 'other.exe', 'title': 'Online Banking',
                                       'state': 'visible, foreground', 'foreground': True}]

            backend.apply_visual_input = switch_to_other
            res3, st3, _ = tools.invoke('poke_control', {
                'app_id': 'player', 'window_id': main_wid, 'action': 'visual_click',
                'frame_id': 'a' * 24, 'x': 20, 'y': 20, 'observe': 'force',
            })
            self.assertEqual(st3, '成功', res3)
            d3 = json.loads(res3.split('\n', 1)[1])
            self.assertNotIn('observation', d3)
            self.assertNotIn('foreground', d3['after'])
            self.assertIn('observation_note', d3)

    def test_chat_turn_delivers_inline_observation_image_without_leaking_to_ledger(self):
        from contextlib import ExitStack
        from dataclasses import replace

        from veil.tools.tools_agent import open_tool_services
        from veil.windows.windows_observer import WindowsToolResult

        png = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII='
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'characters/test').mkdir(parents=True)
            cfg = write_chat_character(
                root, input_tokens=32768, persona='Persona',
                config='[windows_observation]\nenabled = true\n[windows_interaction]\nenabled = true',
            )
            launcher = r'C:\Program Files\FixtureLaunch\StartEditor.exe'
            cfg = replace(cfg, tools={'enabled': True, 'max_steps': 10})
            store, files = Store(root / 'data'), FilesystemTools(root, cfg, Store(root / 'data'))
            backend = FakeInteractionBackend()
            window = backend.windows.pop()
            window['process_path'] = launcher
            backend.read_controls = lambda _sel, _stop: [backend.control]
            applied = {'type': 'ButtonControl', 'name': 'Apply', 'parent_type': 'PaneControl', 'ancestor_labels': ('Settings',)}

            def launch(app, *_):
                self.assertEqual(app['launch_path'], launcher)
                backend.windows.append(window)

            backend.start_application = Mock(side_effect=launch)

            def capture(sel, _stop):
                img = WindowsToolResult(png)
                img.screenshot_frame = {'width': 100, 'height': 50, 'frame_id': 'b' * 24}
                return img

            backend.capture_window = capture
            backend.visual_click_target = lambda _s, _f, pt, _st: ((), pt, applied)

            def apply_settings(selected, *_args, validate_control, **_kwargs):
                validate_control(selected, applied)
                window['title'] = 'Settings applied - Notepad'
                backend.control.update(name='Pay', type='ButtonControl', patterns=['invoke'], details=('Total $88',))

            backend.apply_visual_input = apply_settings
            stack = ExitStack()
            self.addCleanup(stack.close)
            from types import SimpleNamespace
            platform = SimpleNamespace(name='nt')
            with patch('veil.tools.tools_agent.os', platform), \
                 patch('veil.windows.windows_observer.os', platform), \
                 patch('veil.tools.tools_agent.WindowsInteractionBackend', return_value=backend), \
                 patch('veil.windows.windows_interaction.DesktopInputMonitor', return_value=FakeInputMonitor()):
                directory, windows, interaction, _ = open_tool_services(stack, files, None, None, None)
            interaction.discovery.discover_raw_candidates = lambda: [
                {'name': 'Local Editor', 'target': launcher, 'args': '', 'source': 'start_menu'}]
            interaction.discovery.backend.file_exists = lambda path: path == launcher
            interaction.discovery.backend.resolve_executable = lambda path: path
            seen = []

            def model(messages, **kwargs):
                seen.append(list(messages))
                available = {spec['function']['name'] for spec in kwargs.get('tools') or ()}
                receipts = [m['content'] for m in messages if m.get('role') == 'tool']
                frame = {}
                if receipts and '{' in receipts[-1]:
                    text = receipts[-1]
                    frame = json.loads(text[text.index('{'):text.rindex('}') + 1])
                turn = len(seen)
                if turn == 1:
                    name, args = 'scout_desktop', {'view': 'apps'}
                elif turn == 2:
                    name, args = 'open_app', {'app_id': frame['applications'][0]['app_id'], 'observe': 'force'}
                elif turn == 3:
                    screenshot = frame['observation']['screenshot_frame']
                    name = 'poke_control'
                    args = {key: frame[key] for key in ('app_id', 'window_id')}
                    args.update(action='visual_click', frame_id=screenshot['frame_id'], x=10, y=10, observe='force')
                elif turn == 4:
                    self.assertIn('Settings applied - Notepad', receipts[-1])
                    control, = frame['observation']['controls']
                    name = 'poke_control'
                    args = {key: frame[key] for key in ('app_id', 'window_id')}
                    args.update(action='invoke', control_id=control['control_id'])
                elif turn == 5:
                    self.assertIn('not approve', receipts[-1])
                    name = 'scribble'
                    args = {'path': 'drawing.svg', 'content': '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"><circle cx="10" cy="10" r="8"/></svg>'}
                elif turn == 6:
                    name, args = 'read_notes', {'path': 'drawing.svg'}
                elif turn == 7:
                    self.assertIn('<circle cx="10" cy="10" r="8"/>', receipts[-1])
                    name, args = 'scribble', {'path': 'drawing.svg', 'operation': 'edit',
                                             'edits': [{'oldText': 'r="8"', 'newText': 'r="6"'}]}
                elif turn == 8:
                    name, args = 'read_notes', {'path': 'drawing.svg'}
                else:
                    self.assertIn('<circle cx="10" cy="10" r="6"/>', receipts[-1])
                    return _text_message('Done.'), 130, 10, 0, 'stop'
                self.assertIn(name, available, f'model step {turn}')
                return tool_response([_call(name, args, f'c{turn}')]), 120, 20, 0, 'stop'

            approval = Mock(return_value='n')
            chat = Chat(cfg, store, Budget(store), model, tools=directory, files=files, approval=approval, output=lambda _: None)
            self.addCleanup(chat.mcp_services.close)
            self.assertEqual(chat.send('Open the local editor, apply display settings, ask before payment, and save an SVG drawing'), 'Done.')
            self.assertEqual(len(seen), 9)
            approval.assert_called_once()
            self.assertIn('Total $88', approval.call_args.args[0])
            self.assertEqual(backend.actions, [])
            backend.start_application.assert_called_once()
            reopened = FilesystemTools(root, cfg, Store(root / 'data'))
            drawing, state, _ = reopened.invoke('read_notes', {'path': 'drawing.svg'})
            self.assertEqual(state, '成功')
            self.assertIn('<circle cx="10" cy="10" r="6"/>', drawing)
            images = [p['image_url']['url'] for m in seen[2] if m.get('role') == 'user' and isinstance(m.get('content'), list)
                      for p in m['content'] if p.get('type') == 'image_url']
            self.assertEqual(images, [png])
            self.assertNotIn(png, str(store.read('test/tools.jsonl')))

    def test_inline_observe_respects_observation_disabled_switch(self):
        from veil.windows.windows_observer import (
            WindowsObservationTools,
            observation_image_message,
        )
        tools, _, backend, _, _ = self._setup_pair()
        read_mock, capture_mock = Mock(return_value=[]), Mock(side_effect=AssertionError('must not capture'))
        backend.read_controls, backend.capture_window = read_mock, capture_mock
        tools.observer = WindowsObservationTools(False, backend=backend, platform_enabled=True, timeout_seconds=2)

        for name, args in (
            ('open_app', {'app_id': 'notepad', 'observe': 'force'}),
            ('herd_window', {'app_id': 'notepad', 'window_id': WINDOW_ID, 'action': 'activate', 'observe': 'force'}),
            ('poke_control', {'app_id': 'notepad', 'window_id': WINDOW_ID, 'control_id': CONTROL_ID,
                              'action': 'set_text', 'text': 'hi', 'observe': 'force'}),
        ):
            with self.subTest(tool=name):
                res, state, _ = tools.invoke(name, args)
                self.assertEqual(state, '成功', res)
                data = json.loads(res.split('\n', 1)[1])
                for key in ('title', 'after', 'observation'):
                    self.assertNotIn(key, data)
                self.assertIn('unavailable', data['observation_note'].lower())
                self.assertIsNone(observation_image_message(res))
        read_mock.assert_not_called()
        capture_mock.assert_not_called()

    def test_late_action_receipt_releases_desktop_after_timeout(self):
        tools, _, _, _, _ = self._setup_pair()
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        workers = []

        def late_action(stopped):
            workers.append(threading.current_thread())
            started.set()
            release.wait(5)
            return 'sent'

        _, state = tools._run(late_action, 'fixture', None, timeout=1, side_effect=True,
                              after_action=lambda result, stopped: result)
        self.assertTrue(started.wait(2), 'Action worker did not enter before the timeout')
        release.set()
        self.assertEqual(state, '结果未确认')
        workers[0].join(2)
        self.assertFalse(workers[0].is_alive())
        self.assertEqual(tools.invoke('open_app', {'app_id': 'notepad'})[1], '成功')

    def test_action_keeps_desktop_until_observed_and_skips_read_for_never(self):
        from veil.windows.desktop_access import DesktopBusy, desktop_access
        tools, observer, _, _, _ = self._setup_pair()
        started, release = threading.Event(), threading.Event()
        def read(*args):
            started.set()
            release.wait(3)
        observer.append_action_state = Mock(side_effect=read)
        args = {'app_id': 'notepad', 'observe': 'never'}
        self.assertEqual(tools.invoke('open_app', args)[1], '成功')
        observer.append_action_state.assert_not_called()
        worker = threading.Thread(target=tools.invoke, args=('open_app', dict(args, observe='force')))
        worker.start()
        try:
            self.assertTrue(started.wait(2))
            with self.assertRaises(DesktopBusy), desktop_access():
                pass
        finally:
            release.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())

    def test_stuck_post_action_uia_keeps_action_succeeded_and_marks_window_unresponsive(self):
        from veil.windows.windows_observer import WindowsObservationTools
        release = threading.Event()
        self.addCleanup(release.set)
        tools, _, backend, _, _ = self._setup_pair()
        tools.timeout_seconds = 1
        tools.observer = WindowsObservationTools(True, backend=backend, platform_enabled=True, timeout_seconds=1)
        read_calls = 0

        def wedged_read(_selected, _stopped):
            nonlocal read_calls
            read_calls += 1
            release.wait(10)
            return []

        backend.read_controls = wedged_read
        res, state, _ = tools.invoke('herd_window', {
            'app_id': 'notepad', 'window_id': WINDOW_ID, 'action': 'activate', 'observe': 'force',
        })
        self.assertEqual(state, '成功', res)
        data = json.loads(res.split('\n', 1)[1])
        self.assertTrue(data['confirmed'])
        self.assertNotIn('observation', data)
        self.assertIn('timed out', data['observation_note'].lower())
        self.assertTrue(tools.observer._is_unresponsive(WINDOW_ID))
        self.assertEqual(read_calls, 1)

        # Follow-up inline observe on the same wedged window must back off immediately without another UIA read.
        res2, state2, _ = tools.invoke('herd_window', {
            'app_id': 'notepad', 'window_id': WINDOW_ID, 'action': 'activate', 'observe': 'force',
        })
        self.assertEqual(state2, '成功', res2)
        data2 = json.loads(res2.split('\n', 1)[1])
        self.assertNotIn('observation', data2)
        self.assertIn('skipped', data2['observation_note'].lower())
        self.assertEqual(read_calls, 1)

    def test_stalled_window_discovery_does_not_erase_dispatch_or_repeat_action(self):
        tools, observer, backend, _, _ = self._setup_pair()
        release = threading.Event()
        self.addCleanup(release.set)
        dispatched = []
        def dispatch(*args, **kwargs):
            dispatched.append(True)
            def wait_for_release(stop):
                release.wait(3)
                return []
            backend.list_windows = wait_for_release
            return {'confirmed': True, 'verification': 'value_read_back'}
        backend.apply_control_action = dispatch
        observer.discovery_wait_seconds = 0.05
        res, state, _ = tools.invoke('poke_control', {'app_id': 'notepad', 'window_id': WINDOW_ID,
                                     'control_id': CONTROL_ID, 'action': 'set_text', 'text': 'hello', 'observe': 'force'})
        data = json.loads(res.split('\n', 1)[1])
        self.assertEqual((state, dispatched, data['confirmed']), ('成功', [True], True))
        self.assertIn('timed out', data['observation_note'])

    def test_launch_only_app_returns_no_observation_and_bad_mode_never_dispatches(self):
        tools, observer, backend, _, _ = self._setup_pair()
        tools.discovered_applications['notepad']['can_observe'] = False
        observer.invoke = Mock(side_effect=AssertionError('launch-only app must not be read'))
        res, state, _ = tools.invoke('open_app', {'app_id': 'notepad', 'observe': 'force'})
        self.assertEqual(state, '成功', res)
        data = json.loads(res.split('\n', 1)[1])
        self.assertTrue(data['confirmed'])
        self.assertNotIn('title', data)
        self.assertIn('unavailable', data['observation_note'])
        n = len(backend.actions)
        for value in ([], {}):
            _, state, _ = tools.invoke('open_app', {'app_id': 'notepad', 'observe': value})
            self.assertEqual(state, '被拒绝')
        self.assertEqual(len(backend.actions), n)

    def test_small_budget_preserves_action_receipt_even_when_observation_is_too_big(self):
        tools, _, backend, _, _ = self._setup_pair()
        tools.max_result_bytes = 512
        backend.windows[0]['title'] = '界' * 200
        res, state, _ = tools.invoke('open_app', {'app_id': 'notepad', 'observe': 'force'})
        self.assertEqual(state, '成功', res)
        self.assertLessEqual(len(res.encode()), 512)
        data = json.loads(res.split('\n', 1)[1])
        self.assertEqual((data['window_id'], data['confirmed']), (WINDOW_ID, True))
        self.assertIn('frame_id', data['observation']['screenshot_frame'])

    def test_cold_scan_timeout_does_not_launch_or_populate_cache_late(self):
        tools, _, backend, discovery, _ = self._setup_pair()
        release, completed = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def scan(**kwargs):
            release.wait(3)
            completed.set()
            return [{'app_id': 'late'}]
        tools.timeout_seconds = 0.1
        discovery.discover_applications.side_effect = scan
        res, state, _ = tools.invoke('open_app', {'app_id': 'late'})
        self.assertEqual(state, '出错', res)
        self.assertIn('no action was performed', res)
        release.set()
        self.assertTrue(completed.wait(1))
        self.assertEqual(backend.launches, 0)
        self.assertNotIn('late', tools.discovered_applications)
