"""Exercise the existing Brain and QQ evidence across separate autonomous wakes."""

import re
from types import SimpleNamespace

from tests.chat_fixture import _tool_message
from tests.qq_fixture import QQFixture, eventually
from veil.autonomy.autonomy import AutonomyController


class QQBrainTest(QQFixture):
    use_brain = True

    def test_autonomous_wakes_recall_and_update_one_memory_without_changing_qq_evidence(self):
        contact = 'Rowan'
        original = 'The orange postcard is for the library archive, not for me.'
        title = 'Rowan and the orange postcard'
        before = 'I thought Rowan wanted to keep the postcard.'
        after = 'I realized Rowan wanted the library to keep the postcard.'
        source_ref = memory_id = None

        def wake(actions, finish=None):
            step = 0
            completed = []

            def model(messages, tools):
                nonlocal step
                response = next((str(m['content']) for m in reversed(messages) if m['role'] == 'tool'), '')
                if step == len(actions):
                    if finish:
                        finish(response)
                    completed.append(True)
                    return SimpleNamespace(content='决定：不主动发消息。\n原因：只回看了这段经历。', tool_calls=[])
                name, arguments, check = actions[step]
                if check:
                    check(response)
                step += 1
                self.assertIn(name, [t['function']['name'] for t in tools])
                return _tool_message((f'qq-brain-{step}', name, arguments() if callable(arguments) else arguments))

            self.script = model
            self.hub.activity.set(True)
            controller = AutonomyController(self.chat, self.hub)
            controller.run()
            self.assertEqual(completed, [True], str(controller.rows[-1]))

        def check_inbox(response):
            nonlocal source_ref
            self.assertIn(original, response)
            self.assertIn(contact, response)
            source_ref = re.search(r'"ref"\s*:\s*"(qq-[0-9a-f]+)"', response)[1]

        def check_recall(response):
            nonlocal memory_id
            self.assertIn(before, response)
            self.assertIn(source_ref, response)
            memory_id = re.search(r'\[Memory ID: (\S+) \|', response)[1]

        def check_source(response):
            self.assertIn(original, response)
            self.assertIn(source_ref, response)

        def browse_source():
            return {'view': 'source', 'ref': source_ref}

        def body(text):
            return f'{text} QQ source: {source_ref}'

        expand = ('expand_capability', {'groups': ['mcp_qq']}, None)
        self.endpoint.emit(2002, 81, original, nickname=contact)
        eventually(lambda: self.qq.history.browse(owner='1200'))
        self.assertFalse(self.requests)
        wake([
            expand,
            ('mcp__qq__browse', {'view': 'unread'}, None),
            ('hold', lambda: {'title': title, 'content': body(before)}, check_inbox),
        ])
        self.restart_product()
        wake([
            ('expand_capability', {'groups': ['mcp_qq', 'memory_admin']}, None),
            ('recall', {'query': contact}, None),
            ('mcp__qq__browse', browse_source, check_recall),
            ('trace_mem', lambda: {'bucket_id': memory_id, 'content': body(after)}, check_source),
        ])
        self.assertEqual(self.chat.memory.content_for(memory_id).strip(), body(after))
        versions = self.chat.memory._brain_read(lambda reader: reader.versions(memory_id))
        self.assertEqual(len(versions), 1)
        self.assertIn(body(before), versions[0]['old_content'])
        self.restart_product()

        def check_updated(response):
            self.assertEqual(re.findall(r'\[Memory ID: (\S+) \|', response), [memory_id])
            self.assertIn(body(after), response)
            self.assertNotIn(before, response)

        wake([
            expand,
            ('recall', {'query': contact}, None),
            ('mcp__qq__browse', browse_source, check_updated),
        ], finish=check_source)
        self.assertFalse(any(op == 'send_private_msg' for op, _ in self.endpoint.calls))
        self.assertFalse(any(r.get('role') == 'user' for r in self.store.read(self.chat.path)))
