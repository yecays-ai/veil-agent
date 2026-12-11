import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from veil.autonomy import phone_push
from veil.core.agent_types import ChatOutput
from veil.system.diagnostics import recent_issues
from veil.system.ledger_recovery import Store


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

    def test_failed_push_reaches_diagnostics_without_chat_or_key(self):
        with TemporaryDirectory() as folder, patch.object(phone_push, 'Thread') as worker:
            cfg = SimpleNamespace(root=folder, name='Companion', id='fictional')
            store = Store(Path(folder) / 'data')
            Path(folder, '.env').write_text(
                'VEIL_BARK_TEST_LINK=https://api.day.app/dummy-example/test', encoding='utf-8')
            visible = []
            publish = phone_push.for_wake(visible.append, cfg, store=store)
            for i, (status, data) in enumerate(((200, b'{"code":200}'), (200, b'{"code":403,"message":"dummy-example"}'),
                                                (503, b''), (None, None))):
                publish(ChatOutput('private chat text', message_id=str(i)))
                args = worker.call_args.kwargs
                with patch.object(phone_push, 'HTTPSConnection') as connection:
                    transport = connection.return_value
                    if status is None:
                        transport.request.side_effect = OSError('dummy-example')
                    else:
                        response = MagicMock(status=status)
                        response.read.return_value = data
                        transport.getresponse.return_value.__enter__.return_value = response
                    args['target'](*args['args'], **args['kwargs'])
                    transport.request.assert_called_once()
            concerns = recent_issues(store.root, cfg.id)
            self.assertEqual(len(visible), 4)
            self.assertEqual(len(concerns), 3)
            self.assertTrue(all(row['kind'] == 'bark_push_failed' and row['module_label'] == '手机通知'
                                for row in concerns))
            details = {row['detail'] for row in concerns}
            self.assertEqual(details, {'Bark 拒收，返回代码 403。', 'Bark 返回 HTTP 503，未确认送达。',
                                       '连接中断或返回无效，无法确认 Bark 是否收到。'})
            raw = (store.root / cfg.id / phone_push.FAILURE_LOG).read_text(encoding='utf-8')
            self.assertNotIn('private chat text', raw)
            self.assertNotIn('dummy-example', raw)

    def test_opt_out_is_silent_but_an_invalid_config_records_an_issue(self):
        with TemporaryDirectory() as folder, patch.object(phone_push, 'Thread') as worker:
            cfg = SimpleNamespace(root=folder, name='Companion', id='fictional')
            store = Store(Path(folder) / 'data')
            phone_push.notify(cfg, 'chat', store=store)
            self.assertEqual(recent_issues(store.root, cfg.id), [])
            Path(folder, '.env').write_text(
                'VEIL_BARK_TEST_LINK=https://api.day.app/wrong', encoding='utf-8')
            phone_push.notify(cfg, 'chat', store=store)
            worker.assert_not_called()
            row, = recent_issues(store.root, cfg.id)
            self.assertFalse(row['confirmed'])  # No specific chat turn correlation.
            self.assertIn('未发出', row['detail'])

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


    def test_web_push_encrypts_payload_and_never_follows_redirects(self):
        import base64
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        from requests import Session, Response

        def b64(raw):
            return base64.urlsafe_b64encode(raw).decode().rstrip('=')

        public = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
            Encoding.X962, PublicFormat.UncompressedPoint)
        target = 'https://web.push.apple.com/fixture'
        subscription = {'endpoint': target, 'keys': {'p256dh': b64(public), 'auth': b64(b'a' * 16)}}
        with TemporaryDirectory() as folder:
            phone_push.web_push_settings(folder, 'fixture', {'subscription': subscription})

            def transmit(request, **kwargs):
                self.assertEqual(request.url, target)
                self.assertFalse(kwargs['allow_redirects'])
                self.assertEqual(request.headers['content-encoding'], 'aes128gcm')
                self.assertTrue(request.headers['Authorization'].lower().startswith('vapid '))
                response = Response()
                response.status_code = 201
                response._content = b''
                return response

            with patch.object(Session, 'send', side_effect=transmit) as send:
                self.assertEqual(phone_push.web_push_settings(folder, 'fixture', {'test': True})[0], 200)
                send.assert_called_once()
