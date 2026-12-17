import base64
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from veil.autonomy import phone_push
from veil.system.diagnostics import recent_issues
from veil.system.ledger_recovery import Store


def b64(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


def subscription():
    return {'endpoint': 'https://web.push.apple.com/fixture',
            'keys': {'p256dh': b64(b'\x04' + b'a' * 64), 'auth': b64(b'a' * 16)}}


class PhonePushTests(unittest.TestCase):
    def test_no_subscription_never_starts_a_sender_even_with_old_bark_settings(self):
        with TemporaryDirectory() as folder, patch.object(phone_push, 'Thread') as worker:
            cfg = SimpleNamespace(root=folder, name='Companion', id='fixture')
            store = Store(Path(folder) / 'data')
            Path(folder, '.env').write_text('VEIL_BARK_TEST_LINK=https://api.day.app/dummy-example/test')
            phone_push.notify(cfg, 'chat', store=store)
            phone_push.web_push_settings(store.root, cfg.id, {'subscription': None})
            phone_push.notify(cfg, 'chat', store=store)
            worker.assert_not_called()

    def test_failed_web_push_is_visible_without_the_subscription_or_content(self):
        with TemporaryDirectory() as folder:
            cfg = SimpleNamespace(id='fixture', name='Companion')
            store = Store(Path(folder))
            sub = subscription()
            phone_push.web_push_settings(store.root, cfg.id, {'subscription': sub})
            path = phone_push._web_state_path(store.root, cfg.id)
            with patch.object(phone_push, '_send_web', return_value=410):
                phone_push._deliver_web(path, sub, cfg, 'approval', store, 'a' * 12)
            self.assertFalse(phone_push.web_push_settings(store.root, cfg.id)[1]['subscribed'])
            with patch.object(phone_push, '_send_web') as send:
                phone_push._deliver_web(path, sub, cfg, 'approval', store, 'a' * 12)
                send.assert_not_called()
            row, = recent_issues(store.root, cfg.id)
            self.assertEqual(row['kind'], 'web_push_failed')
            self.assertIn('网页推送失败', row['detail'])
            raw = (store.root / cfg.id / phone_push.FAILURE_LOG).read_text(encoding='utf-8')
            self.assertNotIn(sub['endpoint'], raw)
            self.assertNotIn('a' * 12, raw)


    def test_chat_and_danmaku_notify_with_one_title_and_no_body(self):
        with TemporaryDirectory() as folder:
            cfg = SimpleNamespace(id='fixture')
            store = Store(Path(folder))
            phone_push.web_push_settings(store.root, cfg.id, {'subscription': subscription()})
            with patch('pywebpush.webpush', return_value=SimpleNamespace(status_code=201)) as send:
                self.assertTrue(phone_push.send_screen_notice(cfg, 'danmaku', store))
                self.assertEqual(json.loads(send.call_args.kwargs['data']),
                                 {'kind': 'danmaku', 'title': '给你发了一条弹幕', 'body': ''})
                path = phone_push._web_state_path(store.root, cfg.id)
                self.assertTrue(phone_push._deliver_web(path, subscription(), cfg, 'chat', store, None))
                self.assertEqual(json.loads(send.call_args.kwargs['data']),
                                 {'kind': 'chat', 'title': '给你发了一条新消息', 'body': ''})

    def test_interaction_push_keeps_excerpt_and_skips_a_phone_that_saw_it(self):
        with TemporaryDirectory() as folder:
            cfg = SimpleNamespace(id='fixture')
            store = Store(Path(folder))
            sub = subscription()
            phone_push.web_push_settings(store.root, cfg.id, {'subscription': sub})
            path = phone_push._web_state_path(store.root, cfg.id)
            excerpt = 'Peter 收藏了你的消息：「虚构的摘录」'
            view = (object(), 17)
            with (patch('pywebpush.webpush', return_value=SimpleNamespace(status_code=201)) as send,
                  patch.object(phone_push, '_phone_saw_message', side_effect=[False, True])):
                self.assertTrue(phone_push._deliver_web(path, sub, cfg, 'interaction', store, None, view, excerpt))
                self.assertFalse(phone_push._deliver_web(path, sub, cfg, 'interaction', store, None, view, excerpt))
            send.assert_called_once()
            self.assertEqual({'kind': 'interaction', 'title': '互动提醒', 'body': excerpt},
                             json.loads(send.call_args.kwargs['data']))

    def test_web_push_encrypts_payload_and_never_follows_redirects(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        from requests import Session, Response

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
                self.assertEqual(phone_push._send_web(phone_push._web_state(Path(folder)/'fixture/web-push.json'), 'chat', '聊天消息'), 201)
                send.assert_called_once()
