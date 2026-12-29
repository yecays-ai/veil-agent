import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.chat_fixture import write_character
from veil.tools.tools_agent import FilesystemTools, _rename_noreplace
from veil.tools.tool_access import permitted_tools
from veil.core.veil_agent import Budget, Chat, Store, UserError, load_character


class LabTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.cfg = write_character(self.root, input_tokens=32768, model='fake',
                                        persona='Fictional persona', config='''[tools]
enabled = true
persistent_append_file = "growth-journal.md"
''')
        self.config = self.root / 'characters/test/character.toml'
        self.store = Store(self.root / 'data')
        self.no_approval = Mock(side_effect=AssertionError('lab must not ask'))
        self.tools = self.open_tools()
        self.lab = self.tools.lab

    def open_tools(self):
        return FilesystemTools(self.root, self.cfg, self.store)

    def call(self, name, path, content=None, approval=None, tools=None):
        args = {'path': path}
        operation = {'append_file': 'append', 'create_directory': 'mkdir', 'delete_file': 'delete'}.get(name)
        if operation:
            args['operation'] = operation
            name = 'scribble'
        if content is not None:
            args['content'] = content
        return (tools or self.tools).invoke(name, args,
            self.no_approval if approval is None else approval)

    def move(self, source, destination, tools=None):
        return (tools or self.tools).invoke('scribble',
            {'operation': 'move', 'path': source, 'destination': destination}, self.no_approval)

    def test_three_moves_in_one_model_response_have_independent_receipts(self):
        from tests.chat_fixture import _text_message, _tool_message
        from contextlib import ExitStack
        from veil.tools.tools_agent import open_tool_services
        for key in 'abc':
            (self.lab / key).write_text(key)
        (self.lab / 'b2').write_text('keep')
        calls = [(k, 'scribble', {'operation': 'move', 'path': 'lab/' + k, 'destination': 'lab/' + k + '2'}) for k in 'abc']
        model = Mock(side_effect=[(_tool_message(*calls), 80, 30, 0), (_text_message('Checked.'), 80, 5, 0)])
        with ExitStack() as stack:
            directory, *_ = open_tool_services(stack, self.tools, None, None, None)
            chat = Chat(self.cfg, self.store, Budget(self.store), model, tools=directory, files=self.tools,
                        approval=self.no_approval, output=lambda *_: None)
            chat.send('Move these three files.')
        self.assertEqual(model.call_count, 2)
        self.assertEqual([m['tool_call_id'] for m in model.call_args.args[0] if m['role'] == 'tool'], list('abc'))
        self.assertEqual([(self.lab / k).read_text() for k in ('a2', 'b', 'b2', 'c2')], ['a', 'b', 'keep', 'c'])

    def test_backup_collision_keeps_the_existing_version(self):
        from veil.tools.host_files import keep_previous_version

        path = Path('work.txt')
        with patch('veil.tools.host_files.datetime') as clock:
            clock.now.return_value.astimezone.return_value.strftime.return_value = 'same-time'
            backup = keep_previous_version(self.root, path, b'previous version')
            with self.assertRaises(FileExistsError):
                keep_previous_version(self.root, path, b'new version')
        self.assertEqual(backup.read_bytes(), b'previous version')

    def test_lab_attachment_is_a_bounded_verified_snapshot(self):
        source = self.lab / 'story.md'
        source.write_text('first version', encoding='utf-8')

        snapshot = self.tools.read_lab_attachment('lab/story.md')

        self.assertEqual(snapshot['name'], 'story.md')
        self.assertEqual(snapshot['view'], 'text')
        self.assertEqual(snapshot['data'], b'first version')
        source.write_text('edited after sending', encoding='utf-8')
        self.assertEqual(snapshot['data'], b'first version')

    def test_lab_attachment_rejects_unsafe_paths_links_and_types(self):
        outside = self.root / 'secret.txt'
        outside.write_text('not for sharing', encoding='utf-8')
        (self.lab / 'secret.txt').write_text('lab copy', encoding='utf-8')
        with self.assertRaises(ValueError):
            self.tools.read_lab_attachment('lab/../secret.txt')
        with self.assertRaises(ValueError):
            self.tools.read_lab_attachment(str(outside))
        unsupported = self.lab / 'payload.exe'
        unsupported.write_bytes(b'MZ')
        with self.assertRaises(ValueError):
            self.tools.read_lab_attachment('lab/payload.exe')
        (self.lab / 'too-large.txt').write_bytes(b'x' * (5 * 1024 * 1024 + 1))
        with self.assertRaises(ValueError):
            self.tools.read_lab_attachment('lab/too-large.txt')
        linked = self.lab / 'linked.txt'
        try:
            linked.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks are unavailable for this account')
        with self.assertRaises(ValueError):
            self.tools.read_lab_attachment('lab/linked.txt')

    def test_directory_cannot_take_the_growth_journal_path(self):
        target = self.tools.workspace / 'growth-journal.md'
        self.assertEqual(self.call('create_directory', 'growth-journal.md')[1], '被拒绝')
        self.assertFalse(target.exists())

    def test_journal_grant_is_independent_and_outside_permissions_are_unchanged(self):
        journal = self.tools.workspace / 'growth-journal.md'
        journal.write_bytes(b'original journal')
        self.assertEqual(self.call('grant_append', 'growth-journal.md', approval=lambda _: 'y')[1], '被拒绝')
        self.call('scribble', 'lab/notes.md', 'fictional notes')
        self.call('append_file', 'lab/notes.md', 'continued')
        self.assertFalse(self.tools.grant_path.exists())
        self.assertEqual(journal.read_bytes(), b'original journal')
        self.assertEqual(self.call('append_file', 'growth-journal.md', '\nsecond', tools=self.open_tools(), approval=lambda _: 'y')[1], '成功')
        # Ticket 247: the rest of the workspace is Peter's too, directly and without asking.
        self.assertEqual(self.call('scribble', 'outside.md', 'new')[1], '成功')
        self.assertEqual(self.call('append_file', 'outside.md', 'more')[1], '成功')
        self.assertEqual(self.call('create_directory', 'projects/game')[1], '成功')
        # The journal keeps its own rules: no overwrite, edit, delete or move.
        self.assertEqual(self.call('scribble', 'growth-journal.md', 'overwrite')[1], '被拒绝')
        for name in ('edit_file', 'delete_file'):
            self.assertEqual(self.call(name, 'growth-journal.md')[1], '被拒绝')
        for name in ('move_file', 'execute_script'):
            self.assertEqual(self.call(name, 'lab/notes.md', 'bad')[1], '被拒绝')
        self.assertEqual(self.move('growth-journal.md', 'lab/archive/growth-journal.md')[1], '被拒绝')
        self.assertEqual(self.move('lab/notes.md', 'growth-journal.md')[1], '被拒绝')
        self.assertEqual(journal.read_bytes(), b'original journal\nsecond')

    def test_delete_large_lab_file_keeps_its_complete_recoverable_bytes(self):
        target = self.lab / 'large.bin'
        original = bytes(range(256)) * 8192
        target.write_bytes(original)

        result = self.tools.invoke('scribble', {'operation': 'delete', 'path': 'lab/large.bin'},
                                   self.no_approval)
        self.assertEqual(result[1], '成功', result)
        self.assertFalse(target.exists())
        self.no_approval.assert_not_called()
        versions = self.root / 'data/test/own-work-versions/lab'
        backup, = versions.glob('*-large.bin')
        backup.replace(target)
        self.assertEqual(target.read_bytes(), original)

    def test_peter_can_edit_overwrite_and_delete_his_own_files_and_every_old_version_is_kept(self):
        versions = self.root / 'data/test/own-work-versions'
        self.assertEqual(self.call('scribble', 'projects/page.html', '<p>one</p>')[1], '成功')
        self.assertEqual(self.call('scribble', 'projects/page.html', '<p>two</p>')[1], '成功')
        edited = self.tools.invoke('scribble', {'operation': 'edit', 'path': 'projects/page.html', 'edits': [
            {'oldText': 'two', 'newText': 'three'}]}, self.no_approval)
        self.assertEqual(edited[1], '成功', edited)
        self.assertEqual((self.tools.workspace / 'projects/page.html').read_text(encoding='utf-8'), '<p>three</p>')
        self.assertEqual(self.tools.invoke('scribble', {'operation': 'edit', 'path': 'projects/page.html', 'edits': [
            {'oldText': 'missing', 'newText': 'x'}]}, self.no_approval)[1], '被拒绝')
        self.assertEqual(self.call('delete_file', 'projects/page.html')[1], '成功')
        self.assertFalse((self.tools.workspace / 'projects/page.html').exists())
        absent, state, _ = self.tools.invoke('case_the_lab', {'operation': 'hash', 'path': 'projects/page.html'})
        self.assertEqual(state, '成功')
        self.assertEqual(json.loads(absent), {'path': 'projects/page.html', 'exists': False})
        kept = sorted(p.read_text(encoding='utf-8') for p in (versions / 'workspace/projects').iterdir())
        self.assertEqual(kept, ['<p>one</p>', '<p>three</p>', '<p>two</p>'])
        # Lab files use the same store as before.
        self.call('scribble', 'lab/a.md', 'a1')
        self.assertEqual(self.call('delete_file', 'lab/a.md')[1], '成功')
        self.assertEqual([p.read_text(encoding='utf-8') for p in (versions / 'lab').iterdir()], ['a1'])
        self.assertEqual(self.call('delete_file', 'projects')[1], '被拒绝')
        self.assertEqual(self.call('delete_file', '../nonexistent.md')[1], '被拒绝')

    def test_edit_matches_lf_text_in_crlf_files_and_preserves_crlf(self):
        target = self.tools.workspace / 'projects/lines.txt'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b'first\r\nsecond\r\n')
        result = self.tools.invoke('scribble', {'operation': 'edit', 'path': 'projects/lines.txt', 'edits': [
            {'oldText': 'first\nsecond\n', 'newText': 'one\ntwo\n'}]}, self.no_approval)
        self.assertEqual(result[1], '成功', result)
        self.assertEqual(target.read_bytes(), b'one\r\ntwo\r\n')

    def test_files_move_anywhere_in_the_workspace_without_overwriting(self):
        self.call('scribble', 'a/one.md', 'one')
        self.assertEqual(self.move('a/one.md', 'b/two.md')[1], '成功')
        self.assertEqual((self.tools.workspace / 'b/two.md').read_text(encoding='utf-8'), 'one')
        self.call('scribble', 'c.md', 'c')
        self.assertEqual(self.move('b/two.md', 'c.md')[1], '被拒绝')
        self.assertEqual(self.move('b/two.md', '../out.md')[1], '被拒绝')

    def test_archive_and_restore_preserve_complete_file_and_survive_reopen(self):
        self.call('create_directory', 'lab/play')
        original = b'<!doctype html>\r\n<!-- old version -->\x00\xff\r\n'
        source = self.lab / 'play/find-the-bug-v1.html'
        source.write_bytes(original)
        result = self.move('lab/play/find-the-bug-v1.html',
                           'lab/archive/play/find-the-bug-v1.html')
        self.assertEqual(result[1], '成功', result)
        self.assertIn('SHA-256', result[0])
        archived = self.lab / 'archive/play/find-the-bug-v1.html'
        self.assertFalse(source.exists())
        self.assertEqual(archived.read_bytes(), original)
        reopened = self.open_tools()
        result = self.move('lab/archive/play/find-the-bug-v1.html',
                           'lab/play/recovered-v1.html', tools=reopened)
        self.assertEqual(result[1], '成功', result)
        self.assertFalse(archived.exists())
        self.assertEqual((self.lab / 'play/recovered-v1.html').read_bytes(), original)
        self.no_approval.assert_not_called()

    def test_move_conflict_and_failed_atomic_move_keep_source_and_target_intact(self):
        source = self.lab / 'play.md'
        source.write_bytes(b'complete original')
        target = self.lab / 'archive/play.md'
        target.parent.mkdir()
        target.write_bytes(b'existing destination')
        result = self.move('lab/play.md', 'lab/archive/play.md')
        self.assertEqual(result[1], '被拒绝', result)
        self.assertEqual(source.read_bytes(), b'complete original')
        self.assertEqual(target.read_bytes(), b'existing destination')

        target.unlink()
        atomic_rename = _rename_noreplace
        def create_racing_destination(src, dst, *args, **kwargs):
            Path(dst).write_bytes(b'racing destination')
            return atomic_rename(src, dst)
        with patch('veil.tools.tools_agent._rename_noreplace', side_effect=create_racing_destination):
            result = self.move('lab/play.md', 'lab/archive/play.md')
        self.assertEqual(result[1], '被拒绝', result)
        self.assertEqual(source.read_bytes(), b'complete original')
        self.assertEqual(target.read_bytes(), b'racing destination')

        target.unlink()
        with patch('veil.tools.tools_agent._rename_noreplace', side_effect=OSError('simulated move failure')):
            result = self.move('lab/play.md', 'lab/archive/play.md')
        self.assertEqual(result[1], '出错', result)
        self.assertEqual(source.read_bytes(), b'complete original')
        self.assertFalse(target.exists())

    def test_source_replacement_during_move_is_restored_without_loss(self):
        source = self.lab / 'play.md'
        source.write_bytes(b'original source')
        destination = self.lab / 'archive/play.md'
        calls = 0

        def replace_before_atomic_move(src, dst):
            nonlocal calls
            if calls == 0:
                Path(src).unlink()
                Path(src).write_bytes(b'concurrent replacement')
            calls += 1
            return _rename_noreplace(src, dst)

        with patch('veil.tools.tools_agent._rename_noreplace', side_effect=replace_before_atomic_move):
            result = self.move('lab/play.md', 'lab/archive/play.md')
        self.assertEqual(result[1], '出错', result)
        self.assertEqual(source.read_bytes(), b'concurrent replacement')
        self.assertFalse(destination.exists())

    def test_move_rejects_paths_outside_archive_boundary_and_non_regular_files(self):
        (self.lab / 'play').mkdir()
        source = self.lab / 'play/item.md'
        source.write_bytes(b'original')
        for destination in ('../outside.md', str(self.tools.workspace / 'outside.md')):
            result = self.move('lab/play/item.md', destination)
            self.assertEqual(result[1], '被拒绝', (destination, result))
            self.assertEqual(source.read_bytes(), b'original')
        (self.lab / 'play/folder').mkdir()
        self.assertEqual(self.move('lab/play/folder', 'lab/archive/folder')[1], '被拒绝')
        try:
            (self.lab / 'play/link.md').symlink_to(source)
        except (OSError, NotImplementedError):
            pass
        else:
            self.assertEqual(self.move('lab/play/link.md', 'lab/archive/play/link.md')[1], '被拒绝')
        self.assertEqual(source.read_bytes(), b'original')

    def test_missing_or_host_move_source_never_pauses_autonomy(self):
        from veil.core.budget import ActivityState
        from veil.system.runtime_monitor import RuntimeMonitor

        activity = ActivityState(self.store.root / 'test' / 'resident-state.json')
        activity.set(True)
        monitor = RuntimeMonitor(self.store, 'test', activity.enabled)
        with patch.object(self.tools, '_ensure_lab_parent') as mkdir, \
                patch('veil.tools.tools_agent._rename_noreplace') as rename:
            for source in ('lab/missing.html', '@desktop/page.html', '@DESKTOP\\page.html'):
                result, state, _ = self.move(source, 'lab/gallery/page.html')
                monitor.observe_tool('scribble', state, autonomy=True)
                self.assertEqual(state, '被拒绝', result)
                self.assertIn('No file was moved.', result)
                self.assertTrue(activity.enabled())
            mkdir.assert_not_called()
            rename.assert_not_called()
        self.assertEqual(monitor.current['code'], 'ready')

    def test_unverified_result_after_move_keeps_attention_without_pausing_autonomy(self):
        from veil.core.budget import ActivityState
        from veil.system.runtime_monitor import RuntimeMonitor

        activity = ActivityState(self.store.root / 'test' / 'resident-state.json')
        activity.set(True)
        monitor = RuntimeMonitor(self.store, 'test', activity.enabled)
        source, target = self.lab / 'source.html', self.lab / 'target.html'
        source.write_bytes(b'original')
        stat = Path.stat
        renamed = False

        def rename(src, dst):
            nonlocal renamed
            _rename_noreplace(src, dst)
            renamed = True

        def fail_verification(path, **kwargs):
            if renamed and path == target:
                raise FileNotFoundError('fixture: cannot verify destination after rename')
            return stat(path, **kwargs)

        with patch('veil.tools.tools_agent._rename_noreplace', side_effect=rename), \
                patch.object(Path, 'stat', fail_verification):
            result, state, _ = self.move('lab/source.html', 'lab/target.html')
            monitor.observe_tool('scribble', state, autonomy=True)
        self.assertEqual(state, '结果未知', result)
        self.assertEqual(target.read_bytes(), b'original')
        self.assertTrue(activity.enabled())
        self.assertEqual(monitor.current['code'], 'side_effect_result_unknown')

    def test_move_rejects_hardlink_and_preserves_both_names(self):
        (self.lab / 'play').mkdir()
        source = self.lab / 'play/source.md'
        alias = self.lab / 'play/alias.md'
        source.write_bytes(b'linked original')
        try:
            os.link(source, alias)
        except OSError:
            self.skipTest('hardlinks unavailable')
        result = self.move('lab/play/source.md', 'lab/archive/play/source.md')
        self.assertEqual(result[1], '被拒绝', result)
        self.assertEqual(source.read_bytes(), b'linked original')
        self.assertEqual(alias.read_bytes(), b'linked original')
        self.assertFalse((self.lab / 'archive/play/source.md').exists())

    def test_lab_file_digest_hashes_large_binary_files_in_bounded_chunks(self):
        content = bytes(range(256)) * 128
        path = self.lab / 'archive/large.bin'
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
        result, state, _ = self.tools.invoke('case_the_lab', {'operation': 'hash', 'path': 'lab/archive/large.bin'})
        self.assertEqual(state, '成功', result)
        self.assertEqual(json.loads(result), {
            'path': 'lab/archive/large.bin', 'byte_length': len(content),
            'sha256': hashlib.sha256(content).hexdigest()})
        absent, state, _ = self.tools.invoke('case_the_lab', {'operation': 'hash', 'path': 'missing.bin'})
        self.assertEqual((state, json.loads(absent)), ('成功', {'path': 'missing.bin', 'exists': False}))
        denied, state, _ = self.tools.invoke('case_the_lab', {'operation': 'hash', 'path': '../outside.bin'})
        self.assertEqual(state, '被拒绝', denied)

    def test_move_tool_is_lab_only_and_never_exposes_filesystem_server_move(self):
        names = {tool.name for tool in self.tools.tools}
        self.assertNotIn('shove_it', names)
        self.assertNotIn('file_hash', names)
        self.assertNotIn('move_file', {item['function']['name']
                                      for item in permitted_tools(self.tools.tools)})
        self.call('scribble', 'lab/source.md', 'original')
        result, state, _ = self.tools.invoke('move_file', {
            'source': 'lab/source.md', 'destination': 'lab/wrong.md',
        })
        self.assertEqual(state, '被拒绝')
        self.assertIn('not authorized', result)
        self.assertEqual((self.lab / 'source.md').read_text(encoding='utf-8'), 'original')
        self.assertFalse((self.lab / 'wrong.md').exists())
        # The workspace belongs to Peter whether or not the lab folder is enabled.
        self.cfg.tools['lab'] = False
        still = self.open_tools()
        self.assertIsNone(still.lab)
        self.assertIn('scribble', {tool.name for tool in still.tools})
        self.assertNotIn('test_drive', {t['function']['name'] for t in permitted_tools(still.tools)})
        self.assertEqual(self.call('scribble', 'lab/new.md', 'new', tools=still)[1], '成功')

    @unittest.skipUnless(os.name == 'nt', 'Windows junction behavior')
    def test_windows_junction_root_disables_lab(self):
        self.lab.rmdir()
        destination = self.root / 'outside'
        destination.mkdir()
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(self.lab), str(destination)],
                       check=True, capture_output=True)
        reopened = self.open_tools()
        self.assertIsNone(reopened.lab)
        names = {t.name for t in reopened.tools}
        self.assertIn('scribble', names)
        self.assertNotIn('create_directory', names)
        self.assertNotIn('launch_game', names)
        from contextlib import ExitStack
        from veil.tools.tools_agent import open_tool_services
        with ExitStack() as stack:
            open_tool_services(stack, reopened, None, None, None)
            self.assertFalse(json.loads(reopened.cap_path.read_text(encoding='utf-8'))['lab'])
        self.assertIn('实验室不可用', reopened.startup_notice)

    def test_symlink_lab_root_disables_lab(self):
        self.lab.rmdir()
        destination = self.root / 'outside'
        destination.mkdir()
        try:
            self.lab.symlink_to(destination, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        reopened = self.open_tools()
        self.assertIsNone(reopened.lab)
        self.assertEqual(self.call('scribble', 'ordinary.md', 'x', tools=reopened)[1], '成功')

    @unittest.skipUnless(os.name == 'nt', 'Windows junction behavior')
    def test_windows_nested_junction_cannot_escape_in_move_lab_file(self):
        link = self.lab / 'escape'
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(self.tools.workspace)],
                       check=True, capture_output=True)
        (self.lab / 'source.md').write_bytes(b'original')
        self.assertEqual(self.move('lab/source.md', 'lab/escape/archive/source.md')[1], '被拒绝')
        self.assertEqual((self.lab / 'source.md').read_bytes(), b'original')

    def test_configuration_defaults_custom_name_and_invalid_values(self):
        self.assertEqual(self.cfg.tools['lab'], 'lab')
        self.assertEqual(self.cfg.tools['lab_max_write_bytes'], 200000)
        original = self.config.read_text(encoding='utf-8')
        for option in ('lab = true', 'lab = "../escape"', 'lab = "nested/lab"',
                       'lab = "CON.txt"', 'lab = "bad."', 'lab = "Growth-Journal.md"',
                       'lab_max_write_bytes = 0', 'lab_max_write_bytes = true'):
            with self.subTest(option=option):
                self.config.write_text(original + '\n' + option, encoding='utf-8')
                with self.assertRaises(UserError):
                    load_character(self.root, 'test')
        self.config.write_text(original + '\nlab = "atelier"\nlab_max_write_bytes = 400', encoding='utf-8')
        self.cfg = load_character(self.root, 'test')
        reopened = self.open_tools()
        self.assertEqual(reopened.lab.name, 'atelier')
        self.assertEqual(self.call('scribble', 'atelier/v1.md', 'notes', tools=reopened)[1], '成功')

    def test_peter_creates_reads_and_reopens_a_lab_file_without_approval(self):
        path = 'lab/research/v1.md'
        original = '# First draft\n原文\r\n'
        actions = iter([
            ('scribble', {'operation': 'mkdir', 'path': 'lab/research'}),
            ('scribble', {'path': path, 'content': original}),
            ('scribble', {'path': path, 'content': '\nsecond', 'operation': 'append'}),
            ('case_the_lab', {'path': 'lab/research'}),
            ('read_notes', {'path': path}),
            ('read_notes', {'path': 'lab/research/absent.md'}),
            None,
            ('scribble', {'path': path, 'content': '\nthird', 'operation': 'append'}),
            ('read_notes', {'path': path}),
            None,
        ])
        receipts = []

        def model(messages, **kwargs):
            if messages[-1]['role'] == 'tool':
                receipts.append(messages[-1]['content'])
            action = next(actions)
            offered = {t['function']['name'] for t in kwargs.get('tools') or []}
            self.assertTrue({'scribble', 'test_drive', 'case_the_lab', 'launch_game'} <= offered)
            self.assertFalse({'move_file', 'grant_append'} & offered)
            calls = []
            if action:
                name, args = action
                self.assertIn(name, offered)
                calls.append({'id': f'call{len(receipts)}', 'type': 'function',
                              'function': {'name': name, 'arguments': json.dumps(args)}})
            content = None if calls else 'Saved.'
            payload = {'role': 'assistant', 'content': content, 'tool_calls': calls}
            tool_calls = [SimpleNamespace(**{**c, 'function': SimpleNamespace(**c['function'])}) for c in calls]
            return SimpleNamespace(content=content, tool_calls=tool_calls, reasoning_content='',
                                   model_dump=lambda **kw: payload), 100, 20, 0

        from veil.life.lab_games import LabGames
        from contextlib import ExitStack
        from veil.tools.tools_agent import attach_game_tool, open_tool_services

        self.cfg.tools['max_steps'] = 8
        for manager, request in ((self.tools, 'The lab is open; choose what to create.'),
                                 (self.open_tools(), 'Add one line to your existing notes.')):
            stack = ExitStack()
            self.addCleanup(stack.close)
            directory, *_ = open_tool_services(stack, manager, None, None, None)
            attach_game_tool(directory, LabGames(manager.workspace, 9000))
            chat = Chat(self.cfg, self.store, Budget(self.store), model, tools=directory, files=manager,
                        approval=self.no_approval, output=lambda text: None)
            self.addCleanup(chat.mcp_services.close)
            self.assertEqual(chat.send(request), 'Saved.')
        self.assertIn('v1.md', receipts[3])
        self.assertIn('原文', receipts[4])
        self.assertIn('second', receipts[4])
        self.assertIn('File not found', receipts[5])
        self.assertIn('third', receipts[7])
        self.assertEqual((self.lab / 'research/v1.md').read_bytes(), (original + '\nsecond\nthird').encode())
        self.no_approval.assert_not_called()
