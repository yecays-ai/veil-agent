"""Tests for desktop tidy closure: fixed-plan approval, large file move, conflict-safe revert, and icon order."""
import os
from pathlib import Path
import tempfile
import unittest

from veil.tools.desktop_tidy import DesktopTidyTools
from veil.tools.tool_groups import ALWAYS_ON, group_of


class FakeIconManager:
    def __init__(self, *, fail_restore=None, order_log=None):
        self.fail_restore = fail_restore
        self.order_log = order_log if order_log is not None else []
        self.taken = []
        self.restored = []

    def take_snapshot(self, trigger='desktop_tidy'):
        snap_id = f'snap-test-{len(self.taken) + 1}'
        self.taken.append((trigger, snap_id))
        self.order_log.append(('take_snapshot', snap_id))
        return {'snapshot_id': snap_id}

    def restore_snapshot(self, snapshot_id=None, should_stop=None):
        self.order_log.append(('restore_snapshot', snapshot_id))
        if self.fail_restore is not None:
            raise self.fail_restore
        self.restored.append(snapshot_id)
        return {
            'status': 'success',
            'snapshot_id': snapshot_id,
            'restored_count': 2,
            'skipped_conflicts': [],
            'unmatched': [],
            'message': '已恢复 2 个图标位置。',
        }


class DesktopTidyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.desktop = self.root / 'Desktop'
        self.desktop.mkdir()
        self.runs_path = self.root / 'data' / 'peter' / 'desktop_tidy_runs.jsonl'
        self.trash_root = self.root / 'data' / 'peter' / 'desktop_tidy_trash'

    def _make_tools(self, icon_mgr=None):
        return DesktopTidyTools(
            True,
            folder_for=lambda name: self.desktop if name == 'desktop' else None,
            runs_path=self.runs_path,
            trash_root=self.trash_root,
            icon_manager_for=(lambda: icon_mgr) if icon_mgr is not None else None,
        )

    def test_native_composition_and_publish_use_real_folder_guards(self):
        import json
        from veil.tools.desktop_files import DesktopFileReadTools, DesktopFileTools
        from veil.tools.desktop_tidy import windows_file_tools
        from veil.tools.tools_agent import FilesystemTools, permitted_tools

        docs = self.root / 'Documents'
        docs.mkdir()
        roots = {'desktop': self.desktop, 'documents': docs}
        own = DesktopFileTools(True, folder_for=roots.get)
        own.bind_own_work(self.root / 'owned.json', self.root / 'versions', lambda: self.trash_root)
        read = DesktopFileReadTools(True, folder_for=roots.get, platform_enabled=True)
        tidy = self._make_tools()
        fs = FilesystemTools.__new__(FilesystemTools)
        fs.desktop_file_reads, fs.desktop_files, fs.desktop_tidy = read, own, tidy
        fs.tools = windows_file_tools(own, read, tidy)
        schemas = permitted_tools(fs.tools)
        offered = {schema['function']['name'] for schema in schemas}
        self.assertIn('windows_files', offered)
        from veil.tools.tool_groups import BUDGET
        self.assertLessEqual(len(json.dumps(next(s for s in schemas if s['function']['name'] == 'windows_files')).encode()),
                             BUDGET['tool'])
        self.assertEqual(offered, {'windows_files', 'desktop_read_image'})
        (self.desktop / 'old.txt').write_text('old original')
        (self.desktop / 'other.txt').write_text('preserve')
        prompts = []
        def approve(prompt):
            prompts.append(prompt)
            return 'y'

        result, state, summary = fs.invoke('windows_files', {
            'folder': 'desktop', 'list': '',
            'create': [{'path': 'new-note.txt', 'content': 'Native output'}],
            'moves': [{'source': 'old.txt', 'action': 'trash'}],
        }, approve)
        self.assertEqual(state, '成功', result)
        self.assertIn('tidy-', summary)
        self.assertEqual([step['action'] for step in json.loads(result)], ['list', 'create', 'moves'])
        self.assertEqual((self.desktop / 'new-note.txt').read_text(), 'Native output')
        self.assertFalse((self.desktop / 'old.txt').exists())
        self.assertEqual((self.desktop / 'other.txt').read_text(), 'preserve')
        self.assertEqual(len(prompts), 1)
        self.assertIn('old.txt', prompts[0])
        self.assertNotIn('other.txt', prompts[0])
        result, state, _ = fs.invoke('windows_files', {'create': [
            {'path': 'first.txt', 'content': 'first'},
            {'path': 'invalid.txt', 'content': chr(0xD800)},
            {'path': 'last.txt', 'content': 'last'},
        ]})
        self.assertEqual(state, '部分完成', result)
        self.assertEqual([step['state'] for step in json.loads(result)], ['成功', '被拒绝', '成功'])
        self.assertTrue((self.desktop / 'first.txt').exists())
        self.assertFalse((self.desktop / 'invalid.txt').exists())
        self.assertTrue((self.desktop / 'last.txt').exists())
        artifact = self.root / 'rows.csv'
        artifact.write_bytes(b'sku,total\nS01,1521\n')
        fs.read_workspace_input = lambda filename, limit: (artifact, artifact.read_bytes())
        result, state, _ = fs.invoke('windows_files', {'folder': 'documents',
            'publish': [{'source': 'lab/rows.csv', 'path': 'Orders/rows.csv'}]}, approve)
        self.assertEqual(state, '成功', result)
        self.assertEqual((docs / 'Orders/rows.csv').read_bytes(), artifact.read_bytes())
        self.assertEqual(len(prompts), 1)
        denied = ('../outside.csv', 'Orders/rows.csv', 'private-key.csv')
        for path in denied:
            result, state, _ = fs.invoke('windows_files', {'folder': 'documents',
                'publish': [{'source': 'lab/rows.csv', 'path': path}]}, approve)
            self.assertEqual(state, '被拒绝', result)
        run = tidy.list_runs()[0]
        self.assertEqual(fs.invoke('windows_files', {'undo': run['tidy_id']})[1], '成功')
        self.assertEqual((self.desktop / 'old.txt').read_text(), 'old original')
        result, state, _ = fs.invoke('windows_files', {'moves': [
            {'source': 'new-note.txt', 'action': 'trash'}]}, approve)
        self.assertEqual(state, '成功', result)
        self.assertFalse((self.desktop / 'new-note.txt').exists())
        self.assertEqual(len(prompts), 1)

    def test_fixed_plan_approval_ignores_newly_added_file_and_preserves_large_file(self):
        # Create a 1.5MB file (> 512KB old lab/trash limit) with explicit mtime
        big_img = self.desktop / 'big_photo.png'
        payload = b'PNGDATA!' * (200 * 1024)  # ~1.6 MB
        big_img.write_bytes(payload)
        target_mtime = 1700000000
        os.utime(big_img, (target_mtime, target_mtime))

        old_zip = self.desktop / 'old_installer.zip'
        old_zip.write_bytes(b'ZIPDATA')

        prompts = []

        def approve_and_add_new_file(prompt):
            prompts.append(prompt)
            # Simulate a new file appearing on Desktop right during approval
            (self.desktop / 'surprise_new.png').write_bytes(b'NEW')
            return 'y'

        tools = self._make_tools()
        text, state, _ = tools.apply(
            {
                'folder': 'desktop',
                'summary': '归类大图与清理旧包',
                'moves': [
                    {'source': 'big_photo.png', 'action': 'move', 'destination': '截图/big_photo.png'},
                    {'source': 'old_installer.zip', 'action': 'trash'},
                ],
            },
            approval=approve_and_add_new_file,
        )

        self.assertEqual(state, '成功', text)
        self.assertEqual(len(prompts), 1)
        self.assertIn('big_photo.png -> 截图/big_photo.png', prompts[0])
        self.assertIn('old_installer.zip', prompts[0])

        # Fixed plan executed; large file moved intact with mtime preserved
        moved_big = self.desktop / '截图' / 'big_photo.png'
        self.assertTrue(moved_big.exists())
        self.assertFalse(big_img.exists())
        self.assertEqual(moved_big.read_bytes(), payload)
        self.assertEqual(int(moved_big.stat().st_mtime), target_mtime)

        # Trashed file moved out of desktop into revertible trash
        self.assertFalse(old_zip.exists())
        runs = tools.list_runs()
        self.assertEqual(len(runs), 1)
        self.assertEqual(len(runs[0]['moved']), 2)
        trash_entry = [m for m in runs[0]['moved'] if m['action'] == 'trash'][0]
        self.assertTrue(Path(trash_entry['trash_path']).exists())

        # Newly added file during approval was NEVER touched
        self.assertTrue((self.desktop / 'surprise_new.png').exists())

    def test_denied_approval_touches_nothing(self):
        note = self.desktop / 'todo.txt'
        note.write_text('hello', encoding='utf-8')
        tools = self._make_tools()

        _text, state, _ = tools.apply(
            {'moves': [{'source': 'todo.txt', 'destination': '文档/todo.txt'}]},
            approval=lambda _prompt: 'n',
        )
        self.assertEqual(state, '被拒绝')
        self.assertTrue(note.exists())
        self.assertFalse((self.desktop / '文档' / 'todo.txt').exists())

    def test_sensitive_and_escape_paths_rejected_without_asking(self):
        (self.desktop / '.env').write_text('SECRET=1', encoding='utf-8')
        (self.desktop / 'my_api_key.txt').write_text('KEY=1', encoding='utf-8')
        asked = []
        tools = self._make_tools()

        for bad in ('.env', 'my_api_key.txt', '../outside.txt'):
            _text, state, _ = tools.apply(
                {'moves': [{'source': bad, 'action': 'trash'}]},
                approval=lambda p: (asked.append(p), 'y')[1],
            )
            self.assertEqual(state, '被拒绝')
        self.assertEqual(asked, [])

    def test_revert_restores_files_before_icons_and_never_overwrites_conflict(self):
        a = self.desktop / 'a.png'
        b = self.desktop / 'b.png'
        a.write_bytes(b'OLD-A')
        b.write_bytes(b'OLD-B')

        order_log = []
        icon_mgr = FakeIconManager(order_log=order_log)
        tools = self._make_tools(icon_mgr=icon_mgr)

        _text, state, _ = tools.apply(
            {
                'summary': '整理两张图',
                'moves': [
                    {'source': 'a.png', 'destination': '图片/a.png'},
                    {'source': 'b.png', 'destination': '图片/b.png'},
                ],
            },
            approval=lambda _p: 'y',
        )
        self.assertEqual(state, '成功')

        # Put a brand new file at a.png's original location to trigger conflict
        a.write_bytes(b'NEW-A-DO-NOT-OVERWRITE')

        # Record when file restore happens relative to icon restore
        orig_restore = icon_mgr.restore_snapshot

        def checked_restore(snapshot_id=None, should_stop=None):
            # By the time icons are restored, b.png MUST already be back on Desktop
            self.assertTrue(b.exists(), 'files must be restored BEFORE icons')
            return orig_restore(snapshot_id=snapshot_id, should_stop=should_stop)

        icon_mgr.restore_snapshot = checked_restore

        revert_text, revert_state, _ = tools.revert()
        # Must NOT report full success when an original-path conflict prevented restoring a file
        self.assertEqual(revert_state, '部分撤回', revert_text)

        # b.png restored, a.png NOT overwritten, old a.png still preserved in 图片/a.png
        self.assertTrue(b.exists())
        self.assertEqual(b.read_bytes(), b'OLD-B')
        self.assertEqual(a.read_bytes(), b'NEW-A-DO-NOT-OVERWRITE')
        self.assertTrue((self.desktop / '图片' / 'a.png').exists())
        self.assertEqual((self.desktop / '图片' / 'a.png').read_bytes(), b'OLD-A')

        # Report the conflict without replaying any old icon positions yet.
        self.assertIn('原位置已有新文件，未覆盖', revert_text)
        self.assertIn('a.png', revert_text)
        self.assertEqual(icon_mgr.restored, [])
        a.unlink()
        self.assertEqual(tools.revert()[1], '成功')
        self.assertEqual(icon_mgr.restored, ['snap-test-1'])
        self.assertEqual(tools.revert()[1], '成功')
        self.assertEqual(icon_mgr.restored, ['snap-test-1'])

    def test_revert_handles_auto_arrange_icon_error_gracefully(self):
        f = self.desktop / 'doc.txt'
        f.write_text('ok', encoding='utf-8')
        icon_mgr = FakeIconManager(fail_restore=RuntimeError('Windows 桌面开启了自动排列图标'))
        tools = self._make_tools(icon_mgr=icon_mgr)

        _, state, _ = tools.apply(
            {'moves': [{'source': 'doc.txt', 'destination': '文档/doc.txt'}]},
            approval=lambda _p: 'y',
        )
        self.assertEqual(state, '成功')

        revert_text, revert_state, _ = tools.revert()
        self.assertEqual(revert_state, '部分撤回')
        self.assertTrue(f.exists())
        self.assertIn('自动排列', revert_text)
        icon_mgr.fail_restore = None
        self.assertEqual(self._make_tools(icon_mgr=icon_mgr).revert()[1], '成功')
        self.assertEqual(icon_mgr.restored, ['snap-test-1'])

    def test_desktop_discovery_is_direct_and_actions_remain_discoverable(self):
        self.assertIn('desktop_list', ALWAYS_ON)
        for name in ('desktop_find_file', 'desktop_tidy_apply', 'desktop_tidy_revert'):
            self.assertEqual(group_of(name), 'desktop_files')
        for name in ('desktop_icons_read', 'desktop_icons_arrange', 'desktop_icons_restore'):
            self.assertEqual(group_of(name), 'desktop_control')

    def test_plan_over_25_items_rejected_and_25_items_fully_shown_in_prompt(self):
        moves = []
        for i in range(1, 27):
            name = f'file_{i:02d}.txt'
            (self.desktop / name).write_text(f'body-{i}', encoding='utf-8')
            moves.append({'source': name, 'destination': f'归类/{name}'})

        asked = []
        tools = self._make_tools()
        # 26 items must be rejected before asking
        _t, state, _ = tools.apply({'moves': moves}, approval=lambda p: (asked.append(p), 'y')[1])
        self.assertEqual(state, '被拒绝')
        self.assertEqual(asked, [])

        # 25 items must show EVERY single item in the approval prompt with zero truncation
        _t, state, _ = tools.apply({'moves': moves[:25]}, approval=lambda p: (asked.append(p), 'n')[1])
        self.assertEqual(state, '被拒绝')
        self.assertEqual(len(asked), 1)
        for i in range(1, 26):
            self.assertIn(f'file_{i:02d}.txt -> 归类/file_{i:02d}.txt', asked[0])
        self.assertNotIn('其余', asked[0])

    def test_directory_source_is_rejected_without_asking(self):
        sub = self.desktop / 'my_folder'
        sub.mkdir()
        (sub / 'a.txt').write_text('a', encoding='utf-8')
        asked = []
        tools = self._make_tools()
        text, state, _ = tools.apply(
            {'moves': [{'source': 'my_folder', 'destination': 'archive/my_folder'}]},
            approval=lambda p: (asked.append(p), 'y')[1],
        )
        self.assertEqual(state, '被拒绝')
        self.assertIn('目录', text)
        self.assertEqual(asked, [])

    def test_toctou_modified_file_during_approval_is_skipped(self):
        f = self.desktop / 'changing.txt'
        f.write_text('original', encoding='utf-8')

        def approve_and_mutate(_prompt):
            f.write_text('completely-different-content-after-approval', encoding='utf-8')
            return 'y'

        tools = self._make_tools()
        text, state, _ = tools.apply(
            {'moves': [{'source': 'changing.txt', 'destination': '文档/changing.txt'}]},
            approval=approve_and_mutate,
        )
        self.assertEqual(state, '出错')
        self.assertIn('已变化', text)
        self.assertTrue(f.exists())
        self.assertFalse((self.desktop / '文档' / 'changing.txt').exists())

    def test_write_ahead_persists_before_move_and_reopen_reverts_moved_file(self):
        f1 = self.desktop / 'one.txt'
        f2 = self.desktop / 'two.txt'
        f1.write_text('ORIGINAL-ONE', encoding='utf-8')
        f2.write_text('ORIGINAL-TWO', encoding='utf-8')

        tools = self._make_tools()

        # Case 1: initial write-ahead save fails -> zero files touched, explicit error
        def fail_always(_rows):
            raise OSError('disk full')

        tools.executor.save_runs = fail_always
        text, state, _ = tools.apply(
            {'moves': [{'source': 'one.txt', 'destination': 'a/one.txt'}]},
            approval=lambda _p: 'y',
        )
        self.assertEqual(state, '出错')
        self.assertIn('无法保存操作记录', text)
        self.assertTrue(f1.exists())

        # Case 2: initial write-ahead succeeds, save after 1st move fails ->
        # stops before 2nd move, then a fresh reopened instance truly reverts the 1st file!
        tools2 = self._make_tools()
        real_save = tools2.executor.save_runs
        calls = {'n': 0}

        def fail_on_second(rows):
            calls['n'] += 1
            if calls['n'] >= 2:
                raise OSError('io error mid-run')
            return real_save(rows)

        tools2.executor.save_runs = fail_on_second
        text2, state2, _ = tools2.apply(
            {
                'moves': [
                    {'source': 'one.txt', 'destination': 'a/one.txt'},
                    {'source': 'two.txt', 'destination': 'a/two.txt'},
                ],
            },
            approval=lambda _p: 'y',
        )
        self.assertEqual(state2, '出错')
        self.assertIn('记录保存失败', text2)
        self.assertFalse(f1.exists())
        self.assertTrue((self.desktop / 'a' / 'one.txt').exists())
        self.assertTrue(f2.exists())  # stopped before 2nd file

        # Simulate reopening after crash/restart with a brand-new instance
        reopened = self._make_tools()
        # Disk WAL has status=doing and moved=[] (because the 2nd save failed)
        disk_runs = reopened.list_runs()
        self.assertEqual(len(disk_runs), 1)
        self.assertEqual(disk_runs[0]['status'], 'doing')
        self.assertEqual(disk_runs[0]['moved'], [])

        # Reopen and revert -> one.txt MUST actually come back!
        rev_text, rev_state, _ = reopened.revert()
        self.assertEqual(rev_state, '成功', rev_text)
        self.assertTrue(f1.exists(), 'first moved file must return after crash/reopen revert')
        self.assertEqual(f1.read_text(encoding='utf-8'), 'ORIGINAL-ONE')
        self.assertFalse((self.desktop / 'a' / 'one.txt').exists())
        self.assertTrue(f2.exists())

    def test_crash_reopen_revert_reports_conflict_and_never_overwrites_or_claims_success(self):
        f1 = self.desktop / 'one.txt'
        f1.write_text('OLD-ONE', encoding='utf-8')

        tools = self._make_tools()
        real_save = tools.executor.save_runs
        calls = {'n': 0}

        def fail_after_first_move(rows):
            calls['n'] += 1
            if calls['n'] >= 2:
                raise OSError('save failed after move')
            return real_save(rows)

        tools.executor.save_runs = fail_after_first_move
        _, state, _ = tools.apply(
            {'moves': [{'source': 'one.txt', 'destination': 'a/one.txt'}]},
            approval=lambda _p: 'y',
        )
        self.assertEqual(state, '出错')
        self.assertTrue((self.desktop / 'a' / 'one.txt').exists())

        # A brand-new file is placed at the original path before reopened revert
        f1.write_text('NEW-ONE-DO-NOT-OVERWRITE', encoding='utf-8')

        reopened = self._make_tools()
        rev_text, rev_state, _ = reopened.revert()
        self.assertEqual(rev_state, '部分撤回', rev_text)
        self.assertNotEqual(rev_state, '成功')
        self.assertEqual(f1.read_text(encoding='utf-8'), 'NEW-ONE-DO-NOT-OVERWRITE')
        self.assertEqual((self.desktop / 'a' / 'one.txt').read_text(encoding='utf-8'), 'OLD-ONE')
        self.assertIn('原位置已有新文件，未覆盖', rev_text)

    def test_unrecorded_move_edited_before_reopen_revert_reports_conflict_not_success(self):
        # Case 1: moved on disk, progress save failed (unrecorded), then user edited the moved file.
        # Reopen + revert must NOT silently skip & report full success; must leave in place and report conflict.
        f1 = self.desktop / 'draft.txt'
        f1.write_text('v1-original', encoding='utf-8')

        tools = self._make_tools()
        real_save = tools.executor.save_runs
        calls = {'n': 0}

        def fail_after_first_move(rows):
            calls['n'] += 1
            if calls['n'] >= 2:
                raise OSError('save failed after move')
            return real_save(rows)

        tools.executor.save_runs = fail_after_first_move
        _, state, _ = tools.apply(
            {'moves': [{'source': 'draft.txt', 'destination': '文档/draft.txt'}]},
            approval=lambda _p: 'y',
        )
        self.assertEqual(state, '出错')

        moved_path = self.desktop / '文档' / 'draft.txt'
        self.assertTrue(moved_path.exists())
        # Edit the moved file so its fingerprint no longer matches the original
        moved_path.write_text('v2-edited-after-crash', encoding='utf-8')

        reopened = self._make_tools()
        rev_text, rev_state, _ = reopened.revert()
        self.assertEqual(rev_state, '部分撤回', rev_text)
        self.assertNotEqual(rev_state, '成功')
        self.assertFalse(f1.exists())
        self.assertEqual(moved_path.read_text(encoding='utf-8'), 'v2-edited-after-crash')
        self.assertIn('已被修改或替换', rev_text)

    def test_normal_move_target_replaced_before_revert_leaves_replacement_and_reports_conflict(self):
        # Case 2: normal move succeeded, then target file was replaced by a different file.
        # Revert must NOT move the replacement back to Desktop or claim success.
        f1 = self.desktop / 'photo.png'
        f1.write_bytes(b'ORIGINAL-PHOTO-BYTES')

        tools = self._make_tools()
        _, state, _ = tools.apply(
            {'moves': [{'source': 'photo.png', 'destination': '图片/photo.png'}]},
            approval=lambda _p: 'y',
        )
        self.assertEqual(state, '成功')

        target = self.desktop / '图片' / 'photo.png'
        self.assertTrue(target.exists())
        # Replace target with a completely different file
        target.unlink()
        target.write_bytes(b'DIFFERENT-REPLACEMENT-FILE-BYTES')

        rev_text, rev_state, _ = tools.revert()
        self.assertEqual(rev_state, '部分撤回', rev_text)
        self.assertNotEqual(rev_state, '成功')
        self.assertFalse(f1.exists(), 'replacement file must NOT be moved back to Desktop')
        self.assertEqual(target.read_bytes(), b'DIFFERENT-REPLACEMENT-FILE-BYTES')
        self.assertIn('已被修改或替换', rev_text)

    def test_junction_introduced_during_approval_blocks_apply_move(self):
        import subprocess

        outside = self.root / 'OutsideTarget'
        outside.mkdir()
        f = self.desktop / 'photo_move.txt'
        f.write_text('KEEP-INSIDE', encoding='utf-8')
        dst_dir = self.desktop / '分类'

        def approve_and_swap_junction(_prompt):
            if os.name == 'nt':
                subprocess.run(
                    ['cmd', '/c', 'mklink', '/J', str(dst_dir), str(outside)],
                    check=True,
                    capture_output=True,
                )
            else:
                os.symlink(outside, dst_dir)
            return 'y'

        tools = self._make_tools()
        text, state, _ = tools.apply(
            {'moves': [{'source': 'photo_move.txt', 'destination': '分类/photo_move.txt'}]},
            approval=approve_and_swap_junction,
        )
        self.assertEqual(state, '出错', text)
        self.assertIn('目录边界校验未通过', text)
        self.assertTrue(f.exists(), 'file must stay at original path when target dir becomes a junction')
        self.assertFalse((outside / 'photo_move.txt').exists(), 'file must never escape into junction target')

    def test_junction_introduced_before_revert_blocks_restore_and_reports_partial(self):
        import subprocess

        outside = self.root / 'OutsideRestore'
        outside.mkdir()
        sub = self.desktop / '原目录'
        sub.mkdir()
        f = sub / 'item.txt'
        f.write_text('ORIG', encoding='utf-8')

        tools = self._make_tools()
        _, state, _ = tools.apply(
            {'moves': [{'source': '原目录/item.txt', 'destination': '新目录/item.txt'}]},
            approval=lambda _p: 'y',
        )
        self.assertEqual(state, '成功')
        self.assertTrue((self.desktop / '新目录' / 'item.txt').exists())

        # Replace the original parent directory with a Windows junction pointing outside
        sub.rmdir()
        if os.name == 'nt':
            subprocess.run(
                ['cmd', '/c', 'mklink', '/J', str(sub), str(outside)],
                check=True,
                capture_output=True,
            )
        else:
            os.symlink(outside, sub)

        rev_text, rev_state, _ = tools.revert()
        self.assertEqual(rev_state, '部分撤回', rev_text)
        self.assertIn('目录边界校验未通过', rev_text)
        self.assertTrue((self.desktop / '新目录' / 'item.txt').exists())
        self.assertFalse((outside / 'item.txt').exists(), 'revert must never write outside via junction')

    def test_cross_volume_move_stops_in_place_without_copy_delete(self):
        import errno
        from unittest.mock import patch

        f = self.desktop / 'stay.txt'
        f.write_text('STAY-HERE', encoding='utf-8')
        tools = self._make_tools()

        with patch('veil.tools.file_batch.os.rename', side_effect=OSError(errno.EXDEV, 'Cross-device link')):
            text, state, _ = tools.apply(
                {'moves': [{'source': 'stay.txt', 'destination': 'sub/stay.txt'}]},
                approval=lambda _p: 'y',
            )
        self.assertEqual(state, '出错')
        self.assertIn('跨盘移动不支持', text)
        self.assertTrue(f.exists())
        self.assertEqual(f.read_text(encoding='utf-8'), 'STAY-HERE')
        self.assertFalse((self.desktop / 'sub' / 'stay.txt').exists())

    def test_skipped_item_does_not_block_revert_or_prune_preexisting_folder(self):
        folder = self.desktop / 'existing'
        folder.mkdir()
        (self.desktop / 'a.txt').write_text('a')
        (self.desktop / 'b.txt').write_text('b')
        (self.desktop / 'occupied.txt').write_text('unrelated')
        tools = self._make_tools()
        self.assertEqual(tools.apply({'summary': 'line\u2028separator', 'moves': [
            {'source': 'a.txt', 'destination': 'existing/a.txt'},
            {'source': 'b.txt', 'destination': 'occupied.txt'},
        ]}, approval=lambda _: 'y')[1], '成功')
        reopened = self._make_tools()
        run, = reopened.list_runs()
        self.assertEqual(run['summary'], 'line\u2028separator')
        (self.desktop / 'b.txt').write_text('user edited the skipped file')
        self.assertEqual(reopened.revert()[1], '成功')
        self.assertTrue(folder.is_dir())
        self.assertEqual(list(folder.iterdir()), [])
        self.assertEqual((self.desktop / 'a.txt').read_text(), 'a')
        self.assertEqual((self.desktop / 'occupied.txt').read_text(), 'unrelated')

    def test_reopen_revert_reports_missing_unrecorded_move(self):
        from unittest.mock import patch
        src = self.desktop / 'a.txt'
        src.write_text('original')
        tools = self._make_tools()
        save = tools.executor.save_runs
        def stop_after_wal(rows):
            if not rows[-1]['moved']:
                return save(rows)
            raise OSError('write failed')

        with patch.object(tools.executor, 'save_runs', side_effect=stop_after_wal):
            self.assertEqual(tools.apply({'moves': [
                {'source': 'a.txt', 'destination': 'box/a.txt'},
            ]}, approval=lambda _: 'y')[1], '出错')
        (self.desktop / 'box' / 'a.txt').rename(self.desktop / 'moved-again.txt')
        reopened = self._make_tools()
        self.assertEqual(reopened.revert()[1], '部分撤回')
        self.assertEqual((self.desktop / 'moved-again.txt').read_text(), 'original')

    def test_reopen_revert_reconciles_file_restored_before_write_failed(self):
        from unittest.mock import patch
        src = self.desktop / 'a.txt'
        src.write_text('original')
        tools = self._make_tools()
        self.assertEqual(tools.apply({'moves': [
            {'source': 'a.txt', 'destination': 'box/a.txt'},
        ]}, approval=lambda _: 'y')[1], '成功')
        with patch.object(tools.executor, 'save_runs', side_effect=OSError('write failed')):
            self.assertEqual(tools.revert()[1], '出错')
        reopened = self._make_tools()
        self.assertEqual(reopened.revert()[1], '成功')
        self.assertEqual(src.read_text(), 'original')
        self.assertTrue(reopened.list_runs()[0]['moved'][0]['restored'])

    def test_filesystem_tools_binds_real_desktop_icons_manager(self):
        from veil.core.veil_agent import Store, load_character
        from veil.tools.tools_agent import FilesystemTools

        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('Test persona.', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text(
            'name = "Test"\n'
            'provider = "fake"\n'
            'persona = "persona/test.md"\n'
            'max_output_tokens = 50\n'
            '[providers.fake]\n'
            'model = "fake-model"\n'
            'base_url = "https://example.invalid/v1"\n'
            'api_key_env = "FAKE_KEY"\n'
            'max_input_tokens = 6000\n'
            'input_cny_per_million = "2"\n'
            'cached_input_cny_per_million = "1"\n'
            'output_cny_per_million = "8"\n'
            '[tools]\n'
            'enabled = true\n'
            '[desktop_file_read]\n'
            'enabled = true\n',
            encoding='utf-8',
        )
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        fs_tools = FilesystemTools(self.root, cfg, store)
        self.assertFalse(fs_tools.desktop_tidy.enabled)  # Read-only config must not expose file moves.
        self.assertIsNotNone(fs_tools.windows_interaction_tools.desktop_icons_manager)
        self.assertIs(
            fs_tools.desktop_tidy._icon_manager(),
            fs_tools.windows_interaction_tools.desktop_icons_manager,
        )


if __name__ == '__main__':
    unittest.main()
