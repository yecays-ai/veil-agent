import os
from pathlib import Path
import tempfile
import unittest
from typing import Dict, List, Optional, Tuple
from unittest.mock import patch

from veil.windows.windows_discovery import (
    WindowsAppDiscovery,
    WindowsAppDiscoveryBackend,
    _slugify,
    is_ambiguous_confirmation,
    is_file_dialog_control,
    is_unsafe_text_input,
)


class FakeAppDiscoveryBackend(WindowsAppDiscoveryBackend):
    def __init__(self, shortcuts=None, win_apps=None, reg_apps=None, sys_apps=None, existing_files=None):
        self.shortcuts = shortcuts or {}
        self.win_apps = win_apps or []
        self.reg_apps = reg_apps or {}
        self.sys_apps = sys_apps or []
        self.existing_files = set(existing_files or [])

    def get_start_menu_dirs(self) -> List[str]:
        return ['C:\\StartMenu']

    def get_windows_apps_dir(self) -> Optional[str]:
        return 'C:\\WindowsApps'

    def get_system_apps(self) -> List[Tuple[str, str]]:
        return list(self.sys_apps)

    def read_shortcuts(self, paths):
        return [{'name': name, 'target': target, 'args': args, 'source': 'start_menu',
                 'shortcut_path': path, 'cwd': cwd}
                for name, path in paths if path in self.shortcuts
                for target, args, cwd in [self.shortcuts[path]] if target]

    def read_packaged_apps(self):
        return []

    def read_registry_app_paths(self) -> Dict[str, str]:
        return dict(self.reg_apps)

    def file_exists(self, path: str) -> bool:
        return path in self.existing_files

    def resolve_executable(self, path: str) -> str:
        return path


class WindowsAppDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeAppDiscoveryBackend(
            shortcuts={
                'C:\\StartMenu\\Visual Studio Code.lnk': ('C:\\VSCode\\Code.exe', '', 'C:\\VSCode'),
                'C:\\StartMenu\\Paint.lnk': ('C:\\WindowsApps\\mspaint.exe', '', ''),
                'C:\\StartMenu\\Uninstaller.lnk': ('C:\\App\\Uninstall.exe', '', ''),
                'C:\\StartMenu\\Command Prompt.lnk': ('C:\\Windows\\System32\\cmd.exe', '', ''),
                'C:\\StartMenu\\PowerShell.lnk': ('C:\\Windows\\System32\\powershell.exe', '-Command Write-Host hi', ''),
                'C:\\StartMenu\\ScriptRunner.lnk': ('C:\\App\\app.exe', '-c import os; os.system("calc")', ''),
                'C:\\StartMenu\\BatchRunner.lnk': ('C:\\App\\tool.exe', 'run.bat', ''),
                'C:\\StartMenu\\Bitwarden.lnk': ('C:\\App\\bitwarden.exe', '', ''),
                'C:\\StartMenu\\Duplicate 1.lnk': ('C:\\VSCode\\Code.exe', '', ''),
            },
            win_apps=[],
            reg_apps={
                'bandizip.exe': 'C:\\Program Files\\Bandizip\\Bandizip.exe',
                'regedit.exe': 'C:\\Windows\\regedit.exe',
            },
            sys_apps=[
                ('Calculator', 'C:\\Windows\\System32\\calc.exe'),
            ],
            existing_files={
                'C:\\VSCode\\Code.exe',
                'C:\\WindowsApps\\mspaint.exe',
                'C:\\App\\Uninstall.exe',
                'C:\\Windows\\System32\\cmd.exe',
                'C:\\Windows\\System32\\powershell.exe',
                'C:\\App\\app.exe',
                'C:\\App\\tool.exe',
                'C:\\App\\bitwarden.exe',
                'C:\\Program Files\\Bandizip\\Bandizip.exe',
                'C:\\Windows\\regedit.exe',
                'C:\\Windows\\System32\\calc.exe',
            },
        )
        self.discovery = WindowsAppDiscovery(backend=self.backend)

    def test_start_menu_walk_reports_at_most_one_real_failure_and_keeps_apps(self):
        shortcut = r'C:\StartMenu\Visual Studio Code.lnk'
        folder, name = shortcut.rsplit('\\', 1)
        self.backend.shortcuts[os.path.join(folder, name)] = self.backend.shortcuts[shortcut]
        def walk(_root, *, onerror):
            onerror(FileNotFoundError('disappeared folder'))
            onerror(PermissionError('first private folder'))
            onerror(OSError('second private folder'))
            return [(r'C:\StartMenu', [], ['Visual Studio Code.lnk'])]

        with (
            patch('veil.windows.windows_discovery.os.walk', side_effect=walk),
            patch('veil.windows.windows_discovery.os.path.isdir', return_value=False),
            self.assertLogs('veil.windows.windows_discovery', level='WARNING') as log,
        ):
            candidates = self.discovery.discover_raw_candidates()
        self.assertTrue(any(row['name'] == 'Visual Studio Code' for row in candidates))
        self.assertEqual(log.output, [
            'WARNING:veil.windows.windows_discovery:Windows Start Menu directory scan failed (PermissionError)',
        ])

    @unittest.skipUnless(os.name == 'nt', 'requires pywin32')
    def test_shortcut_batch_setup_failure_is_not_silent(self):
        import pythoncom

        for entry in ('pythoncom.CoInitialize', 'win32com.client.Dispatch'):
            with (
                self.subTest(entry=entry),
                patch(entry, side_effect=pythoncom.com_error('private detail')),
                self.assertLogs('veil.windows.windows_discovery', level='WARNING') as log,
            ):
                result = WindowsAppDiscoveryBackend().read_shortcuts([('test', 'test.lnk')])
            self.assertEqual(result, [])
            self.assertEqual(log.output, [
                'WARNING:veil.windows.windows_discovery:Windows Start Menu shortcut scan failed (com_error)',
            ])

    @unittest.skipUnless(os.name == 'nt', 'requires pywin32')
    def test_shortcut_batch_reuses_com_and_skips_only_failing_file(self):
        import pythoncom
        from types import SimpleNamespace
        from unittest.mock import Mock

        shortcut = SimpleNamespace(TargetPath='good.exe', Arguments='', WorkingDirectory='')
        shell = SimpleNamespace(CreateShortcut=Mock(side_effect=[pythoncom.com_error('private'), shortcut]))
        with patch('pythoncom.CoInitialize') as start, patch('pythoncom.CoUninitialize') as stop, \
                patch('win32com.client.Dispatch', return_value=shell) as dispatch:
            rows = WindowsAppDiscoveryBackend().read_shortcuts([('bad', 'bad.lnk'), ('good', 'good.lnk')])
        self.assertEqual([(row['name'], row['target']) for row in rows], [('good', 'good.exe')])
        start.assert_called_once()
        stop.assert_called_once()
        dispatch.assert_called_once_with('WScript.Shell')

    def test_shortcut_batch_import_failure_keeps_discovery_available(self):
        import sys
        from types import SimpleNamespace

        paths = [('test', 'test.lnk')]
        reader = WindowsAppDiscoveryBackend()
        with patch.dict(sys.modules, {'pythoncom': None}):
            with patch('veil.windows.windows_discovery.os', SimpleNamespace(name='nt')), \
                    self.assertLogs('veil.windows.windows_discovery', 'WARNING'):
                self.assertEqual(reader.read_shortcuts(paths), [])
            with patch('veil.windows.windows_discovery.os', SimpleNamespace(name='posix')), \
                    self.assertNoLogs('veil.windows.windows_discovery', 'WARNING'):
                self.assertEqual(reader.read_shortcuts(paths), [])

    def test_alias_scan_reports_access_failure_and_still_lists_system_apps(self):
        with (
            patch('veil.windows.windows_discovery.os.walk', return_value=[]),
            patch('veil.windows.windows_discovery.os.path.isdir', return_value=True),
            patch('veil.windows.windows_discovery.os.listdir', side_effect=PermissionError('private path')),
            self.assertLogs('veil.windows.windows_discovery', level='WARNING') as log,
        ):
            candidates = self.discovery.discover_raw_candidates()
        self.assertTrue(any(row['name'] == 'Calculator' for row in candidates))
        self.assertEqual(len(log.output), 1)
        self.assertIn('WindowsApps alias scan failed (PermissionError)', log.output[0])
        self.assertNotIn('private path', log.output[0])

    def test_slugify(self):
        self.assertEqual(_slugify('Visual Studio Code'), 'visual_studio_code')
        self.assertEqual(_slugify('Notepad++'), 'notepad')
        self.assertEqual(_slugify('123 Player'), 'app_123_player')
        self.assertEqual(_slugify('画图 (Paint)'), 'paint')
        self.assertEqual(_slugify('画图', fallback_exe='C:\\Windows\\mspaint.exe'), 'mspaint')
        self.assertEqual(_slugify(''), 'app_custom')

    def test_discovers_safe_apps_and_filters_dangerous_ones(self):
        # Override discover_raw_candidates to return mocked list
        self.discovery.discover_raw_candidates = lambda: [
            {'name': 'Visual Studio Code', 'target': 'C:\\VSCode\\Code.exe', 'args': '', 'source': 'start_menu'},
            {'name': 'Paint', 'target': 'C:\\WindowsApps\\mspaint.exe', 'args': '', 'source': 'start_menu'},
            {'name': 'Uninstaller', 'target': 'C:\\App\\Uninstall.exe', 'args': '', 'source': 'start_menu'},
            {'name': 'Command Prompt', 'target': 'C:\\Windows\\System32\\cmd.exe', 'args': '', 'source': 'start_menu'},
            {'name': 'PowerShell', 'target': 'C:\\Windows\\System32\\powershell.exe', 'args': '-Command dir', 'source': 'start_menu'},
            {'name': 'ScriptRunner', 'target': 'C:\\App\\app.exe', 'args': '-c import os', 'source': 'start_menu'},
            {'name': 'BatchRunner', 'target': 'C:\\App\\tool.exe', 'args': 'run.bat', 'source': 'start_menu'},
            {'name': 'Bitwarden', 'target': 'C:\\App\\bitwarden.exe', 'args': '', 'source': 'start_menu'},
            {'name': 'Python 3.12', 'target': 'C:\\Python312\\python3.12.exe', 'args': '', 'source': 'start_menu'},
            {'name': 'Ubuntu WSL', 'target': 'C:\\WindowsApps\\ubuntu.exe', 'args': '', 'source': 'start_menu'},
            {'name': 'Google Chrome', 'target': 'C:\\Program Files\\Google\\Chrome\\chrome.exe', 'args': '', 'source': 'start_menu'},
            {'name': 'Downloaded Tool', 'target': 'C:\\Users\\lan\\Downloads\\tool.exe', 'args': '', 'source': 'start_menu'},
            {'name': 'Temp Tool', 'target': 'C:\\Temp\\scratch.exe', 'args': '', 'source': 'start_menu'},
            {'name': 'Bandizip', 'target': 'C:\\Program Files\\Bandizip\\Bandizip.exe', 'args': '', 'source': 'registry_app_paths'},
            {'name': 'Registry Editor', 'target': 'C:\\Windows\\regedit.exe', 'args': '', 'source': 'registry_app_paths'},
            {'name': 'Calculator', 'target': 'C:\\Windows\\System32\\calc.exe', 'args': '', 'source': 'system32'},
            {'name': 'Duplicate Code', 'target': 'C:\\VSCode\\Code.exe', 'args': '', 'source': 'start_menu'},
            {'name': 'Notepad App', 'target': 'C:\\Windows\\notepad.exe', 'args': '', 'source': 'start_menu'},
        ]

        self.backend.existing_files.add(r'C:\Windows\notepad.exe')
        apps = self.discovery.discover_applications(existing_apps={'notepad': {'launch_path': 'C:\\Windows\\notepad.exe'}})
        app_ids = [a['app_id'] for a in apps]
        labels = [a['label'] for a in apps]

        # Safe apps are discovered
        self.assertIn('visual_studio_code', app_ids)
        self.assertIn('paint', app_ids)
        self.assertIn('bandizip', app_ids)
        self.assertIn('calculator', app_ids)

        # Disallowed / dangerous apps are filtered out
        self.assertNotIn('uninstaller', app_ids)
        self.assertNotIn('command_prompt', app_ids)
        self.assertNotIn('powershell', app_ids)
        self.assertNotIn('scriptrunner', app_ids)
        self.assertNotIn('batchrunner', app_ids)
        self.assertNotIn('bitwarden', app_ids)
        self.assertNotIn('registry_editor', app_ids)
        self.assertNotIn('python_3_12', app_ids)
        self.assertNotIn('ubuntu_wsl', app_ids)
        self.assertNotIn('google_chrome', app_ids)
        self.assertNotIn('downloaded_tool', app_ids)
        self.assertNotIn('temp_tool', app_ids)

        # Existing configured app targets are deduplicated
        self.assertNotIn('notepad_app', app_ids)
        self.assertEqual(app_ids.count('notepad'), 1)

        # Duplicate targets are deduplicated
        code_apps = [a for a in apps if 'code.exe' in a['launch_path'].lower()]
        self.assertEqual(len(code_apps), 1)

        # Capabilities
        for app in apps:
            self.assertTrue(app['can_launch'])
            self.assertTrue(app['can_observe'])
            self.assertTrue(app['can_interact'])
            self.assertTrue(app['discovered'])

    def test_browser_launch_uses_regular_discovery_without_shortcut_arguments_or_uia(self):
        from veil.windows.windows_discovery import is_blocked_window_exe

        chrome = r'C:\Program Files\Google\Chrome\Application\chrome.exe'
        firefox = r'C:\Program Files\Mozilla Firefox\firefox.exe'
        edge = r'C:\Program Files\Microsoft\Edge\Application\msedge.exe'
        protected = r'C:\Program Files\Bitwarden\Bitwarden.exe'
        unsafe = r'C:\Downloads\opera.exe'
        self.backend.existing_files.update((chrome, firefox, edge, protected, unsafe))
        discovery = WindowsAppDiscovery(self.backend, allow_browsers=True)
        discovery.discover_raw_candidates = lambda: [
            {'name': 'Google Chrome', 'target': chrome, 'args': '--profile-directory=Profile1', 'source': 'start_menu'},
            {'name': 'Firefox', 'target': firefox, 'args': '', 'source': 'registry_app_paths'},
            {'name': 'Edge', 'target': edge, 'args': '--script=run.bat', 'source': 'start_menu'},
            {'name': 'Bitwarden', 'target': protected, 'args': '', 'source': 'start_menu'},
            {'name': 'Opera', 'target': unsafe, 'args': '', 'source': 'start_menu'},
        ]
        apps = discovery.discover_applications()
        self.assertEqual([row['app_id'] for row in apps], ['google_chrome', 'firefox'])
        for row in apps:
            self.assertTrue(row['can_launch'])
            self.assertFalse(row['can_observe'])
            self.assertFalse(row['can_interact'])
            self.assertFalse(row['actions'])
            self.assertIsNone(row['launch_args'])
            self.assertEqual(row['process_paths'], (row['launch_path'].lower(),))
            self.assertTrue(is_blocked_window_exe(row['launch_path']))
        moved = r'D:\Program Files\Moved Chrome\chrome.exe'
        rejected = r'C:\Downloads\firefox.exe'
        self.backend.existing_files.update((moved, rejected))
        with patch.object(self.backend, 'resolve_executable', side_effect=lambda path: {chrome: moved, firefox: rejected}.get(path, path)):
            relocated, = discovery.discover_applications()
        self.assertIn(moved.lower(), relocated['process_paths'])
        self.assertFalse(relocated['can_interact'])

    def test_registered_package_uses_manifest_entry_matching_aumid_and_exact_executable(self):
        from veil.windows.windows_discovery import _registered_package_app

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / 'WindowsApps' / 'FixturePackage'
            package.mkdir(parents=True)
            exe = package / 'player.exe'
            exe.touch()
            (root / 'WindowsApps' / 'outside.exe').touch()
            (package / 'AppxManifest.xml').write_text(
                '<Package xmlns="urn:fixture"><Applications>'
                '<Application Id="Unrelated" Executable="../outside.exe" />'
                '<Application Id="MAIN" Executable="player.exe" />'
                '</Applications></Package>', encoding='utf-8')
            candidate = _registered_package_app('Music Player', 'FixturePackage_publisher!MAIN', str(package))
            self.assertIsNone(_registered_package_app('Outside', 'FixturePackage_publisher!Unrelated', str(package)))
            self.assertIsNone(_registered_package_app('Missing', 'FixturePackage_publisher!Missing', str(package)))
            self.assertEqual(candidate['target'], str(exe.resolve()))

        # Classify the same installed record at a normal Windows install location.
        target = r'C:\Program Files\WindowsApps\FixturePackage\player.exe'
        self.backend.existing_files.add(target)
        self.discovery.discover_raw_candidates = lambda: [{**candidate, 'target': target}]
        app, = self.discovery.discover_applications()
        self.assertEqual(app['activation_id'], 'FixturePackage_publisher!MAIN')
        self.assertEqual(app['process_paths'], (target.lower(),))
        self.assertIsNone(app['launch_args'])
        self.assertTrue(app['can_interact'])

    def test_filters_non_existent_target(self):
        cand = {'name': 'Ghost App', 'target': 'C:\\Missing\\app.exe', 'args': ''}
        is_safe, reason, caps = self.discovery.validate_candidate(cand)
        self.assertFalse(is_safe)
        self.assertIn('does not exist', reason)

    def test_file_dialog_control_detection(self):
        # Direct file dialog window title
        self.assertTrue(is_file_dialog_control({'name': 'OK'}, {'title': 'Open'}))
        self.assertTrue(is_file_dialog_control({'name': 'OK'}, {'title': '另存为'}))
        self.assertTrue(is_file_dialog_control({'name': 'OK'}, {'title': 'Select File to Export'}))

        # Control name or ancestor labels
        self.assertTrue(is_file_dialog_control({'name': 'Save As', 'ancestor_labels': ()}))
        self.assertTrue(is_file_dialog_control({'name': 'Button', 'ancestor_labels': ('#32770', 'Open File')}))
        self.assertTrue(is_file_dialog_control({'name': 'Browse...', 'ancestor_labels': ('Settings',)}))
        self.assertTrue(is_file_dialog_control({'name': '浏览', 'ancestor_labels': ()}))

        # Ordinary control in normal window
        self.assertFalse(is_file_dialog_control({'name': 'Brush 1', 'ancestor_labels': ('Toolbar',)}, {'title': 'Paint'}))
        self.assertFalse(is_file_dialog_control({'name': 'Equals', 'ancestor_labels': ('NumberPad',)}, {'title': 'Calculator'}))

    def test_ambiguous_confirmation_detection(self):
        # Generic "OK" in a dialog
        self.assertTrue(is_ambiguous_confirmation({'name': 'OK', 'ancestor_labels': ('Dialog',)}))
        self.assertTrue(is_ambiguous_confirmation({'name': '确定', 'ancestor_labels': ('MessageBox',)}))
        self.assertTrue(is_ambiguous_confirmation({'name': 'Yes', 'ancestor_labels': ('Confirm Action',)}))
        self.assertTrue(is_ambiguous_confirmation({'name': 'OK', 'ancestor_labels': (), 'parent_type': 'WindowControl'}))

        # Generic "OK" inside a warning/delete confirmation window title
        self.assertTrue(is_ambiguous_confirmation({'name': 'OK', 'ancestor_labels': ()}, {'title': 'Confirm Delete'}))

        # Safe toolbar button or non-confirmation button
        self.assertFalse(is_ambiguous_confirmation({'name': 'Calculate', 'ancestor_labels': ()}))
        self.assertFalse(is_ambiguous_confirmation({'name': 'Zoom In', 'ancestor_labels': ('ViewMenu',)}))

    def test_unsafe_text_input_detection(self):
        self.assertTrue(is_unsafe_text_input({'name': 'File Path', 'automation_id': 'PathBox'}))
        self.assertTrue(is_unsafe_text_input({'name': 'Location', 'automation_id': 'Edit'}))
        self.assertTrue(is_unsafe_text_input({'name': 'Command', 'automation_id': 'cmdLine'}))
        self.assertTrue(is_unsafe_text_input({'name': '输入文件路径', 'automation_id': 'EditBox'}))

        self.assertFalse(is_unsafe_text_input({'name': 'Canvas Text', 'automation_id': 'TextArea'}))
        self.assertFalse(is_unsafe_text_input({'name': 'Display', 'automation_id': 'CalculatorResults'}))

    @unittest.skipUnless(os.name == 'nt', 'Windows-only real discovery test')
    def test_real_windows_discovery(self):
        real_discovery = WindowsAppDiscovery()
        apps = real_discovery.discover_applications()
        self.assertIsInstance(apps, list)
        self.assertGreater(len(apps), 0)
        # Verify all discovered apps pass schema and safety requirements
        for app in apps:
            self.assertTrue(app['app_id'][0].isalpha())
            self.assertTrue(app['can_launch'])
            self.assertTrue(app['can_observe'])
            self.assertTrue(os.path.isfile(app['launch_path']))
            self.assertNotIn(os.path.basename(app['launch_path']).lower(), ['cmd.exe', 'powershell.exe', 'uninstall.exe'])


if __name__ == '__main__':
    unittest.main()


class VendorFolderIdentityTests(unittest.TestCase):
    def test_launcher_in_install_root_covers_real_window_exe(self):
        import os
        from unittest.mock import patch
        from veil.windows.windows_discovery import _vendor_dir_pattern, is_blocked_window_exe
        env = {'ProgramFiles': 'C:\\Program Files', 'LOCALAPPDATA': 'C:\\Users\\lan\\AppData\\Local'}
        with patch.dict(os.environ, env, clear=False):
            pattern = _vendor_dir_pattern('C:\\Users\\lan\\AppData\\Local\\Kingsoft\\WPS Office\\ksolaunch.exe')
            self.assertIsNotNone(pattern)
            import fnmatch
            real = 'c:\\users\\lan\\appdata\\local\\kingsoft\\wps office\\12.1\\office6\\wps.exe'
            self.assertTrue(fnmatch.fnmatchcase(real, pattern))
            # shared / system folders never get a folder-wide identity
            self.assertIsNone(_vendor_dir_pattern('C:\\Program Files\\app.exe'))
            self.assertIsNone(_vendor_dir_pattern('C:\\Windows\\System32\\calc.exe'))
        self.assertTrue(is_blocked_window_exe('C:\\x\\office6\\unins000.exe'))
        self.assertTrue(is_blocked_window_exe('C:\\x\\cmd.exe'))
        self.assertFalse(is_blocked_window_exe('C:\\x\\office6\\wps.exe'))

    def test_search_boxes_are_allowed_while_path_and_url_inputs_stay_blocked(self):
        from veil.windows.windows_discovery import is_unsafe_text_input
        self.assertFalse(is_unsafe_text_input({'name': '搜索', 'automation_id': 'search_box', 'ancestor_labels': ()}))
        self.assertFalse(is_unsafe_text_input({'name': 'Search', 'automation_id': 'query', 'ancestor_labels': ('Filter',)}))
        self.assertTrue(is_unsafe_text_input({'name': 'Address and search bar', 'automation_id': 'address', 'ancestor_labels': ()}))
        self.assertTrue(is_unsafe_text_input({'name': 'File path', 'automation_id': 'path_input', 'ancestor_labels': ()}))
