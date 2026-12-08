import os
import tempfile
import unittest
from pathlib import Path
from io import BytesIO
from unittest.mock import patch

from veil.tools.desktop_files import MAX_CREATE_BYTES, DesktopFileTools
from veil.tools.tools_agent import tool_policy


class DesktopFileToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name in ('Desktop', 'Documents', 'Pictures'):
            (self.root / name).mkdir()
        self.tools = DesktopFileTools(True, folder_for=lambda name: self.root / name.capitalize())

    def create(self, path, content='hi', folder='desktop'):
        return self.tools.invoke('desktop_create_file', {'folder': folder, 'path': path, 'content': content})

    def test_creates_new_files_and_folders_without_approval(self):
        result, state, summary = self.create('raccoon/plan.md', '# Plan\n你好')
        self.assertEqual(state, '成功', result)
        self.assertEqual((self.root / 'Desktop' / 'raccoon' / 'plan.md').read_text(encoding='utf-8'), '# Plan\n你好')
        self.assertEqual(summary, 'desktop/raccoon/plan.md')
        result, state, _ = self.create('art.svg', '<svg/>', folder='pictures')
        self.assertEqual(state, '成功', result)
        self.assertEqual(tool_policy('desktop_create_file'), 'desktop_create')

    def test_never_overwrites_an_existing_file(self):
        mine = self.root / 'Documents' / 'diary.txt'
        mine.write_text('Lan wrote this', encoding='utf-8')
        result, state, _ = self.create('diary.txt', 'replaced', folder='documents')
        self.assertEqual(state, '被拒绝')
        self.assertIn('already exists', result)
        self.assertEqual(mine.read_text(encoding='utf-8'), 'Lan wrote this')

    def test_refuses_escapes_bad_names_and_runnable_types(self):
        for path in ('../escape.txt', 'C:\\Windows\\x.txt', '\\x.txt', 'a/../../x.txt', 'CON.txt',
                     'run.bat', 'run.ps1', 'page.js', 'tool.exe', 'shortcut.lnk', 'noext', 'bad?.txt'):
            result, state, _ = self.create(path)
            self.assertEqual(state, '被拒绝', path)
        self.assertEqual(sorted(p.name for p in self.root.rglob('*')), ['Desktop', 'Documents', 'Pictures'])

    def test_size_limit_per_file(self):
        result, state, _ = self.create('big.txt', 'x' * (MAX_CREATE_BYTES + 1))
        self.assertEqual(state, '被拒绝')
        self.assertFalse((self.root / 'Desktop' / 'big.txt').exists())

    @unittest.skipIf(os.name == 'nt', 'symlink creation needs privileges on Windows')
    def test_does_not_follow_a_linked_folder(self):
        outside = self.root / 'outside'
        outside.mkdir()
        (self.root / 'Desktop' / 'link').symlink_to(outside, target_is_directory=True)
        result, state, _ = self.create('link/x.txt')
        self.assertEqual(state, '被拒绝')
        self.assertEqual(list(outside.iterdir()), [])

    def test_disabled_tool_is_absent(self):
        tools = DesktopFileTools(False)
        self.assertEqual(tools.tools, [])
        self.assertEqual(tools.invoke('desktop_create_file', {})[1], '被拒绝')

    def test_created_formats_are_readable_and_user_edited_files_remain_editable(self):
        from veil.tools.desktop_files import DesktopFileReadTools
        self.tools.bind_own_work(self.root / 'ledger.json', self.root / 'versions', lambda: self.root / 'trash')
        reader = DesktopFileReadTools(True, folder_for=self.tools.folder_for, platform_enabled=True)
        # Emulate the Windows filesystem reporting a stable creation time.
        owner = patch('veil.tools.desktop_files._file_owner', side_effect=lambda s: [s.st_dev, s.st_ino, 42])
        owner.start()
        self.addCleanup(owner.stop)
        for ext, body in [('.json', '{"a": 1}'), ('.csv', 'a,b\n1,2'), ('.html', '<p>hi</p>'), ('.htm', '<p>hello</p>'),
                          ('.xml', '<r/>'), ('.svg', '<svg/>'), ('.css', 'body{}')]:
            _, state, _ = self.create(f'sample{ext}', body)
            self.assertEqual(state, '成功', ext)
            res, rstate, _ = reader.invoke('desktop_read_text_file', {'folder': 'desktop', 'path': f'sample{ext}'})
            self.assertEqual(rstate, '成功', ext)
            self.assertEqual(res, body)
        target = self.root / 'Desktop' / 'sample.json'
        edited = '{"a": 1, "edited_by": "lan"}'
        target.write_text(edited, encoding='utf-8')
        _, rewrite_state, _ = self.tools.invoke('desktop_create_file', {
            'folder': 'desktop', 'path': 'sample.json', 'content': '{"a": 2}', 'replace': True,
        })
        self.assertEqual(rewrite_state, '成功')
        versions = list((self.root / 'versions').rglob('*sample.json'))
        self.assertEqual([p.read_text(encoding='utf-8') for p in versions], [edited])
        _, trash_state, _ = self.tools.invoke('desktop_move_to_trash', {
            'folder': 'desktop', 'path': 'sample.json',
        })
        self.assertEqual(trash_state, '成功')

    def test_replaced_or_oversized_owned_files_are_left_alone(self):
        owner = patch('veil.tools.desktop_files._file_owner', side_effect=lambda s: [s.st_dev, s.st_ino, 42])
        owner.start()
        self.addCleanup(owner.stop)
        self.create('owned.txt')
        path = self.root / 'Desktop' / 'owned.txt'
        path.write_bytes(b'x' * (MAX_CREATE_BYTES + 1))
        args = {'folder': 'desktop', 'path': 'owned.txt'}
        self.assertNotEqual(self.tools.invoke('desktop_move_to_trash', args)[1], '成功')
        self.assertNotEqual(self.tools.invoke('desktop_create_file', {**args, 'content': 'new', 'replace': True})[1], '成功')
        other = path.with_name('lan.txt')
        other.write_text('Lan', encoding='utf-8')
        other.replace(path)
        self.assertEqual(self.tools.invoke('desktop_move_to_trash', args)[1], '被拒绝')
        self.assertEqual(self.tools.invoke('desktop_create_file', {**args, 'content': 'new', 'replace': True})[1], '被拒绝')
        self.assertEqual(path.read_text(encoding='utf-8'), 'Lan')

    def test_config_settings_profile_not_hidden_while_env_and_keys_blocked(self):
        from veil.tools.desktop_files import DesktopFileReadTools
        reader = DesktopFileReadTools(True, folder_for=self.tools.folder_for, platform_enabled=True)
        (self.root / 'Desktop' / 'config.json').write_text('{"ok": true}', encoding='utf-8')
        (self.root / 'Desktop' / 'settings.txt').write_text('theme=dark', encoding='utf-8')
        (self.root / 'Desktop' / 'profile').mkdir()
        (self.root / 'Desktop' / 'profile' / 'bio.py').write_text('x = 1', encoding='utf-8')
        (self.root / 'Desktop' / '.env').write_text('SECRET=1', encoding='utf-8')
        (self.root / 'Desktop' / 'private.key').write_text('KEY', encoding='utf-8')
        (self.root / 'Desktop' / 'service.toml').write_text('api_key = "fake"', encoding='utf-8')
        listing, state, _ = reader.invoke('desktop_list', {'folder': 'desktop'})
        self.assertEqual(state, '成功')
        self.assertIn('config.json', listing)
        self.assertIn('settings.txt', listing)
        self.assertIn('profile', listing)
        self.assertNotIn('.env', listing)
        self.assertNotIn('private.key', listing)
        self.assertNotIn('service.toml', listing)
        self.assertEqual(reader.invoke('desktop_read_text_file', {'path': 'service.toml'})[1], '被拒绝')
        self.assertEqual(reader.invoke('desktop_read_text_file', {'folder': 'desktop', 'path': 'profile/bio.py'})[1], '成功')
        self.assertEqual(reader.invoke('desktop_read_text_file', {'folder': 'desktop', 'path': '.env'})[1], '被拒绝')

    def test_read_image_supports_webp_and_gif(self):
        from veil.tools.desktop_files import DesktopFileReadTools
        reader = DesktopFileReadTools(True, folder_for=self.tools.folder_for, platform_enabled=True)
        from PIL import Image
        for ext in ('gif', 'webp'):
            buffer = BytesIO()
            Image.new('RGB', (10, 20), 'navy').save(buffer, format=ext.upper())
            (self.root / 'Desktop' / ('a.gif' if ext == 'gif' else 'b.webp')).write_bytes(buffer.getvalue())
        (self.root / 'Desktop' / 'broken.gif').write_bytes(b'GIF89a\x0a\x00\x14\x00;')
        self.assertNotEqual(reader.invoke('desktop_read_image', {'path': 'broken.gif'})[1], '成功')
        res_gif, state_gif, _ = reader.invoke('desktop_read_image', {'folder': 'desktop', 'path': 'a.gif'})
        self.assertEqual(state_gif, '成功')
        self.assertTrue(res_gif.image_data_uri.startswith('data:image/gif;base64,'))
        res_webp, state_webp, _ = reader.invoke('desktop_read_image', {'folder': 'desktop', 'path': 'b.webp'})
        self.assertEqual(state_webp, '成功')
        self.assertTrue(res_webp.image_data_uri.startswith('data:image/webp;base64,'))


if __name__ == '__main__':
    unittest.main()
