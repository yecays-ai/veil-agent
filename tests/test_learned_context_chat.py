
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.core.veil_agent import Budget, Chat, Store, load_character
from veil.tools.learned_tools import ONGOING_TOOL
from tests.test_learned_context import add_note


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
[profile]
file = "learned-context.json"
learned = true
legacy_file = "about-lan.md"
max_bytes = 4000
[user_persona]
file = "lan.md"
max_bytes = 4000
'''


class LearnedContextChatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('Fictional persona', encoding='utf-8')
        (self.root / 'persona' / 'lan.md').write_text('Lan is a designer.', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text(CONFIG, encoding='utf-8')
        self.cfg = load_character(self.root, 'test')
        self.store = Store(self.root / 'data')
        (self.root / 'data' / 'test').mkdir(parents=True, exist_ok=True)
        (self.root / 'data' / 'test' / 'about-lan.md').write_text('Lan likes blue.\n', encoding='utf-8')
        self.prompts = []

    def chat(self):
        def fake_model(messages, **kwargs):
            self.prompts.append((list(messages), kwargs.get('tools')))
            return ('ok', 10, 1, 0)
        return Chat(self.cfg, self.store, Budget(self.store), Mock(side_effect=fake_model), output=lambda _: None)

    def test_user_persona_and_learned_context_are_injected(self):
        chat = self.chat()
        add_note(chat.profile, 'growth', 'Anger needs repair, not a report.')
        chat.profile.invoke('ongoing_update', {'action': 'add', 'text': 'Lan is angry and has not replied.'})
        chat.send('hello')
        messages = self.prompts[0][0]
        contents = [m['content'] for m in messages if isinstance(m.get('content'), str)]
        self.assertEqual(contents[0], 'Fictional persona')
        self.assertIn('LAN\'S OWN SETTINGS', contents[1])
        self.assertTrue(any('RELATIONSHIP GROWTH' in c and 'Anger needs repair' in c for c in contents))
        self.assertTrue(any('IMPORTANT FACTS' in c and 'Lan likes blue.' in c for c in contents))
        self.assertTrue(any('ONGOING' in c and 'Lan is angry' in c for c in contents))
        ongoing_index = next(i for i, m in enumerate(messages) if 'ONGOING' in str(m.get('content')))
        user_index = next(i for i, m in enumerate(messages) if m.get('role') == 'user')
        self.assertLess(ongoing_index, user_index)

    def test_about_user_learns_and_replaces_a_routine_via_the_chat_tools(self):
        self.cfg.tools = {**(self.cfg.tools or {}), 'enabled': True, 'max_steps': 4,
                          'tool_groups': ['memory_admin']}
        self.cfg.provider['max_input_tokens'] = 32768
        self.requests = []
        dialogue = [
            ('I usually sleep in the morning.', 'Lan usually sleeps in the morning.'),
            ('My routine changed. I usually sleep at midnight now.', 'Lan usually sleeps at midnight now.'),
        ]

        def response(content='', name=None, args=None):
            wire = {'role': 'assistant', 'content': content}
            calls = []
            if name:
                call_id = name + '-about-user'
                arguments = json.dumps(args)
                f = {'name': name, 'arguments': arguments}
                calls.append(SimpleNamespace(id=call_id, function=SimpleNamespace(**f)))
                wire['tool_calls'] = [{'id': call_id, 'type': 'function', 'function': f}]
            return SimpleNamespace(content=content, tool_calls=calls, model_dump=lambda **_: wire), 10, 1, 0

        def model(messages, **kwargs):
            self.requests.append(messages)
            query = next(row['content'] for row in reversed(messages) if row['role'] == 'user')
            match = next(((said, fact) for said, fact in dialogue if said in query), None)
            if not match:
                return response('hey')
            _, fact = match
            instruction = next(row['content'] for row in messages if 'Current user message references' in (row.get('content') or ''))
            source = re.findall(r'chat:[a-zA-Z0-9_-]+', instruction)[-1]
            self.assertIn('section "facts"', instruction)
            self.assertIn('profile_edit', {t['function']['name'] for t in kwargs['tools']})
            results = [row['content'] for row in messages if row['role'] == 'tool']
            if not results:
                return response(name='profile_manifest', args={'section': 'facts'})
            if len(results) == 1:
                entries = json.loads(results[-1])['sections']['facts']['entries']
                old = next((row for row in entries if row['text'] == dialogue[0][1]), None)
                op = {'op': 'replace', 'id': old['id']} if old else {'op': 'add'}
                return response(name='profile_edit', args={'section': 'facts', 'ops': [
                    {**op, 'text': fact, 'sources': [source]}]})
            self.assertIn('Saved', results[-1])
            return response('got it')

        chat = Chat(self.cfg, self.store, Budget(self.store), Mock(side_effect=model), output=lambda _: None)
        with patch.object(chat.profile, '_plan_edit', wraps=chat.profile._plan_edit) as plan:
            for i, (said, _) in enumerate(dialogue):
                self.requests.clear()
                self.assertEqual('got it', chat.send(said, message_id=f'routine-{i}'))
                self.assertEqual(i + 1, plan.call_count)
        versions = [json.loads(line) for line in chat.profile.versions.read_text(encoding='utf-8').splitlines()]
        self.assertEqual([['chat:routine-0'], ['chat:routine-1']],
                         [row['sources'] for row in versions if row['tool'] == 'profile_edit'])
        reopened = Chat(self.cfg, self.store, Budget(self.store), Mock(side_effect=model), output=lambda _: None)
        for autonomy in (False, True):
            self.requests.clear()
            reopened.send('Hey.', message_id='new-context', autonomy=autonomy)
            system = '\n'.join(row['content'] for row in self.requests[0] if row['role'] == 'system')
            self.assertIn(dialogue[1][1], system)
            self.assertNotIn(dialogue[0][1], system)
            self.assertNotIn('chat:routine-', system)
            self.assertIn('Do not infer their current state', system)

    def test_deleting_only_relationship_source_downgrades_next_request_after_restart(self):
        chat = self.chat()
        agreement = '以后别猜我的心情，直接问。'
        chat.send(agreement, message_id='source1')
        add_note(chat.profile, 'relationship', agreement, status='confirmed', sources=['chat:source1'])
        self.assertEqual(chat.profile.relationship_items()[0]['status'], 'confirmed')

        chat.delete_messages(['source1'])
        reopened = self.chat()
        self.assertEqual(reopened.profile.relationship_items()[0]['status'], 'uncertain')
        reopened.send('早。')
        context = [m['content'] for m in self.prompts[-1][0] if m['role'] == 'system'
                   and isinstance(m['content'], str) and agreement in m['content']]
        self.assertTrue(context)
        self.assertTrue(all('(not confirmed yet) ' + agreement in block for block in context))

    def test_persona_reload_applies_next_request(self):
        chat = self.chat()
        chat.send('hello')
        (self.root / 'persona' / 'test.md').write_text('A new persona', encoding='utf-8')
        chat.reload_persona()
        self.assertEqual(chat.cfg.persona, 'A new persona')
        chat.send('again')
        self.assertEqual(self.prompts[-1][0][0]['content'], 'A new persona')

    def test_tool_call_identity_distinguishes_a_retry_from_a_new_todo(self):
        chat = self.chat()

        def run(call_id):
            call = SimpleNamespace(
                id=call_id,
                function=SimpleNamespace(
                    name='ongoing_update',
                    arguments=json.dumps({'action': 'add', 'text': 'Buy stamps.'}),
                ),
            )
            return chat._execute_tool_call(call, 'req-1', f'0:{call_id}', False, [ONGOING_TOOL])

        first = run('call-a')
        retry = run('call-a')
        second = run('call-b')
        self.assertEqual('成功', first.state)
        self.assertEqual(first.result, retry.result)
        self.assertEqual('成功', second.state)
        self.assertNotEqual(first.result, second.result)
        active = [row for row in chat.profile.read()['ongoing']['items'] if row['status'] == 'active']
        self.assertEqual(2, len(active))
        self.assertEqual({'Buy stamps.'}, {row['text'] for row in active})
