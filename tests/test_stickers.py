import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.chat_fixture import TINY_GIF as GIF
from tests.chat_fixture import TINY_PNG as PNG
from veil.chat import stickers
from veil.chat.stickers import (
    StickerError,
    StickerLibrary,
    parse_sticker_text,
    run_tool,
)

SVG = '<svg viewBox="0 0 10 10"><circle cx="5" cy="5" r="4" fill="red"/></svg>'


class StickerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.library = StickerLibrary(Path(self.tmp.name) / 'stickers',
                                      fetch=lambda url: GIF if url.endswith('.gif') else PNG)

    def test_pasted_collections_become_name_and_link_rows(self):
        rows, skipped = parse_sticker_text(
            '1. 打人：https://a.test/1.gif\nhttps://a.test/two.png\n看不懂这行\n'
            '开心 https://a.test/3.webp 哭 https://a.test/4.png\n打人：https://a.test/1.gif')
        self.assertEqual([r['name'] for r in rows], ['打人', 'two', '开心', '哭'])
        self.assertEqual(skipped, ['看不懂这行'])

    def test_empty_packs_do_not_consume_sticker_capacity(self):
        for i in range(61):
            self.library.add_pack(str(i))
        self.library.add_bytes('60', 'ok', PNG)

    def test_pack_sticker_names_are_complete_unique_and_findable(self):
        self.library.add_pack('丑猫')
        first = self.library.add_bytes('丑猫', '打人打人打人打人打人打人', PNG)
        second = self.library.add_bytes('丑猫', first['name'], GIF)
        self.assertEqual(first['name'], '打人' * 6)
        self.assertNotEqual(first['name'], second['name'])
        self.assertEqual(self.library.find('丑猫', first['name'].upper())['id'], first['id'])
        self.assertEqual(stickers.marker('丑猫', '打人'), '[表情包：丑猫/打人]')
        self.assertEqual(self.library.resolve_marker('[表情包：丑猫/' + first['name'] + ']\n好')['id'], first['id'])

    def test_rename_and_delete_remove_files(self):
        pack = self.library.add_pack('p')
        sticker = self.library.add_bytes('p', 'a', PNG)
        self.assertEqual(self.library.rename_sticker(sticker['id'], 'b'), 'b')
        self.assertTrue(self.library.read_file(sticker['file']))
        self.assertEqual(self.library.snapshot()['history']['[表情包：p/a]'], sticker['file'])
        self.library.delete_sticker(sticker['id'])
        for old in ('a', 'b'):
            self.assertNotEqual(self.library.add_bytes('p', old, PNG)['name'], old)
        self.assertIsNone(self.library.read_file(sticker['file']))
        self.library.delete_pack(pack['id'])
        self.assertEqual(self.library.snapshot(), {'packs': []})

    def test_failed_owner_delete_keeps_the_id_for_retry_after_restart(self):
        pack = self.library.add_pack('p')
        for whole in (False, True):
            item = self.library.add_bytes('p', 'cat', PNG)
            self.library.rename_sticker(item['id'], 'bird' if whole else 'dog')
            method, key = ('delete_pack', pack['id']) if whole else ('delete_sticker', item['id'])
            with patch.object(self.library, '_save', side_effect=OSError), self.assertRaises(OSError):
                getattr(self.library, method)(key)
            unlink = Path.unlink

            def busy(path, **kwargs):
                if path.name == item['file']:
                    raise PermissionError
                unlink(path, **kwargs)

            with patch.object(Path, 'unlink', busy), self.assertRaises(StickerError):
                getattr(self.library, method)(key)
            self.library = StickerLibrary(self.library.root)
            self.assertEqual(self.library.snapshot()['packs'][0]['stickers'][0]['id'], item['id'])
            self.assertIsNotNone(self.library.read_file(item['file']))
            getattr(self.library, method)(key)
            getattr(self.library, method)(key)
            self.assertIsNone(self.library.read_file(item['file']))

    def test_corrupt_picture_rejected_on_import_and_after_disk_damage(self):
        with self.assertRaises(StickerError):
            self.library.add_bytes('cats', 'cat', PNG[:8], create_pack=True)
        item = self.library.add_bytes('cats', 'cat', PNG, create_pack=True)
        (self.library.files / item['file']).write_bytes(PNG[:8])
        self.assertIsNone(self.library.read_file(item['file']))
        self.assertEqual(run_tool(self.library, {'pack': 'cats', 'look': 'cat'})[1], '出错')

    def test_links_download_in_bulk_and_report_failures(self):
        self.library.add_pack('狗')

        def fetch(url):
            if 'bad' in url:
                raise StickerError('HTTP 404')
            return PNG
        self.library.fetch = fetch
        added, failed = self.library.add_links('狗', [
            {'name': '一', 'url': 'https://a.test/1.png'}, {'name': '二', 'url': 'https://a.test/bad.png'}])
        self.assertEqual(added, 1)
        self.assertEqual(failed[0]['reason'], 'HTTP 404')

    def test_large_link_batch_reports_the_limit_without_partial_import(self):
        self.library.add_pack('bulk')
        rows = [{'name': str(i), 'url': f'https://a.test/{i}.png'} for i in range(41)]
        with patch.object(self.library, 'fetch', return_value=PNG) as fetch:
            with self.assertRaisesRegex(StickerError, '40'):
                self.library.add_links('bulk', rows)
            fetch.assert_not_called()
        self.assertEqual(self.library.snapshot()['packs'][0]['stickers'], [])

    def test_non_pictures_and_unsafe_svg_are_rejected(self):
        self.library.add_pack('p')
        with self.assertRaises(StickerError):
            self.library.add_bytes('p', 'x', b'<html></html>')
        for bad in ('<svg><script>alert(1)</script></svg>', '<svg onload="x()"></svg>',
                    '<svg><image href="https://evil.test/a.png"/></svg>', 'hello'):
            with self.assertRaises(StickerError):
                stickers.check_svg(bad)
        self.assertIn(b'xmlns', stickers.check_svg(SVG))
        with self.assertRaises(StickerError):
            self.library.add_bytes('p', 'broken', b'<svg><circle></svg>')
        saved = self.library.add_bytes('p', 'dot', SVG.encode())
        (self.library.files / saved['file']).write_bytes(b'<svg>')
        self.assertIsNone(self.library.read_file(saved['file']))

    def test_download_refuses_private_addresses(self):
        for url in ('http://127.0.0.1/a.png', 'http://localhost/a.png', 'ftp://a.test/a.png'):
            with self.assertRaises(StickerError):
                stickers.download_image(url)

    def test_download_deadline_interrupts_a_trickling_http_body(self):
        import http.client
        import socket
        import threading
        import time

        for framing in (b'Content-Length: 65536', b'Transfer-Encoding: chunked'):
            with self.subTest(framing=framing):
                reader, writer = socket.socketpair()
                stop = threading.Event()

                def trickle():
                    try:
                        writer.sendall(b'HTTP/1.1 200 OK\r\n' + framing + b'\r\n\r\n')
                        until = time.monotonic() + 2
                        while time.monotonic() < until and not stop.wait(.025):
                            writer.sendall(b'f')
                    except OSError:
                        pass
                    finally:
                        writer.close()

                thread = threading.Thread(target=trickle, daemon=True)
                thread.start()
                try:
                    response = http.client.HTTPResponse(reader)
                    response.begin()
                    with patch.object(stickers, 'DOWNLOAD_DEADLINE', .2), \
                            patch.object(stickers, '_public_addresses'), \
                            patch.object(stickers.urllib.request, 'getproxies', return_value={}), \
                            patch.object(stickers.urllib.request, 'build_opener') as opener:
                        opener.return_value.open.return_value = response
                        started = time.monotonic()
                        with self.assertRaisesRegex(StickerError, 'download took too long'):
                            stickers.download_image('https://example.invalid/trickling.png')
                    self.assertLess(time.monotonic() - started, 1)
                finally:
                    stop.set()
                    reader.close()
                    thread.join(3)

    def test_deadline_shutdown_is_reported_as_timeout_even_before_next_clock_tick(self):
        from unittest.mock import Mock

        response = Mock()
        response.read1.side_effect = BrokenPipeError('socket was shut down by deadline')
        with patch.object(stickers.time, 'monotonic', return_value=0), \
                patch.object(stickers.threading, 'Timer') as timer:
            timer.return_value.start.side_effect = lambda: timer.call_args.args[1]()
            with self.assertRaisesRegex(StickerError, 'download took too long'):
                stickers._read_image(response, 64, .2)
        response.fp.raw._sock.shutdown.assert_called_once()

    def test_svg_with_crlf_or_immediate_close_is_accepted_and_bad_links_are_skipped(self):
        self.library.add_pack('p')
        self.library.add_bytes('p', 'a', b'<svg>\r\n<rect width="4" height="4"/></svg>')
        self.library.add_bytes('p', 'b', b'<svg\r\n viewBox="0 0 1 1"></svg>')
        rows, skipped = parse_sticker_text('坏：http://[::1/a.png\n好：https://a.test/b.png')
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(skipped), 1)

    def test_a_crafted_index_cannot_delete_files_outside_the_library(self):
        outside = Path(self.tmp.name) / 'precious.txt'
        outside.write_text('keep')
        pack = self.library.add_pack('p')
        data = json.loads(self.library.index_path.read_text(encoding='utf-8'))
        data['packs'][0]['stickers'] = [{'id': 'x', 'name': 'x', 'file': '../../precious.txt', 'by': 'lan'}]
        self.library.index_path.write_text(json.dumps(data), encoding='utf-8')
        self.library.delete_pack(pack['id'])
        self.assertTrue(outside.exists())

    def test_download_resolves_once_and_refuses_names_that_resolve_private(self):
        from unittest.mock import patch
        private = [(2, 1, 6, '', ('10.0.0.5', 80))]
        with patch('veil.chat.stickers.socket.getaddrinfo', return_value=private):
            with self.assertRaises(StickerError):
                stickers.download_image('http://rebind.test/a.png')


class StickerToolTests(unittest.TestCase):
    def setUp(self):
        self.library = StickerLibrary(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.library.add_bytes('丑猫', '打人', PNG, create_pack=True)

    def test_list_and_save_only_suggest_the_enabled_send_tool(self):
        args = {'pack': '丑猫'}
        text, _ = run_tool(self.library, args, send_tool='bubble_up')
        self.assertIn('bubble_up sticker:', text)
        self.assertNotIn('send_message', text)
        text, _ = run_tool(self.library, args, send_tool=None)
        self.assertNotIn('Send one', text)
        text, state = run_tool(self.library, {'pack': '我的', 'add': '红圆', 'svg': SVG}, send_tool='bubble_up')
        self.assertEqual(state, '成功')
        self.assertIn('bubble_up sticker:', text)

    def test_a_wrong_name_or_pack_lists_what_can_be_copied(self):
        self.library.add_pack('空包')
        text, state = run_tool(self.library, {'pack': '丑猫', 'look': '没有'})
        self.assertEqual(state, '被拒绝')
        self.assertIn('丑猫/打人', text)
        self.assertNotIn('Names:  ', text)
        text, state = run_tool(self.library, {'pack': '不存在的包'})
        self.assertEqual(state, '被拒绝')
        self.assertIn('丑猫 (1)', text)
        self.assertIn('空包 (0)', text)

    def test_large_pack_lists_names_beyond_the_first_page(self):
        names = [f'贴纸{i}' + '猫' * 20 for i in range(311)] + ['猫' * 4000]
        with patch.object(self.library, 'names', return_value=('丑猫', names)):
            hint, state = run_tool(self.library, {'pack': '丑猫', 'look': '没有'})
            self.assertEqual(state, '被拒绝')
            self.assertIn('next_offset', hint)
            args, seen = {'pack': '丑猫'}, ''
            while True:
                text, state = run_tool(self.library, args, capacity=1024)
                self.assertEqual(state, '成功')
                self.assertLessEqual(len(text.encode()), 1024)
                page = json.loads(text)
                seen += page['text']
                if page['next_offset'] is None:
                    break
                args.update(offset=page['next_offset'], version=page['version'])
            self.assertEqual(seen.splitlines()[1:], names)

    def test_long_catalog_can_be_read_without_filling_the_tool_description(self):
        catalog = [('猫' * 50 + str(i), i) for i in range(20)] + [('长' * 4000, 0)]
        with patch.object(self.library, 'catalog', return_value=catalog):
            args, seen = {}, ''
            while True:
                text, state = run_tool(self.library, args, capacity=400)
                self.assertEqual(state, '成功')
                self.assertLessEqual(len(text.encode()), 400)
                page = json.loads(text)
                seen += page['text']
                if page['next_offset'] is None:
                    break
                args.update(offset=page['next_offset'], version=page['version'])
            self.assertEqual(seen.splitlines()[1:], [f'{name} ({count})' for name, count in catalog])

    def test_empty_library_is_not_a_read_error(self):
        library = StickerLibrary(self.library.root / 'empty-library')
        text, state = run_tool(library, {'pack': '不存在'})
        self.assertEqual(state, '被拒绝')
        self.assertIn('no sticker packs yet', text)

    def test_peter_looks_only_when_he_asks(self):
        text, state = run_tool(self.library, {'pack': '丑猫', 'look': '打人'})
        self.assertEqual(state, '成功')
        self.assertTrue(text.image_data_uris[0].startswith('data:image/png;base64,'))
        self.assertNotIn('Describe what it shows', text.image_prompt)
        _, state = run_tool(self.library, {'pack': '丑猫', 'look': '没有'})
        self.assertEqual(state, '被拒绝')

    def test_peter_saves_his_own_svg_and_it_can_be_looked_at_as_source(self):
        text, state = run_tool(self.library, {'pack': '我的', 'add': '红圆', 'svg': SVG})
        self.assertEqual(state, '成功')
        self.assertIn('我的/红圆', text)
        self.assertEqual(self.library.find('我的', '红圆')['by'], 'character')
        source, _ = run_tool(self.library, {'pack': '我的', 'look': '红圆'})
        self.assertIn('<circle', source)

    def test_peter_saves_a_lab_picture(self):
        reader = lambda path: {'data': PNG, 'suffix': '.png', 'name': 'a.png'}
        _, state = run_tool(self.library, {'pack': '我的', 'add': '图', 'file': 'lab/a.png'}, reader)
        self.assertEqual(state, '成功')

    def test_owner_can_rename_and_delete_without_breaking_old_chats(self):
        def invoke(**args):
            return run_tool(self.library, args, author='peter')

        self.assertIn('Saved', invoke(pack='own', add='dot', svg=SVG)[0])
        original = self.library.find('own', 'dot')
        self.library.add_bytes('own', 'taken', PNG, by='peter')
        msg, state = invoke(pack='own', rename='dot', name='taken')
        self.assertEqual(state, '被拒绝')
        self.assertIn('dot', msg)
        self.assertIn('own/taken 2', invoke(pack='own', rename='dot', name='taken 2')[0])
        self.assertIn('Renamed', invoke(pack='own', rename_pack='work')[0])
        self.assertIn('Renamed', invoke(pack='work', rename_pack='own')[0])
        self.assertIn('Renamed', invoke(pack='own', rename_pack='work')[0])
        self.assertIn('work/taken 2 (current name)', invoke(pack='own', look='dot')[0])
        self.assertIn('Removed', invoke(pack='work', delete='taken 2')[0])
        self.assertIn('no longer sendable', invoke(pack='own', look='dot')[0])
        self.assertIn('Removed', invoke(pack='work', delete_pack=True)[0])
        self.assertEqual(self.library.names('work'), (None, []))
        reloaded = StickerLibrary(self.library.root)
        history = reloaded.snapshot()['history']
        for pack, name in (('own', 'dot'), ('own', 'taken 2'), ('work', 'taken 2')):
            file = history[stickers.marker(pack, name)]
            self.assertEqual(file, original['file'])
            self.assertIsNotNone(reloaded.read_file(file))
        replacement = reloaded.add_bytes('own', 'dot', PNG, by='peter', create_pack=True)
        self.assertNotEqual(replacement['name'], 'dot')

    def test_own_item_in_mixed_pack_does_not_grant_pack_or_foreign_edit(self):
        self.library.add_bytes('mixed', 'mine', PNG, by='peter', create_pack=True)
        self.library.add_bytes('mixed', 'foreign', PNG, by='user')
        checks = (
            ({'rename_pack': 'renamed'}, 'packs you made'),
            ({'delete_pack': True}, 'packs you made'),
            ({'rename': 'foreign', 'name': 'changed'}, 'stickers you made'),
            ({'delete': 'foreign'}, 'stickers you made'),
        )
        for args, expected in checks:
            with self.subTest(args=args):
                args['pack'] = 'mixed'
                self.assertTrue(stickers.sticker_write_requested(args))
                self.assertIn(expected, run_tool(self.library, args, author='peter')[0])
        self.assertIn('Renamed', run_tool(self.library, {
            'pack': 'mixed', 'rename': 'mine', 'name': 'mine2'}, author='peter')[0])
        self.assertIsNotNone(self.library.find('mixed', 'foreign'))
        self.assertFalse(stickers.sticker_write_requested({'pack': 'mixed', 'look': 'foreign'}))

    def test_rename_to_archived_or_deleted_name_fails_without_overwriting_history(self):
        def invoke(**args):
            return run_tool(self.library, args, author='peter')

        first = self.library.add_bytes('own', 'A', PNG, by='peter', create_pack=True)
        second = self.library.add_bytes('own', 'A', GIF, by='peter')
        self.assertEqual(second['name'], 'A 2')
        self.assertEqual(invoke(pack='own', delete='A')[1], '成功')

        rev_before = self.library.revision
        msg, state = invoke(pack='own', rename='A 2', name='A')
        self.assertEqual(state, '被拒绝')
        self.assertIn('A 2', msg)
        self.assertEqual(self.library.revision, rev_before)
        self.assertEqual(self.library.find('own', 'A 2')['id'], second['id'])
        self.assertIsNone(self.library.find('own', 'A'))
        look_msg, look_state = invoke(pack='own', look='A')
        self.assertEqual(look_state, '成功')
        self.assertIn('archived', look_msg)
        self.assertEqual(self.library.snapshot()['history'][stickers.marker('own', 'A')], first['file'])

        # Renaming to an unused name succeeds and old archived picture remains intact.
        ok_msg, ok_state = invoke(pack='own', rename='A 2', name='B')
        self.assertEqual(ok_state, '成功')
        self.assertIn('own/B', ok_msg)
        self.assertEqual(self.library.snapshot()['history'][stickers.marker('own', 'A')], first['file'])
        self.assertEqual(self.library.snapshot()['history'][stickers.marker('own', 'A 2')], second['file'])
        self.assertEqual(self.library.read_file(first['file'])[0], PNG)
        self.assertEqual(self.library.read_file(second['file'])[0], GIF)

        # User permanent delete also reserves the old name so old chat bubbles never show a new sticker.
        user_old = self.library.add_bytes('own', 'gone', PNG, by='user')
        user_other = self.library.add_bytes('own', 'stay', GIF, by='user')
        self.library.delete_sticker(user_old['id'], by=None)
        with self.assertRaisesRegex(StickerError, 'stay'):
            self.library.rename_sticker(user_other['id'], 'gone', by=None)
        self.assertEqual(self.library.find('own', 'stay')['id'], user_other['id'])

    def test_bad_arguments_are_refused(self):
        for args in ({'offset': -1}, {'pack': 'x', 'add': 'y'}, {'pack': 'x', 'svg': SVG}, {'pack': 'x', 'bogus': 1}):
            self.assertEqual(run_tool(self.library, args)[1], '被拒绝')


if __name__ == '__main__':
    unittest.main()
