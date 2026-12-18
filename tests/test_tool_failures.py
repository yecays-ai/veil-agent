import json
import tempfile
import threading
import unittest
from unittest.mock import Mock
from pathlib import Path
from types import SimpleNamespace

from veil.tools.tool_failures import finalize, refusal
from veil.core.veil_agent import Budget, Chat, Store, load_character
from veil.tools.tools_agent import FilesystemTools
from veil.windows.windows_observer import WindowsObservationTools


class FinalizeTests(unittest.TestCase):
    def test_success_and_an_authored_reason_are_returned_unchanged(self):
        self.assertEqual(finalize('saved', '成功'), ('saved', None))
        reason = 'The project is outside the configured workspace.'
        self.assertEqual(finalize(reason, '被拒绝'), (reason, reason))

    def test_received_arguments_alone_do_not_invent_a_correction(self):
        text, _ledger = finalize(refusal('Could not use this call.', received={'a': 1}),
                                 '被拒绝', None)
        self.assertIn('arguments received: {"a": 1}', text)
        self.assertNotIn('correction:', text)

    def test_refusal_exposes_a_safe_path_but_never_secret_values_in_model_or_ledger(self):
        token = 'sk-' + 'x' * 32
        cases = [
            ({'api_key': 'fixture-value', 'path': 'lab/x.txt'}, ['fixture-value']),
            ({'password': 'correct horse, battery staple'}, ['correct horse', 'battery staple']),
            ({'authorization': 'Bearer abc def ghi'}, ['abc def']),
            ({'api_key': 'sk-abc, def'}, ['sk-abc, def']),
            ({'nested': {'client_secret': 'a b, c'}}, ['a b, c']),
            ('{"token": "abc def, ghi"', ['abc def']),
            ({'value': token}, [token]),
        ]
        for received, secrets in cases:
            text, ledger = finalize(refusal('Bad call.', received=received), '被拒绝', None)
            for surface in (text, ledger):
                for secret in secrets:
                    self.assertNotIn(secret, surface)
                if isinstance(received, dict) and 'path' in received:
                    self.assertIn(received['path'], surface)

    def test_nested_sensitive_argument_has_no_unsafe_fallback(self):
        with unittest.mock.patch('veil.tools.tool_failures.safe_tool_activity_detail',
                                 side_effect=ValueError('raw nested secret')):
            text, ledger = finalize(refusal('Bad call.', received={'nested': {'password': 'sensitive'}}),
                                    '被拒绝')
        for surface in (text, ledger):
            self.assertIn('[arguments withheld]', surface)
            self.assertNotIn('sensitive', surface)
            self.assertNotIn('raw nested secret', surface)

class InternalFailureTests(unittest.TestCase):
    def test_an_authored_user_error_keeps_its_own_words(self):
        # UserError / RequestFailed / BudgetExceeded are meant to be read; they must
        # not be relabelled as an internal fault or write a traceback row.
        from veil.core.agent_types import UserError
        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp) / 'data')
            fake = SimpleNamespace(store=store, cfg=SimpleNamespace(id='test'))
            note = Chat._internal_note(
                fake, 'long_task_update',
                UserError('Long-task state could not be saved safely; the previous version was preserved.'),
                '{"a": 1}')
            self.assertIn('could not be saved safely', note)
            self.assertNotIn('err-', note)
            self.assertEqual(store.read('test/tool-errors.jsonl'), [])

class NoArgumentToolTests(unittest.TestCase):
    """The exact case lan saw: peek_screen / snooping_around rejected for taking no arguments."""

    def tools(self):
        return WindowsObservationTools(True, platform_enabled=True, backend=object())

    def test_readonly_window_entries_return_actionable_refusals(self):
        tools = self.tools()
        for action, args in (
            ('windows_list', {'window_id': 'w-1'}),
            ('windows_foreground', {'app': 'Chrome'}),
        ):
            with self.subTest(action=action):
                result, state, summary = tools.invoke(action, args)
                self.assertEqual(state, '被拒绝')
                text, ledger = finalize(result, state, result.activity_detail)
                self.assertIn('This tool takes no arguments.', text)
                self.assertIn('[program] arguments received: ' + json.dumps(args), text)
                self.assertIn('[program] correction:', text)
                self.assertIn('收到参数：' + json.dumps(args), ledger)
                self.assertIn('怎么改：', ledger)
                if action == 'windows_list':
                    self.assertEqual(summary, 'open application windows')
                    self.assertIn('windows_observe', text)

    def test_a_non_object_argument_is_reported_as_such(self):
        result, state, _summary = self.tools().invoke('windows_observe', 'not a dict')
        self.assertEqual(state, '被拒绝')
        text, _ledger = finalize(result, state, result.activity_detail)
        self.assertIn('A JSON object of arguments is required.', text)
        self.assertIn('correction:', text)


class RealToolProbeTests(unittest.TestCase):
    """Probe REAL tool objects, not a mock that always says ok.

    A mock backend would prove only the funnel.  These are the real validator
    paths (filesystem path checks, window argument checks) driven through the
    same `_execute_tool_call` the model uses.
    """

    TOML = '''name = "Peter"
provider = "fake"
persona = "persona/test.md"
max_output_tokens = 50

[providers.fake]
model = "fake"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"

[tools]
enabled = true
max_steps = 3
max_result_bytes = 200
'''

    NAMES = ('read_text_file', 'write_file', 'list_directory', 'directory_tree',
             'lab_file_digest', 'windows_list', 'windows_foreground', 'windows_observe')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        (root / 'characters' / 'test').mkdir(parents=True)
        (root / 'persona').mkdir()
        (root / 'persona' / 'test.md').write_text('test persona', encoding='utf-8')
        (root / 'characters' / 'test' / 'character.toml').write_text(self.TOML, encoding='utf-8')
        self.cfg = load_character(root, 'test')
        self.store = Store(root / 'data')
        workspace = root / 'workspace'
        workspace.mkdir()
        backend = SimpleNamespace(
            list_windows=lambda stopped: [],
            read_controls=lambda window, stopped: [],
            capture_window=lambda window, stopped: None)
        manager = FilesystemTools.__new__(FilesystemTools)
        manager.workspace = workspace
        manager.cfg = self.cfg
        manager.lab = None
        manager.lab_max_write_bytes = 200000
        manager.workspace_operation_lock = threading.RLock()
        manager.store = self.store
        manager.host_ready = True
        manager.capability_event = None
        manager.capability_event_model = None
        manager.tools = [SimpleNamespace(name=name, description='tool', inputSchema={})
                         for name in self.NAMES]
        manager.windows_tools = WindowsObservationTools(True, platform_enabled=True,
                                                        backend=backend)
        self.chat = Chat(self.cfg, self.store, Budget(self.store), Mock(), tools=manager,
                         output=lambda *_: None)

    def probe(self, name, arguments):
        offered = self.chat.tool_schemas()
        call = SimpleNamespace(id='real-' + name,
                               function=SimpleNamespace(name=name, arguments=arguments))
        return self.chat._execute_tool_call(call, 'probe', 'step:0', False, offered)

    def test_json_parse_failure_redacts_the_arguments(self):
        execution = self.probe('read_text_file', '{"api_key": "fixture-value", bad')
        self.assertIn('not a valid JSON object', str(execution.result))
        self.assertNotIn('fixture-value', str(execution.result))
        self.assertNotIn('fixture-value', str(execution.failure_detail))

    def test_real_tools_explain_their_failures(self):
        probes = {
            'read_text_file': '{"path": "does-not-exist-probe.txt"}',
            'write_file': '{"path": "probe.txt", "content": 123}',
            'list_directory': '{"path": "does-not-exist-dir"}',
            'directory_tree': '{"path": "does-not-exist-dir"}',
            'lab_file_digest': '{"path": "../../etc/passwd"}',
            'windows_list': '{"window_id": "w-1"}',
            'windows_foreground': '{"app": "Chrome"}',
            'windows_observe': '{"window_id": "nope"}',
        }
        unexplained = []
        for name, arguments in probes.items():
            execution = self.probe(name, arguments)
            text = str(execution.result)
            self.assertNotEqual(execution.state, '成功', f'{name} must refuse junk arguments')
            if not text.strip():
                unexplained.append(f'{name}: {text[:80]}')
        self.assertEqual(unexplained, [],
                         'real tools that did not explain their failure: ' + '; '.join(unexplained))


if __name__ == '__main__':
    unittest.main()
