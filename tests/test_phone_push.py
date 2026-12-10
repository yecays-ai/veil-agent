import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from veil.autonomy import phone_push
from veil.core.agent_types import ChatOutput


class PhonePushTests(unittest.TestCase):
    def test_each_visible_autonomous_message_gets_a_private_ping(self):
        with TemporaryDirectory() as folder, patch.object(phone_push, 'Thread') as worker:
            cfg = SimpleNamespace(root=folder, name='Companion')
            path = Path(folder) / '.env'
            path.write_text('VEIL_BARK_TEST_LINK=https://api.day.app/dummy-example/test\n'
                            'VEIL_BARK_OPEN_URL=https://phone.example/\n', encoding='utf-8')
            messages = []
            publish = phone_push.for_wake(messages.append, cfg)
            publish(ChatOutput('not saved'))
            publish(ChatOutput('error', message_id='x', is_error=True))
            publish(ChatOutput('card status', message_id='status', virtual_card_event={'action': 'accept'}))
            worker.assert_not_called()
            publish(ChatOutput('secret chat body', message_id='one'))
            publish(ChatOutput('another bubble', message_id='two'))
            self.assertEqual(len(messages), 5)
            expected = {'device_key': 'dummy-example', 'title': 'Companion',
                        'body': '给你发了一条新消息', 'group': 'VEIL',
                        'url': 'https://phone.example/'}
            self.assertEqual([call.kwargs['args'] for call in worker.call_args_list],
                             [(expected,), (expected,)])
            self.assertEqual(worker.return_value.start.call_count, 2)

    def test_push_icon_is_optional_and_never_carries_chat_credentials(self):
        with TemporaryDirectory() as folder:
            cfg = SimpleNamespace(root=folder, name='Companion')
            path = Path(folder, '.env')
            key = 'VEIL_BARK_TEST_LINK=https://api.day.app/dummy-example/test\n'
            image = 'https://phone.example/mobile/assets/bark-avatar-' + 'a' * 32 + '.jpg'
            path.write_text(key + 'VEIL_BARK_ICON_URL=' + image, encoding='utf-8')
            self.assertEqual(phone_push._payload(cfg)['icon'], image)
            path.write_text(key + 'VEIL_BARK_ICON_URL=' + image + '?t=private-session', encoding='utf-8')
            self.assertNotIn('icon', phone_push._payload(cfg))

    def test_approval_push_does_not_include_request_details(self):
        with TemporaryDirectory() as folder, patch.object(phone_push, 'Thread') as worker:
            cfg = SimpleNamespace(root=folder, name='Companion')
            Path(folder, '.env').write_text(
                'VEIL_BARK_TEST_LINK=https://api.day.app/dummy-example/test', encoding='utf-8')
            phone_push.notify(cfg, 'approval')
            worker.assert_called_once()
            payload, = worker.call_args.kwargs['args']
            self.assertEqual(payload, {'device_key': 'dummy-example', 'title': 'Companion',
                                       'body': '有个申请待你确认', 'group': 'VEIL'})

    def test_no_key_or_private_url_parameters(self):
        with TemporaryDirectory() as folder:
            cfg = SimpleNamespace(root=folder, name='Companion')
            self.assertIsNone(phone_push._payload(cfg))
            Path(folder, '.env').write_text(
                'VEIL_BARK_TEST_LINK=https://api.day.app/dummy-example/test\n'
                'VEIL_BARK_OPEN_URL=https://phone.example/?session=sensitive\n', encoding='utf-8')
            self.assertNotIn('url', phone_push._payload(cfg))
