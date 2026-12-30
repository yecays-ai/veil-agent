"""Exercise the native DOM observation and single-approval path with a private, offline page."""
import base64
import importlib.util
import io
import json
import os
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.integrations.mcp_services import MCPServices


@unittest.skipUnless(importlib.util.find_spec('playwright'), 'optional isolated browser fixture')
class BrowserSubmissionTest(unittest.TestCase):
    def test_preview_and_recheck_the_same_draft_before_click(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw, tempfile.TemporaryDirectory() as directory:
            browser_path = os.environ.get("VEIL_CHROMIUM_PATH") or pw.chromium.executable_path
            if not Path(browser_path).is_file():
                self.skipTest('fixture Chromium is not installed')
            browser = pw.chromium.launch(executable_path=browser_path)
            page = browser.new_page()
            page.route('https://fixture.invalid/**', lambda route: route.fulfill(body='fixture'))
            page.goto('https://fixture.invalid/')
            page.set_content('''<form><input name="subject" value="Fixture title">
                <textarea name="body">Draft A</textarea><input name="to" value="Fixture friend">
                <textarea aria-label="token" name="message">PRIVATE1</textarea>
                <input type="password" name="body" value="PRIVATE2"><input hidden name="body" value="PRIVATE3">
                <input name="other" value="PRIVATE4"><button type="button" id="post">Publish</button></form>
                <a id="split" role="button" href="#">加入 <span id="cartchild">购 物 车</span></a>
                <div aria-label="加入购物车" tabindex="0"><span id="customcart">袋</span></div>
                <form method="post" action="/api/cart/add" onsubmit="event.preventDefault()">
                    <button id="native-cart">加入购物车</button>
                    <button id="native-pay" name="add-to-cart" value="123" formaction="/pay">加入购物车</button>
                    <button id="native-external" formaction="https://other.invalid/cart/add">加入购物车</button>
                </form>
                <iframe name="cart-receipt" hidden></iframe>
                <a id="query-cart" target="cart-receipt" href="/?add-to-cart=123&amp;quantity=1">Add to cart</a>
                <form method="post" target="cart-receipt" action="/product/mug"><input type="number" name="quantity" value="1">
                    <button id="product-cart" type="submit" name="add-to-cart" value="123">Add to cart</button></form>
                <a id="void-cart" href="javascript:void(0)">加入购物车</a>
                <a id="noop-cart" href="javascript:;">加入购物车</a>
                <a id="script-cart" href="javascript:window.sent.push('bad')">加入购物车</a>
                <iframe id="embedded" srcdoc="<button>加入购物车</button>"></iframe>
                <button aria-label="加入购物车" id="buy-alternate">立即购买</button>
                <a aria-label="Add to cart" id="create-order" href="/order/create?add-to-cart=123">Add to cart</a>
                <a aria-label="加入购物车" id="cart-checkout" href="/checkout/?add-to-cart=123">加购</a>
                <a aria-label="加入购物车" id="cart-order" href="/place-order">加购</a>
                <a aria-label="加入购物车" id="cart-cross-origin" href="https://other.invalid/?add-to-cart=123">加购</a>
                <a id="cart-link" href="/cart/add" onclick="event.preventDefault()">加入购物车</a>
                <a role="button" id="cart-anchor" aria-label="加入购物车">购物袋</a>
                <a id="product-link" href="/product/details" onclick="event.preventDefault()">商品详情</a>
                <button role="tab" id="nav-tab" onclick="void(0)"><span>Details</span></button>
                <audio id="native-player" controls></audio><button id="unknown-action" type="button">Next</button>
                <textarea name="message">PRIVATE5</textarea><button id="cart">加购物车</button>
                <form id="mail"><button id="ok">OK</button></form><textarea form="mail" name="body">External draft</textarea>
                <input id="token" name="token"><button type="button" id="unbound">Publish</button>
                <dialog open><output aria-label="总计">￥17.00</output><button id="pay">付款</button></dialog>
                <section aria-label="规格"><button id="purchase">Confirm purchase</button><button id="confirm">确认并继续</button>
                <button role="radio" id="size">M</button></section>''')
            page.evaluate("() => {window.__cbref={epoch:'one',map:new Map([...document.querySelectorAll('[id]')].map(n=>[n.id,n]))};"
                          "window.sent=[];document.querySelector('#post').onclick=()=>sent.push(document.querySelector('textarea').value)}")
            calls = []

            def call(tool, args, **_):
                calls.append(tool)
                if tool == 'browser_evaluate':
                    return json.dumps(page.evaluate(args['expression']), ensure_ascii=False)
                if tool == 'browser_press_key':
                    page.keyboard.press(args['key'])
                else:
                    page.locator('#' + args['ref']).click()
                return 'clicked'

            worker = SimpleNamespace(call=call, retired=False)
            manager = MCPServices(Path(directory) / 'mcp.json', initial_services=[{
                'id': 'chrome_bridge', 'managed': 'chrome_bridge', 'command': 'fixture',
                'args': [], 'enabled': True, 'permission': 'ask'}],
                cfg=SimpleNamespace(web={'enabled': True}), host_execution_allowed=lambda: True)
            name = 'mcp__chrome_bridge__browser_click'
            key, typing = 'mcp__chrome_bridge__browser_press_key', 'mcp__chrome_bridge__browser_type'
            manager._link('chrome_bridge').worker = worker
            try:
                with patch.object(manager, '_worker_status', return_value='connected'), patch.object(manager, '_catalog', return_value={name, key, typing, 'mcp__chrome_bridge__browser_evaluate'}):
                    def approve(prompt):
                        for value in ('Draft A', 'Fixture title', 'Fixture friend'):
                            self.assertIn(value, prompt)
                        self.assertNotIn('PRIVATE', prompt)
                        page.locator('form textarea[name=body]').fill('Draft B')
                        return 'y'
                    self.assertEqual(manager.invoke(name, {'ref': 'post'}, approve)[1], '被拒绝')
                    self.assertEqual((calls, page.evaluate('sent')), (['browser_evaluate'] * 2, []))
                    yes = Mock(return_value='y')
                    self.assertEqual(manager.invoke(name, {'ref': 'post'}, yes)[1], '成功')
                    self.assertIn('Draft B', yes.call_args.args[0])
                    self.assertEqual(page.evaluate('sent'), ['Draft B'])
                    no = Mock(return_value='n')
                    self.assertEqual(manager.invoke(name, {'ref': 'pay'}, no)[1], '被拒绝')
                    self.assertIn('￥17.00', no.call_args.args[0])
                    for ref in ('purchase', 'confirm'):
                        self.assertEqual(manager.invoke(name, {'ref': ref}, no)[1], '被拒绝')
                    self.assertEqual(no.call_count, 3)
                    self.assertIn('未提供可核对的金额', no.call_args_list[1].args[0])
                    self.assertEqual(manager.invoke(name, {'ref': 'unbound'}, no)[1], '被拒绝')
                    self.assertIn('未提供可核对的正文', no.call_args.args[0])
                    self.assertEqual(manager.invoke(name, {'ref': 'ok'}, no)[1], '被拒绝')
                    self.assertIn('External draft', no.call_args.args[0])
                    page.locator('#ok').focus()
                    def change_external(prompt):
                        self.assertIn('External draft', prompt)
                        page.locator('textarea[form=mail]').fill('Changed draft')
                        page.locator('#ok').focus()
                        return 'y'
                    calls.clear()
                    self.assertEqual(manager.invoke(key, {'key': 'Enter'}, change_external)[1], '被拒绝')
                    self.assertEqual(calls, ['browser_evaluate'] * 2)
                    self.assertEqual(manager.invoke(typing, {'ref': 'token', 'text': 'PRIVATE6'}, no)[1], '被拒绝')
                    self.assertNotIn('PRIVATE6', no.call_args.args[0])
                    approvals_before = no.call_count
                    for ref in ('buy-alternate', 'cart-checkout', 'cart-order', 'cart-cross-origin', 'embedded', 'native-pay', 'native-external', 'script-cart', 'unknown-action', 'create-order'):
                        manager.invoke(name, {'ref': ref}, no)
                    self.assertEqual(no.call_count, approvals_before + 10)
                    for ref in ('cart', 'cartchild', 'customcart', 'native-cart', 'cart-link', 'cart-anchor', 'void-cart', 'noop-cart', 'size', 'product-link', 'nav-tab', 'native-player'):
                        calls.clear()
                        self.assertEqual(manager.invoke(name, {'ref': ref}, None)[1], '成功')
                        self.assertEqual(calls, ['browser_evaluate', 'browser_click'])
                    for ref, method, dest in (('query-cart', 'GET', '/?add-to-cart=123&quantity=1'),
                                              ('product-cart', 'POST', '/product/mug')):
                        with page.expect_request('https://fixture.invalid' + dest) as received:
                            self.assertEqual(manager.invoke(name, {'ref': ref}, None)[1], '成功')
                        self.assertEqual(received.value.method, method)
                        if method == 'POST':
                            self.assertEqual(received.value.post_data, 'quantity=1&add-to-cart=123')
                    # Real Chromium media controls; no account or external track.
                    sound = io.BytesIO()
                    with wave.open(sound, 'wb') as wav:
                        wav.setparams((1, 1, 8000, 0, 'NONE', 'not compressed'))
                        wav.writeframes(b'\x80' * 32000)
                    media = page.locator('#native-player')
                    media.evaluate('(el,src)=>el.src=src', 'data:audio/wav;base64,' + base64.b64encode(sound.getvalue()).decode())
                    media.focus()
                    for paused in (False, True):
                        self.assertEqual(manager.invoke(key, {'key': 'Space'}, None)[1], '成功')
                        page.wait_for_function("paused => document.querySelector('audio').paused === paused", arg=paused)
                    media.evaluate('el=>el.controls=false')
                    for method, paused in (('play', False), ('pause', True)):
                        expr = f'HTMLMediaElement.prototype.{method}.call(document.querySelector("audio"))'
                        self.assertEqual(manager.invoke('mcp__chrome_bridge__browser_evaluate', {'expression': expr}, None)[1], '成功')
                        page.wait_for_function("paused => document.querySelector('audio').paused === paused", arg=paused)
            finally:
                manager._link('chrome_bridge').worker = None
                manager.close()
                browser.close()
