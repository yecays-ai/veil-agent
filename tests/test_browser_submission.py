"""Exercise the native DOM observation and single-approval path with a private, offline page."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.integrations.mcp_services import MCPServices


@unittest.skipUnless(importlib.util.find_spec('playwright'), 'optional isolated browser fixture')
class BrowserSubmissionTest(unittest.TestCase):
    def test_preview_and_recheck_the_same_draft_before_click(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw, tempfile.TemporaryDirectory() as directory:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest('fixture Chromium is not installed')
            browser = pw.chromium.launch(executable_path=pw.chromium.executable_path)
            page = browser.new_page()
            page.set_content('''<form><input name="subject" value="Fixture title">
                <textarea name="body">Draft A</textarea><input name="to" value="Fixture friend">
                <textarea aria-label="token" name="message">PRIVATE1</textarea>
                <input type="password" name="body" value="PRIVATE2"><input hidden name="body" value="PRIVATE3">
                <input name="other" value="PRIVATE4"><button type="button" id="post">Publish</button></form>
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
                with patch.object(manager, '_worker_status', return_value='connected'), patch.object(manager, '_catalog', return_value={name, key, typing}):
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
                    for ref in ('cart', 'size'):
                        calls.clear()
                        self.assertEqual(manager.invoke(name, {'ref': ref}, None)[1], '成功')
                        self.assertEqual(calls, ['browser_evaluate', 'browser_click'])
            finally:
                manager._link('chrome_bridge').worker = None
                manager.close()
                browser.close()
