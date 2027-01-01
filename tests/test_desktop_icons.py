import tempfile
import unittest

from veil.core.veil_agent import Store
from veil.windows.desktop_icons import (
    DesktopIcon,
    DesktopIconsManager,
    DesktopIconsPaused,
    DisplayMetrics,
    generate_icon_id,
    validate_layout_plan,
)


class FakeDesktopIconsBackend:
    def __init__(self, icons, metrics, obstructions=()):
        self.icons = {icon.icon_id: icon for icon in icons}
        self.metrics, self.obstructions = metrics, obstructions

    def get_metrics(self):
        return self.metrics

    def get_icons(self):
        return [DesktopIcon(**icon.to_dict()) for icon in self.icons.values()]

    def display_obstructions(self):
        return self.obstructions

    def set_icon_positions(self, moves):
        moves = [move for move in moves if move[0] in self.icons]
        for key, x, y in moves:
            self.icons[key].x, self.icons[key].y = x, y
        return {key: (x, y) for key, x, y in moves}


class DesktopIconsFixture(unittest.TestCase):
    def setUp(self):
        self.temp_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.store = Store(self.temp_dir)
        self.metrics = DisplayMetrics(
            resolution=(1920, 1080),
            monitors=[{'id': 0, 'left': 0, 'top': 0, 'right': 1920, 'bottom': 1080, 'is_primary': True}],
            scale_factor=1.0,
            grid_spacing=(100, 100),
            auto_arrange=False,
            align_to_grid=True,
        )


class DesktopIconsCoreTests(DesktopIconsFixture):
    def setUp(self):
        super().setUp()
        self.test_icons = [
            DesktopIcon('icon_recycle_bin_system', '回收站', 'system', 20, 20),
            DesktopIcon('icon_calculator_shortcut', '计算器', 'shortcut', 20, 120),
            DesktopIcon('icon_paint_shortcut', '画图', 'shortcut', 20, 220),
            DesktopIcon('icon_notes_file', 'notes.txt', 'file', 20, 320),
        ]
        self.backend = FakeDesktopIconsBackend(icons=self.test_icons, metrics=self.metrics)
        self.manager = DesktopIconsManager(
            store=self.store,
            character_id='peter',
            backend=self.backend,
        )

    def test_generate_icon_id_slugification_and_deduplication(self):
        seen = set()
        id1 = generate_icon_id('Visual Studio Code', 'shortcut', seen)
        id2 = generate_icon_id('Visual Studio Code', 'shortcut', seen)
        id3 = generate_icon_id('123 App', 'file', seen)

        self.assertEqual(id1, 'visual_studio_code_shortcut')
        self.assertEqual(id2, 'visual_studio_code_shortcut_1')
        self.assertTrue(id3.startswith('item_'))

    def test_read_desktop_returns_metrics_and_icons(self):
        data = self.manager.read_desktop()
        self.assertEqual(data['count'], 4)
        self.assertEqual(data['metrics']['resolution'], [1920, 1080])
        self.assertFalse(data['metrics']['auto_arrange'])
        icon_ids = [i['icon_id'] for i in data['icons']]
        self.assertIn('icon_recycle_bin_system', icon_ids)
        self.assertIn('icon_calculator_shortcut', icon_ids)

    def test_validate_layout_plan_rejects_overlaps(self):
        # Overlapping two proposed moves
        moves = [
            {'icon_id': 'icon_calculator_shortcut', 'x': 200, 'y': 200},
            {'icon_id': 'icon_paint_shortcut', 'x': 210, 'y': 210},
        ]
        ok, reason = validate_layout_plan(self.test_icons, moves, self.metrics)
        self.assertFalse(ok)
        self.assertIn('重叠', reason)

        # Overlapping proposed move with an unmoved icon ('icon_recycle_bin_system' is at 20, 20)
        moves_unmoved_conflict = [
            {'icon_id': 'icon_calculator_shortcut', 'x': 25, 'y': 25},
        ]
        ok_unmoved, reason_unmoved = validate_layout_plan(self.test_icons, moves_unmoved_conflict, self.metrics)
        self.assertFalse(ok_unmoved)
        self.assertIn('重叠', reason_unmoved)

    def test_validate_layout_plan_rejects_auto_arrange(self):
        metrics_auto = DisplayMetrics(
            resolution=(1920, 1080),
            monitors=[{'id': 0, 'left': 0, 'top': 0, 'right': 1920, 'bottom': 1080, 'is_primary': True}],
            auto_arrange=True,
        )
        moves = [{'icon_id': 'icon_calculator_shortcut', 'x': 200, 'y': 200}]
        ok, reason = validate_layout_plan(self.test_icons, moves, metrics_auto)
        self.assertFalse(ok)
        self.assertIn('自动排列', reason)

    def test_take_snapshot_and_list_snapshots(self):
        self.assertEqual(self.manager.list_snapshots(limit=1), [])
        snap = self.manager.take_snapshot(trigger='test')
        self.assertTrue(snap['snapshot_id'].startswith('snap-'))
        self.assertEqual(snap['icon_count'], 4)
        self.assertEqual(snap['trigger'], 'test')

        snaps = self.manager.list_snapshots()
        self.assertEqual(len(snaps), 1)
        self.assertEqual(snaps[0]['snapshot_id'], snap['snapshot_id'])

        second = self.manager.take_snapshot(trigger='second')
        restarted = DesktopIconsManager(store=Store(self.temp_dir), character_id='peter',
                                        backend=self.backend)
        latest, = restarted.list_snapshots(limit=1)
        self.assertEqual(latest['snapshot_id'], second['snapshot_id'])
        self.assertEqual([item['snapshot_id'] for item in restarted.list_snapshots()],
                         [second['snapshot_id'], snap['snapshot_id']])
        from veil.windows.desktop_icons import DesktopIconsError
        empty_mgr = DesktopIconsManager(store=Store(self.temp_dir + '/empty'),
                                        character_id='peter', backend=FakeDesktopIconsBackend(icons=[self.test_icons[0]], metrics=self.metrics))
        with self.assertRaises(DesktopIconsError):
            empty_mgr.take_snapshot(icons=[])
        self.assertEqual(empty_mgr.list_snapshots(), [])
        before_pos = (self.test_icons[0].x, self.test_icons[0].y)
        arranged = empty_mgr.arrange_icons([{'icon_id': self.test_icons[0].icon_id, 'x': 300, 'y': 300}])
        saved, = empty_mgr.list_snapshots(limit=1)
        self.assertEqual(saved['snapshot_id'], arranged['snapshot_id'])
        self.assertEqual((saved['icons'][0]['x'], saved['icons'][0]['y']), before_pos)

    def test_arrange_icons_interrupted_by_user_input(self):
        moves = [
            {'icon_id': 'icon_calculator_shortcut', 'x': 600, 'y': 100},
            {'icon_id': 'icon_paint_shortcut', 'x': 600, 'y': 220},
        ]
        # Interrupt immediately
        with self.assertRaises(DesktopIconsPaused):
            self.manager.arrange_icons(moves, should_stop=lambda: True)

    def test_validate_layout_plan_rejects_non_integers(self):
        moves_float = [{'icon_id': 'icon_calculator_shortcut', 'x': 200.5, 'y': 200}]
        ok, reason = validate_layout_plan(self.test_icons, moves_float, self.metrics)
        self.assertFalse(ok)
        self.assertIn('坐标必须为整数', reason)

        moves_bool = [{'icon_id': 'icon_calculator_shortcut', 'x': True, 'y': 200}]
        ok_b, reason_b = validate_layout_plan(self.test_icons, moves_bool, self.metrics)
        self.assertFalse(ok_b)
        self.assertIn('坐标必须为整数', reason_b)

    def test_restore_skips_blocked_chain_but_allows_a_swap(self):
        self.manager.take_snapshot()
        a, b, c, d = (icon.icon_id for icon in self.test_icons)
        self.backend.set_icon_positions([(a, 20, 120), (b, 20, 420), (c, 20, 320), (d, 20, 220)])
        self.backend.icons['new'] = DesktopIcon('new', 'Added', 'file', 20, 20)

        result = self.manager.restore_snapshot()
        self.assertEqual(result['status'], 'partial')
        self.assertEqual({r['icon_id'] for r in result['skipped_conflicts']}, {a, b})
        self.assertEqual({icon.icon_id: icon.y for icon in self.backend.get_icons()},
                         {a: 120, b: 420, c: 220, d: 320, 'new': 20})

    def test_restore_snapshot_handles_unmatched_or_new_icons(self):
        # Take snapshot of 4 icons
        snap = self.manager.take_snapshot()

        # Remove notes.txt and add a new game shortcut that CONFLICTS with recycle bin at (20, 20)
        del self.backend.icons['icon_notes_file']
        self.backend.icons['icon_game_shortcut'] = DesktopIcon('icon_game_shortcut', '游戏', 'shortcut', 20, 20)

        # Restore
        res = self.manager.restore_snapshot(snapshot_id=snap['snapshot_id'])
        self.assertEqual(res['status'], 'partial')
        # notes.txt is unmatched
        self.assertIn('notes.txt', res['unmatched'])
        # recycle bin target (20, 20) conflicted with new game icon and was skipped safely
        self.assertEqual(len(res['skipped_conflicts']), 1)
        self.assertEqual(res['skipped_conflicts'][0]['icon_id'], 'icon_recycle_bin_system')
        # Calculator and paint were restored
        self.assertEqual(res['restored_count'], 2)
        # New icon at (20, 20) was preserved untouched without overlap
        self.assertIn('icon_game_shortcut', self.backend.icons)
        self.assertEqual((self.backend.icons['icon_game_shortcut'].x, self.backend.icons['icon_game_shortcut'].y), (20, 20))




class DesktopIconsObstructionTests(unittest.TestCase):
    def test_organizer_overlay_is_reported_not_claimed_as_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = FakeDesktopIconsBackend(
                [DesktopIcon('icon_calculator_shortcut', '计算器', 'shortcut', 20, 20)],
                DisplayMetrics((1920, 1080), [dict(left=0, top=0, right=1920, bottom=1080)]),
                obstructions=['检测到桌面整理软件正在运行：desktopmgr.exe。'])
            manager = DesktopIconsManager(store=Store(tmp), character_id='peter', backend=backend)
            result = manager.arrange_icons([{'icon_id': 'icon_calculator_shortcut', 'x': 500, 'y': 100}])
        self.assertFalse(result['verified'])
        self.assertFalse(result['visible_on_screen'])
        self.assertIn('desktopmgr.exe', result['obstructions'][0])
        self.assertIn('看不到', result['note'])


class DesktopIconsComReleaseTests(unittest.TestCase):
    def test_items_returns_list_and_drops_com_references_on_error(self):
        import sys
        import types
        from unittest.mock import patch

        from veil.windows.desktop_icons import Win32DesktopIconsBackend

        class FakeShell:
            @staticmethod
            def SHGetDesktopFolder():
                return SimpleDesktop()

        class SimpleDesktop:
            def GetDisplayNameOf(self, _pidls, _flags):
                return 'notes.txt'

        class FakeFolder:
            def ItemCount(self, _flags):
                return 2

            def Item(self, idx):
                if idx == 1:
                    raise RuntimeError('com boom')
                return f'pidl-{idx}'

        class FakeShellCon:
            SVGIO_ALLVIEW = 1
            SHGDN_NORMAL = 0

        fake_shell_pkg = types.ModuleType('win32com.shell')
        fake_shell_pkg.shell = FakeShell
        fake_shell_pkg.shellcon = FakeShellCon
        fake_win32com = types.ModuleType('win32com')
        fake_win32com.shell = fake_shell_pkg

        backend = Win32DesktopIconsBackend.__new__(Win32DesktopIconsBackend)
        with patch.dict(sys.modules, {'win32com': fake_win32com, 'win32com.shell': fake_shell_pkg}):
            with self.assertRaisesRegex(RuntimeError, 'com boom'):
                backend._items(FakeFolder())

            class OkFolder:
                def ItemCount(self, _flags):
                    return 1

                def Item(self, idx):
                    return f'pidl-{idx}'

            result = backend._items(OkFolder())
        self.assertIsInstance(result, list)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][1], 'notes.txt')


if __name__ == '__main__':
    unittest.main()
