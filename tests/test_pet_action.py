import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from veil.server.http_chat import ChatRoutes


class PetActionTest(TestCase):
    def test_recent_mcp_action_is_shared_in_compact_events_and_expires(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / 'fixture/workspace/mcp-local/.pet-action.json'
            target.parent.mkdir(parents=True)
            chat = SimpleNamespace(store=SimpleNamespace(root=root), cfg=SimpleNamespace(id='fixture'))
            hub = SimpleNamespace(chat=chat, models_reload_pending=False, snapshot=lambda *a, **kw: {})
            routes = SimpleNamespace(hub=hub, headers={})
            with (patch('veil.chat.chat_appearance.current', return_value=None),
                  patch('veil.server.http_chat.activity_revision', return_value=0)):
                def read():
                    return json.loads(ChatRoutes._get_events(routes, {'after': ['1'], 'compact': ['1']}).body)
                stamp = time.time()
                target.write_text(json.dumps({'action': 'nuzzle', 'at': stamp}), encoding='utf-8')
                self.assertEqual(read()['pet_action'], {'action': 'nuzzle', 'at': stamp})
                target.write_text(json.dumps({'action': 'nuzzle', 'at': stamp - 60}), encoding='utf-8')
                self.assertNotIn('pet_action', read())
                target.write_text('{broken', encoding='utf-8')
                self.assertNotIn('pet_action', read())
