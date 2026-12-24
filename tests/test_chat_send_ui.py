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
        from veil.chat.delivery import create_virtual_card, act_on_virtual_card

        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.hub.chat = web.Chat(fixture.cfg, fixture.store, web.Budget(fixture.store),
                                    fixture.model, output=fixture.hub.output)
        fixture.hub.ready = True
        fixture.hub.busy = False
        token = 'fictional_phone_key_12345'
        (fixture.store.root / 'web_service.json').write_text(json.dumps({
            'port': fixture.port, 'token': web.TOKEN,
            'gateway_token': fixture.server.gateway_token,
        }), encoding='utf8')

        def request(path, body=None):
            status, data = fixture.call(path, body)
            return {'ok': status == 200, 'status': status, 'data': data}

        def account_balance():
            return next(a['balance_cents'] for a in request('/api/bookkeeping')['data']['accounts']
                        if a['name'] == 'Test cash')

        phone = serve(create_server('127.0.0.1', 0, '127.0.0.0/24', fixture.store.root, token, 'test'))
        with phone as port, sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get('VEIL_CHROMIUM_PATH') or None)
            page = browser.new_page(viewport={'width':430,'height':932},has_touch=True,is_mobile=True)
            page.set_default_timeout(10000)
            page.on('dialog', lambda dialog: dialog.accept())
            page.goto(f'http://127.0.0.1:{port}/mobile/?t={token}')
            page.locator('button[data-page="bookkeeping"]:visible').first.click()
            fr=page.frame_locator('iframe.bookkeeping-frame')
            expect(fr.get_by_text('我们的账本',exact=True)).to_be_visible()
            bounds=page.locator('iframe.bookkeeping-frame').bounding_box()
            self.assertAlmostEqual(bounds['width'],430,delta=2)
            self.assertLessEqual(bounds['y']+bounds['height'],934)
            self.assertLessEqual(bounds['y'],2)
            self.assertGreater(bounds['height'],925)
            expect(page.locator('.topbar')).to_be_hidden()
            expect(page.locator('#phone-tabs')).to_have_count(0)
            fr.get_by_role('button',name='返回应用首页').click()
            expect(page.locator('#mobile-navigation')).to_be_visible()
            page.locator('button[data-page="bookkeeping"]:visible').first.click()
            fr.get_by_text('钱包详情',exact=True).click()
            fr.get_by_role('button',name='新增',exact=True).click()
            fr.get_by_placeholder('账户名称（如：信用卡、外币卡）').fill('Test cash')
            fr.get_by_placeholder('0.00',exact=True).fill('100.50')
            fr.get_by_role('button',name='添加账户').click()
            expect(fr.get_by_text('Test cash',exact=True)).to_be_visible()
            account=next(a for a in request('/api/bookkeeping')['data']['accounts'] if a['name']=='Test cash')
            fr.get_by_role('button',name='记一笔').click()
            fr.get_by_placeholder('写一句备注或名称...').fill('Lunch fixture')
            fr.get_by_label('支付账户（选填，联动余额）').select_option(account['id'])
            for key in ['1','2','.','3','4']:
                fr.get_by_role('button',name=key,exact=True).click()
            fr.get_by_role('button',name='确定',exact=True).click()
            expect(fr.get_by_text('本月支出',exact=False).first).to_be_visible()
            self.assertEqual(account_balance(),8816)
            fr.get_by_role('button',name='流水',exact=True).click()
            fr.get_by_text('Lunch fixture',exact=True).click()
            fr.get_by_label('金额',exact=True).fill('10.50')
            fr.get_by_label('名称',exact=True).fill('Corrected lunch')
            fr.get_by_role('button',name='保存',exact=True).click()
            expect(fr.get_by_text('Corrected lunch',exact=True)).to_be_visible()
            self.assertEqual(account_balance(),9000)
            fr.get_by_text('Corrected lunch',exact=True).click()
            fr.get_by_role('button',name='删除',exact=True).click()
            expect(fr.get_by_text('Corrected lunch',exact=True)).to_have_count(0)
            self.assertEqual(account_balance(),10050)
            fr.get_by_role('button',name='钱包',exact=True).click()
            fr.get_by_text('Peter 的小钱包',exact=True).first.click()
            fr.get_by_role('button',name='+ 奖励',exact=True).click()
            fr.get_by_placeholder('0.00',exact=True).fill('1.01')
            fr.get_by_placeholder('比如：乖乖提醒喝水、哄睡满分...').fill('Reward fixture')
            fr.get_by_role('button',name='确认发奖励').click()
            expect(fr.get_by_text('Reward fixture',exact=True)).to_be_visible()
            self.assertEqual(request('/api/wallet')['data']['pocket_cents'],101)
            self.assertFalse(request('/api/bookkeeping')['data']['transactions'])
            card, _ = create_virtual_card(fixture.hub.chat,'user','transfer',{'amount':'1','note':'Transfer fixture'})
            card_id = card['message_id']
            self.assertEqual(card['virtual_card']['status'],'pending')
            updated, _, _ = act_on_virtual_card(fixture.hub.chat,'assistant',card_id,'receive')
            self.assertEqual(updated['status'],'received')
            self.assertEqual(request('/api/wallet')['data']['pocket_cents'],201)
            self.assertEqual(account_balance(),10050)
            self.assertEqual(next(a['balance_cents'] for a in request('/api/bookkeeping')['data']['accounts'] if a['id']=='alipay'),-100)
            rows=request('/api/bookkeeping')['data']['transactions']
            self.assertEqual([(t['memberId'],t['amount_cents'],t['linkedReceiptId']) for t in rows],
                             [('lan',100,'transfer-' + card_id)])

            desktop=browser.new_page(viewport={'width':1440,'height':900})
            desktop.expose_function('fixtureRequest',request)
            desktop.add_init_script("""window.veilDesktop=new Proxy({request:window.fixtureRequest,
                detachedViews:async()=>[],getVisualTheme:async()=>'rose',getCustomCss:async()=>({}),
                getAvatar:async()=>'',getBackground:async()=>'',getPinned:async()=>false},
                {get:(o,k)=>o[k]||(async()=>null)});""")
            desktop.goto((Path(__file__).resolve().parents[1]/'desktop/chat.html').as_uri())
            desktop.locator('button[data-page="bookkeeping"]:visible').first.click()
            dfr=desktop.frame_locator('iframe.bookkeeping-frame')
            expect(dfr.get_by_text('Reward fixture',exact=True)).to_be_visible()
            page.reload()
            page.locator('button[data-page="bookkeeping"]:visible').first.click()
            fr.get_by_role('button',name='流水',exact=True).click()
            fr.get_by_text('Transfer fixture',exact=True).click()
            expect(fr.get_by_text('前往 Peter 钱包修改小票',exact=True)).to_be_visible()
            expect(fr.get_by_role('dialog',name='账单详情').get_by_text('支付宝',exact=True)).to_be_visible()
            expect(fr.get_by_role('button',name='删除',exact=True)).to_have_count(0)
            browser.close()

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
                if mobile:
                    page.add_init_script("""let fakeHeight;
                        Object.defineProperty(visualViewport, 'height', {get: () => fakeHeight ?? innerHeight});
                        window.testKeyboardHeight = h => {fakeHeight = h; visualViewport.dispatchEvent(new Event('resize'))};
                    """)
                page.add_init_script(f"(() => {{const inject={LATE_RESULT}; window.testSendMode='late'; {transport}}})()")
                page.set_default_timeout(8000)
                page.goto(f'http://127.0.0.1:{port}{suffix}' if mobile else url)
                if mobile:
                    page.locator('button[data-page="chat"]:visible').first.click()
                    draft = page.locator('#box')
                    draft.focus()
                    page.evaluate('testKeyboardHeight(534)')
                    page.wait_for_function("document.documentElement.style.getPropertyValue('--phone-keyboard-height') === '310px'")
                    draft.blur()
                    page.evaluate('testKeyboardHeight(844)')
                    page.locator('#composer-more').click()
                    page.locator('#transfer-button').click()
                    page.locator('#virtual-card-amount').focus()
                    page.evaluate('testKeyboardHeight(280)')
                    expect(page.locator('html.phone-keyboard-open')).to_have_count(1)
                    page.wait_for_function("document.documentElement.style.getPropertyValue('--phone-viewport-height') === '280px'")
                    self.assertEqual(page.evaluate("document.documentElement.style.getPropertyValue('--phone-keyboard-height')"), '310px')
                    page.locator('#virtual-card-close').click()
                    page.evaluate('testKeyboardHeight(844)')
                    page.locator('#composer-more').click()
                    page.locator('#sticker-button').click()
                    expect(page.locator('#sticker-panel')).to_be_visible()
                    self.assertAlmostEqual(page.locator('#sticker-panel').bounding_box()['height'], 306, delta=2)
                    page.locator('#composer-more').click()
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
                if mobile: composer.blur()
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
                if mobile: composer.blur()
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
                    favorites = page.get_by_role('button', name='查看收藏的消息')
                    self.assertGreaterEqual(favorites.bounding_box()['height'], 44)
                    self.assertLessEqual(favorites.bounding_box()['x'] + favorites.bounding_box()['width'],
                                         page.locator('#mobile-settings').bounding_box()['x'])
                    favorites.tap()
                    dialog = page.locator('#chat-search')
                    expect(dialog).to_be_visible()
                    expect(dialog.locator('.archive-message')).to_have_count(2)
                    dialog.locator('[data-close]').click()
                    second_bubble.tap()
                    page.get_by_role('menuitem', name='取消收藏', exact=True).tap()
                    expect(second_bubble.locator('.msg-favorite')).to_have_count(0)
                    favorites.tap()
                    expect(dialog.locator('.archive-message')).to_have_count(1)
                    dialog.locator('[data-close]').click()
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
