"""P7-04: test the shipped desktop and phone composers over a local, fictional Hub."""
import json
import os
from contextlib import nullcontext
from pathlib import Path
from threading import Thread
import unittest

import test_web as web
from test_mobile_lan import serve
from veil.server.mobile_gateway import create_server


# Change only the result returned to the composer, not the server's recorded receipt.
LATE_RESULT = r"""async (next, path, fail) => {
    if (path !== '/api/send') return next();
    if (window.testSendMode === 'reject') return fail();
    const reply = await next();
    if (!reply.ok || window.testSendMode !== 'late') return reply;
    return new Promise(resolve => { window.releaseSend = () => resolve(fail()); });
}"""


@unittest.skipUnless(os.environ.get('VEIL_REQUIRE_CHAT_UI') == '1', 'requires a local browser')
class ChatSendUITests(unittest.TestCase):
    def test_desktop_receipt_and_retry(self):
        self.check_delivery(mobile=False)

    def test_phone_gateway_receipt_and_retry(self):
        self.check_delivery(mobile=True)

    def check_delivery(self, *, mobile):
        from playwright.sync_api import expect, sync_playwright

        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        suffix = '/mobile/?t=fictional_phone_key_12345'
        url = (Path(__file__).resolve().parents[1] / 'desktop' / 'chat.html').as_uri()
        phone = nullcontext(None)
        if mobile:
            (fixture.store.root / 'web_service.json').write_text(json.dumps({
                'port': fixture.port, 'token': web.TOKEN,
                'gateway_token': fixture.server.RequestHandlerClass.gateway_token,
            }), encoding='utf-8')
            phone = serve(create_server('127.0.0.1', 0, '127.0.0.0/24', fixture.store.root,
                                        'fictional_phone_key_12345', 'test'))

        def scenario(_):
            self.assertTrue(fixture.wait(lambda: fixture.call('/api/events')[1].get('ready')))
            sent, errors = [], []

            def request(route, body=None):
                if route == '/api/send':
                    sent.append(body['request_id'])
                status, data = fixture.call(route, body)
                return {'ok': status == 200, 'status': status, 'data': data}

            with phone as port, sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={'width':390,'height':844},has_touch=True,is_mobile=True) if mobile else browser.new_page()
                page.on('pageerror', lambda exc: errors.append(str(exc)))
                if mobile:
                    page.on('request', lambda req: sent.append(req.post_data_json['request_id'])
                            if req.url.endswith('/api/send') else None)
                    transport = r"""
                    const fetchLocal = window.fetch.bind(window);
                    window.fetch = (path, options) => inject(() => fetchLocal(path, options), path,
                        () => new Response('{"error":"storage"}', {status:503}));
                    """
                else:
                    page.expose_function('fixtureRequest', request)
                    transport = r"""
                    window.veilDesktop = new Proxy({
                        request: (path, body) => inject(() => window.fixtureRequest(path, body), path,
                            () => ({ok:false,status:503,data:{error:'storage'}})),
                        detachedViews: async () => [], getVisualTheme: async () => 'rose',
                        getCustomCss: async () => ({}), getAvatar: async () => '',
                        getBackground: async () => '', getPinned: async () => false,
                    }, {get: (target,key) => target[key] || (async () => null)});
                    """
                page.add_init_script(f"(() => {{const inject={LATE_RESULT}; window.testSendMode='late'; {transport}}})()")
                page.set_default_timeout(8000)
                page.goto(f'http://127.0.0.1:{port}{suffix}' if mobile else url)
                if mobile:
                    page.locator('button[data-page="chat"]:visible').first.click()
                else:
                    tray = page.locator('#composer-tray')
                    self.assertTrue(tray.is_hidden())
                    for action in ('sticker-button', 'transfer-button', 'gift-button', 'image-button'):
                        self.assertEqual(tray.locator('#' + action).count(), 1, action)
                composer, send = page.locator('#box'), page.locator('#send')
                sentence = 'Same message on purpose'
                composer.fill(sentence)
                send.click()
                page.wait_for_function('() => !!window.releaseSend')
                first, = sent
                expect(page.locator(f'.msg.user[data-message-id="{first}"]')).to_have_count(1)
                page.evaluate('() => window.releaseSend()')
                page.wait_for_function('() => !sending && !busy')
                expect(composer).to_have_value('')
                expect(page.locator(f'.msg.error[data-request-id="{first}"]')).to_have_count(0)

                page.evaluate("() => window.testSendMode='reject'")
                composer.fill(sentence)
                send.click()
                page.wait_for_function('() => !sending')
                expect(composer).to_have_value(sentence)
                self.assertEqual(sent,[first])
                page.evaluate("() => window.testSendMode='ok'")
                send.click()
                expect(composer).to_have_value('')
                page.wait_for_function('() => !sending')
                _, second = sent
                self.assertNotEqual(first,second)
                expect(page.locator(f'.msg.user[data-message-id="{second}"]')).to_have_count(1)
                self.assertTrue(fixture.wait(lambda: [row.get('message_id') for row in
                    fixture.store.read('test/chat.jsonl') if row.get('role')=='user'] == [first,second]))
                if mobile:
                    from veil.chat.interactions import execute_message_interact
                    execute_message_interact(fixture.hub.chat, json.dumps({
                        'action': 'favorite', 'message_id': first, 'favorite': True,
                    }))
                    first_bubble = page.locator(f'.msg[data-message-id="{first}"]')
                    second_bubble = page.locator(f'.msg[data-message-id="{second}"]')
                    expect(first_bubble.locator('.msg-char-favorite')).to_be_visible()
                    second_bubble.tap()
                    page.get_by_role('menuitem', name='收藏', exact=True).tap()
                    expect(second_bubble.locator('.msg-favorite')).to_be_visible()
                    favorites = page.get_by_role('button', name='只看收藏的消息')
                    self.assertGreaterEqual(favorites.bounding_box()['height'], 44)
                    self.assertLessEqual(favorites.bounding_box()['x'] + favorites.bounding_box()['width'],
                                         page.locator('#mobile-settings').bounding_box()['x'])
                    favorites.tap()
                    expect(favorites).to_have_attribute('aria-pressed', 'true')
                    expect(page.locator('#col .msg[data-message-id]:visible')).to_have_count(2)
                    second_bubble.tap()
                    page.get_by_role('menuitem', name='取消收藏', exact=True).tap()
                    expect(second_bubble).to_be_hidden()
                    favorites.tap()
                    expect(second_bubble).to_be_visible()

                answers = []
                worker = Thread(target=lambda: answers.append(fixture.hub.approval('Fictional approval')), daemon=True)
                worker.start()
                self.assertTrue(fixture.wait(lambda: fixture.hub.pending is not None))
                approval_id = fixture.hub.pending
                card = page.locator(f'.approval[data-id="{approval_id}"]')
                try:
                    expect(card).not_to_have_class('approval done')
                    expect(card).to_be_visible()
                    self.assertEqual(fixture.call('/api/approve', {'id': approval_id, 'answer': 'n'})[0], 200)
                    expect(card).to_have_class('approval done')
                finally:
                    if fixture.hub.pending == approval_id:
                        fixture.hub.answer(approval_id, 'n')
                    worker.join(3)
                self.assertEqual(answers, ['n'])
                self.assertFalse(errors,errors)
                browser.close()

        fixture.run_loop(scenario)
