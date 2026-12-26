"""P7-04: test the shipped desktop and phone composers over a local, fictional Hub."""
import json
import os
import re
from contextlib import nullcontext
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit
from mimetypes import guess_type
import unittest

import test_web as web
from test_mobile_lan import serve
from veil.server.mobile_gateway import create_server


ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "desktop/ui/dist"
RENDERER_URL = "http://localhost:41781/"


def open_renderer(page, suffix=""):
    """Serve the compiled renderer in Playwright, with the actual preload-shaped test bridge."""
    if not (RENDERER / "index.html").is_file():
        raise AssertionError("Build the React renderer before UI tests: npm run build --prefix desktop/ui")

    def static(route):
        name = urlsplit(route.request.url).path.lstrip("/") or "index.html"
        if name.startswith("mobile/bookkeeping/dist/"):
            folder = ROOT / "desktop/bookkeeping/dist"
            name = name.removeprefix("mobile/bookkeeping/dist/")
        else:
            folder = RENDERER
        path = (folder / name).resolve()
        if path.is_relative_to(folder) and path.is_file():
            route.fulfill(path=str(path), content_type=guess_type(str(path))[0])
        else:
            route.fulfill(status=404)
    page.route(RENDERER_URL + "**", static)
    page.goto(RENDERER_URL + suffix)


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

    def paired_chat(self, **identity):
        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        if identity:
            from dataclasses import replace
            fixture.cfg = replace(fixture.cfg, **identity)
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

        return fixture, token, request

    def test_wallet_on_phone_and_desktop(self):
        from playwright.sync_api import expect, sync_playwright
        from veil.chat.delivery import create_virtual_card, act_on_virtual_card

        fixture, token, request = self.paired_chat(name="Mira", user_name="River")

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
            page.locator('[data-app-id="bookkeeping"]').first.click()
            fr=page.frame_locator('iframe[title="我们的账本"]')
            expect(fr.get_by_text('我们的账本',exact=True)).to_be_visible()
            expect(fr.get_by_role('button',name='切换到 River')).to_be_visible()
            expect(fr.get_by_role('button',name='切换到 Mira')).to_be_visible()
            expect(fr.get_by_text('River 的账户余额',exact=True)).to_be_visible()
            page.evaluate("""() => document.querySelector('iframe[title="我们的账本"]').contentWindow
                .postMessage({type:'bookkeepingTheme', memberNames:{lan:' ',peter:'  '}}, location.origin)""")
            expect(fr.get_by_text('用户 的账户余额',exact=True)).to_be_visible()
            page.evaluate("""() => document.querySelector('iframe[title="我们的账本"]').contentWindow
                .postMessage({type:'bookkeepingTheme', memberNames:{lan:'  River ',peter:' Mira  '}}, location.origin)""")
            expect(fr.get_by_text('River 的账户余额',exact=True)).to_be_visible()
            fr.get_by_role('button',name='更换 River 卡面背景').click()
            expect(fr.get_by_text('更换「River 的钱包」卡面背景',exact=True)).to_be_visible()
            fr.get_by_role('button',name='关闭',exact=True).click()
            bounds=page.locator('iframe[title="我们的账本"]').bounding_box()
            self.assertAlmostEqual(bounds['width'],430,delta=2)
            self.assertLessEqual(bounds['y']+bounds['height'],934)
            self.assertLessEqual(bounds['y'],2)
            self.assertGreater(bounds['height'],925)
            expect(page.locator('[data-app-id="messages"]')).to_be_hidden()
            fr.get_by_role('button',name='返回应用首页').click()
            expect(page.locator('[data-app-id="bookkeeping"]').first).to_be_visible()
            page.locator('[data-app-id="bookkeeping"]').first.click()
            fr.get_by_text('钱包详情',exact=True).click()
            fr.get_by_role('button',name='新增',exact=True).click()
            fr.get_by_placeholder('账户名称（如：信用卡、外币卡）').fill('Test cash')
            fr.get_by_placeholder('0.00',exact=True).fill('100.50')
            fr.get_by_role('button',name='添加账户').click()
            expect(fr.get_by_text('Test cash',exact=True)).to_be_visible()
            account=next(a for a in request('/api/bookkeeping')['data']['accounts'] if a['name']=='Test cash')
            fr.get_by_role('button',name='记一笔').click()
            fr.get_by_placeholder('写一句备注或名称...').fill('Lunch fixture')
            fr.get_by_label('支付账户').select_option(account['id'])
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
            fr.get_by_text('Mira 的小钱包',exact=True).first.click()
            fr.get_by_role('button',name='+ 奖励',exact=True).click()
            expect(fr.get_by_text('给 Mira 发奖励',exact=True)).to_be_visible()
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

            returned, _ = create_virtual_card(fixture.hub.chat,'assistant','transfer',{'amount':'0.50','note':'Return fixture'})
            result, _, _ = act_on_virtual_card(fixture.hub.chat,'user',returned['message_id'],'receive')
            self.assertEqual(result['status'],'received')

            desktop=browser.new_page(viewport={'width':1440,'height':900})
            desktop.expose_function('fixtureRequest',request)
            desktop.add_init_script("""window.veilDesktop=new Proxy({request:window.fixtureRequest,
                detachedViews:async()=>[],getVisualTheme:async()=>({visualTheme:'night'}),getAvatar:async()=>'',getPinned:async()=>false},
                {get:(o,k)=>o[k]||(async()=>null)});""")
            open_renderer(desktop, '?view=bookkeeping&detached=1')
            dfr=desktop.frame_locator('iframe[title="我们的账本"]')
            expect(dfr.get_by_text('Reward fixture',exact=True)).to_be_visible()
            expect(dfr.get_by_role('button',name='切换到 River')).to_be_visible()
            expect(dfr.get_by_role('button',name='切换到 Mira')).to_be_visible()
            expect(dfr.get_by_role('button').filter(has_text='Return fixture')).to_contain_text('Mira')
            expect(dfr.get_by_role('button').filter(has_text='Return fixture')).to_contain_text('−¥0.50')
            expect(dfr.get_by_role('button').filter(has_text='Transfer fixture')).to_contain_text('River')
            expect(dfr.get_by_role('button').filter(has_text='Transfer fixture')).to_contain_text('+¥1.00')
            expect(desktop.locator('html')).to_have_attribute('data-theme', 'midnight')
            expect(dfr.locator('html')).to_have_attribute('data-theme', 'midnight')
            fr.get_by_text('Reward fixture', exact=True).click()
            dfr.get_by_text('Reward fixture', exact=True).click()
            editor = dfr.get_by_role('dialog', name='编辑零花钱小票')
            editor.get_by_placeholder('0.00').fill('2.40')
            editor.locator('textarea').fill('Desktop revision')
            editor.get_by_role('button', name='保存修改').click()
            expect(editor).to_be_hidden()
            expect(dfr.get_by_text('Desktop revision', exact=True)).to_be_visible()
            page.bring_to_front()
            with page.expect_response(lambda r: '/api/bookkeeping' in r.url and r.request.method == 'GET') as updated:
                fr.locator('body').evaluate("el => el.ownerDocument.defaultView.dispatchEvent(new Event('focus'))")
            self.assertEqual(updated.value.json()['wallet']['pocket_cents'], 290)
            expect(fr.get_by_text('Desktop revision', exact=True)).to_be_attached()
            stale = fr.get_by_role('dialog', name='编辑零花钱小票')
            expect(stale.locator('textarea')).to_have_value('Reward fixture')
            stale.get_by_role('button', name='删除', exact=True).click()
            expect(stale.get_by_role('status')).to_contain_text('小票已变更')
            self.assertEqual(request('/api/wallet')['data']['pocket_cents'], 290)
            page.reload()  # A shared-app deep link remains on its current page.
            fr.get_by_role('button',name='流水',exact=True).click()
            expect(fr.get_by_role('button').filter(has_text='Transfer fixture').get_by_text('R', exact=True)).to_be_visible()
            fr.get_by_text('Transfer fixture',exact=True).click()
            expect(fr.get_by_text('前往 Mira 钱包修改小票',exact=True)).to_be_visible()
            expect(fr.get_by_role('dialog',name='账单详情').get_by_text('支付宝',exact=True)).to_be_visible()
            expect(fr.get_by_role('button',name='删除',exact=True)).to_have_count(0)

            # The first days of January are still in December's billing cycle.
            self.assertTrue(request('/api/bookkeeping', {'action': 'save_prefs', 'data': {'monthStartDay': 15}})['ok'])
            desktop.clock.set_fixed_time('2027-01-05T12:00:00+08:00')
            desktop.reload()
            expect(dfr.get_by_text('2026年12月', exact=True)).to_be_visible()
            dfr.get_by_text('收支报表', exact=True).click()
            expect(dfr.get_by_label('选择报表时间')).to_have_text('2026年12月')
            expect(dfr.get_by_text('2027年1月', exact=True)).to_have_count(0)
            dfr.get_by_text('手机预览', exact=True).click()
            expect(dfr.locator('header')).to_contain_text('2026年12月')
            browser.close()

    def test_gift_receipts_on_phone_and_desktop(self):
        from playwright.sync_api import expect, sync_playwright
        from veil.chat.delivery import create_virtual_card, card_action
        from veil.server.chat_timeline import bubble_fields

        fixture, token, request = self.paired_chat()
        fixture.hub.chat.bind_channel_hooks(virtual_card_changed=fixture.hub.publish_virtual_card)

        def incoming(content):
            row, _ = create_virtual_card(fixture.hub.chat, 'assistant', 'gift', {'content': content})
            fixture.hub.push('assistant', row['content'], **bubble_fields(fixture.hub, row))
            return row['message_id']

        def outgoing(kind, fields):
            self.assertEqual(fixture.call('/api/message/action', {'action': 'create_' + kind, 'card': {**fields, 'client_id': 'fixture-' + kind}})[0], 200)
            return fixture.store.read(fixture.hub.chat.path)[-1]['message_id']

        accepted, declined = incoming('Fictional flower'), incoming('Fictional book')
        sent = outgoing('gift', {'icon': '🎁', 'content': 'Fictional note'})
        sent_transfer = outgoing('transfer', {'amount': '1', 'note': 'Fictional transfer'})
        for mid, action in ((sent, 'decline'), (sent_transfer, 'receive')):
            self.assertEqual(card_action(fixture.hub.chat, json.dumps({'message_id': mid, 'action': action}))[1], '成功')

        phone = serve(create_server('127.0.0.1', 0, '127.0.0.0/24', fixture.store.root, token, 'test'))
        with phone as port, sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get('VEIL_CHROMIUM_PATH') or None)
            desktop = browser.new_page(viewport={'width':1440,'height':900})
            desktop.expose_function('fixtureRequest', request)
            desktop.add_init_script("""window.veilDesktop=new Proxy({request:window.fixtureRequest,
                detachedViews:async()=>[],getVisualTheme:async()=>({visualTheme:'rose'}),getAvatar:async()=>'',getPinned:async()=>false},
                {get:(o,k)=>o[k]||(async()=>null)});""")
            open_renderer(desktop)
            mobile = browser.new_page(viewport={'width':430,'height':932},has_touch=True,is_mobile=True)
            mobile.goto(f'http://127.0.0.1:{port}/mobile/?t={token}')
            mobile.locator('[data-app-id="messages"]').first.click()
            mobile.locator(".imsg-pinned-card").first.click()
            for page, mid, action, state in ((desktop, accepted, '领取礼物', '已收下'), (mobile, declined, '退回', '已退回')):
                page.locator(f'[data-message-id="{mid}"] [data-message-bubble] button').click()
                dialog = page.get_by_role('dialog', name='礼物详情')
                expect(dialog.get_by_role('button', name='领取礼物')).to_be_visible()
                expect(dialog.get_by_role('button', name='退回')).to_be_visible()
                dialog.get_by_role('button', name=action).click()
                if action == '领取礼物':
                    expect(dialog.get_by_text('Fictional flower',exact=True)).to_be_visible()
                    dialog.get_by_role('button', name='收好珍藏').click()
                expect(page.locator(f'[data-message-id="{mid}"]')).to_contain_text(state)
                page.locator(f'[data-message-id="{mid}"] [data-message-bubble] button').click()
                expect(dialog.get_by_role('button', name='领取礼物')).to_have_count(0)
                expect(dialog.get_by_role('button', name='退回')).to_have_count(0)
                dialog.get_by_role('button', name='关闭').click()

            receipts = request('/api/chat/search?kind=keepsakes')['data']['items']
            receipts = [row for row in receipts if 'virtual_card_event' in row]
            self.assertEqual(len(receipts), 4)
            for page in (desktop, mobile):
                for row in receipts:
                    card = page.locator(f'[data-message-id="{row["id"]}"] [data-message-bubble]')
                    expect(card).to_contain_text('礼物回执' if row['virtual_card_event']['type'] == 'gift' else '转账回执')
                    expect(card).not_to_contain_text('[VEIL')
                page.locator(f'[data-message-id="{sent}"] [data-message-bubble] button').click()
                dialog = page.get_by_role('dialog', name='礼物详情')
                expect(dialog).to_contain_text('Test 已退回')
                expect(dialog.get_by_role('button', name='领取礼物')).to_have_count(0)
                expect(dialog.get_by_role('button', name='退回')).to_have_count(0)
                dialog.get_by_role('button', name='知道了').click()
            browser.close()
        fixture.model.assert_not_called()

    def test_calendar_chat_activity_uses_four_shades_on_both_views(self):
        from datetime import date
        from unittest.mock import patch
        from playwright.sync_api import expect, sync_playwright

        fixture, token, request = self.paired_chat()
        today = date.today()
        days = [today.replace(day=n).isoformat() for n in range(1, 6) if n != today.day][:4]
        counts = dict(zip(days, [301, 401, 501, 601]))
        together = {'today': today.isoformat(), 'days': 1, 'streak': 1, 'since': '',
                    'lit_today': True, 'activity': counts, 'keepsakes': []}

        def assert_shades(page):
            cells = [page.locator(f'button[title*="{count} 条消息"]') for count in counts.values()]
            for cell in cells:
                expect(cell).to_be_visible()
            colors = [cell.evaluate("el => getComputedStyle(el).backgroundColor") for cell in cells]
            self.assertEqual(len(set(colors)), 4, colors)

        gateway = create_server('127.0.0.1', 0, '127.0.0.0/24', fixture.store.root, token, 'test')
        with patch('veil.server.chat_timeline.archive_together', return_value=(200, together)), serve(gateway) as port, sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get('VEIL_CHROMIUM_PATH') or None)
            for view in ['life', 'chat']:
                desktop = browser.new_page(viewport={'width': 1440, 'height': 900})
                desktop.expose_function('fixtureRequest', request)
                desktop.add_init_script('''window.veilDesktop=new Proxy({request:window.fixtureRequest,
                    detachedViews:async()=>[],getVisualTheme:async()=>({visualTheme:'night'}),getAvatar:async()=>'',getPinned:async()=>false},
                    {get:(o,k)=>o[k]||(async()=>null)});''')
                open_renderer(desktop, f'?view={view}&detached=1')
                phone = browser.new_page(viewport={'width': 430, 'height': 932}, has_touch=True, is_mobile=True)
                phone.goto(f'http://127.0.0.1:{port}/mobile/?t={token}')
                phone.locator(f'[data-app-id="{view if view == "life" else "messages"}"]').first.click()
                if view == 'chat':
                    phone.locator('.imsg-pinned-card').first.click()
                for page in [desktop, phone]:
                    page.set_default_timeout(10000)
                    if view == 'chat':
                        page.get_by_role('button', name='查找聊天记录').click()
                        page.get_by_role('button', name='日期', exact=True).click()
                    assert_shades(page)
                    page.close()
            browser.close()

    def test_phone_keeps_image_ahead_of_followup_and_shows_reply_dots(self):
        import base64
        from threading import Event
        from playwright.sync_api import expect, sync_playwright

        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        collect, reply = Event(), Event()
        fixture.hub.input_coordinator.wait_for_complete_expression = lambda **_: collect.wait(60)
        def answer(*args, **kwargs):
            reply.wait(60)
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
                    browser = pw.chromium.launch(executable_path=os.environ.get('VEIL_CHROMIUM_PATH') or None)
                    page = browser.new_page(viewport={'width': 390, 'height': 844}, has_touch=True, is_mobile=True)
                    page.set_default_timeout(5000)
                    page.goto(f'http://127.0.0.1:{port}/mobile/?t={token}')
                    page.locator('[data-app-id="messages"]').first.click()
                    page.locator(".imsg-pinned-card").first.click()
                    box, send = page.get_by_placeholder('和 ',exact=False), page.get_by_role('button',name='发送',exact=True)
                    pixels = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAABgAAAAYCAIAAABvFaqvAAAAKklEQVR4nGP8z0AdwEQlcxhGDSIMRsOIMBgNI8JgNIwIg9EwIgwGXxgBAHuqAS9ARg1/AAAAAElFTkSuQmCC')
                    # Reject an earlier plain-text send. Its ID must not be reused by an attachment caption.
                    sends = []
                    uploads = []
                    reject_plain = True
                    reject_caption = True
                    def observe_send(route):
                        nonlocal reject_plain, reject_caption
                        body = route.request.post_data_json
                        sends.append(body)
                        if body['text'].lstrip().startswith('/'):
                            # Never let a regression execute a real command even in the fixture.
                            route.fulfill(status=503, json={'error': 'command trap', 'message': 'Fixture trapped command'})
                        elif body['text'] == 'Image sent first' and reject_plain:
                            reject_plain = False
                            route.fulfill(status=503, json={'error': 'fixture', 'message': 'Fixture text refused'})
                        elif body['text'] == 'Image sent first' and reject_caption:
                            reject_caption = False
                            route.fulfill(status=503, json={'error': 'fixture', 'message': 'Fixture caption refused'})
                        else:
                            route.continue_()
                    page.route('**/api/send', observe_send)
                    page.on('request', lambda r: uploads.append(r) if r.url.endswith('/api/media') else None)
                    box.fill('Image sent first')
                    send.click()
                    expect(page.get_by_role('button', name=re.compile('Fixture text refused'))).to_be_visible()
                    expect(box).to_have_value('Image sent first')
                    page.get_by_role('button',name='更多功能').click()
                    page.get_by_role('button',name='媒体 / 文件').click()
                    page.locator('input[type=file]').set_input_files({'name': 'test.png', 'mimeType': 'image/png', 'buffer': pixels})
                    box.fill('/quit')
                    send.click()
                    expect(page.get_by_role('button', name=re.compile('带附件的消息不能执行命令'))).to_be_visible()
                    expect(box).to_have_value('/quit')
                    self.assertEqual(len(sends), 1)
                    self.assertEqual(len(uploads), 0)
                    box.fill('Image sent first')
                    send.click()
                    expect(page.get_by_role('button', name=re.compile('Fixture caption refused'))).to_be_visible()
                    expect(box).to_have_value('Image sent first')
                    send.click()
                    image = page.locator('[data-message-id]').filter(has=page.get_by_role('img',name='test.png')).first
                    expect(image).to_be_visible()
                    expect(box).to_have_value('')
                    captions = [v for v in sends if v['text'] == 'Image sent first']
                    self.assertEqual(len(captions), 3)
                    self.assertNotEqual(captions[0]['request_id'], captions[1]['request_id'])
                    self.assertEqual(captions[1]['request_id'], captions[2]['request_id'])
                    self.assertEqual(len(uploads), 1)
                    box.fill('Text sent second')
                    send.click()
                    box.blur()
                    followup = page.locator('[data-message-id]').filter(has_text='Text sent second').first
                    expect(followup).to_be_visible()
                    expect(image).to_be_visible()
                    # The optimistic bubble appears before the HTTP admission finishes.
                    # This test orders three accepted messages, not two simultaneous disk writes.
                    expect(followup.get_by_text(re.compile('^已(送达|读)$'))).to_be_visible()
                    self.assertTrue(fixture.wait(lambda: not fixture.hub.input_coordinator.submission_pending))
                    cross_id = 'fixture-cross-device'
                    cross_status, cross_response = fixture.call('/api/send', {'text': 'Later from the other device',
                                                                             'request_id': cross_id})
                    self.assertEqual(cross_status, 200, cross_response)
                    cross = page.locator(f'[data-message-id="{cross_id}"]')
                    expect(cross).to_be_visible()
                    expect(cross.get_by_text(re.compile('^已(送达|读)$'))).to_be_visible()
                    fixture.hub.push('assistant', 'Reply from the other device')
                    later_reply = page.locator('[data-message-id]').filter(has_text='Reply from the other device').first
                    expect(later_reply).to_be_visible()
                    for first, second in ((image, followup), (followup, cross), (cross, later_reply)):
                        self.assertLess(first.bounding_box()['y'],second.bounding_box()['y'])
                    page.evaluate('() => document.activeElement.blur()')
                    collect.set()
                    try:
                        expect(page.locator('.typing-indicator i')).to_have_count(3, timeout=10000)
                    except AssertionError:
                        print('synthetic reply diagnostics', fixture.hub.busy, fixture.hub.is_user_composing(),
                              [(e.get('kind'), e.get('message_id')) for e in fixture.hub.events[-12:]],
                              page.locator('[data-message-id]').last.inner_text())
                        raise
                    after = [row['content'] for row in fixture.store.read('test/chat.jsonl') if row.get('role') == 'user']
                    dots = page.locator('.typing-indicator i').count()
                    reply.set()
                    expected = ['[图片]', 'Image sent first', 'Text sent second', 'Later from the other device']
                    self.assertEqual((after, dots), (expected, 3))
                    expect(page.locator('.typing-indicator')).to_have_count(0)
                    self.assertTrue(fixture.wait(lambda: [
                        row['content'] for row in fixture.store.read('test/chat.jsonl') if row.get('role') == 'user'
                    ] == expected))
                    # Actual grouped-photo taps select that photo only, and the native lightbox owns focus.
                    image_media = next(row['media'] for row in fixture.store.read('test/chat.jsonl')
                                       if row.get('role') == 'user' and row.get('media'))
                    for index in range(2):
                        fixture.hub.push('assistant', '[图片]', message_id=f'group-photo-{index}',
                                         request_id=f'photo-fixture_{index}', media=image_media)
                    group = page.locator('[data-message-id="group-photo-0"]')
                    toggle = group.locator('.cps-toggle')
                    expect(toggle).to_be_visible()
                    toggle.click()
                    photos = group.locator('.cps-photo')
                    photos.nth(1).click()
                    lightbox = page.get_by_role('dialog', name='查看原图')
                    expect(lightbox).to_be_visible()
                    expect(lightbox.get_by_role('button', name='关闭')).to_be_focused()
                    page.keyboard.press('Escape')
                    expect(lightbox).to_have_count(0)
                    photos.nth(0).click(button='right')
                    page.get_by_text('多选', exact=True).click()
                    expect(page.get_by_text(re.compile(r'已选择\s*1\s*条消息'))).to_be_visible()
                    photos.nth(1).click()
                    expect(page.get_by_text(re.compile(r'已选择\s*2\s*条消息'))).to_be_visible()
                    photos.nth(0).click()
                    expect(page.get_by_text(re.compile(r'已选择\s*1\s*条消息'))).to_be_visible()
                    page.get_by_role('button', name='完成', exact=True).click()

                    raw = b'Fictional attachment contents'
                    attachment = fixture.hub.media.save_attachment({'name': 'fixture.txt', 'suffix': '.txt',
                        'mime': 'text/plain', 'view': 'text', 'size': len(raw), 'data': raw})
                    fixture.hub.push('assistant', 'Attachment fixture', message_id='text-attachment',
                                     attachments=[attachment])
                    page.locator('[data-message-id="text-attachment"]').get_by_text('在聊天里查看', exact=True).click()
                    expect(page.get_by_text(raw.decode(), exact=True)).to_be_visible()
                    expect(page.get_by_role('menu')).to_have_count(0)

                    def reject_image(route):
                        route.fulfill(status=503, json={'error': 'fixture', 'message': 'Fixture image refused'})
                    page.route('**/api/send', reject_image)
                    page.get_by_role('button',name='更多功能').click()
                    page.get_by_role('button',name='媒体 / 文件').click()
                    page.locator('input[type=file]').set_input_files({'name': 'fail.png', 'mimeType': 'image/png', 'buffer': pixels})
                    box.fill('Rejected image')
                    with page.expect_response(lambda res: res.url.endswith('/api/send') and res.status == 503):
                        send.click()
                    expect(page.get_by_role('button',name=re.compile('Fixture image refused'))).to_be_visible()
                    expect(page.locator('[data-message-id]').filter(has=page.get_by_role('img',name='fail.png'))).to_have_count(0)
                    self.assertEqual([row['content'] for row in fixture.store.read('test/chat.jsonl') if row.get('role')=='user'], expected)
            finally:
                collect.set()
                reply.set()

        fixture.run_loop(scenario)


    def test_phone_recording_reaches_native_audio_route(self):
        import base64
        from dataclasses import replace
        from io import BytesIO
        from threading import Event
        from playwright.sync_api import expect, sync_playwright
        from veil.chat.attachment_utils import project_media, voice_recording

        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.cfg = replace(fixture.cfg, provider={**fixture.cfg.provider, 'input_modalities': ['text', 'audio']})
        release = Event()
        fixture.hub.input_coordinator.wait_for_complete_expression = lambda **_: True
        def answer(*args, **kwargs):
            release.wait(20)
            return 'A fictional voice reply', 100, 20, 10
        fixture.model.side_effect = answer
        token = 'fictional_phone_key_12345'
        (fixture.store.root / 'web_service.json').write_text(json.dumps({
            'port': fixture.port, 'token': web.TOKEN, 'gateway_token': fixture.server.gateway_token,
        }), encoding='utf-8')

        def scenario(_):
            phone = serve(create_server('127.0.0.1', 0, '127.0.0.0/24', fixture.store.root, token, 'test'))
            try:
                with phone as port, sync_playwright() as pw:
                    browser = pw.chromium.launch(executable_path=os.environ.get('VEIL_CHROMIUM_PATH') or None,
                                                 args=['--autoplay-policy=no-user-gesture-required'])
                    page = browser.new_page(viewport={'width':430,'height':932}, has_touch=True, is_mobile=True)
                    # Silence from a live stream, not a real microphone or an uploaded audio fixture.
                    page.add_init_script("""navigator.mediaDevices.getUserMedia=async()=>{
                      const c=new AudioContext(); await c.resume();const dest=c.createMediaStreamDestination();
                      const silence=c.createConstantSource();silence.offset.value=0;silence.connect(dest);silence.start();
                      return dest.stream;
                    };""")
                    uploads = []
                    page.on('request', lambda r: uploads.append(r) if r.url.endswith('/api/voice') else None)
                    page.goto(f'http://127.0.0.1:{port}/mobile/?t={token}')
                    page.locator('[data-app-id="messages"]').first.click()
                    page.locator(".imsg-pinned-card").first.click()
                    mic=page.get_by_test_id('ar_mic')
                    mic.click()
                    expect(page.locator('.audio-recorder.recording')).to_be_visible()
                    page.get_by_test_id('ar_cancel').click()
                    expect(page.locator('.audio-recorder.recording')).to_have_count(0)
                    page.wait_for_timeout(300)
                    self.assertEqual(len(uploads),0)
                    mic.click()
                    expect(page.locator('.audio-recorder.recording')).to_be_visible()
                    page.wait_for_timeout(1200)
                    mic.click()
                    expect(page.locator('[data-voice-clock]').last).to_be_visible()
                    expect(page.locator('.typing-indicator i')).to_have_count(3, timeout=10000)
                    self.assertEqual(len(uploads),1)
                    saved, = [r for r in fixture.store.read('test/chat.jsonl') if r['role']=='user']
                    media=saved['media']
                    self.assertEqual(media['mime'],'audio/wav')
                    self.assertTrue(media['filename'].endswith('.wav'))
                    self.assertGreaterEqual(media['duration'],1)
                    raw=(fixture.hub.media.root/media['filename']).read_bytes()
                    ref=voice_recording(fixture.hub.media.root,media)
                    projected=project_media([{'role':'user','content':[ref]}],media_dir=fixture.hub.media.root)
                    self.assertEqual(base64.b64decode(projected[0]['content'][0]['input_audio']['data']),raw)
                    self.assertTrue(fixture.wait(lambda: fixture.model.called))
                    parts=[part for msg in fixture.model.call_args.args[0] if msg['role']=='user' and isinstance(msg['content'], list)
                           for part in msg['content'] if part.get('type')=='input_audio']
                    self.assertEqual([base64.b64decode(part['input_audio']['data']) for part in parts],[raw])
                    expect(page.locator('[data-message-id]').filter(has=page.locator('[data-voice-clock]')).last.get_by_text('已读',exact=True)).to_be_visible()
                    release.set()
                    expect(page.locator('.typing-indicator')).to_have_count(0)
                    browser.close()
            finally:
                release.set()

        with web._mock_transcription(return_value=BytesIO(b'{"text":"fixture transcript"}')):
            fixture.run_loop(scenario)

    def test_voice_upload_success_send_failure_marks_retained_draft(self):
        from playwright.sync_api import expect, sync_playwright

        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.hub.chat = web.Chat(fixture.cfg, fixture.store, web.Budget(fixture.store), fixture.model)
        fixture.hub.ready = True
        token = 'fictional_phone_key_12345'
        (fixture.store.root / 'web_service.json').write_text(json.dumps({
            'port': fixture.port, 'token': web.TOKEN, 'gateway_token': fixture.server.gateway_token,
        }), encoding='utf-8')
        with serve(create_server('127.0.0.1', 0, '127.0.0.0/24', fixture.store.root, token, 'test')) as port, sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get('VEIL_CHROMIUM_PATH') or None)
            page = browser.new_page(viewport={'width':430,'height':932}, has_touch=True, is_mobile=True)
            page.add_init_script("""navigator.mediaDevices.getUserMedia=async()=>{
              const c=new AudioContext(); await c.resume(); const dest=c.createMediaStreamDestination();
              const silence=c.createConstantSource();silence.offset.value=0;silence.connect(dest);silence.start();
              return dest.stream;
            };""")
            fixture.hub.media.start_voice_transcription = lambda *_: None  # No external STT request.
            page.route('**/api/send', lambda route: route.fulfill(status=409, json={'error': 'fixture refused'}))
            page.goto(f'http://127.0.0.1:{port}/mobile/?t={token}&view=chat')
            mic = page.get_by_test_id('ar_mic')
            mic.click()
            expect(page.locator('.audio-recorder.recording')).to_be_visible()
            page.wait_for_timeout(1200)
            with page.expect_response(lambda r: r.url.endswith('/api/voice') and r.status == 202) as upload:
                mic.click()
            media = upload.value.json()['media']
            draft_id = 'voice-draft-' + media['id']
            self.assertGreater((fixture.hub.media.root / media['filename']).stat().st_size, 44)
            draft = page.locator(f'[data-message-id="{draft_id}"]')
            expect(draft.get_by_text('没能发送，可删除这条录音。', exact=True)).to_be_visible()
            expect(draft.locator('audio')).to_have_count(1)
            self.assertEqual(fixture.store.read('test/chat.jsonl'), [])
            browser.close()

    def test_phone_notification_icon_crop_cancel_and_save(self):
        from io import BytesIO
        from PIL import Image
        from playwright.sync_api import expect, sync_playwright

        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.hub.chat = web.Chat(fixture.cfg, fixture.store, web.Budget(fixture.store),
                                    fixture.model, output=fixture.hub.output)
        fixture.hub.ready = True
        token = 'fictional_phone_key_12345'
        (fixture.store.root / 'web_service.json').write_text(json.dumps({
            'port': fixture.port, 'token': web.TOKEN, 'gateway_token': fixture.server.gateway_token,
        }), encoding='utf-8')
        image = Image.new('RGB', (400, 200), 'red')
        image.paste((0, 0, 255), (200, 0, 400, 200))
        buffer = BytesIO()
        image.save(buffer, 'PNG')
        file = {'name': 'fictional.png', 'mimeType': 'image/png', 'buffer': buffer.getvalue()}
        phone = serve(create_server('127.0.0.1', 0, '127.0.0.0/24', fixture.store.root, token, 'test'))
        with phone as port, sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get('VEIL_CHROMIUM_PATH') or None)
            page = browser.new_page(viewport={'width':430,'height':932}, has_touch=True, is_mobile=True)
            page.set_default_timeout(10000)
            uploads = []
            page.on('request', lambda request: uploads.append(request) if request.url.endswith('/api/mobile/notification-icon') else None)
            base = f'http://127.0.0.1:{port}'
            page.goto(base + f'/mobile/?t={token}')
            page.get_by_role("button",name="切换到第 2 页").click()
            page.locator('[data-app-id="appearance"]').first.click()
            picker = page.get_by_label('更换图标', exact=True)
            picker.set_input_files(file)
            dlg = page.get_by_role('dialog',name='调整图标')
            expect(dlg).to_be_visible()
            if directory := os.environ.get('VEIL_ICON_TEST_SCREENSHOT'):
                page.screenshot(path=str(Path(directory) / 'notification-crop.png'))
            dlg.get_by_role('button',name='取消',exact=True).click()
            expect(dlg).to_have_count(0)
            self.assertEqual(len(uploads),0)
            picker.set_input_files(file)
            expect(dlg).to_be_visible()
            # Exercise real two-finger pinch and one-finger drag through Chromium's touch input.
            frame = dlg.locator('.reactEasyCrop_Container')
            media = frame.locator('img')
            expect(dlg.get_by_role('button', name='完成')).to_be_enabled()
            expect(dlg.get_by_role('slider')).to_have_count(0)
            rect = frame.bounding_box()
            x, y = rect['x']+rect['width']/2, rect['y']+rect['height']/2
            cdp = page.context.new_cdp_session(page)
            def touch(kind, points):
                cdp.send('Input.dispatchTouchEvent', {'type':kind, 'touchPoints':[
                    {'x': px, 'y': py, 'id': i} for i, (px,py) in enumerate(points)]})
            before = media.evaluate('(e) => new DOMMatrix(getComputedStyle(e).transform).a')
            touch('touchStart', [(x-30,y), (x+30,y)])
            touch('touchMove', [(x-60,y), (x+60,y)])
            page.wait_for_function("(before) => new DOMMatrix(getComputedStyle(document.querySelector('.reactEasyCrop_Image')).transform).a > before * 1.5", arg=before)
            touch('touchEnd', [])
            self.assertEqual(page.evaluate('visualViewport.scale'), 1)
            touch('touchStart', [(x,y)])
            touch('touchMove', [(x+80,y)])
            page.wait_for_function("new DOMMatrix(getComputedStyle(document.querySelector('.reactEasyCrop_Image')).transform).e > 35")
            touch('touchEnd', [])
            with page.expect_response(lambda res: res.url.endswith('/api/mobile/notification-icon') and res.status==200):
                dlg.get_by_role('button',name='完成').click()
            expect(dlg).to_have_count(0)
            expect(page.get_by_text('图标已保存，主屏幕图标需重新添加网页。')).to_be_visible()
            self.assertEqual(len(uploads),1)
            icon = page.request.get(base+'/mobile/assets/notification-icon')
            self.assertEqual(icon.headers.get('content-type'),'image/jpeg')
            with Image.open(BytesIO(icon.body())) as saved:
                self.assertEqual(saved.size,(512,512))
                red,green,blue=saved.getpixel((256,256))
                self.assertGreater(red,200)
                self.assertLess(blue,50)
            browser.close()

    def test_phone_chat_appearance_restored_and_applied(self):
        from io import BytesIO
        from PIL import Image
        from playwright.sync_api import expect, sync_playwright

        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.hub.chat = web.Chat(fixture.cfg, fixture.store, web.Budget(fixture.store), fixture.model)
        fixture.hub.ready = True
        token = 'fictional_phone_key_12345'
        (fixture.store.root / 'web_service.json').write_text(json.dumps({
            'port': fixture.port, 'token': web.TOKEN, 'gateway_token': fixture.server.gateway_token,
        }), encoding='utf-8')
        buffer = BytesIO()
        Image.new('RGB', (80, 60), '#aa9955').save(buffer, 'PNG')
        with serve(create_server('127.0.0.1', 0, '127.0.0.0/24', fixture.store.root, token, 'test')) as port, sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get('VEIL_CHROMIUM_PATH') or None)
            page = browser.new_page(viewport={'width':430, 'height':932}, has_touch=True, is_mobile=True)
            url = f'http://127.0.0.1:{port}/mobile/?t={token}&view=chat'
            page.goto(url)
            page.get_by_role('button', name='聊天设置').click()
            css = page.locator('section').filter(has=page.get_by_role('heading', name='聊天专属 CSS'))
            expect(css.locator('textarea')).to_be_visible()
            css.locator('textarea').fill(':root { --fixture-chat-marker: passed; }')
            wallpaper = page.locator('section').filter(has=page.get_by_role('heading', name='聊天专属背景'))
            # Delay the first canvas encoding; the latest selected image still owns the crop.
            page.evaluate("""() => { const original = HTMLCanvasElement.prototype.toBlob;
                let first = true; HTMLCanvasElement.prototype.toBlob = function(callback, ...args) {
                    if (!first) return original.call(this, callback, ...args);
                    first = false; return original.call(this, blob => {window.releaseFirstEncode = () => callback(blob)}, ...args);
                };
            }""")
            stale = BytesIO()
            Image.new('RGB', (33, 33), '#3344ff').save(stale, 'PNG')
            picker = wallpaper.locator('input[type=file]')
            picker.set_input_files({'name':'first.png','mimeType':'image/png','buffer':stale.getvalue()})
            page.wait_for_function('typeof window.releaseFirstEncode === "function"')
            picker.set_input_files({'name':'fixture.png','mimeType':'image/png','buffer':buffer.getvalue()})
            dialog = page.get_by_role('dialog',name='调整背景图片')
            expect(dialog).to_be_visible()
            preview = dialog.locator('img')
            page.wait_for_function('document.querySelector("dialog img")?.naturalWidth === 80')
            page.evaluate('window.releaseFirstEncode()')
            page.wait_for_function('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
            self.assertEqual(preview.evaluate('(e) => e.naturalWidth'), 80)
            dialog.get_by_role('slider', name='模糊程度').fill('9')
            dialog.get_by_role('button',name='完成').click()
            expect(dialog).to_have_count(0)
            expect(page.locator('main[data-phone-app="chat"]')).to_have_attribute('data-has-wallpaper','true')
            painted = page.locator('main[data-phone-app="chat"] [aria-hidden="true"] > .bg-cover')
            expect(painted).to_be_visible()
            self.assertRegex(painted.evaluate('(e) => getComputedStyle(e).backgroundImage'), r'data:image/(?:webp|jpeg|png)')
            self.assertEqual(painted.evaluate('(e) => getComputedStyle(e).filter'), 'blur(9px)')
            page.wait_for_function("getComputedStyle(document.documentElement).getPropertyValue('--fixture-chat-marker').trim() === 'passed'")
            self.assertEqual(page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--fixture-chat-marker').trim()"), 'passed')
            page.reload()
            expect(page.locator('main[data-phone-app="chat"]')).to_have_attribute('data-has-wallpaper','true')
            page.wait_for_function("getComputedStyle(document.documentElement).getPropertyValue('--fixture-chat-marker').trim() === 'passed'")
            page.goto(url.replace('view=chat','view=me'))
            expect(page.locator('style#veil-chat-custom-css')).to_have_count(0)
            self.assertEqual(page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--fixture-chat-marker').trim()"), '')
            browser.close()
        fixture.model.assert_not_called()

    def check_delivery(self, *, mobile):
        from playwright.sync_api import expect, sync_playwright

        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        suffix = '/mobile/?t=fictional_phone_key_12345'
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
                browser = pw.chromium.launch(executable_path=os.environ.get('VEIL_CHROMIUM_PATH') or None)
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
                        getAvatar: async () => '',
                        getPinned: async () => false,
                    }, {get: (target,key) => target[key] || (async () => null)});
                    """
                if mobile:
                    page.add_init_script("""let fakeHeight;
                        Object.defineProperty(visualViewport, 'height', {get: () => fakeHeight ?? innerHeight});
                        window.testKeyboardHeight = h => {fakeHeight = h; visualViewport.dispatchEvent(new Event('resize'))};
                    """)
                page.add_init_script(f"(() => {{const inject={LATE_RESULT}; window.testSendMode='late'; {transport}}})()")
                page.set_default_timeout(8000)
                page.goto(f'http://127.0.0.1:{port}{suffix}') if mobile else open_renderer(page)
                if mobile:
                    page.locator('[data-app-id="messages"]').first.click()
                    page.locator(".imsg-pinned-card").first.click()
                    draft = page.get_by_placeholder('和 ', exact=False)
                    draft.focus()
                    page.evaluate('testKeyboardHeight(534)')
                    page.wait_for_function("() => document.documentElement.style.getPropertyValue('--phone-keyboard-height') === '310px'")
                    draft.blur()
                    page.evaluate('testKeyboardHeight(844)')
                page.get_by_role('button', name='更多功能' if mobile else '展开面板').click()
                for action in ('表情包', '转账', '礼物', '媒体'):
                    expect(page.get_by_role('button',name=action,exact=False).first).to_be_visible()
                if mobile:
                    page.get_by_role('button',name='表情包',exact=True).click()
                    tray=page.locator('div[style*="--phone-keyboard-height"]').filter(has=page.get_by_text('表情包',exact=True)).last
                    page.wait_for_function("""() => [...document.querySelectorAll('div[style*="--phone-keyboard-height"]')]
                        .some(n => Math.abs(n.getBoundingClientRect().height - 310) <= 3)""")
                    self.assertAlmostEqual(tray.bounding_box()['height'],310,delta=3)
                    page.get_by_role('button',name='返回',exact=True).click()
                    page.get_by_role('button',name='转账',exact=True).click()
                    page.get_by_label('转账金额').focus()
                    page.evaluate('testKeyboardHeight(280)')
                    page.wait_for_function("() => document.documentElement.style.getPropertyValue('--phone-viewport-height') === '280px'")
                    self.assertEqual(page.evaluate("document.documentElement.style.getPropertyValue('--phone-keyboard-height')"),'310px')
                    page.evaluate('() => document.activeElement.blur()')
                    page.evaluate('testKeyboardHeight(844)')
                page.get_by_role('button',name='更多功能' if mobile else '收起面板').click()
                composer = page.get_by_placeholder('和 ', exact=False)
                send = page.get_by_role('button', name='发送' if mobile else '发送消息',exact=True)
                page.evaluate("""() => {
                    window.arrivals = [];
                    document.addEventListener('animationstart', e => {
                      if (e.animationName === 'veil-bubble-in-user')
                        window.arrivals.push(e.target.dataset.messageId);
                    });
                }""")
                sentence = 'Same message on purpose'
                composer.fill(sentence)
                send.click()
                page.wait_for_function('() => !!window.releaseSend')
                first, = sent
                page.wait_for_function("id => window.arrivals.includes(id)", arg=first)
                expect(page.locator(f'[data-message-id="{first}"]')).to_have_count(1)
                expect(page.locator(f'[data-message-id="{first}"]').get_by_text(re.compile('^已(送达|读)$'))).to_be_visible()
                page.evaluate('() => window.releaseSend()')
                if mobile: composer.blur()
                expect(composer).to_have_value('')
                expect(page.get_by_text('storage',exact=True)).to_have_count(0)

                page.evaluate("() => window.testSendMode='reject'")
                composer.fill(sentence)
                send.click()
                expect(send).to_be_enabled()
                expect(composer).to_have_value(sentence)
                self.assertEqual(sent,[first])
                if mobile:
                    page.get_by_role('button',name=re.compile('storage')).click()
                page.evaluate("() => window.testSendMode='ok'")
                send.click()
                if mobile: composer.blur()
                expect(composer).to_have_value('')
                expect(send).to_be_disabled()
                _, second = sent
                self.assertNotEqual(first,second)
                page.wait_for_function('id => window.arrivals.includes(id)', arg=second)
                self.assertEqual(page.evaluate('window.arrivals'), [first, second])
                expect(page.locator(f'[data-message-id="{second}"]')).to_have_count(1)
                self.assertTrue(fixture.wait(lambda: [row.get('message_id') for row in
                    fixture.store.read('test/chat.jsonl') if row.get('role')=='user'] == [first,second]))
                if mobile:
                    from veil.chat.interactions import execute_message_interact
                    execute_message_interact(fixture.hub.chat, json.dumps({
                        'action': 'favorite', 'message_id': first, 'favorite': True,
                        'note': 'A fictional favorite reason.',
                    }))
                    first_bubble = page.locator(f'[data-message-id="{first}"]')
                    second_bubble = page.locator(f'[data-message-id="{second}"]')
                    expect(first_bubble).to_be_visible()
                    self.assertTrue(fixture.call('/api/chat/search?favorites=1')[1]['items'])
                    second_bubble.click(button='right')
                    page.get_by_text('收藏',exact=True).click()
                    self.assertTrue(fixture.wait(lambda: len(fixture.call('/api/chat/search?favorites=1')[1]['items']) == 2))
                    page.get_by_role('button',name='打开收藏页面').click()
                    tabs = page.get_by_role('tab',name=re.compile('的收藏 · 1'))
                    expect(tabs).to_have_count(2)
                    tabs.last.click()
                    expect(page.get_by_text('A fictional favorite reason.',exact=True)).to_be_visible()
                    tabs.first.click()
                    page.get_by_role('button',name='定位原消息').click()
                    second_bubble.click(button='right')
                    page.get_by_text('取消收藏',exact=True).click()
                    self.assertTrue(fixture.wait(lambda: len(fixture.call('/api/chat/search?favorites=1')[1]['items']) == 1))

                answers = []
                worker = Thread(target=lambda: answers.append(fixture.hub.approval('Fictional approval')), daemon=True)
                worker.start()
                self.assertTrue(fixture.wait(lambda: fixture.hub.pending is not None))
                approval_id = fixture.hub.pending
                card = page.locator('article').filter(has_text='Fictional approval')
                try:
                    expect(card.get_by_role('button',name='拒绝')).to_be_visible()
                    expect(card).to_be_visible()
                    self.assertEqual(fixture.call('/api/approve', {'id': approval_id, 'answer': 'n'})[0], 200)
                    expect(card.get_by_text('审批已结束')).to_be_visible()
                finally:
                    if fixture.hub.pending == approval_id:
                        fixture.hub.answer(approval_id, 'n')
                    worker.join(3)
                self.assertEqual(answers, ['n'])
                self.assertFalse(errors,errors)
                browser.close()

        fixture.run_loop(scenario)
