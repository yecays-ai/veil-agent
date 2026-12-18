from concurrent.futures import ThreadPoolExecutor
import threading
from unittest.mock import patch

from tests.qq_fixture import QQFixture, eventually
from veil.core.agent_types import UserError
from veil.integrations.qq_history import QQHistory, event_key


class QQAdapterReliabilityTest(QQFixture):
    def test_incoming_archive_retry_does_not_drop_the_dequeued_event(self):
        real = self.qq.history.add
        denied = []

        def fail_once(*args, **kwargs):
            if not denied and args[2] == 'message':
                denied.append(True)
                raise UserError('fixture storage temporarily unavailable')
            return real(*args, **kwargs)

        with patch.object(self.qq.history, 'add', side_effect=fail_once):
            self.endpoint.emit(1200, 801, 'Durable after reconnect.')
            eventually(lambda: len(self.requests) == 1)
        events = [row for row in self.store.read('test/chat.jsonl') if row.get('role') == 'user']
        self.assertEqual(len(events), 1)
        self.assertEqual(QQHistory(self.store, 'test', None).reply_route(events[0]['message_id']), ('1001', '1200'))

    def test_storage_status_leaves_inbound_row_retryable(self):
        real = self.hub.submit
        refused = []

        def fail_once(*args, **kwargs):
            if not refused:
                refused.append(True)
                return 'storage'
            return real(*args, **kwargs)

        with patch.object(self.hub, 'submit', side_effect=fail_once):
            self.endpoint.emit(1200, 802, 'Reattempt local admission.')
            key = event_key('1001', '1200', 'message', 802)
            eventually(lambda: (self.qq.history.by_key(key) or {}).get('state') == 'admitted')
        eventually(lambda: len(self.requests) == 1)
        self.assertEqual(len([row for row in self.store.read('test/chat.jsonl')
                              if row.get('message_id') == key]), 1)

    def test_shutdown_after_durable_admission_preserves_recoverable_receipt(self):
        real = self.chat.persist_incoming

        def persist_then_stop(*args, **kwargs):
            result = real(*args, **kwargs)
            self.hub.request_stop()
            return result

        key = event_key('1001', '1200', 'message', 803)
        with patch.object(self.chat, 'persist_incoming', side_effect=persist_then_stop):
            self.endpoint.emit(1200, 803, 'Recover this on restart.')
            eventually(lambda: self.hub.stopping)
        rows = [r for r in self.store.read('test/incoming-submissions.jsonl') if r.get('message_id') == key]
        self.assertEqual([r['state'] for r in rows], ['received'])
        self.restart_product()
        eventually(lambda: len(self.requests) == 1)
        self.assertEqual(len([row for row in self.store.read('test/chat.jsonl')
                              if row.get('message_id') == key]), 1)

    def test_pre_upgrade_stopped_submission_is_recovered_once(self):
        key = event_key('1001', '1200', 'message', 807)
        self.hub.request_stop()
        self.worker.join(10)
        self.assertFalse(self.worker.is_alive())
        self.qq.history.add(key, '1200', 'message', 807, 1800000000, '', [
            {'type': 'text', 'data': {'text': 'Saved but not queued.'}}], 'submitting')
        self.chat.persist_incoming('Saved but not queued.', key, source='qq')
        self.chat.fail_incoming([key], reason='stopped')
        self.restart_product()
        eventually(lambda: self.qq.history.by_key(key)['state'] == 'admitted')
        eventually(lambda: any(op == 'send_private_msg' for op, _ in self.endpoint.calls))
        self.restart_product()
        self.assertEqual(sum(r.get('message_id') == key for r in self.store.read(self.chat.path)), 1)
        self.assertEqual(len(self.requests), 1)

    def test_saving_mcp_while_qq_waits_for_chat_does_not_deadlock(self):
        entered_submit = threading.Event()
        submit = self.hub.submit

        def signal_submit(*args, **kwargs):
            entered_submit.set()
            return submit(*args, **kwargs)

        with patch.object(self.hub, 'submit', side_effect=signal_submit), ThreadPoolExecutor() as pool:
            with self.hub.cond:
                self.endpoint.emit(1200, 808, 'Chat and settings at the same time.')
                self.assertTrue(entered_submit.wait(5))
                config = {'enabled': True, 'services': [{'id': 'qq', 'builtin': True, 'enabled': True}]}
                # This is the lock boundary of an MCP activation approval.
                pool.submit(self.chat.mcp_services.save, config).result(timeout=3)
            eventually(lambda: len(self.requests) == 1)
        self.assertTrue(self.qq.active())

    def test_slow_space_read_does_not_hold_the_qq_switch(self):
        started, release = threading.Event(), threading.Event()
        qq = self.qq
        original = qq.protocol.client.post
        old_receiver = qq.receiver

        def slow_post(op, **kwargs):
            if op == 'get_qzone_feeds':
                self.assertGreater(kwargs['timeout'].read, 21)
                started.set()
                if not release.wait(5):
                    raise AssertionError('The QQ switch is still waiting for the Space request')
            else:
                self.assertNotIn('timeout', kwargs)
            return original(op, **kwargs)

        self.endpoint.responses['get_qzone_feeds'] = lambda _: {'feeds': []}
        with patch.object(qq.protocol.client, 'post', side_effect=slow_post), ThreadPoolExecutor() as pool:
            request = pool.submit(
                self.chat.mcp_services.invoke, 'mcp__qq__space', {'action': 'feeds'}, None, host_task=False
            )
            try:
                self.assertTrue(started.wait(5))
                self.chat.mcp_services.save(
                    {'enabled': True, 'services': [{'id': 'qq', 'builtin': True, 'enabled': False}]}
                )
                self.assertFalse(qq.active())
                old_receiver.thread.join(2)
                self.assertFalse(old_receiver.thread.is_alive())
                self.assertFalse(request.done())
            finally:
                release.set()
            result, status, _ = request.result(timeout=5)
        self.assertIn('turned off during the read', result)
        self.assertNotEqual(status, '成功')

    def test_slow_owner_photo_does_not_block_receiving_friend_message(self):
        from tests.qq_fixture import PNG

        started, release = threading.Event(), threading.Event()

        def slow_image(url):
            started.set()
            if not release.wait(5):
                raise AssertionError('fixture did not release photo')
            return PNG, 'image/png'

        with patch('veil.integrations.qq_adapter.external_image', side_effect=slow_image):
            try:
                self.endpoint.emit(1200, 804, 'A slow drawing.', extra=[
                    {'type': 'image', 'data': {'url': 'https://example.invalid/large.png'}}])
                self.assertTrue(started.wait(5))
                self.endpoint.emit(2002, 805, 'Friend while downloading.')
                key = event_key('1001', '2002', 'message', 805)
                eventually(lambda: self.qq.history.by_key(key), seconds=2)
                self.assertFalse(self.requests)
            finally:
                release.set()
            eventually(lambda: len(self.requests) == 1)
        self.assertIn('image_url', str(self.requests[0][0]))

    def test_qq_download_accepts_chat_size_without_raising_sticker_limit(self):
        from io import BytesIO
        from random import Random
        from PIL import Image
        from veil.chat.stickers import download_image, StickerError
        from veil.integrations.qq_social import external_image

        buf = BytesIO()
        Image.frombytes('RGB', (1024, 1024), Random(77).randbytes(1024 * 1024 * 3)).save(buf, format='PNG')
        raw = buf.getvalue()
        self.assertGreater(len(raw), 2 * 1024 * 1024)
        self.assertLess(len(raw), 5 * 1024 * 1024)
        url = 'https://example.invalid/large.png'
        with patch('veil.chat.stickers.urllib.request.getproxies', return_value={}), \
                patch('veil.chat.stickers._public_addresses'), \
                patch('veil.chat.stickers.urllib.request.build_opener') as opener:
            opener.return_value.open.side_effect = lambda *a, **k: BytesIO(raw)
            with self.assertRaises(StickerError):
                download_image(url)
            self.assertEqual(external_image(url), (raw, 'image/png'))
            self.endpoint.emit(1200, 806, 'My large drawing.', extra=[
                {'type': 'image', 'data': {'url': url}}])
            eventually(lambda: len(self.requests) == 1)
        self.assertIn('image_url', str(self.requests[0][0]))
        self.assertNotIn('unavailable', self.store.read(self.chat.path)[0]['content'])
