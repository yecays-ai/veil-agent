"""Prompt overrides, registration, role scoping, and model-facing text."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests.chat_fixture import write_character
from veil import prompts
from veil.brain.learned_context import LearnedContext
from veil.core.agent_types import UserError
from veil.core.budget import ActivityState, Budget
from veil.core.veil_agent import Chat, Store
from veil.life import life_state
from veil.prompts import instructions
from veil.prompts.store import PromptStore
from veil.server.web_agent import Hub, start_server


class PromptStoreTests(unittest.TestCase):
    def test_registry_page_placeholders_reset_and_validation(self):
        self.assertTrue(prompts.validate())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = PromptStore(prompts.DEFAULTS, root / 'overrides')
            # Missing placeholders, blank edits, unknown entries, oversize, and readonly edits are rejected.
            with self.assertRaises(UserError) as caught:
                store.save('life.time_gap', 'Missing placeholders.')
            self.assertIn('{duration}', str(caught.exception))
            self.assertIn('{when}', str(caught.exception))
            for bad in (('no.such.entry', 'x'), ('voice.frame', '  \n '), ('system.facts', 'STATIC_ONLY'),
                        ('chat.stay_silent', 'x' * 100000), ('tool.facts.frame', 'x')):
                with self.assertRaises(UserError):
                    store.save(*bad)
            # Valid edit reaches consumers, records default baseline, and reset archives prior override.
            edited = 'She last wrote {when}, about {duration} ago.'
            store.save('life.time_gap', edited)
            self.assertEqual(store.text('life.time_gap'), edited)
            with prompts.scoped(store):
                stamp = datetime(2026, 11, 20, 17, 0, tzinfo=timezone(timedelta(hours=8)))
                rows = [{'role': 'user', 'time': (stamp - timedelta(hours=13)).isoformat(), 'content': 'hi', 'message_id': 'm1'}]
                self.assertIn('She last wrote', life_state.gap_text(rows, stamp.isoformat()))
                data = instructions.page()
            rows_map = {row['id']: row for group in data['categories'] for row in group['entries']}
            self.assertEqual(set(rows_map), {p.stem for p in prompts.DEFAULTS.glob('*.md')})
            self.assertTrue({'identity.persona', 'identity.user', 'background.library', 'voice.samples', 'memory.notes'}.isdisjoint(rows_map))
            self.assertTrue(all(row['text'].strip() for row in rows_map.values()))

            original = store.default('chat.send_message')
            store.save('chat.send_message', 'A local edit.')
            store.reset('chat.send_message')
            self.assertEqual(store.text('chat.send_message'), original)
            self.assertFalse(store.override_path('chat.send_message').exists())
            self.assertEqual(len(list((root / 'overrides').glob('chat.send_message.md.before-reset-*'))), 1)
            with self.assertRaises(UserError):
                store.reset('safety.untrusted_mcp')

            # Broken override falls back to default without crashing.
            (root / 'overrides' / 'chat.send_message.md').write_bytes(b'\xff\xfe broken')
            self.assertEqual(store.text('chat.send_message'), original)

            # Default digest detects upstream default changes.
            defaults = root / 'defaults'
            defaults.mkdir()
            (defaults / 'chat.stay_silent.md').write_text('Default A', encoding='utf-8')
            s2 = PromptStore(defaults, root / 'ov2')
            s2.save('chat.stay_silent', 'Custom')
            (defaults / 'chat.stay_silent.md').write_text('Default B', encoding='utf-8')
            self.assertTrue(s2.status('chat.stay_silent', s2.baseline())['default_changed'])

    def test_role_isolation_tool_descriptions_and_safe_templates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Hyphenated MCP tool round-trip & path traversal guard.
            tools = PromptStore(prompts.DEFAULTS, root / 'tool-only')
            tools.save_tool('mcp__demo__find-item', 'Find a saved item.')
            self.assertEqual(PromptStore(prompts.DEFAULTS, root / 'tool-only').tool_overrides(), {'mcp__demo__find-item': 'Find a saved item.'})
            tools.reset_tool('mcp__demo__find-item')
            self.assertEqual(tools.tool_overrides(), {})
            with self.assertRaises(UserError):
                tools.save_tool('../find-item', 'Invalid')

            # Legacy persona/instructions migrates once for peter only (never iris/noel) and never resurrects OLD.
            legacy_file = root / 'persona' / 'instructions' / 'voice.frame.md'
            legacy_file.parent.mkdir(parents=True)
            legacy_file.write_text('LEGACY_PETER', encoding='utf-8')
            store = Store(root / 'data')
            tool_stub = SimpleNamespace(tools=[SimpleNamespace(name='eye_window', description='Original tool text.', inputSchema={'type': 'object'})])
            chats = {role: Chat(write_character(root, role=role, name=role.title()), store, Budget(store),
                                Mock(return_value=('ok', 1, 1, 0)), tools=tool_stub, output=lambda *_: None)
                     for role in ('iris', 'noel')}
            self.assertNotEqual(prompts.text('voice.frame', chats['iris']), 'LEGACY_PETER')
            self.assertTrue(legacy_file.exists())
            with self.assertRaises(UserError):
                prompts.for_role(root / 'data', 'peter', root)
            target = root / 'data/peter/instructions' / legacy_file.name
            target.parent.mkdir(parents=True)
            legacy_file.rename(target)  # explicit offline migration, never a fallback reader
            chats['peter'] = Chat(write_character(root, role='peter', name='Peter'), store, Budget(store),
                                  Mock(return_value=('ok', 1, 1, 0)), tools=tool_stub, output=lambda *_: None)
            for c in chats.values():
                self.addCleanup(c.mcp_services.close)
            self.assertEqual(prompts.text('voice.frame', chats['peter']), 'LEGACY_PETER')
            self.assertFalse(legacy_file.exists())
            self.assertEqual(chats['peter'].prompts.override_path('voice.frame').read_text(encoding='utf-8'), 'LEGACY_PETER')
            instructions.save_page(chats['peter'], {'id': 'voice.frame', 'text': 'NEW_PETER', 'previous_text': 'LEGACY_PETER'})
            chats['peter'].prompts.override_path('voice.frame').unlink()
            default_frame = chats['peter'].prompts.default('voice.frame')
            self.assertEqual(prompts.text('voice.frame', chats['peter']), default_frame)
            self.assertEqual(prompts.for_role(root / 'data', 'peter', root).text('voice.frame'), default_frame)

            # HTTP edit of tool & instruction for iris never leaks to noel, and noel reset keeps iris intact.
            hub = Hub('Iris', ActivityState(root / 'state.json'), data_root=root / 'data', config_root=root)
            hub.chat = chats['iris']
            server = start_server(hub, 'fixture-token', 0)
            try:
                url = f'http://127.0.0.1:{server.server_address[1]}/api/instructions'
                def call(body=None):
                    req = Request(url, data=None if body is None else json.dumps(body).encode(),
                                  headers={'X-Token': 'fixture-token', 'Content-Type': 'application/json'})
                    with urlopen(req, timeout=4) as resp:
                        return json.load(resp)
                tool_row = lambda p: next(r for g in p['categories'] for r in g['entries'] if r['id'] == 'tool.eye_window')
                self.assertEqual(tool_row(call())['text'], 'Original tool text.')
                refreshed = tool_row(call({'id': 'tool.eye_window', 'text': 'Edited tool text.', 'previous_text': 'Original tool text.'})['page'])
                self.assertEqual((refreshed['text'], refreshed['overridden']), ('Edited tool text.', True))
                self.assertEqual(prompts.tool_overrides(chats['iris']).get('eye_window'), 'Edited tool text.')
                self.assertNotIn('eye_window', prompts.tool_overrides(chats['noel']))
                for _ in range(2):
                    with self.assertRaises(HTTPError) as conflict:
                        call({'id': 'tool.eye_window', 'text': 'STALE', 'previous_text': 'Original tool text.'})
                    self.assertEqual(conflict.exception.code, 409)
                with self.assertRaises(HTTPError) as missing:
                    call({'id': 'tool.eye_window', 'action': 'reset'})
                self.assertEqual(missing.exception.code, 400)
                self.assertEqual(tool_row(call())['text'], 'Edited tool text.')
                for bad in ((None, {'id': 'tool.', 'text': 'x'}), (chats['iris'], {'id': 'tool.read_the_notes', 'text': 'x'})):
                    with self.assertRaises(UserError):
                        instructions.save_page(*bad)
            finally:
                server.shutdown()
                server.server_close()

            instructions.save_page(chats['iris'], {'id': 'voice.frame', 'text': 'IRIS_FRAME', 'previous_text': prompts.text('voice.frame', chats['iris'])})
            self.assertNotEqual(prompts.text('voice.frame', chats['noel']), 'IRIS_FRAME')
            instructions.save_page(chats['noel'], {'id': 'voice.frame', 'action': 'reset', 'previous_text': prompts.text('voice.frame', chats['noel'])})
            self.assertEqual(prompts.text('voice.frame', chats['iris']), 'IRIS_FRAME')

            # Unmatched/unknown braces in memory.ongoing.done must never crash chat projection.
            instructions.save_page(chats['iris'], {'id': 'memory.ongoing.done', 'text': '{count} done {unknown} {', 'previous_text': prompts.text('memory.ongoing.done', chats['iris'])})
            lc = LearnedContext(store.root, 'iris', {'file': 'learned-context.json'})
            lc.invoke('ongoing', {'action': 'add', 'text': 'Check lantern'})
            lc.invoke('ongoing', {'action': 'complete', 'id': lc.read()['ongoing']['items'][0]['id']})
            with prompts.scoped(chats['iris']):
                self.assertIn('1 done {unknown} {', lc.build_prompt()['ongoing'])


if __name__ == '__main__':
    unittest.main()
