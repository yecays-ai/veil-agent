"""Queued QQ input is inert once its channel is switched off or unbound."""

import threading
from unittest.mock import patch

from tests.qq_fixture import QQFixture, eventually
from veil.core.budget import ActivityState
from veil.core.veil_agent import Store
from veil.server.web_agent import Hub, serve_chat


class QQOffTest(QQFixture):
    @property
    def intake(self):
        return f'{self.chat.cfg.id}/incoming-submissions.jsonl'

    def assert_cancelled(self, message_ids):
        def outcomes():
            latest = {r['message_id']: r for r in self.store.read(self.intake)}
            return all(latest.get(mid, {}).get('state') == 'cancelled' for mid in message_ids)

        eventually(outcomes)
        cancelled = [r for r in self.store.read(self.intake) if r.get('state') == 'cancelled']
        self.assertEqual([(r['message_id'], r['reason']) for r in cancelled],
                         [(mid, 'qq_disabled') for mid in message_ids])

    def assert_local_chat_works(self):
        self.assertEqual(self.hub.submit('Still here on desktop.', 'local-after-off', source='desktop'), 'accepted')
        eventually(lambda: any(r.get('content') == 'An ordinary reply.' for r in self.store.read(self.chat.path)))
        self.assertEqual(len(self.requests), 1)
        self.assertIn('Still here on desktop.', str(self.requests[0][0]))

    def test_switch_off_drops_queued_qq_without_affecting_local_conversation(self):
        entered, release = threading.Event(), threading.Event()
        real_take = self.hub._take_chat_input

        def gated_take(item):
            if isinstance(item, tuple) and len(item) > 5 and item[5] == 'qq':
                entered.set()
                if not release.wait(5):
                    raise AssertionError('fixture did not release queued input')
            return real_take(item)

        with patch.object(self.hub, '_take_chat_input', side_effect=gated_take):
            try:
                self.endpoint.emit(1200, 301, 'A QQ message waiting for dispatch.')
                self.assertTrue(entered.wait(5))
                self.endpoint.emit(1200, 302, '/quit')
                queued = eventually(lambda: [r['message_id'] for r in self.store.read(self.intake)
                                             if r.get('source') == 'qq' and r.get('state') == 'received']
                                    if self.hub.inbox.qsize() == 1 else None)
                self.assertEqual(len(queued), 2)
                manager = self.chat.mcp_services
                manager.save({'enabled': True, 'services': [{'id': 'qq', 'builtin': True, 'enabled': False}]})
                self.assertFalse(any(t['function']['name'].startswith('mcp__qq__') for t in manager.schemas()))
                _, state, _ = manager.invoke('mcp__qq__private_message', {'peer': 'owner', 'text': 'no'}, None)
                self.assertEqual(state, '被拒绝')
            finally:
                release.set()
            self.assert_cancelled(queued)
        self.assertFalse(self.requests)
        self.assertFalse(any(op == 'send_private_msg' for op, _ in self.endpoint.calls))
        self.assertTrue(self.worker.is_alive())
        self.assert_local_chat_works()

    def test_restart_without_binding_does_not_run_recovered_qq_commands(self):
        self.hub.request_stop()
        self.worker.join(10)
        self.assertFalse(self.worker.is_alive())
        commands = [('qq-command', '/quit'), ('qq-recovered', 'Still waiting on QQ.')]
        for mid, text in commands:
            self.chat.persist_incoming(text, mid, source='qq')
        self.store = Store(self.store.root)
        cfg = self.chat.cfg
        role = self.store.root / cfg.id
        (role / 'qq-account.json').unlink()
        self.hub = Hub('Test', ActivityState(role / 'state.json'), media_root=role / 'media', data_root=self.store.root)
        self.chat = self.make_chat(cfg)
        self.addCleanup(self.chat.mcp_services.close)
        self.worker = threading.Thread(target=serve_chat, args=(self.chat, self.hub, True), daemon=True)
        self.worker.start()
        self.assert_cancelled([mid for mid, _ in commands])
        self.assertEqual([(r['message_id'], r['content']) for r in self.store.read(self.intake)
                          if r.get('state') == 'received'], commands)
        self.assertIsNone(self.chat.mcp_services.channel('qq'))
        self.assertFalse(self.requests)
        self.assert_local_chat_works()
