"""Prompt overrides, registration and model-facing text."""
import tempfile
import unittest
from pathlib import Path

from veil import prompts
from veil.core.agent_types import UserError
import veil.prompts.inline as inline
from veil.prompts.store import PromptStore


class PlaceholderTests(unittest.TestCase):
    def test_save_refuses_missing_required_placeholder(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PromptStore(prompts.DEFAULTS, tmp)
            with self.assertRaises(Exception) as caught:
                store.save('life.time_gap', 'It has been a long time since her last message.')
            message = str(caught.exception)
            self.assertIn('{duration}', message)
            self.assertIn('{when}', message)
            self.assertFalse(store.overridden('life.time_gap'))
            edited = 'She last wrote {when}, about {duration} ago.'
            store.save('life.time_gap', edited)
            self.assertEqual(store.text('life.time_gap'), edited)

    def test_memory_writer_allows_local_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PromptStore(prompts.DEFAULTS, tmp)
            key = 'memory.consolidation.prompt'
            edited = 'Local wording.\n' + store.default(key).rstrip('\n')
            store.save(key, edited)
            self.assertTrue(store.overridden(key))
            self.assertEqual(store.text(key).strip(), edited)

    def test_edited_guidance_reaches_the_next_gap_text(self):
        from datetime import datetime, timedelta, timezone
        from veil.life import life_state
        with tempfile.TemporaryDirectory() as tmp:
            old = prompts._store
            try:
                prompts._store = PromptStore(prompts.DEFAULTS, tmp)
                prompts._store.save('life.time_gap', 'Edited gap {when} {duration}.')
                stamp = datetime(2026, 11, 20, 17, 0, tzinfo=timezone(timedelta(hours=8)))
                rows = [{'role': 'user', 'time': stamp - timedelta(hours=13),
                         'content': 'hello', 'message_id': 'm1'}]
                rows[0]['time'] = rows[0]['time'].isoformat()
                text = life_state.gap_text(rows, stamp.isoformat())
                self.assertIn('Edited gap', text)
                self.assertNotIn('Time since', text)
            finally:
                prompts._store = old


class RegistryTests(unittest.TestCase):
    def test_registry_is_valid(self):
        self.assertTrue(prompts.validate())

    def test_reset_restores_default_and_keeps_the_previous_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PromptStore(prompts.DEFAULTS, tmp)
            original = store.default('chat.send_message')
            store.save('chat.send_message', 'A local edit.')
            store.reset('chat.send_message')
            self.assertEqual(store.text('chat.send_message'), original)
            self.assertFalse(store.overridden('chat.send_message'))
            self.assertEqual(len(list(Path(tmp).glob('chat.send_message.md.before-reset-*'))), 1)
            with self.assertRaises(Exception):
                store.reset('safety.untrusted_mcp')

    def test_save_refuses_unknown_or_oversize(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PromptStore(prompts.DEFAULTS, tmp)
            with self.assertRaises(UserError):
                store.save('no.such.entry', 'x')
            with self.assertRaises(Exception):
                store.save('chat.stay_silent', 'x' * 100000)

    def test_broken_override_falls_back_to_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PromptStore(prompts.DEFAULTS, tmp)
            path = Path(tmp) / 'chat.send_message.md'
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'\xff\xfe broken')
            self.assertEqual(store.text('chat.send_message'), store.default('chat.send_message'))

    def test_save_instruction_refuses_readonly_entry(self):
        from veil.prompts import instructions
        with tempfile.TemporaryDirectory() as tmp:
            old = prompts._store
            try:
                prompts._store = PromptStore(prompts.DEFAULTS, tmp)
                with self.assertRaises(Exception):
                    instructions.save_page(None, {'id': 'tool.facts.frame', 'text': 'x'})
            finally:
                prompts._store = old


class InstructionsPageTests(unittest.TestCase):
    CONFIG = '''name = "Test"
provider = "fake"
persona = "persona/test.md"
[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
'''

    def test_page_lists_every_entry_with_text(self):
        from veil.prompts import instructions
        from veil.core.veil_agent import load_character
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'characters' / 'test').mkdir(parents=True)
            (root / 'persona').mkdir()
            (root / 'persona' / 'test.md').write_text('Fictional persona body', encoding='utf-8')
            (root / 'characters' / 'test' / 'character.toml').write_text(self.CONFIG, encoding='utf-8')
            cfg = load_character(root, 'test')
            old_store = prompts._store
            prompts._store = PromptStore(prompts.DEFAULTS, root / 'instructions')
            try:
                data = instructions.page()
            finally:
                prompts._store = old_store
            groups = {group['id']: group for group in data['categories']}
            rows = {row['id']: row for group in data['categories'] for row in group['entries']}
            self.assertEqual(set(rows), {p.stem for p in prompts.DEFAULTS.glob('*.md')})
            # Persona, background, samples and notes have their own pages; never listed twice here.
            for absent in ('identity.persona', 'identity.user', 'background.library',
                           'voice.samples', 'memory.notes'):
                self.assertNotIn(absent, rows)
            self.assertTrue(all(row['text'].strip() for row in rows.values()))


class MaintenanceTests(unittest.TestCase):
    def test_only_saving_an_edit_records_the_default_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            default = root / 'chat.stay_silent.md'
            default.write_text('Default A', encoding='utf-8')
            store = PromptStore(root, root / 'overrides')
            store.save('chat.stay_silent', 'Custom')
            default.write_text('Default B', encoding='utf-8')
            row = store.status('chat.stay_silent', store.baseline())
            self.assertTrue(row['default_changed'])
            self.assertEqual(row['text'], 'Custom')

    def test_git_really_ignores_the_override_file(self):
        import subprocess
        root = Path(__file__).resolve().parents[1]
        if not (root / '.git').exists() and not (root / '.git').is_file():
            self.skipTest('not a git checkout')
        result = subprocess.run(['git', '-c', f'safe.directory={root}', '-C', str(root),
                                 'check-ignore', 'persona/instructions/chat.send_message.md'],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class InlineProseTests(unittest.TestCase):
    def test_request_builders_and_prompt_consumers_are_scanned(self):
        prose = '和他说话的时候，要记得先停一下，不要急着回答，也不要替他决定任何事情，除非他明确问你怎么做。'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui = root / 'veil/prompts/instructions.py'
            ui.parent.mkdir(parents=True)
            ui.write_text(f'from veil import prompts\nPROMPT = "{prose}"', encoding='utf-8')
            (root / 'request.py').write_text(f'messages = [{{"role": "user", "content": "{prose}"}}]', encoding='utf-8')
            (root / 'veil/extra.py').write_text(f'import veil.prompts\nTEXT = "{prose}"', encoding='utf-8')
            rows = inline.collect(root)
        self.assertCountEqual([r['file'] for r in rows], ['request.py', 'veil/extra.py', 'veil/prompts/instructions.py'])
        self.assertNotIn(rows[0]['hash'], inline.feedback())

    def test_no_unreviewed_inline_prose(self):
        allowed = inline.feedback()
        unknown = [row for row in inline.collect() if row['hash'] not in allowed]
        self.assertEqual(unknown, [], (
            'Prompt prose was written directly into code again. Move it to prompts/defaults and call '
            'prompts.text(<id>), or give it a reason in prompts/inline_feedback_allowlist.txt. '
            + ', '.join(row['file'] + ':' + str(row['line']) + ' ' + row['preview'] for row in unknown)))

    def test_feedback_list_is_reviewed_and_shrinks(self):
        allowed = inline.feedback()
        self.assertLessEqual(len(allowed), inline.BASELINE, (
            'The feedback list may only shrink. Raising inline.BASELINE is a reviewed decision.'))
        for digest, reason in allowed.items():
            self.assertTrue(reason.startswith(inline.REASONS), digest + ' has no typed reason: ' + reason)
        present = {row['hash'] for row in inline.collect()}
        stale = [digest for digest in allowed if digest not in present]
        self.assertEqual(stale, [], 'remove stale entries from inline_feedback_allowlist.txt')


class ToolRowTests(unittest.TestCase):
    def make_chat(self, tmp, description):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from tests.test_subagents import _make_role
        from veil.core.veil_agent import Budget, Chat

        cfg, store = _make_role(Path(tmp), web_enabled=False)
        tools = SimpleNamespace(tools=[SimpleNamespace(
            name='eye_window', description=description, inputSchema={'type': 'object'})])
        chat = Chat(cfg, store, Budget(store), Mock(), tools=tools, output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        return chat

    def test_hyphenated_mcp_tool_description_round_trip(self):
        from veil.prompts.tools import ToolText
        with tempfile.TemporaryDirectory() as tmp:
            tools = ToolText(Path(tmp))
            name = 'mcp__demo__find-item'
            tools.save(name, 'Find a saved item.')
            self.assertEqual(ToolText(Path(tmp)).all(), {name: 'Find a saved item.'})
            tools.reset(name)
            self.assertEqual(tools.all(), {})
            with self.assertRaises(UserError):
                tools.save('../find-item', 'Invalid')

    def test_retired_tool_description_is_not_imported(self):
        from veil.prompts.tools import ToolText
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'tool.read_the_notes.md').write_text('Lan’s original wording.', encoding='utf-8')
            tools = ToolText(root)
            self.assertNotIn('read_notes', tools.all())
            tools.save('read_notes', 'Current wording.')
            self.assertEqual(tools.all()['read_notes'], 'Current wording.')
            tools.reset('read_notes')
            self.assertNotIn('read_notes', tools.all())
            self.assertEqual(len(list(root.glob('*.before-reset-*'))), 1)
            self.assertTrue((root / 'tool.read_the_notes.md').is_file())

    def test_tool_rows_come_from_the_tool_list_and_are_editable(self):
        import json
        from urllib.request import Request, urlopen
        from veil.core.budget import ActivityState
        from veil.prompts.tools import ToolText
        from veil.server.web_agent import Hub, start_server

        with tempfile.TemporaryDirectory() as tmp:
            old = prompts._tools
            prompts._tools = ToolText(tmp)
            try:
                root = Path(tmp)
                hub = Hub('Test', ActivityState(root / 'state.json'),
                          data_root=root / 'data', config_root=root)
                hub.chat = self.make_chat(tmp, 'Original tool text.')
                server = start_server(hub, 'fixture-token', 0)
                try:
                    url = f'http://127.0.0.1:{server.server_address[1]}/api/instructions'
                    def call(body=None):
                        request = Request(url, data=None if body is None else json.dumps(body).encode(),
                                          headers={'X-Token': 'fixture-token',
                                                   'Content-Type': 'application/json'})
                        with urlopen(request, timeout=4) as response:
                            self.assertEqual(response.status, 200)
                            return json.load(response)
                    def tool_row(page):
                        return next(row for group in page['categories'] for row in group['entries']
                                    if row['id'] == 'tool.eye_window')

                    row = tool_row(call())
                    self.assertEqual(row['text'], 'Original tool text.')
                    self.assertEqual(row['kind_label'], '工具说明')
                    self.assertTrue(row['editable'])
                    self.assertFalse(row['overridden'])
                    refreshed = tool_row(call({'id': row['id'], 'text': 'Edited tool text.'})['page'])
                    self.assertEqual(refreshed['text'], 'Edited tool text.')
                    self.assertTrue(refreshed['overridden'])
                    self.assertEqual(tool_row(call())['text'], 'Edited tool text.')
                    self.assertEqual(prompts.tool_overrides().get('eye_window'), 'Edited tool text.')
                    from veil.prompts import instructions
                    with self.assertRaises(UserError):
                        instructions.save_page(None, {'id': 'tool.', 'text': 'x'})
                    with self.assertRaises(UserError):
                        instructions.save_page(hub.chat, {'id': 'tool.read_the_notes', 'text': 'Obsolete edit'})
                finally:
                    server.shutdown()
                    server.server_close()
            finally:
                prompts._tools = old

class SendProtocolUnificationTests(unittest.TestCase):
    def test_current_send_and_voice_overrides_are_read_verbatim(self):
        with tempfile.TemporaryDirectory() as tmp:
            defaults = Path(tmp) / 'defaults'
            overrides = Path(tmp) / 'overrides'
            defaults.mkdir()
            overrides.mkdir()
            store = PromptStore(defaults, overrides)
            for entry in ('chat.send_message', 'voice.frame'):
                (defaults / (entry + '.md')).write_text('Current default.', encoding='utf-8')
                text = 'Custom note.\nDo not replace this.'
                path = overrides / (entry + '.md')
                path.write_text(text, encoding='utf-8')
                self.assertEqual(store.text(entry), text)
                self.assertEqual(path.read_text(encoding='utf-8'), text)


if __name__ == '__main__':
    unittest.main()
