import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests.chat_fixture import _model_script, _text_message, _tool_message, write_character
from veil.windows.desktop_icons import DesktopIcon, DisplayMetrics
from tests.test_desktop_icons import FakeDesktopIconsBackend
from veil.tools.tool_access import READ_ONLY_TOOLS
from veil.tools.tool_access import tool_policy
from veil.core.veil_agent import Store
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
        self.assertEqual(tool_policy('scout_desktop'), 'desktop_read')
        self.assertEqual(tool_policy('tidy_icons'), 'desktop_control')
        from veil.tools.tool_access import replay_has_side_effect

        self.assertNotIn('scout_desktop', READ_ONLY_TOOLS)
        self.assertFalse(replay_has_side_effect('scout_desktop'))
        self.assertTrue(replay_has_side_effect('tidy_icons'))

    def test_invoke_desktop_icons_read(self):
        result, state, summary = self.interaction_tools.invoke('scout_desktop', {'view': 'icons'})
        self.assertEqual(state, '成功')
        self.assertEqual(summary, 'Desktop icons inspection')
        self.assertIn('count', str(result))
        self.assertIn('计算器', str(result))

    def test_desktop_icon_pages_can_drive_arrangement(self):
        icons = [DesktopIcon(f'icon_{i}', f'文件{i}', 'shortcut', i % 15 * 100, i // 15 * 100) for i in range(100)]
        tools = WindowsInteractionTools(enabled=True, applications={}, platform_enabled=True,
            input_monitor=FakeInputMonitor(), desktop_icons_backend=FakeDesktopIconsBackend(icons=icons, metrics=self.metrics),
            store=self.store, character_id='peter')
        seen = []
        for _ in icons:
            raw, state, _ = tools.invoke('scout_desktop', dict(view='icons', offset=len(seen)))
            self.assertEqual(state, '成功')
            self.assertLessEqual(len(raw.encode()), 8192)
            page = json.loads(raw.splitlines()[-1])
            self.assertEqual((page['total'], page['count']), (100, len(page['icons'])))
            seen.extend(i['icon_id'] for i in page['icons'])
            if page.get('next_offset') is None:
                break
            self.assertEqual(page['next_offset'], len(seen))
        self.assertEqual(len(set(seen)), 100)
        self.metrics.monitors *= 4
        tools.max_result_bytes = 512
        raw, state, _ = tools.invoke('scout_desktop', dict(view='icons', offset=75))
        self.assertEqual(state, '成功')
        self.assertLessEqual(len(raw.encode()), 512)
        self.assertEqual(json.loads(raw.splitlines()[-1])['icons'][0]['icon_id'], seen[75])
        move = dict(icon_id=seen[-1], x=300, y=800)
        self.assertEqual(tools.invoke('tidy_icons', dict(moves=[move]))[1], '成功')

    def test_invoke_desktop_icons_arrange_and_restore(self):
        # 1. Arrange icons
        moves = [
            {'icon_id': 'icon_calc_shortcut', 'x': 300, 'y': 300},
            {'icon_id': 'icon_paint_shortcut', 'x': 300, 'y': 420},
        ]
        result, state, summary = self.interaction_tools.invoke(
            'tidy_icons',
            {'moves': moves}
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
            'tidy_icons', {'restore': 'last'}
        )
        self.assertEqual(state_restore, '成功')
        restored_result = json.loads(res_restore.split('\n', 1)[1])
        self.assertEqual(restored_result['restored_count'], 2)
        self.assertTrue(restored_result['verified'])

        restored = {i.icon_id: i for i in self.backend.get_icons()}
        self.assertEqual((restored['icon_calc_shortcut'].x, restored['icon_calc_shortcut'].y), (10, 10))
        self.assertEqual((restored['icon_paint_shortcut'].x, restored['icon_paint_shortcut'].y), (10, 110))

    def test_arrange_counts_only_confirmed_positions(self):
        moves = [{'icon_id': icon.icon_id, 'x': 300, 'y': 300 + i * 120} for i, icon in enumerate(self.icons)]
        apply = self.backend.set_icon_positions
        self.backend.set_icon_positions = lambda positions: {key: (x, y) for key, x, y in positions}
        result, state, _ = self.interaction_tools.invoke('tidy_icons', {'moves': moves})
        self.assertEqual(state, '结果未确认')
        self.assertNotIn('已整理', result)
        self.backend.set_icon_positions = lambda positions: apply(positions) if positions[0][0] == moves[0]['icon_id'] else {}
        result, state, _ = self.interaction_tools.invoke('tidy_icons', {'moves': moves})
        self.assertEqual(state, '部分完成')
        self.assertEqual(json.loads(result.split('\n', 1)[1])['moved_count'], 1)

    def test_default_restore_ignores_its_own_backup_after_restart(self):
        from veil.windows.desktop_icons import DesktopIconsManager

        manager = self.interaction_tools.desktop_icons_manager
        layout = manager.arrange_icons([{'icon_id': self.icons[0].icon_id, 'x': 300, 'y': 300}])
        first = manager.restore_snapshot()
        restarted = DesktopIconsManager(store=Store(self.temp_dir.name), character_id='peter', backend=self.backend)
        self.assertEqual(restarted.restore_snapshot()['snapshot_id'], layout['snapshot_id'])
        self.assertEqual(self.icons[0].x, 10)
        restarted.restore_snapshot(first['pre_restore_snapshot_id'])
        self.assertEqual(self.icons[0].x, 300)

    def test_arrange_reports_obstruction_in_activity_summary(self):
        self.backend = FakeDesktopIconsBackend(icons=self.icons, metrics=self.metrics,
                                               obstructions=['桌面整理软件正在运行'])
        self.interaction_tools.desktop_icons_manager.backend = self.backend
        result, state, _ = self.interaction_tools.invoke('tidy_icons', {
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
            'tidy_icons', {'restore': original['snapshot_id']})
        self.assertEqual(state, '部分完成')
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
        result, state, _ = self.interaction_tools.invoke('tidy_icons', {'restore': 'older-layout'})
        self.assertEqual(state, '部分完成')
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
        name = 'tidy_icons'
        manager = self.interaction_tools.desktop_icons_manager
        original = manager.take_snapshot()
        apply = self.backend.set_icon_positions
        moved = []

        def move(positions):
            moved.extend(positions)
            return apply(positions)

        self.backend.set_icon_positions = move
        checkpoint = InvestigationCheckpoint(self.store, 'peter')
        for args in ({'moves': moves}, {'restore': original['snapshot_id']}):
            with self.subTest(tool=name):
                moved.clear()
                if 'restore' in args:
                    apply([(m['icon_id'], m['x'], m['y']) for m in moves])
                _, stopped, _ = self.interaction_tools.invoke(name, args, should_stop=lambda: True)
                self.assertEqual(stopped, '中断')
                self.assertEqual(len(moved), 0)
                result, partial, _ = self.interaction_tools.invoke(name, args, should_stop=lambda: bool(moved))
                self.assertEqual(len(moved), 1)
                self.assertEqual(partial, '部分完成')
                count_key = 'restored_count' if 'restore' in args else 'moved_count'
                self.assertEqual(json.loads(result.split('\n', 1)[1])[count_key], 1)

                args_hash = tool_arguments_hash(json.dumps(args))
                for state, blocked in ((stopped, False), (partial, True)):
                    request = f'{name}/{state}/{next(iter(args))}'
                    receipt = {'tool': name, 'call_id': 'call', 'request_id': request,
                               'state': state, 'arguments_hash': args_hash}
                    self.store.append('peter/tools.jsonl', receipt)
                    self.assertEqual(bool(replay_receipt(tool_fact_rows([receipt]), name, args_hash)), blocked)
                    for regenerate in (False, True):
                        guard = checkpoint.tool_replay_guard(
                            autonomy=False, checkpoint_resuming=not regenerate,
                            history_events=[{'message_id': 'reply', 'request_id': request}],
                            regeneration_parent_message_id='reply' if regenerate else None,
                            retry_of_request_id=None if regenerate else request,
                        )
                        self.assertEqual(bool(guard(name, args, True)), blocked)

    def test_regeneration_after_partial_restore_does_not_move_icons_again(self):
        from veil.chat.processing import latest_reply_message_id, prepare_regeneration
        from veil.core.veil_agent import Budget, Chat
        from veil.tools.tool_access import ToolBinding, ToolDirectory

        cfg = write_character(Path(self.temp_dir.name), role='peter', input_tokens=65536,
                                   config='[tools]\nenabled=true\nmax_steps=4')
        interaction = self.interaction_tools
        interaction.desktop_icons_manager.arrange_icons([
            {'icon_id': icon.icon_id, 'x': 300, 'y': 300 + 120 * i} for i, icon in enumerate(self.icons)])
        tools = ToolDirectory([ToolBinding(
            lambda: interaction.tools, lambda n, a, p, stop, _: interaction.invoke(n, a, p, should_stop=stop),
            interaction.preview_summary)])
        apply = self.backend.set_icon_positions
        self.backend.set_icon_positions = lambda moves: apply(moves) if moves[0][0] == self.icons[0].icon_id else {}
        model, requests = _model_script(
            _tool_message(('first', 'tidy_icons', {'restore': 'last'})), _text_message('Partly restored.'),
            _tool_message(('retry', 'tidy_icons', {'restore': 'last'})), _text_message('Checked the receipt.'))

        def restart():
            store = Store(self.temp_dir.name)
            chat = Chat(cfg, store, Budget(store), model, tools=tools, output=lambda _: None)
            self.addCleanup(chat.mcp_services.close)
            return chat

        restart().send('Restore the last arrangement.')
        self.assertIn('tidy_icons', {s['function']['name'] for s in requests[0][1]})
        self.assertEqual(self.store.read('peter/tools.jsonl')[-1]['fact_status'], 'partial')
        self.backend.set_icon_positions = apply
        chat = restart()
        chat.send(**prepare_regeneration(chat, latest_reply_message_id(chat)))
        self.assertIn('do not replay', next(row['content'] for row in requests[-1][0] if row.get('role') == 'tool'))
        self.assertEqual([i.x for i in self.icons], [10, 300])
        self.assertEqual(len(interaction.desktop_icons_manager.list_snapshots()), 2)

    def test_invoke_desktop_icons_arrange_validation_failure(self):
        # Out of bounds move
        bad_moves = [{'icon_id': 'icon_calc_shortcut', 'x': -500, 'y': 100}]
        result, state, _ = self.interaction_tools.invoke(
            'tidy_icons', {'moves': bad_moves}
        )
        self.assertEqual(state, '出错')
        self.assertIn('超出可见显示器区域', str(result))

    def test_icon_stop_preserves_user_input_and_pause(self):
        stop = self.interaction_tools._desktop_icon_stop(lambda: False)
        self.assertFalse(stop())
        self.interaction_tools.input_monitor.changed_since = lambda _snapshot: True
        self.assertTrue(stop())
        self.assertTrue(self.interaction_tools._desktop_icon_stop(lambda: True)())

    def test_manual_restore_uses_the_same_snapshot_as_the_tool(self):
        from veil.server.http_workspace import WorkspaceRoutes

        routes = WorkspaceRoutes()
        routes.hub = SimpleNamespace(chat=None)
        self.assertEqual(routes._desktop_icons().status_code, 503)
        routes.hub.chat = SimpleNamespace(windows_interaction=self.interaction_tools)
        self.interaction_tools.invoke('tidy_icons', {'moves': [
            {'icon_id': self.icons[0].icon_id, 'x': 300, 'y': 300}]})
        snapshot, = json.loads(routes._desktop_icons().body)['snapshots']
        receipt = json.loads(routes._desktop_icons({'snapshot_id': snapshot['snapshot_id']}).body)
        self.assertTrue(receipt['ok'])
        self.assertEqual(self.icons[0].x, 10)


if __name__ == '__main__':
    unittest.main()
