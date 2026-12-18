"""Ticket 400: the instruction registry stays the only place prompt text can come from."""
import tempfile
import unittest
from pathlib import Path

from veil import prompts
import veil.prompts.inline as inline
from veil.prompts.store import PromptStore


class ScanCoverageTests(unittest.TestCase):
    """Ticket 405 review: a module that builds model text must never fall outside the scan."""

    def test_scanner_covers_every_model_request_builder(self):
        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp, 'request.py')
            bare.write_text("def turn(text): return [{'role': 'user', 'content': text}]", encoding='utf-8')
            self.assertTrue(inline.builds_requests(bare))
        scanned = set(inline.modules())
        self.assertIn('veil/prompts/instructions.py', scanned)
        sources = [*inline.ROOT.glob('*.py'), *(inline.ROOT / 'veil').rglob('*.py')]
        missing = [p.relative_to(inline.ROOT).as_posix() for p in sources
                   if p.name != '__init__.py' and p.relative_to(inline.ROOT).as_posix() not in scanned
                   and (inline._imports_prompts(p) or inline.builds_requests(p))]
        self.assertEqual(missing, [])


class PlaceholderTests(unittest.TestCase):
    """Ticket 405 review: required placeholders carry real data into the request."""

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

    def test_memory_writers_and_judges_allow_local_edits(self):
        ids = ('memory.experience.prompt', 'memory.experience.fix', 'memory.experience.format_repair',
               'memory.event.group', 'memory.event.story', 'memory.event.story.merge',
               'memory.consolidation.prompt', 'memory.judge.prompt', 'memory.judge.wake')
        with tempfile.TemporaryDirectory() as tmp:
            store = PromptStore(prompts.DEFAULTS, tmp)
            for entry_id in ids:
                with self.subTest(entry_id=entry_id):
                    edited = 'Local wording.\n' + store.default(entry_id).rstrip('\n')
                    self.assertTrue(store.save(entry_id, edited)['overridden'])
                    self.assertEqual(store.text(entry_id).strip(), edited)
            with self.assertRaisesRegex(Exception, '花括号'):
                store.save(ids[0], '{example_date} {max_entries} {not_a_variable}')

    def test_edited_guidance_reaches_the_next_gap_text(self):
        from datetime import datetime, timedelta, timezone
        from veil.life import life_state
        with tempfile.TemporaryDirectory() as tmp:
            old = prompts._store
            try:
                prompts._store = PromptStore(prompts.DEFAULTS, tmp)
                prompts._store.save('life.time_guidance', 'Edited guidance for the next request.')
                stamp = datetime(2026, 11, 20, 17, 0, tzinfo=timezone(timedelta(hours=8)))
                rows = [{'role': 'user', 'time': stamp - timedelta(hours=13),
                         'content': 'hello', 'message_id': 'm1'}]
                rows[0]['time'] = rows[0]['time'].isoformat()
                text = life_state.gap_text(rows, stamp.isoformat())
                self.assertIn('Edited guidance for the next request.', text)
                self.assertNotIn('Her silence may mean busy, asleep, or upset.', text)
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
            self.assertFalse(store.status('chat.send_message')['overridden'])
            self.assertEqual(len(list(Path(tmp).glob('chat.send_message.md.before-reset-*'))), 1)
            with self.assertRaises(Exception):
                store.reset('memory.recalled')

    def test_save_refuses_unknown_or_oversize(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PromptStore(prompts.DEFAULTS, tmp)
            with self.assertRaises(KeyError):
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
                    instructions.save('memory.recalled', 'x')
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
            self.assertEqual(len(groups), 8)
            self.assertEqual(data['maintenance']['overridden'], 0)
            self.assertEqual(data['maintenance']['default_changed'], 0)
            self.assertEqual(data['maintenance']['entries'], len(prompts.entries()))
            rows = {row['id']: row for group in data['categories'] for row in group['entries']}
            self.assertEqual(len(rows), len(prompts.entries()))
            # Persona, background, samples and notes have their own pages; never listed twice here.
            for absent in ('identity.persona', 'identity.user', 'background.library',
                           'voice.samples', 'memory.notes'):
                self.assertNotIn(absent, rows)
            self.assertTrue(all(row['kind'] in ('text', 'marker') for row in rows.values()))
            for row in rows.values():
                if row['kind'] == 'text':
                    self.assertTrue(row['text'].strip(), row['id'])
                if row['kind'] == 'marker':
                    self.assertEqual(row['text'], '')
                    self.assertFalse(row['editable'])


class MaintenanceTests(unittest.TestCase):
    def test_existing_override_gets_a_baseline_without_rewriting_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            defaults = Path(tmp) / 'defaults'
            overrides = Path(tmp) / 'overrides'
            defaults.mkdir()
            overrides.mkdir()
            (defaults / 'chat.stay_silent.md').write_text('Default A.', encoding='utf-8')
            original = overrides / 'chat.stay_silent.md'
            original.write_text('Text Lan saved before fingerprints existed.\n', encoding='utf-8')
            store = PromptStore(defaults, overrides)
            status = store.status('chat.stay_silent')
            self.assertEqual(status['text'], 'Text Lan saved before fingerprints existed.')
            self.assertFalse(status['default_changed'])
            self.assertTrue((overrides / '.base.json').exists())
            self.assertEqual(original.read_text(encoding='utf-8').strip(),
                             'Text Lan saved before fingerprints existed.')
            (defaults / 'chat.stay_silent.md').write_text('Default B, shipped later.', encoding='utf-8')
            later = store.status('chat.stay_silent')
            self.assertTrue(later['default_changed'])
            self.assertEqual(later['text'], 'Text Lan saved before fingerprints existed.')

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
    def test_synthetic_chinese_prompt_is_flagged(self):
        source = 'PROMPT = "和他说话的时候，要记得先停一下，不要急着回答，也不要替他决定任何事情，除非他明确问你怎么做。"\n'
        rows = inline.collect_text(source)
        self.assertTrue(rows)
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
        self.assertEqual(stale, [], 'feedback list has stale entries; run python -m prompts.inline --update')


class ToolRowTests(unittest.TestCase):
    def make_chat(self, tmp, description, aliases=None):
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import Mock
        from tests.test_subagents import _make_role
        from veil.core.veil_agent import Budget, Chat

        cfg, store = _make_role(Path(tmp), web_enabled=False)
        cfg = replace(cfg, tool_aliases=aliases or {})
        tools = SimpleNamespace(tools=[SimpleNamespace(
            name='windows_list', description=description, inputSchema={'type': 'object'})])
        chat = Chat(cfg, store, Budget(store), Mock(), tools=tools, output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        return chat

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
                                    if row['id'] == 'tool.windows_list')

                    row = tool_row(call())
                    self.assertEqual(row['text'], 'Original tool text.')
                    self.assertEqual(row['kind_label'], '工具说明')
                    self.assertTrue(row['editable'])
                    self.assertFalse(row['overridden'])
                    refreshed = tool_row(call({'id': row['id'], 'text': 'Edited tool text.'})['page'])
                    self.assertEqual(refreshed['text'], 'Edited tool text.')
                    self.assertTrue(refreshed['overridden'])
                    self.assertEqual(tool_row(call())['text'], 'Edited tool text.')
                finally:
                    server.shutdown()
                    server.server_close()
            finally:
                prompts._tools = old

    def test_alias_tool_rows_use_the_name_the_model_sees(self):
        from veil.prompts import instructions
        from veil.prompts.tools import ToolText

        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            old = prompts._tools
            try:
                prompts._tools = ToolText(tmp)
                chat = self.make_chat(tmp, 'List windows.', {'search': 'lookup'})
                service_schema = {'type': 'function', 'function': {
                    'name': 'mcp__service__search', 'description': 'Search text.',
                    'parameters': {'type': 'object'},
                }}
                with patch.object(chat.mcp_services, 'schemas', return_value=[service_schema]):
                    rows = [row for row in instructions._tool_rows(chat) if row['id'] == 'tool.lookup']
                    self.assertEqual(rows[0]['text'], 'Search text.')
                    self.assertIsNone(instructions.save('tool.lookup', 'Edited by Lan.'))
                    rows = [row for row in instructions._tool_rows(chat) if row['id'] == 'tool.lookup']
                    self.assertEqual(rows[0]['text'], 'Edited by Lan.')
                    self.assertTrue(rows[0]['overridden'])
            finally:
                prompts._tools = old

    def test_save_tool_does_not_touch_registered_text(self):
        from veil.prompts import instructions
        from veil.prompts.tools import ToolText
        with tempfile.TemporaryDirectory() as tmp:
            old = prompts._tools
            try:
                prompts._tools = ToolText(tmp)
                self.assertIsNone(instructions.save('tool.windows_list', 'Changed.'))
                self.assertEqual(prompts.tool_overrides().get('windows_list'), 'Changed.')
                with self.assertRaises(Exception):
                    instructions.save('tool.', 'x')
            finally:
                prompts._tools = old


class SendProtocolUnificationTests(unittest.TestCase):
    def test_legacy_send_message_override_strips_retired_protocol_and_keeps_user_custom(self):
        with tempfile.TemporaryDirectory() as tmp:
            defaults = Path(tmp) / 'defaults'
            overrides = Path(tmp) / 'overrides'
            defaults.mkdir()
            overrides.mkdir()
            (defaults / 'chat.send_message.md').write_text(
                'Use only for side effects like capture_ref or stickers.', encoding='utf-8')
            (overrides / 'chat.send_message.md').write_text(
                "Send her a chat message. Write the way you actually text her: one thought per message.\n"
                "When a reply has more than one beat, send them as separate messages in the same step instead of packing paragraphs into one.\n"
                "Short replies can be one message, and sticker-only moments don't need text.\n"
                "When you're done, don't write text after your last message (it isn't shown), or set done to true on that message and your turn ends there.\n\n"
                "A transfer or a gift goes out as its own bubble.\nKeep replies concise and warm.",
                encoding='utf-8',
            )
            store = PromptStore(defaults, overrides)
            merged = store.text('chat.send_message')
            self.assertIn('Use only for side effects like capture_ref or stickers.', merged)
            self.assertIn('A transfer or a gift goes out as its own bubble.', merged)
            self.assertIn('Keep replies concise and warm.', merged)
            self.assertNotIn('one thought per message', merged)
            self.assertNotIn("it isn't shown", merged)

    def test_local_legacy_send_override_preserves_style_but_not_old_delivery_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package_defaults = Path(__file__).resolve().parents[1] / 'veil' / 'prompts' / 'defaults'
            override = root / 'chat.send_message.md'
            original = (
                "Send her a chat message. Write the way you actually text her: one thought per message — "
                "a word, a sentence, a sticker, or a short ramble. If you have several things to say, "
                "send them as separate messages in the same step; if it's one thing, send one; don't bundle "
                "everything into one block. When you're done, don't write text after your last message "
                "(it isn't shown), or set done to true on that message and your turn ends there.\n"
                "Keep one thought per bubble."
            )
            override.write_text(original, encoding='utf-8')
            store = PromptStore(package_defaults, root)
            value = store.text('chat.send_message')
            self.assertIn('In ordinary chat, write text replies directly', value)
            self.assertIn('In autonomous turns, use this tool if you choose to send a chat message.', value)
            self.assertIn('one thought per message', value)
            self.assertIn('Keep one thought per bubble.', value)
            self.assertNotIn('send them as separate messages', value)
            self.assertNotIn("it isn't shown", value)
            self.assertEqual(override.read_text(encoding='utf-8'), original)

    def test_non_legacy_override_and_voice_frame_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            defaults = Path(tmp) / 'defaults'
            overrides = Path(tmp) / 'overrides'
            defaults.mkdir()
            overrides.mkdir()
            (defaults / 'chat.send_message.md').write_text('Current default.', encoding='utf-8')
            (defaults / 'voice.frame.md').write_text('Default frame.', encoding='utf-8')
            (overrides / 'chat.send_message.md').write_text(
                'Completely custom send note with no retired rules.', encoding='utf-8')
            (overrides / 'voice.frame.md').write_text(
                'Samples (one send_message call per line); custom note preserved.', encoding='utf-8')
            store = PromptStore(defaults, overrides)
            self.assertEqual(store.text('chat.send_message'), 'Completely custom send note with no retired rules.')
            self.assertIn('in ordinary chat, paragraphs become separate bubbles',
                          store.text('voice.frame'))
            self.assertIn('custom note preserved.', store.text('voice.frame'))


if __name__ == '__main__':
    unittest.main()
