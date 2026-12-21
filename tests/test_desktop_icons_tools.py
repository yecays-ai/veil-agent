import json
import tempfile
import unittest
from types import SimpleNamespace

from veil.windows.desktop_icons import DesktopIcon, DisplayMetrics, FakeDesktopIconsBackend
from veil.tools.tool_access import READ_ONLY_TOOLS
from veil.tools.tool_access import tool_policy
from veil.core.veil_agent import Store
from veil.server.local_http import _get_desktop_icons_manager
from veil.windows.windows_interaction import WindowsInteractionTools


class FakeInputMonitor:
    def __init__(self, idle=True):
        self.idle = idle

    def require_idle(self, _minimum_seconds):
        pass

    def idle_seconds(self):
        return 10 if self.idle else 0

    def snapshot(self):
        return 0

    def changed_since(self, snapshot):
        return False


class DesktopIconsToolsTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = Store(self.temp_dir.name)
        self.metrics = DisplayMetrics(
            resolution=(1920, 1080),
            monitors=[{'id': 0, 'left': 0, 'top': 0, 'right': 1920, 'bottom': 1080, 'is_primary': True}],
            scale_factor=1.0,
            grid_spacing=(100, 100),
            auto_arrange=False,
            align_to_grid=True,
        )
        self.icons = [
            DesktopIcon('icon_calc_shortcut', '计算器', 'shortcut', 10, 10),
            DesktopIcon('icon_paint_shortcut', '画图', 'shortcut', 10, 110),
        ]
        self.backend = FakeDesktopIconsBackend(icons=self.icons, metrics=self.metrics)
        self.interaction_tools = WindowsInteractionTools(
            enabled=True,
            applications={},
            platform_enabled=True,
            input_monitor=FakeInputMonitor(),
            desktop_icons_backend=self.backend,
            store=self.store,
            character_id='peter',
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_tool_policies_and_read_only_declarations(self):
        self.assertEqual(tool_policy('desktop_icons_read'), 'desktop_read')
        self.assertEqual(tool_policy('desktop_icons_arrange'), 'desktop_control')
        self.assertEqual(tool_policy('desktop_icons_restore'), 'desktop_control')
        from veil.tools.tool_access import replay_has_side_effect

        self.assertNotIn('desktop_icons_read', READ_ONLY_TOOLS)
        self.assertFalse(replay_has_side_effect('desktop_icons_read'))
        self.assertTrue(replay_has_side_effect('desktop_icons_arrange'))
        self.assertTrue(replay_has_side_effect('desktop_icons_restore'))

    def test_invoke_desktop_icons_read(self):
        result, state, summary = self.interaction_tools.invoke('desktop_icons_read', {})
        self.assertEqual(state, '成功')
        self.assertEqual(summary, 'Desktop icons inspection')
        self.assertIn('count', str(result))
        self.assertIn('计算器', str(result))

    def test_invoke_desktop_icons_arrange_and_restore(self):
        # 1. Arrange icons
        moves = [
            {'icon_id': 'icon_calc_shortcut', 'x': 300, 'y': 300},
            {'icon_id': 'icon_paint_shortcut', 'x': 300, 'y': 420},
        ]
        result, state, summary = self.interaction_tools.invoke(
            'desktop_icons_arrange',
            {'moves': moves, 'reason': 'Align on right'}
        )
        self.assertEqual(state, '成功')
        self.assertIn('300', str(result))
        arranged = json.loads(result.split('\n', 1)[1])
        self.assertEqual(arranged['moved_count'], 2)
        self.assertTrue(arranged['verified'])
        self.assertEqual(arranged['obstructions'], [])

        # 2. Check updated coordinates
        updated = {i.icon_id: i for i in self.backend.get_icons()}
        self.assertEqual((updated['icon_calc_shortcut'].x, updated['icon_calc_shortcut'].y), (300, 300))
        self.assertEqual((updated['icon_paint_shortcut'].x, updated['icon_paint_shortcut'].y), (300, 420))

        snapshot, = self.interaction_tools.desktop_icons_manager.list_snapshots()
        self.assertEqual(snapshot['snapshot_id'], arranged['snapshot_id'])
        before = {item['icon_id']: (item['x'], item['y']) for item in snapshot['icons']}
        self.assertEqual(before, {'icon_calc_shortcut': (10, 10), 'icon_paint_shortcut': (10, 110)})

        # 3. Restore
        res_restore, state_restore, summary_restore = self.interaction_tools.invoke(
            'desktop_icons_restore', {}
        )
        self.assertEqual(state_restore, '成功')
        restored_result = json.loads(res_restore.split('\n', 1)[1])
        self.assertEqual(restored_result['restored_count'], 2)
        self.assertTrue(restored_result['verified'])

        restored = {i.icon_id: i for i in self.backend.get_icons()}
        self.assertEqual((restored['icon_calc_shortcut'].x, restored['icon_calc_shortcut'].y), (10, 10))
        self.assertEqual((restored['icon_paint_shortcut'].x, restored['icon_paint_shortcut'].y), (10, 110))

    def test_arrange_reports_obstruction_in_activity_summary(self):
        self.backend = FakeDesktopIconsBackend(icons=self.icons, metrics=self.metrics,
                                               obstructions=['桌面整理软件正在运行'])
        self.interaction_tools.desktop_icons_manager.backend = self.backend
        result, state, _ = self.interaction_tools.invoke('desktop_icons_arrange', {
            'moves': [{'icon_id': 'icon_calc_shortcut', 'x': 300, 'y': 300}],
        })
        self.assertEqual(state, '成功')
        self.assertFalse(json.loads(result.split('\n', 1)[1])['verified'])
        self.assertIn('屏幕上可能看不到变化', result.activity_detail)

    def test_restore_retains_target_snapshot_when_a_move_target_disappears(self):
        manager = self.interaction_tools.desktop_icons_manager
        original = manager.take_snapshot()
        self.interaction_tools.max_result_bytes = 40
        apply = self.backend.set_icon_positions

        def move(positions):
            if positions[0][0] == 'icon_calc_shortcut':
                self.backend.icons.pop('icon_calc_shortcut')
            return apply(positions)

        self.backend.set_icon_positions = move
        result, state, _ = self.interaction_tools.invoke(
            'desktop_icons_restore', {'snapshot_id': original['snapshot_id']})
        self.assertEqual(state, '出错')
        self.assertIn(original['snapshot_id'], result)
        self.assertNotIn('用户操作打断', result)
        self.assertEqual(json.loads(result.split('\n', 1)[1]), {'truncated': True})

    def test_restore_uses_exact_id_over_earlier_name_match(self):
        manager = self.interaction_tools.desktop_icons_manager
        original = manager.take_snapshot()
        calc, paint = original['icons']
        calc['icon_id'] = 'removed-legacy-icon'
        calc['name'] = paint['name']
        self.store.append(manager.storage_path, {**original, 'snapshot_id': 'older-layout'})
        self.backend.icons.pop('icon_calc_shortcut')
        result, state, _ = self.interaction_tools.invoke('desktop_icons_restore', {'snapshot_id': 'older-layout'})
        self.assertEqual(state, '出错')
        data = json.loads(result.split('\n', 1)[1])
        self.assertEqual(data['unmatched'], [paint['name']])
        self.assertEqual(data['positions']['icon_paint_shortcut'], [10, 110])

    def test_partial_icon_move_blocks_replay_but_stopping_before_a_move_does_not(self):
        from veil.autonomy.investigation_checkpoint import InvestigationCheckpoint
        from veil.core.facts import tool_arguments_hash
        from veil.tools.tool_facts import replay_receipt, tool_fact_rows

        moves = [
            {'icon_id': 'icon_calc_shortcut', 'x': 300, 'y': 300},
            {'icon_id': 'icon_paint_shortcut', 'x': 300, 'y': 420},
        ]
        arrange = 'desktop_icons_arrange'
        restore = 'desktop_icons_restore'
        manager = self.interaction_tools.desktop_icons_manager
        original = manager.take_snapshot()
        apply = self.backend.set_icon_positions
        moved = []

        def move(positions):
            moved.extend(positions)
            return apply(positions)

        self.backend.set_icon_positions = move
        checkpoint = InvestigationCheckpoint(self.store, 'peter')
        for name, args in ((arrange, {'moves': moves}), (restore, {'snapshot_id': original['snapshot_id']})):
            with self.subTest(tool=name):
                moved.clear()
                if name == restore:
                    apply([(m['icon_id'], m['x'], m['y']) for m in moves])
                _, stopped, _ = self.interaction_tools.invoke(name, args, should_stop=lambda: True)
                self.assertEqual(stopped, '中断')
                self.assertEqual(len(moved), 0)
                result, partial, _ = self.interaction_tools.invoke(name, args, should_stop=lambda: bool(moved))
                self.assertEqual(len(moved), 1)
                self.assertEqual(partial, '部分完成')
                count_key = 'restored_count' if name == restore else 'moved_count'
                self.assertEqual(json.loads(result.split('\n', 1)[1])[count_key], 1)

                args_hash = tool_arguments_hash(json.dumps(args))
                for state, blocked in ((stopped, False), (partial, True)):
                    request = f'{name}/{state}'
                    receipt = {'tool': name, 'call_id': 'call', 'request_id': request,
                               'state': state, 'arguments_hash': args_hash}
                    self.store.append('peter/tools.jsonl', receipt)
                    self.assertEqual(bool(replay_receipt(tool_fact_rows([receipt]), (name,), args_hash)), blocked)
                    for regenerate in (False, True):
                        guard = checkpoint.tool_replay_guard(
                            autonomy=False, checkpoint_resuming=not regenerate,
                            history_events=[{'message_id': 'reply', 'request_id': request}],
                            regeneration_parent_message_id='reply' if regenerate else None,
                            retry_of_request_id=None if regenerate else request,
                        )
                        self.assertEqual(bool(guard(name, args, name, True)), blocked)

    def test_invoke_desktop_icons_arrange_validation_failure(self):
        # Out of bounds move
        bad_moves = [{'icon_id': 'icon_calc_shortcut', 'x': -500, 'y': 100}]
        result, state, _ = self.interaction_tools.invoke(
            'desktop_icons_arrange', {'moves': bad_moves}
        )
        self.assertEqual(state, '出错')
        self.assertIn('超出可见显示器区域', str(result))

    def test_icon_stop_preserves_user_input_and_pause(self):
        stop = self.interaction_tools._desktop_icon_stop(lambda: False)
        self.assertFalse(stop())
        self.interaction_tools.input_monitor.changed_since = lambda _snapshot: True
        self.assertTrue(stop())
        self.assertTrue(self.interaction_tools._desktop_icon_stop(lambda: True)())

    def test_web_api_manager_lookup(self):
        hub = SimpleNamespace(
            chat=SimpleNamespace(windows_interaction=self.interaction_tools),
            store_root=self.temp_dir.name,
            name='peter',
        )
        mgr = _get_desktop_icons_manager(hub)
        self.assertIsNotNone(mgr)
        self.assertEqual(mgr, self.interaction_tools.desktop_icons_manager)


if __name__ == '__main__':
    unittest.main()
