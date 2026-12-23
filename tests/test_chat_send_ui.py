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

    def test_wallet_on_phone_and_desktop(self):
        from playwright.sync_api import expect, sync_playwright

        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        token = 'fictional_phone_key_12345'
        (fixture.store.root / 'web_service.json').write_text(json.dumps({
            'port': fixture.port, 'token': web.TOKEN,
            'gateway_token': fixture.server.gateway_token,
        }), encoding='utf-8')
        phone = serve(create_server('127.0.0.1', 0, '127.0.0.0/24', fixture.store.root, token, 'test'))

        def scenario(_):
            self.assertTrue(fixture.wait(lambda: fixture.call('/api/events')[1].get('ready')))
            def request(path, body=None):
                status, data = fixture.call(path, body)
                return {'ok': status == 200, 'status': status, 'data': data}
            with phone as port, sync_playwright() as pw:
                browser = pw.chromium.launch()
                phone_page = browser.new_page(viewport={'width':390,'height':844},has_touch=True,is_mobile=True)
                desktop = browser.new_page()
                desktop.expose_function('fixtureRequest', request)
                desktop.add_init_script("""window.veilDesktop = new Proxy({
                    request: window.fixtureRequest, detachedViews: async () => [],
                    getVisualTheme: async () => 'rose', getCustomCss: async () => ({}),
                    getAvatar: async () => '', getBackground: async () => '', getPinned: async () => false
                }, {get: (target,key) => target[key] || (async () => null)});""")
                phone_page.goto(f'http://127.0.0.1:{port}/mobile/?t={token}')
                desktop.goto((Path(__file__).resolve().parents[1] / 'desktop' / 'chat.html').as_uri())
                phone_page.locator('#mobile-apps').click()
                for page in (phone_page, desktop):
                    page.set_default_timeout(8000)
                    page.locator('button[data-page="bookkeeping"]:visible').first.click()
                    if page == phone_page:
                        rect = page.locator('button[data-bookkeeping-tab="wallet"]').bounding_box()
                        self.assertGreaterEqual(rect['x'], 0)
                        self.assertLessEqual(rect['x']+rect['width'], 390)
                    page.locator('button[data-bookkeeping-tab="wallet"]').click()
                    expect(page.locator('#wallet-pocket')).to_have_text('¥0.00')
                expect(phone_page.locator('#wallet-form')).to_be_hidden()
                phone_page.locator('[data-wallet-action=reward]').click()
                phone_page.locator('[data-wallet-amount="2"]').click()
                expect(phone_page.locator('#wallet-amount')).to_have_value('2')
                phone_page.locator('#wallet-amount').fill('1.01')
                phone_page.locator('#wallet-form button[type=submit]').click()
                expect(phone_page.locator('#wallet-pocket')).to_have_text('¥1.01')
                desktop.evaluate('loadWallet()')
                expect(desktop.locator('#wallet-pocket')).to_have_text('¥1.01')
                desktop.locator('[data-wallet-action=save]').click()
                desktop.locator('#wallet-amount').fill('0.51')
                desktop.locator('#wallet-reason').fill('For books')
                desktop.locator('#wallet-form button[type=submit]').click()
                expect(desktop.locator('#wallet-pocket')).to_have_text('¥0.50')
                expect(desktop.locator('#wallet-savings')).to_have_text('¥0.51')
                phone_page.evaluate('loadWallet()')
                expect(phone_page.locator('#wallet-savings')).to_have_text('¥0.51')
                expect(phone_page.locator('#wallet-history article')).to_have_count(2)
                self.assertEqual(fixture.call('/api/wallet')[1]['pocket_cents'], 50)
                desktop.evaluate("""() => { const request = window.veilDesktop.request;
                    window.veilDesktop.request = async (path, body) => {
                        const result = await request(path, body);
                        return path === '/api/wallet' && body ? new Promise(resolve => window.releaseWallet = () => resolve(result)) : result;
                    } }""")
                desktop.locator('[data-wallet-action=reward]').click()
                expect(desktop.locator('#wallet-amount')).to_have_value('')
                desktop.locator('[data-wallet-amount="1"]').click()
                desktop.locator('#wallet-reason').fill('Delayed receipt')
                desktop.locator('#wallet-form button[type=submit]').click()
                desktop.wait_for_function("typeof window.releaseWallet === 'function'")
                fixture.call('/api/wallet', {'action':'reward','amount_cents':200,'reason':'Newer reward','id':'newer-wallet'})
                desktop.evaluate('loadWallet()')
                expect(desktop.locator('#wallet-pocket')).to_have_text('¥3.50')
                desktop.evaluate('window.releaseWallet()')
                expect(desktop.locator('#wallet-form')).to_be_hidden()
                expect(desktop.locator('#wallet-pocket')).to_have_text('¥3.50')
                phone_page.locator('[data-wallet-action=expense]').click()
                phone_page.locator('#wallet-amount').fill('5.20')
                phone_page.locator('#wallet-reason').fill('Virtual purchase')
                phone_page.locator('#wallet-form button[type=submit]').click()
                expect(phone_page.locator('#wallet-pocket')).to_have_text('−¥1.70')
                desktop.evaluate('loadWallet()')
                expect(desktop.locator('#wallet-pocket')).to_have_text('−¥1.70')
                # A failed latest refresh must not present the previous balance as fresh.
                desktop.evaluate("""() => { const request = window.veilDesktop.request;
                    window.veilDesktop.request = async (path, body) => {
                        if (path === '/api/wallet' && !body) throw Error('offline');
                        return request(path, body);
                    }; window.restoreWalletRequest = () => window.veilDesktop.request = request; }""")
                desktop.evaluate('loadWallet()')
                expect(desktop.locator('#wallet-title')).to_contain_text('未刷新')
                expect(desktop.locator('#wallet-pocket')).to_have_text('−¥1.70')
                desktop.evaluate('window.restoreWalletRequest(); loadWallet()')
                expect(desktop.locator('#wallet-title')).not_to_contain_text('未刷新')
                # A newer refresh can still be in flight when a saved receipt arrives.
                desktop.evaluate("""() => { const request = window.veilDesktop.request;
                    window.veilDesktop.request = async (path, body) => {
                        const result = await request(path, body);
                        return path === '/api/wallet' && !body ? new Promise(resolve => window.releaseRefresh = () => resolve(result)) : result;
                    }; }""")
                desktop.evaluate('delete window.releaseWallet')
                desktop.locator('[data-wallet-action=reward]').click()
                desktop.locator('[data-wallet-amount="1"]').click()
                desktop.locator('#wallet-reason').fill('Overlapping refresh')
                desktop.locator('#wallet-form button[type=submit]').click()
                desktop.wait_for_function("typeof window.releaseWallet === 'function'")
                fixture.call('/api/wallet', {'action':'reward','amount_cents':200,'reason':'Later reward','id':'later-wallet'})
                desktop.evaluate('void loadWallet()')
                desktop.wait_for_function("typeof window.releaseRefresh === 'function'")
                desktop.evaluate('window.releaseWallet()')
                expect(desktop.locator('#wallet-form')).to_be_hidden()
                desktop.evaluate('window.releaseRefresh()')
                expect(desktop.locator('#wallet-pocket')).to_have_text('¥1.30')
                phone_page.evaluate('loadWallet()')
                expect(phone_page.locator('#wallet-pocket')).to_have_text('¥1.30')
                wrong = phone_page.locator('#wallet-history article').filter(has_text='Virtual purchase')
                wrong.click()
                expect(phone_page.locator('#wallet-amount')).to_have_value('5.20')
                phone_page.locator('#wallet-amount').fill('1')
                phone_page.locator('#wallet-reason').fill('Corrected purchase')
                phone_page.mouse.click(5, 5)
                expect(phone_page.locator('#wallet-dialog')).to_be_hidden()
                expect(phone_page.locator('#wallet-pocket')).to_have_text('¥1.30')
                wrong.click()
                phone_page.locator('#wallet-amount').fill('1')
                phone_page.locator('#wallet-reason').fill('Corrected purchase')
                phone_page.locator('#wallet-form button[type=submit]').click()
                expect(phone_page.locator('#wallet-pocket')).to_have_text('¥5.50')
                phone_page.locator('#wallet-history article').filter(has_text='Corrected purchase').click()
                phone_page.locator('#wallet-delete').click()
                expect(phone_page.locator('#wallet-pocket')).to_have_text('¥6.50')
                expect(phone_page.locator('#wallet-history article').filter(has_text='Corrected purchase')).to_have_count(0)
                desktop.evaluate('window.releaseRefresh = undefined; void loadWallet()')
                desktop.wait_for_function("typeof window.releaseRefresh === 'function'")
                desktop.evaluate('window.releaseRefresh()')
                expect(desktop.locator('#wallet-pocket')).to_have_text('¥6.50')
                fixture.call('/api/wallet', {'action':'withdraw','amount_cents':51,'id':'withdraw-all'})
                fixture.call('/api/wallet', {'action':'expense','amount_cents':801,'id':'expense-screenshot'})
                fixture.call('/api/wallet', {'action':'goal','amount_cents':279,'reason':'Stickers','id':'stickers-goal'})
                fixture.call('/api/wallet', {'action':'owe','amount_cents':29,'id':'sticker-debt'})
                phone_page.evaluate('loadWallet()')
                expect(phone_page.locator('#wallet-pocket')).to_have_text('−¥1.29')
                expect(phone_page.locator('#wallet-goal-label')).to_contain_text('还差 ¥4.08')
                self.assertNotIn('iou_cents', fixture.call('/api/wallet')[1])
                expect(phone_page.locator('#wallet-iou')).to_have_count(0)
                browser.close()
        fixture.run_loop(scenario)

    def test_phone_keeps_image_ahead_of_followup_and_shows_reply_dots(self):
        import base64
        from threading import Event
        from playwright.sync_api import expect, sync_playwright

        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        collect, reply = Event(), Event()
        fixture.hub.input_coordinator.wait_for_complete_expression = lambda **_: collect.wait(10)
        def answer(*args, **kwargs):
            reply.wait(10)
            return 'A fictional reply', 100, 20, 10
        fixture.model.side_effect = answer
        token = 'fictional_phone_key_12345'
        (fixture.store.root / 'web_service.json').write_text(json.dumps({
            'port': fixture.port, 'token': web.TOKEN,
            'gateway_token': fixture.server.gateway_token,
        }), encoding='utf-8')

        def scenario(_):
            phone = serve(create_server('127.0.0.1', 0, '127.0.0.0/24', fixture.store.root, token, 'test'))
            try:
                with phone as port, sync_playwright() as pw:
                    browser = pw.chromium.launch()
                    page = browser.new_page(viewport={'width': 390, 'height': 844}, has_touch=True, is_mobile=True)
                    page.set_default_timeout(5000)
                    page.goto(f'http://127.0.0.1:{port}/mobile/?t={token}')
                    page.locator('button[data-page="chat"]:visible').first.click()
                    box, send = page.locator('#box'), page.locator('#send')
                    pixels = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAABgAAAAYCAIAAABvFaqvAAAAKklEQVR4nGP8z0AdwEQlcxhGDSIMRsOIMBgNI8JgNIwIg9EwIgwGXxgBAHuqAS9ARg1/AAAAAElFTkSuQmCC')
                    page.locator('#image-file').set_input_files({'name': 'test.png', 'mimeType': 'image/png', 'buffer': pixels})
                    box.fill('Image sent first')
                    send.click()
                    image = page.locator('.msg.user[data-preview-text="Image sent first"]')
                    expect(image).to_be_visible()
                    page.wait_for_function('() => !sending && !selectedImages.length')
                    box.fill('Text sent second')
                    send.click()
                    box.blur()
                    followup = page.locator('.msg.user[data-message-text="Text sent second"][data-message-id]')
                    expect(followup).to_be_visible()
                    expect(image).to_be_visible()
                    cross_id = 'fixture-cross-device'
                    self.assertEqual(fixture.call('/api/send', {'text': 'Later from the other device',
                                                               'request_id': cross_id})[0], 200)
                    cross = page.locator(f'.msg.user[data-message-id="{cross_id}"]')
                    expect(cross).to_be_visible()
                    expect(page.locator(f'.msg.user[data-message-id="{cross_id}"] + .message-receipt')).to_be_visible()
                    bubbles = page.locator('.msg.user')
                    before = bubbles.evaluate_all('(nodes) => nodes.map(node => node.dataset.messageText)')
                    fixture.hub.push('assistant', 'Reply from the other device')
                    later_reply = page.locator('.msg.assistant[data-message-text="Reply from the other device"]')
                    expect(later_reply).to_be_visible()
                    self.assertEqual(
                        page.locator('.msg.user, .msg.assistant').evaluate_all(
                            '(nodes) => nodes.map(node => node.dataset.messageText)'),
                        before + ['Reply from the other device'],
                    )
                    page.evaluate('() => document.activeElement.blur()')
                    collect.set()
                    page.wait_for_function("""() => [...document.querySelectorAll('.msg.user')]
                        .some(node => node.dataset.messageText === 'Image sent first' && node.dataset.messageId)""")
                    after = bubbles.evaluate_all('(nodes) => nodes.map(node => node.dataset.messageText)')
                    dots = page.locator('#typing .typing-indicator i').count()
                    reply.set()
                    expected = ['Image sent first', 'Text sent second', 'Later from the other device']
                    self.assertEqual((before, after, dots), (expected, expected, 3))
                    expect(page.locator('#typing')).to_have_count(0)
                    self.assertTrue(fixture.wait(lambda: [
                        row['content'] for row in fixture.store.read('test/chat.jsonl') if row.get('role') == 'user'
                    ] == before))
                    def reject_image(route):
                        route.fulfill(status=503, json={'error': 'fixture', 'message': 'Fixture image refused'})
                    page.route('**/api/send', reject_image)
                    page.locator('#image-file').set_input_files({'name': 'fail.png', 'mimeType': 'image/png', 'buffer': pixels})
                    box.fill('Rejected image')
                    with page.expect_response(lambda res: res.url.endswith('/api/send') and res.status == 503):
                        send.click()
                    expect(page.get_by_text('Fixture image refused', exact=True)).to_be_visible()
                    expect(page.locator('.msg.user[data-preview-text="Rejected image"]')).to_have_count(0)
                    self.assertEqual(bubbles.evaluate_all('(nodes) => nodes.map(node => node.dataset.messageText)'), expected)
            finally:
                collect.set()
                reply.set()

        fixture.run_loop(scenario)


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
                'gateway_token': fixture.server.gateway_token,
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
