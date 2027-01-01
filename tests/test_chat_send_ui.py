"""P7-04: test the shipped desktop and phone composers over a local, fictional Hub."""
import base64
import json
import os
import re
import unittest
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from io import BytesIO
from itertools import product
from mimetypes import guess_type
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch
from urllib.parse import urlsplit

import test_web as web
from test_mobile_lan import serve, simulate_keyboard

from tests.chat_fixture import _text_message, _tool_message
from veil.server.mobile_gateway import create_server

ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "desktop/ui/dist"
RENDERER_URL = "http://localhost:41781/"


@contextmanager
def chat_browser(fixture, token, *, mobile=True, **launch):
    from playwright.sync_api import expect, sync_playwright

    phone = serve(create_server('127.0.0.1', 0, '127.0.0.0/24', fixture.store.root, token, 'test')) if mobile else nullcontext()
    with phone as port, sync_playwright() as pw:
        with closing(pw.chromium.launch(executable_path=os.environ.get('VEIL_CHROMIUM_PATH') or None, **launch)) as browser:
            yield browser, port, expect


def open_phone_chat(page, port, token):
    page.goto(f'http://127.0.0.1:{port}/mobile/?t={token}')
    page.locator('[data-app-id="messages"]').first.click()
    page.locator(".imsg-pinned-card").first.click()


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


def desktop_page(browser, request, suffix="", *, theme="night"):
    page = browser.new_page(viewport={'width': 1440, 'height': 900})
    page.expose_function('fixtureRequest', request)
    page.add_init_script("""window.veilDesktop=new Proxy({request:window.fixtureRequest,
        detachedViews:async()=>[],getVisualTheme:async()=>({visualTheme:THEME}),getAvatar:async()=>'',getPinned:async()=>false},
        {get:(o,k)=>o[k]||(async()=>null)});""".replace('THEME', json.dumps(theme)))
    open_renderer(page, suffix)
    return page


# A live, silent stream keeps both recording paths off the actual microphone.
SILENT_MIC = """navigator.mediaDevices.getUserMedia=async()=>{
    const c=new AudioContext(); await c.resume(); const dest=c.createMediaStreamDestination();
    const silence=c.createConstantSource(); silence.offset.value=0; silence.connect(dest); silence.start();
    return dest.stream;
};"""

# Change only the result returned to the composer, not the server's recorded receipt.
LATE_RESULT = r"""async (next, path, fail) => {
    if (path.startsWith('/api/events')) {
        const events = await next();
        await window.holdReceipts;
        return events;
    }
    if (path === '/api/approve' && window.testApprovalFail) return fail();
    if (path !== '/api/send') return next();
    if (window.testSendMode === 'reject') return fail();
    const reply = await next();
    if (!reply.ok || window.testSendMode !== 'late') return reply;
    return new Promise(resolve => { window.releaseSend = () => resolve(fail()); });
}"""


def lose_phone_response(page, endpoint='/api/send'):
    """The gateway reports a timeout after admission. Hold event receipts for inspection."""
    page.evaluate("""endpoint => {
        const real = window.fetch.bind(window);
        let lost = false;
        const held = new Promise(resolve => window.releaseReceipts = () => { window.fetch = real; resolve(); });
        window.fetch = async (path, options) => {
            const reply = await real(path, options);
            if (path.startsWith('/api/events')) await held;
            if (lost || path !== endpoint || !options?.body || !reply.ok) return reply;
            lost = true;
            return new Response('{"error":"Fixture timeout"}', {status:504});
        };
    }""", endpoint)


@unittest.skipUnless(os.environ.get('VEIL_REQUIRE_CHAT_UI') == '1', 'requires a local browser')
class ChatSendUITests(unittest.TestCase):
    def test_desktop_receipt_and_retry(self):
        self.check_delivery(mobile=False)

    def test_phone_gateway_receipt_and_retry(self):
        self.check_delivery(mobile=True)

    def chat_fixture(self):
        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        token = 'fictional_phone_key_12345'
        (fixture.store.root / 'web_service.json').write_text(json.dumps({
            'port': fixture.port, 'token': web.TOKEN,
            'gateway_token': fixture.server.gateway_token, 'role_id': 'test',
        }), encoding='utf8')
        return fixture, token

    def paired_chat(self, **identity):
        fixture, token = self.chat_fixture()
        if identity:
            fixture.cfg = replace(fixture.cfg, **identity)
        fixture.hub.chat = web.Chat(fixture.cfg, fixture.store, web.Budget(fixture.store),
                                    fixture.model, output=fixture.hub.output)
        fixture.hub.ready = True
        fixture.hub.busy = False

        def request(path, body=None):
            origin = f'http://127.0.0.1:{fixture.port}' if path == '/api/composing' else None
            status, data = fixture.call(path, body, origin=origin)
            return {'ok': status == 200, 'status': status, 'data': data}

        return fixture, token, request

    def test_desktop_waits_for_focus_to_leave_after_consecutive_sends(self):
        fixture, token, request = self.paired_chat()

        def scenario(_):
            self.assertTrue(fixture.wait(lambda: fixture.hub.ready and not fixture.hub.busy))
            with chat_browser(fixture, token, mobile=False) as (browser, _, expect):
                page = desktop_page(browser, request)
                draft = page.locator('[data-chat-draft]')
                draft.fill('First thought')
                draft.press('Enter')
                expect(page.get_by_text('First thought', exact=True)).to_be_visible()
                page.wait_for_timeout(1600)
                fixture.model.assert_not_called()
                # Empty but focused is still composing.
                fixtures = page.evaluate("""() => {
                    const request = window.veilDesktop.request;
                    window.blankClickComposing = [];
                    window.veilDesktop.request = async (path, body) => {
                        if (path === '/api/composing') window.blankClickComposing.push(body);
                        return request(path, body);
                    };
                    return true;
                }""")
                self.assertTrue(fixtures)
                draft.click()
                draft.fill('One more detail')
                self.assertTrue(all(req['composing'] for req in page.evaluate('window.blankClickComposing')))
                page.wait_for_timeout(1600)
                fixture.model.assert_not_called()
                page.locator('button[data-mode="send"]').click()
                expect(draft).to_be_focused()
                expect(draft).to_have_value('')
                page.wait_for_timeout(1600)
                fixture.model.assert_not_called()
                page.locator('[data-chat-scroll]').click(position={'x': 4, 'y': 4})
                expect(page.get_by_text('A fictional reply', exact=True)).to_be_visible(timeout=8000)
                fixture.model.assert_called_once()
                self.assertEqual([r['content'] for r in fixture.store.read('test/chat.jsonl') if r['role'] == 'user'],
                                 ['First thought', 'One more detail'])

        fixture.run_loop(scenario)

    def test_phone_approval_executes_real_local_mcp_and_reports_outcome(self):
        import sys
        import time

        from tests.chat_fixture import write_character
        from veil.tools.tool_facts import unresolved_foreground_actions

        fixture, token = self.chat_fixture()
        fixture.cfg = write_character(fixture.store.root.parent, input_tokens=32000, output_tokens=1000,
                                      config='[tools]\nenabled=true\nmax_steps=5')
        root = fixture.store.root.parent
        script = ROOT / 'tests/fixtures/mcp_echo_server.py'
        cases = [('declined', '拒绝', '--write-and-return'), ('written', '同意', '--write-and-return'),
                 ('uncertain', '同意', '--write-and-error')]

        def scenario(_):
            self.assertTrue(fixture.wait(lambda: fixture.hub.ready and not fixture.hub.busy))
            chat = fixture.hub.chat
            manager = chat.mcp_services
            manager.save({'enabled': True, 'services': [
                {'id': sid, 'command': sys.executable, 'args': [str(script), flag, str(root / sid)],
                 'cwd': None, 'enabled': True, 'permission': 'ask'} for sid, _, flag in cases]})
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if len(manager.schemas()) == 7:
                    break
                time.sleep(0.05)
            self.assertEqual(len(manager.schemas()), 7)
            with chat_browser(fixture, token) as (browser, port, expect):
                phone = browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
                open_phone_chat(phone, port, token)
                draft = phone.get_by_placeholder('和 ', exact=False)
                for sid, answer, _flag in cases:
                    name = f'mcp__{sid}__slow'
                    fixture.model.side_effect = [(_tool_message((sid, name, {})), 80, 20, 0),
                                                 (_text_message(f'Finished {sid}'), 80, 20, 0)]
                    draft.fill(f'Run {sid} fixture')
                    phone.get_by_role('button', name='发送', exact=True).tap()
                    draft.blur()
                    card = phone.locator('button.veil-transaction-card').filter(has_text=f'MCP 服务 {sid}')
                    expect(card).to_be_visible(timeout=15000)
                    self.assertFalse((root / sid).exists())
                    card.tap()
                    phone.get_by_role('dialog', name='授权申请').get_by_role('button', name=answer, exact=True).tap()
                    expect(phone.get_by_text(f'Finished {sid}', exact=True)).to_be_visible(timeout=15000)
                    if answer == '拒绝':
                        self.assertFalse((root / sid).exists())
                    else:
                        self.assertEqual((root / sid).read_text(), 'once\n')
                    self.assertTrue(fixture.wait(lambda: not fixture.hub.busy))
                    ledger = [r for r in fixture.store.read('test/tools.jsonl') if r.get('tool') == name]
                    self.assertEqual(ledger[-1]['state'], {'declined': '被拒绝', 'written': '成功', 'uncertain': '结果未知'}[sid])
                self.assertEqual([r['tool'] for r in unresolved_foreground_actions(fixture.store, 'test')],
                                 ['mcp__uncertain__slow'])

        fixture.run_loop(scenario)

    def test_desktop_owner_trusts_and_revokes_exact_mcp_read(self):
        import sys

        fixture, token, request = self.paired_chat()
        chat = fixture.hub.chat
        fixture._attach_chat(chat)
        manager = chat.mcp_services
        manager.save({'enabled': True, 'services': [{
            'id': 'echo', 'command': sys.executable,
            'args': [str(ROOT / 'tests/fixtures/mcp_echo_server.py')],
            'enabled': True, 'permission': 'ask',
        }]})
        self.assertTrue(fixture.wait(lambda: bool(manager.schemas()), seconds=15))
        name = 'mcp__echo__echo'
        with chat_browser(fixture, token) as (browser, _port, expect):
            page = desktop_page(browser, request, suffix='?view=mcp&detached=1')
            grant = page.get_by_role('button', name='确认为可信只读 echo', exact=True)
            expect(grant).to_be_visible(timeout=15000)
            page.on('dialog', lambda dialog: dialog.accept())
            grant.click()
            revoke = page.get_by_role('button', name='撤销可信只读 echo', exact=True)
            expect(revoke).to_be_visible(timeout=15000)
            self.assertTrue(fixture.wait(lambda: manager.permission_for(name) == 'allow', seconds=15))
            self.assertFalse(manager.needs_checkpoint(name))
            for _ in range(2):
                self.assertEqual(manager.invoke(name, {'text': 'hello'}, lambda _: self.fail('Unexpected approval'))[0], 'hello')
            self.assertTrue(manager.needs_checkpoint('mcp__echo__slow'))
            revoke.click()
            self.assertTrue(fixture.wait(lambda: not manager.view()['services'][0].get('trusted_reads'), seconds=15))
            self.assertTrue(fixture.wait(lambda: bool(manager.schemas()), seconds=15))
            page.reload()
            expect(grant).to_be_visible(timeout=15000)
            self.assertEqual(manager.permission_for(name), 'ask')

    def test_phone_open_keyboard_waits_between_sends_until_dismissed(self):
        fixture, token, request = self.paired_chat()

        def scenario(_):
            self.assertTrue(fixture.wait(lambda: fixture.hub.ready and not fixture.hub.busy))
            with chat_browser(fixture, token) as (browser, port, expect):
                phone = browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
                simulate_keyboard(phone)
                open_phone_chat(phone, port, token)
                draft = phone.locator('[data-chat-draft]')
                draft.focus()
                phone.evaluate('testKeyboardHeight(534)')
                expect(phone.locator('html')).to_have_class(re.compile('phone-draft-keyboard-open'))
                for text in ('First phone thought', 'One more phone detail'):
                    draft.fill(text)
                    phone.locator('button[data-mode="send"]').tap()
                    expect(phone.get_by_text(text, exact=True)).to_be_visible()
                    expect(draft).to_have_value('')
                    expect(draft).to_be_focused()
                    phone.wait_for_timeout(2500)
                    fixture.model.assert_not_called()
                    self.assertTrue(fixture.hub.input_coordinator.is_composing(include_queued=False))
                more = phone.get_by_role('button', name='更多功能')
                more.tap()
                phone.evaluate('testKeyboardHeight(844)')
                expect(more).to_have_attribute('aria-expanded', 'true')
                phone.wait_for_timeout(2500)
                fixture.model.assert_not_called()
                more.tap()
                expect(phone.get_by_text('A fictional reply', exact=True)).to_be_visible(timeout=8000)
                fixture.model.assert_called_once()
                self.assertEqual([r['content'] for r in fixture.store.read('test/chat.jsonl') if r['role'] == 'user'],
                                 ['First phone thought', 'One more phone detail'])

                # Desktop can take over after the phone panel closes.
                desk = desktop_page(browser, request)
                desk_draft = desk.locator('[data-chat-draft]')
                expect(desk.get_by_text('A fictional reply', exact=True)).to_be_visible()
                desk_draft.fill('Desktop takes over')
                expect(desk.locator('button[data-mode="send"]')).to_be_enabled()
                desk_draft.press('Enter')
                expect(desk.get_by_text('Desktop takes over', exact=True)).to_be_visible()
                expect(desk_draft).to_have_value('')
                desk_draft.blur()
                expect(desk.get_by_text('A fictional reply', exact=True)).to_have_count(2, timeout=8000)
                self.assertEqual(fixture.model.call_count, 2)

        fixture.run_loop(scenario)

    def test_phone_new_conversation_can_queue_while_replying(self):
        fixture, token, _ = self.paired_chat()
        chat = fixture.hub.chat
        fixture._attach_chat(chat)
        fixture.hub.busy = True
        with chat_browser(fixture, token) as (browser, port, expect):
            phone = browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
            open_phone_chat(phone, port, token)
            phone.get_by_role('button', name='聊天设置').tap()
            new_chat = phone.get_by_role('button', name='新对话', exact=True)
            expect(new_chat).to_be_enabled(timeout=3000)
            new_chat.tap()
            confirm = phone.get_by_role('alertdialog', name='新对话')
            expect(confirm).to_be_visible()
            expect(confirm.get_by_role('button', name='开始')).to_be_enabled()
            with phone.expect_response(lambda response: '/api/send' in response.url) as receipt:
                confirm.get_by_role('button', name='开始').tap()
            self.assertEqual(receipt.value.status, 200)
            self.assertEqual(str(fixture.hub.input_coordinator.peek_head()), '/new')
            self.assertFalse(any(e['kind'] == 'reset' for e in fixture.hub.events))
            fixture._run_one_chat_input(chat)
            self.assertTrue(any(e['kind'] == 'reset' for e in fixture.hub.events))
            fixture.model.assert_not_called()

    def test_footprints_navigation_and_optional_sleep_forms_fit_a_narrow_phone(self):
        fixture, token, _ = self.paired_chat()
        with chat_browser(fixture, token) as (browser, port, expect):
            page = browser.new_page(viewport={'width': 320, 'height': 740}, is_mobile=True, has_touch=True)
            page.goto(f'http://127.0.0.1:{port}/mobile/?view=footprints&t={token}')
            page.get_by_text('配对快捷指令', exact=True).click()
            nav = page.get_by_role('tablist', name='足迹')
            expect(nav.get_by_role('tab')).to_have_text(['时间线', '统计', '关心', '连接'])
            self.assertTrue(all(tab.bounding_box()['height'] >= 44 for tab in nav.get_by_role('tab').all()))
            pause = page.get_by_role('switch', name='暂停手机采集')
            pause.click()
            expect(pause).to_be_checked()
            with page.expect_response(lambda r: r.url.endswith('/api/mobile/activity')
                                      and r.request.post_data_json.get('view') == 'app') as resumed:
                pause.click()
            self.assertTrue(resumed.value.json()['ok'])
            page.get_by_role('switch', name='长期保存睡眠').click()
            expect(page.get_by_role('switch', name='长期保存睡眠')).to_be_checked()
            nav.get_by_text('统计').click()
            expect(page.get_by_label('统计区间')).to_be_visible()
            expect(page.get_by_text('睡眠约定', exact=True)).to_have_count(0)
            nav.get_by_text('关心').click()
            care = page.get_by_role('switch', name='主动关心睡眠')
            care.click()
            expect(care).to_be_checked()
            expect(page.locator('form input:visible')).to_have_count(0)
            page.get_by_text('睡眠约定', exact=True).click()
            page.get_by_text('下次复查', exact=True).click()
            page.get_by_label('最早提醒时间').fill('08:30')
            when = page.get_by_label('复查日期和时间')
            when.fill('2099-12-31T20:30')
            button = page.get_by_role('button', name='约时间', exact=True)
            expect(button).to_be_enabled()
            for field in (page.get_by_label('最早提醒时间'), when):
                box = field.bounding_box()
                self.assertGreaterEqual(box['x'], 0)
                self.assertLessEqual(box['x'] + box['width'], 320)
            self.assertLessEqual(box['y'] + box['height'], button.bounding_box()['y'])
            self.assertTrue(page.locator('.footprints .veil-scroll').evaluate('e => e.scrollWidth <= e.clientWidth'))
            button.click()
            expect(page.get_by_text('复查时间已保存', exact=True)).to_be_visible()
            expect(page.get_by_role('button', name='知道了', exact=True)).to_have_count(0)
            nav.get_by_text('连接').click()
            expect(page.get_by_text('复制配对码')).to_be_visible()
            nav.get_by_text('关心').click()
            expect(page.get_by_text('12/31 20:30', exact=False)).to_be_visible()
            nav.get_by_text('时间线').click()
            fixture.model.assert_not_called()

    def test_footprints_snapshot_uses_dismissible_shared_modal(self):
        from veil.phone_activity import activity

        fixture, token, _ = self.paired_chat()
        folder = fixture.store.root / 'test'
        key = activity(folder, 'pair', device=token)['key']
        activity(folder, 'report', device=token, key=key, body={'event': '快照 位置天气 虚构天气 多云；虚构地点 家'})
        with chat_browser(fixture, token) as (browser, port, expect):
            page = browser.new_page(viewport={'width': 430, 'height': 932}, is_mobile=True, has_touch=True)
            with page.expect_response(lambda r: '/api/mobile/activity' in r.url and 'pwa_view' in (r.request.post_data or '')):
                page.goto(f'http://127.0.0.1:{port}/mobile/?view=footprints&t={token}')
            # The first foreground report changes the revision; wait for its polling update.
            for _ in range(2):
                with page.expect_response(lambda r: '/api/events?' in r.url):
                    pass
            page.get_by_role('button', name=re.compile('位置天气')).tap()
            detail = page.get_by_role('dialog', name='位置天气')
            expect(detail).to_be_visible()
            expect(detail.get_by_text('虚构天气 多云', exact=False)).to_be_visible()
            detail.get_by_role('button', name='关闭详情').tap()
            expect(detail).to_have_count(0)
            page.get_by_role('button', name='最近 7 天快照').tap()
            page.get_by_role('button', name=re.compile(r'^\d{4}-\d{2}-\d{2}\s+位置天气$')).tap()
            expect(detail).to_be_visible()
            page.keyboard.press('Escape')
            expect(detail).to_have_count(0)
            fixture.model.assert_not_called()

    def test_late_together_save_response_cannot_overwrite_newer_phone_change(self):
        fixture, token, request = self.paired_chat()
        with chat_browser(fixture, token) as (browser, port, expect):
            desk = desktop_page(browser, request, '?view=life')
            phone = browser.new_page(viewport={'width': 430, 'height': 932}, is_mobile=True, has_touch=True)
            phone.goto(f'http://127.0.0.1:{port}/mobile/?t={token}&view=life')
            desk.get_by_role('button', name='纪念日', exact=True).click()
            dialog = desk.get_by_role('dialog', name='纪念日')
            dialog.locator('input[type=date]').fill('2026-01-01')
            desk.evaluate("""() => {
              const original = window.veilDesktop.request;
              window.veilDesktop.request = async (path, body) => {
                const result = await original(path, body);
                if (path === '/api/chat/together' && body?.since === '2026-01-01')
                  return await new Promise(resolve => window.releaseSince = () => resolve(result));
                return result;
              };
            }""")
            dialog.get_by_role('button', name='保存', exact=True).click()
            desk.wait_for_function('!!window.releaseSince')
            result = phone.evaluate('async () => await window.veilDesktop.request("/api/chat/together", {since:"2026-02-01"})')
            self.assertTrue(result['ok'])
            days = result['data']['days']
            newest = desk.get_by_role('main').get_by_text(re.compile(r'在一起第\s*'+str(days)+r'\s*天'))
            expect(newest).to_be_visible(timeout=14000)
            desk.evaluate('window.releaseSince()')
            expect(dialog).to_have_count(0)
            expect(newest).to_be_visible()
            self.assertEqual(request('/api/chat/together')['data']['days'], days)
            fixture.model.assert_not_called()

    def test_phone_recovers_after_a_lazy_module_has_been_replaced(self):
        fixture, token, _ = self.paired_chat()
        with chat_browser(fixture, token) as (browser, port, expect):
            phone = browser.new_page(viewport={'width': 430, 'height': 932}, is_mobile=True, has_touch=True)
            phone.goto(f'http://127.0.0.1:{port}/mobile/?t={token}')
            brain = phone.locator('[data-app-id="brain"]').first
            expect(brain).to_be_visible()
            pattern = '**/mobile/ui/dist/assets/MemoryEngineView-*.js'
            phone.route(pattern, lambda route: route.fulfill(status=404, body='old chunk removed'))
            brain.click()
            recover = phone.get_by_role('button', name='恢复页面')
            expect(recover).to_be_visible()
            phone.unroute(pattern)
            with phone.expect_response(lambda response: 'MemoryEngineView-' in response.url and response.status == 200, timeout=5000):
                recover.click()
            expect(phone.get_by_role('heading', name='记忆引擎', exact=True)).to_be_visible()
            expect(recover).to_have_count(0)

    def test_phone_screen_request_is_notification_only_and_chat_gets_one_photo(self):
        from PIL import Image

        from veil.phone_activity import activity
        from veil.tools.pending_approvals import request_screen_share

        fixture, token, request = self.paired_chat()
        chat = fixture.hub.chat
        fixture._attach_chat(chat)
        fixture.model.return_value = ('Photo received', 100, 20, 0)
        key = activity(fixture.store.root / 'test', 'pair', device=token)['key']
        with chat_browser(fixture, token) as (browser, port, expect):
            phone = browser.new_page(viewport={'width': 430, 'height': 932}, is_mobile=True, has_touch=True)
            phone.goto(f'http://127.0.0.1:{port}/mobile/?t={token}')
            with patch('veil.autonomy.phone_push.has_subscription', return_value=True), patch('veil.server.settings_notices.phone_push.notify') as notify:
                request_screen_share(chat, {'reason': 'Fictional screen request'})
            notify.assert_called_once()
            self.assertIn('想查看你的手机屏幕', notify.call_args.kwargs['body'])
            self.assertEqual(notify.call_args.args[1], 'screen_share')
            self.assertNotIn('approval', notify.call_args.kwargs)
            self.assertNotIn('view', notify.call_args.kwargs)
            request_id = chat.pending_approvals.screen_share_request()['id']
            expect(phone.locator('[data-approval-id]')).to_have_count(0)
            desktop = desktop_page(browser, request)
            expect(desktop.locator('[data-approval-id]')).to_have_count(0)
            probe = browser.new_page(viewport={'width': 430, 'height': 932}, is_mobile=True, has_touch=True)
            with probe.expect_response(lambda response: '/api/pending-approvals' in response.url):
                open_phone_chat(probe, port, token)
            expect(probe.locator('[data-approval-id]')).to_have_count(0)
            probe.close()
            image = BytesIO()
            Image.new('RGB', (24, 24), 'blue').save(image, 'JPEG')
            url = f'http://127.0.0.1:{port}/api/mobile/screen-share'
            headers = {'X-Token': key}
            self.assertEqual(phone.request.get(url, headers=headers).json()['request_id'], request_id)
            result = phone.request.post(url, headers=headers, data={
                'request_id': request_id, 'data': base64.encodebytes(image.getvalue()).decode()})
            self.assertEqual(result.status, 200)
            fixture._run_one_chat_input(chat)
            open_phone_chat(phone, port, token)
            row = phone.locator(f'[data-message-id="phone-screen-{request_id}"]')
            expect(row).to_have_count(1)
            expect(row.locator('img')).to_be_visible()
            expect(phone.get_by_text('Photo received', exact=True)).to_be_visible()
            expect(phone.locator('[data-approval-id]')).to_have_count(0)
            expect(phone.get_by_text('Fictional screen request', exact=False)).to_have_count(0)
            expect(phone.get_by_text('我主动分享的图片', exact=False)).to_have_count(0)

    def test_character_decorates_live_chat_on_both_devices(self):
        fixture, token, request = self.paired_chat(tools={'enabled': True, 'max_steps': 8, 'tool_groups': ['self']})
        chat = fixture.hub.chat
        chat.cfg.models.save({'builtin_overrides': {'fake': {'max_input_tokens': 32000}}})
        fixture._attach_chat(chat)
        with chat_browser(fixture, token) as (browser, port, expect):
            desktop = desktop_page(browser, request)
            phone = browser.new_page(viewport={'width': 430, 'height': 932}, is_mobile=True, has_touch=True)
            open_phone_chat(phone, port, token)
            for page in (desktop, phone):
                expect(page.locator('#veil-character-css')).to_have_count(0)

            def turn(call_id, args):
                def answer(messages, **kwargs):
                    offered = [s['function']['name'] for s in kwargs['tools']]
                    if 'decorate_chat' not in offered:
                        return _tool_message((call_id + '-expand', 'expand_capability', {'groups': ['self']})), 100, 20, 0
                    if not any(m.get('tool_call_id') == call_id for m in messages):
                        return _tool_message((call_id, 'decorate_chat', args)), 100, 20, 0
                    return _tool_message((call_id + '-reply', 'bubble_up', {'text': 'Look at our chat!', 'done': True})), 100, 20, 0

                fixture.model.side_effect = answer
                self.assertTrue(request('/api/send', {'text': call_id, 'request_id': call_id})['ok'])
                fixture._run_one_chat_input(chat)
                self.assertIn('decorate_chat', [s['function']['name'] for s in fixture.model.call_args.kwargs['tools']])
                messages = fixture.model.call_args.args[0]
                return next(m['content'] for m in messages if m.get('tool_call_id') == call_id)

            guide = turn('inspect', {})
            for selector in ('[data-chat-backdrop]', '.veil-bubble-ai', '.veil-bubble-user', '--veil-ink'):
                self.assertIn(selector, guide)
            css = """[data-chat-backdrop] { background: linear-gradient(120deg, #d3485533, transparent); }
                .veil-bubble-ai { border-radius: 24px; outline: 1px solid #bb6342; }
                .veil-bubble-user::after { content: "♥"; animation: chat-pulse 3s infinite; }
                @keyframes chat-pulse { from { transform: scale(.9) } to { transform: scale(1.1) } }"""
            self.assertIn('5 minutes', turn('style', {'css': css, 'minutes': 5}))
            for page in (desktop, phone):
                expect(page.locator('[data-chat-backdrop]')).to_have_css('background-image', re.compile('linear-gradient'))
                expect(page.locator('.veil-bubble-ai').first).to_have_css('border-top-left-radius', '24px')
                expect(page.locator('.veil-bubble-ai').first).to_have_css('outline-color', 'rgb(187, 99, 66)')
                self.assertEqual(page.locator('.veil-bubble-user').first.evaluate(
                    "el => getComputedStyle(el, '::after').animationName"), 'chat-pulse')
                expect(page.locator('[data-chat-draft]').first).to_be_visible()
            original = request('/api/events?after=0&compact=1')['data']['chat_appearance']
            self.assertIn('chat-pulse', turn('read', {}))
            self.assertNotIn('chat-pulse', str(chat.store.read(f'{chat.cfg.id}/tools.jsonl')))
            self.assertIn('Unknown chat selector', turn('rejected', {'css': 'body {display: none}'}))
            self.assertEqual(request('/api/events?after=0&compact=1')['data']['chat_appearance'], original)
            desktop.get_by_role('button', name='聊天设置').click()
            user_css = '.veil-bubble-ai { border-radius: 18px !important; }'
            desktop.get_by_role('textbox', name='聊天专属 CSS').fill(user_css)
            expect(desktop.locator('.veil-bubble-ai').first).to_have_css('border-top-left-radius', '18px')
            toggle = desktop.get_by_role('switch', name='临时聊天装饰')
            toggle.click()
            expect(desktop.locator('#veil-character-css')).to_have_count(0)
            expect(phone.locator('[data-chat-backdrop]')).to_be_visible()
            toggle.click()
            expect(desktop.locator('[data-chat-backdrop]')).to_be_visible()
            desktop.get_by_text('查看 CSS', exact=True).click()
            expect(desktop.locator('details pre')).to_contain_text('chat-pulse')
            turn('reset', {'reset': True})
            expect(phone.locator('[data-chat-backdrop]')).to_have_count(0)
            self.assertIsNone(request('/api/events?after=0&compact=1')['data']['chat_appearance'])
            expect(desktop.get_by_role('textbox', name='聊天专属 CSS')).to_have_value(user_css)
            turn('short', {'css': css, 'minutes': 1})
            expect(phone.locator('[data-chat-backdrop]')).to_be_visible()
            from types import SimpleNamespace
            with patch('veil.chat.chat_appearance.time', SimpleNamespace(time=lambda: chat.chat_appearance['expires_at'] + 1)):
                expect(phone.locator('[data-chat-backdrop]')).to_have_count(0)
                self.assertIsNone(request('/api/events?after=0&compact=1')['data']['chat_appearance'])
            turn('again', {'css': css.replace('#bb6342', '#4422bb')})
            # The previous style can reappear when the mocked clock returns to real time.
            for page in (phone, desktop):
                expect(page.locator('.veil-bubble-ai').first).to_have_css('outline-color', 'rgb(68, 34, 187)')
            self.assertNotIn(f'Lan 清空了 {chat.cfg.name} 的临时 CSS', str(fixture.model.call_args.args[0]))
            self.assertEqual(request('/api/message/action', {
                'action': 'clear_chat_css', 'expires_at': original['expires_at']})['status'], 409)
            phone.get_by_role('button', name='聊天设置').click()
            phone.get_by_role('button', name='一键恢复', exact=True).click()
            for page in (phone, desktop):
                expect(page.locator('#veil-character-css')).to_have_count(0)
                expect(page.get_by_role('button', name='一键恢复', exact=True)).to_have_count(0)
            expect(desktop.get_by_role('textbox', name='聊天专属 CSS')).to_have_value(user_css)
            self.assertIn('(none)', turn('after-clear', {}))
            self.assertEqual(str(fixture.model.call_args.args[0]).count(f'Lan 清空了 {chat.cfg.name} 的临时 CSS'), 1)
            events = request('/api/events?after=0')['data']['events']
            notices = [e['text'] for e in events if e['kind'] == 'interaction_activity' and '临时 CSS' in e['text']]
            self.assertEqual(notices, [f'Lan 清空了 {chat.cfg.name} 的临时 CSS'])
            expect(desktop.get_by_text(notices[0], exact=True)).to_have_count(0)
            desktop.get_by_role('switch', name='互动通知').click()
            expect(desktop.get_by_text(notices[0], exact=True)).to_have_count(1)

    def test_response_directive_saves_through_mobile_and_desktop_chat_settings(self):
        fixture, token, request = self.paired_chat()
        chat = fixture.hub.chat
        fixture._attach_chat(chat)
        with chat_browser(fixture, token) as (browser, port, expect):
            phone = browser.new_page(viewport={'width': 430, 'height': 932}, is_mobile=True, has_touch=True)
            open_phone_chat(phone, port, token)
            directive = 'Choose your own virtual color.'

            def editor(page):
                page.get_by_role('button', name='聊天设置').click()
                section = page.locator('section').filter(has=page.get_by_role('heading', name='Response Directive', exact=True))
                field = section.get_by_role('textbox', name='Response Directive')
                expect(field).to_have_attribute('maxlength', '500')
                return field, section.get_by_role('button', name='保存', exact=True)

            field, save = editor(phone)
            mobile_field, mobile_save = field, save
            field.fill(directive)
            save.click()
            expect(phone.get_by_text('Response Directive 已保存', exact=True)).to_be_visible()
            expect(field).to_have_value(directive)
            self.assertEqual(request('/api/peter-page', {'action': 'load_response_directive'})['data']['text'], directive)
            self.assertTrue(request('/api/send', {'text': 'After saving', 'request_id': 'directive-save'})['ok'])
            fixture._run_one_chat_input(chat)
            self.assertIn(directive, str(fixture.model.call_args.args[0]))
            desktop = desktop_page(browser, request)
            field, save = editor(desktop)
            expect(field).to_have_value(directive)
            field.fill('')
            save.click()
            expect(desktop.get_by_text('Response Directive 已保存', exact=True)).to_be_visible()
            self.assertEqual(request('/api/peter-page', {'action': 'load_response_directive'})['data']['text'], '')
            mobile_field.fill('A draft from before the desktop edit.')
            mobile_save.click()
            expect(phone.get_by_role('button', name='用草稿覆盖')).to_be_visible()
            expect(mobile_field).to_have_value('A draft from before the desktop edit.')
            self.assertEqual(request('/api/peter-page', {'action': 'load_response_directive'})['data']['text'], '')
            phone.get_by_role('button', name='使用最新内容').click()
            expect(mobile_field).to_have_value('')
            self.assertTrue(request('/api/send', {'text': 'After clearing', 'request_id': 'directive-clear'})['ok'])
            fixture._run_one_chat_input(chat)
            self.assertNotIn(directive, str(fixture.model.call_args.args[0]))
            open_phone_chat(phone, port, token)
            field, save = editor(phone)
            expect(field).to_have_value('')
            expect(save).to_be_disabled()
            phone.get_by_role('button', name='关闭聊天设置').click()
            phone.locator('button[title$=" 主页"]').first.click()
            expect(phone.get_by_role('heading', name='个性', exact=True)).to_be_visible()
            expect(phone.get_by_role('heading', name='Response Directive', exact=True)).to_have_count(0)

    def test_quoted_sticker_consumes_the_quote_once(self):
        from veil.chat.stickers import StickerLibrary

        fixture, token, request = self.paired_chat()
        library = fixture.hub.sticker_library = StickerLibrary(fixture.store.root / 'stickers')
        library.add_bytes('sky', 'kite', b'<svg width="8" height="8"><circle r="4"/></svg>', create_pack=True)
        self.assertTrue(request('/api/send', {'text': 'original source', 'request_id': 'source'})['ok'])
        fixture._run_one_chat_input(fixture.hub.chat)
        with chat_browser(fixture, token, mobile=False) as (browser, _, expect):
            sent = []

            def record(path, body=None):
                if path == '/api/send':
                    sent.append(body)
                return request(path, body)

            page = desktop_page(browser, record)
            page.get_by_text('original source', exact=True).first.click(button='right')
            page.get_by_text('引用', exact=True).first.click()
            page.get_by_label('展开面板').click()
            page.get_by_text('表情包', exact=True).click()
            tile = page.locator('button[title="kite"]')
            tile.click()
            expect(page.get_by_label('取消引用')).to_have_count(0)
            tile.click()
            draft = page.locator('[data-chat-draft]').first
            draft.fill('next message')
            draft.press('Enter')
            expect(page.get_by_text('next message', exact=True)).to_be_visible()
            self.assertEqual([body.get('reply_to') for body in sent], ['source', None, None])

    def test_live_answer_and_quote_follow_edit_and_deletion(self):
        fixture, token, request = self.paired_chat(tools={'enabled': True, 'max_steps': 4})
        chat = fixture.hub.chat
        chat.cfg.models.save({'builtin_overrides': {'fake': {'max_input_tokens': 12000}}})
        fixture._attach_chat(chat)
        fixture.model.return_value = (_tool_message(('q', 'bubble_up', {
            'text': 'quoted reply', 'reply_to': 'chat:source', 'done': True})), 100, 20, 0)
        with chat_browser(fixture, token, mobile=False) as (browser, _, expect):
            attempts = []

            def timeout_once(path, body=None):
                if path == '/api/send':
                    attempts.append(body)
                    if len(attempts) == 1:
                        return {'ok': False, 'status': 504, 'data': {'message': 'fixture timeout'}}
                return request(path, body)

            page = desktop_page(browser, timeout_once)
            page.locator('[data-chat-draft]').first.wait_for()
            self.assertTrue(request('/api/send', {'text': 'original source', 'request_id': 'source'})['ok'])
            fixture._run_one_chat_input(chat)
            quote = page.locator('.veil-quote-block').first
            expect(quote).to_contain_text('original source')
            page.get_by_text('original source', exact=True).first.click(button='right')
            expect(page.get_by_text('撤回', exact=True).locator('xpath=ancestor-or-self::button')).to_be_disabled()
            page.get_by_text('引用', exact=True).first.click()
            draft = page.locator('[data-chat-draft]').first
            draft.fill('my comment')
            draft.press('Enter')
            expect(page.get_by_role('button', name=re.compile('fixture timeout'))).to_be_visible()
            draft.press('Enter')
            expect(page.get_by_text('my comment', exact=True)).to_be_visible()
            self.assertEqual(attempts, [attempts[0], attempts[0]])
            fixture.model.return_value = (_text_message('received'), 100, 20, 0)
            draft.blur()
            fixture._run_one_chat_input(chat)
            sent = fixture.store.read(chat.path)[-2]
            self.assertEqual((sent['content'], sent['reply_to']), ('my comment', 'source'))
            quoted = [m['role'] for m in fixture.model.call_args.args[0] if '[Quoted user chat:source]' in str(m['content'])]
            self.assertEqual(quoted, ['assistant', 'user'])
            action = {'message_id': 'source'}
            page.get_by_text('original source', exact=True).first.click(button='right')
            page.get_by_text('编辑', exact=True).first.click()
            editor = page.get_by_role('dialog', name='消息详情')
            editor.locator('textarea').fill('stale draft')
            self.assertTrue(request('/api/message/action', dict(action, action='edit', content='changed source'))['ok'])
            expect(page.locator('.veil-quote-block').filter(has_text='changed source')).to_have_count(2)
            editor.get_by_text('保存修改').click()
            expect(editor).to_contain_text('消息已在另一端修改')
            expect(editor.locator('textarea')).to_have_value('stale draft')
            editor.get_by_text('取消', exact=True).click()
            self.assertTrue(request('/api/message/action', dict(action, action='delete'))['ok'])
            expect(quote).to_contain_text('原消息不可用')
            page.reload()
            expect(page.locator('.veil-quote-block').filter(has_text='原消息不可用')).to_have_count(2)

    def test_timeout_retry_keeps_original_submission_and_shows_quote(self):
        pixels = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAABgAAAAYCAIAAABvFaqvAAAAKklEQVR4nGP8z0AdwEQlcxhGDSIMRsOIMBgNI8JgNIwIg9EwIgwGXxgBAHuqAS9ARg1/AAAAAElFTkSuQmCC')
        for mobile, attachment, selected in product((False, True), (False, True), (None, 'other', 'source')):
            with self.subTest(mobile=mobile, attachment=attachment, selected=selected):
                fixture, token, request = self.paired_chat()
                for mid in ('source', 'other'):
                    fixture.store.append('test/chat.jsonl', {'role': 'assistant', 'content': mid + ' message', 'message_id': mid})
                    fixture.hub.push('assistant', mid + ' message', message_id=mid, history=True)
                attempts, uploads = [], []

                def record(path, body=None):
                    if path == '/api/send':
                        attempts.append(body)
                        if len(attempts) == 1:
                            return {'ok': False, 'status': 504, 'data': {'message': 'fixture timeout'}}
                    if path == '/api/media':
                        uploads.append(body)
                        status, data = fixture.call(path, body, origin=f'http://127.0.0.1:{fixture.port}')
                        return {'ok': status < 300, 'status': status, 'data': data}
                    return request(path, body)

                with chat_browser(fixture, token, mobile=mobile) as (browser, port, expect):
                    if mobile:
                        page = browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
                        page.on('request', lambda r: attempts.append(r.post_data_json) if r.url.endswith('/api/send') else None)
                        page.on('request', lambda r: uploads.append(r) if r.url.endswith('/api/media') else None)
                        open_phone_chat(page, port, token)
                    else:
                        page = desktop_page(browser, record)
                    page.set_default_timeout(5000)
                    page.get_by_text('source message', exact=True).first.click(button='right')
                    page.get_by_text('引用', exact=True).first.click()
                    box = page.locator('[data-chat-draft]').first
                    if attachment:
                        page.get_by_role('button', name='更多功能' if mobile else '展开面板').click()
                        page.get_by_role('button', name='媒体 / 文件').click()
                        page.locator('input[type=file]').set_input_files({'name': 'test.png', 'mimeType': 'image/png', 'buffer': pixels})
                        expect(page.get_by_role('button', name='移除 test.png')).to_be_visible()
                        page.get_by_role('button', name='更多功能' if mobile else '收起面板').click()
                    else:
                        box.fill('my comment')
                    send = page.get_by_role('button', name='发送' if mobile else '发送消息', exact=True)
                    if mobile:
                        lose_phone_response(page)
                    send.click()
                    timeout = page.get_by_role('button', name=re.compile('[Ff]ixture timeout'))
                    expect(timeout).to_be_visible()
                    pending = page.get_by_role('status', name='待确认的原消息')
                    expect(pending).to_contain_text('原消息：' + attempts[0]['text'])
                    expect(pending).to_contain_text('原引用：source message')
                    if selected is None:
                        page.get_by_label('取消引用').click()
                    else:
                        page.locator(f'[data-message-id="{selected}"] [data-message-bubble]').first.click(button='right')
                        menu = page.get_by_role('dialog', name='消息操作菜单')
                        expect(menu.locator('.chat-action-selected')).to_contain_text(selected + ' message')
                        menu.get_by_role('menuitem', name='引用', exact=True).click()
                        expect(page.get_by_label('取消引用').locator('..')).to_contain_text(selected + ' message')
                    expect(pending).to_contain_text('原引用：source message')
                    receipts_first = mobile and selected == 'source'
                    if receipts_first and not attachment:
                        box.fill('my comment\nnext draft')
                    if not receipts_first:
                        if mobile:
                            with page.expect_response(lambda r: r.url.endswith('/api/send') and r.status == 200):
                                send.click()
                        else:
                            send.click()
                        if attachment:
                            expect(page.get_by_role('button', name='移除 test.png')).to_have_count(0)
                        expect(timeout).to_have_count(0)
                    self.assertTrue(fixture.wait(lambda: bool(fixture.hub.input_coordinator._queue)))
                    fixture._run_one_chat_input(fixture.hub.chat)
                    if mobile:
                        page.evaluate('window.releaseReceipts()')
                    expect(timeout).to_have_count(0)
                    expect(pending).to_have_count(0)
                    saved = [r for r in fixture.store.read('test/chat.jsonl') if r['role'] == 'user']
                    self.assertEqual(len(saved), 1, saved)
                    self.assertEqual(saved[0].get('reply_to'), 'source')
                    self.assertEqual(saved[0]['content'], attempts[0]['text'])
                    self.assertEqual(len(attempts), 1 if receipts_first else 2)
                    self.assertTrue(all(a == attempts[0] for a in attempts), attempts)
                    self.assertEqual(len(uploads), int(attachment))
                    if selected is None:
                        expect(page.get_by_label('取消引用')).to_have_count(0)
                    else:
                        expect(page.get_by_label('取消引用')).to_be_visible()
                        expect(page.get_by_label('取消引用').locator('..')).to_contain_text(selected + ' message')
                    expect(box).to_have_value('next draft' if receipts_first and not attachment else '')
                    if selected == 'other':
                        box.fill('followup')
                        send.click()
                        expect(page.get_by_label('取消引用')).to_have_count(0)
                        self.assertTrue(fixture.wait(lambda: bool(fixture.hub.input_coordinator._queue)))
                        fixture._run_one_chat_input(fixture.hub.chat)
                        saved = [r for r in fixture.store.read('test/chat.jsonl') if r['role'] == 'user']
                        self.assertEqual([r['content'] for r in saved], [attempts[0]['text'], 'followup'])
                        self.assertEqual(saved[-1].get('reply_to'), 'other')
                        self.assertNotEqual(attempts[-1]['request_id'], attempts[0]['request_id'])
                self.assertEqual(fixture.model.call_count, 2 if selected == 'other' else 1)
                fixture.doCleanups()

    def test_removed_uncertain_attachment_hides_notice_but_keeps_late_receipt(self):
        pixels = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAABgAAAAYCAIAAABvFaqvAAAAKklEQVR4nGP8z0AdwEQlcxhGDSIMRsOIMBgNI8JgNIwIg9EwIgwGXxgBAHuqAS9ARg1/AAAAAElFTkSuQmCC')
        for cancel_quote, receipt_before_text in ((True, False), (True, True), (False, True)):
            with self.subTest(cancel_quote=cancel_quote, receipt_before_text=receipt_before_text):
                fixture, token, _ = self.paired_chat()
                fixture.store.append('test/chat.jsonl', {'role': 'assistant', 'content': 'source message', 'message_id': 'source'})
                fixture.hub.push('assistant', 'source message', message_id='source', history=True)
                attempts, uploads = [], []
                with chat_browser(fixture, token) as (browser, port, expect):
                    page = browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
                    page.set_default_timeout(5000)
                    page.on('request', lambda r: attempts.append(r.post_data_json) if r.url.endswith('/api/send') else None)
                    page.on('request', lambda r: uploads.append(r.post_data_json) if r.url.endswith('/api/media') else None)
                    open_phone_chat(page, port, token)
                    page.get_by_text('source message', exact=True).first.click(button='right')
                    page.get_by_role('menuitem', name='引用', exact=True).click()
                    page.get_by_role('button', name='更多功能').click()
                    page.get_by_role('button', name='媒体 / 文件').click()
                    files = [{'name': 'test.png', 'mimeType': 'image/png', 'buffer': pixels}]
                    if cancel_quote and receipt_before_text:
                        files.append({'name': 'other.png', 'mimeType': 'image/png', 'buffer': pixels})
                    page.locator('input[type=file]').set_input_files(files)
                    remove = page.get_by_role('button', name='移除 test.png')
                    expect(remove).to_be_visible()
                    page.get_by_role('button', name='更多功能').click()
                    lose_phone_response(page)
                    send = page.get_by_role('button', name='发送', exact=True)
                    send.click()
                    timeout = page.get_by_role('button', name=re.compile('Fixture timeout'))
                    pending = page.get_by_role('status', name='待确认的原消息')
                    expect(timeout).to_be_visible()
                    expect(pending).to_contain_text('原引用：source message')
                    if cancel_quote and receipt_before_text:
                        page.get_by_role('button', name='移除 other.png').click()
                        expect(pending).to_be_visible()
                    remove.click()
                    expect(pending).to_have_count(0)
                    if cancel_quote:
                        page.get_by_label('取消引用').click()
                    if receipt_before_text:
                        page.evaluate('window.releaseReceipts()')
                        expect(timeout).to_have_count(0)
                        expect(page.get_by_label('取消引用')).to_have_count(0)
                    box = page.locator('[data-chat-draft]').first
                    box.fill('fresh after removal')
                    with page.expect_response(lambda r: r.url.endswith('/api/send') and r.status == 200):
                        send.click()
                    expect(pending).to_have_count(0)
                    box.fill('next draft')
                    self.assertTrue(fixture.wait(lambda: bool(fixture.hub.input_coordinator._queue)))
                    fixture._run_one_chat_input(fixture.hub.chat)
                    if not receipt_before_text:
                        page.evaluate('window.releaseReceipts()')
                    expect(pending).to_have_count(0)
                    expect(timeout).to_have_count(0)
                    expect(box).to_have_value('next draft')
                    self.assertEqual(len(attempts), 2)
                    self.assertEqual(len(uploads), 1)
                    saved = [r for r in fixture.store.read('test/chat.jsonl') if r['role'] == 'user']
                    self.assertEqual([r['content'] for r in saved], ['[图片]', 'fresh after removal'])
                    self.assertEqual([r['message_id'] for r in saved], [a['request_id'] for a in attempts])
                    self.assertEqual(saved[0]['media']['id'], attempts[0]['media']['id'])
                    self.assertEqual(saved[0].get('reply_to'), 'source')
                    self.assertIsNone(saved[1].get('reply_to'))
                fixture.doCleanups()

    def test_gap_quote_refresh_cannot_restore_edited_text(self):
        fixture, token, request = self.paired_chat()
        fixture._attach_chat(fixture.hub.chat)
        with chat_browser(fixture, token, mobile=False) as (browser, _, expect):
            page = desktop_page(browser, request)
            self.assertTrue(request('/api/send', {'text': 'original source', 'request_id': 'source'})['ok'])
            fixture._run_one_chat_input(fixture.hub.chat)
            page.get_by_text('original source', exact=True).first.click(button='right')
            page.get_by_text('引用', exact=True).first.click()
            preview = page.get_by_label('取消引用').locator('..')
            expect(preview).to_contain_text('original source')
            # This server-admitted preview has disappeared from the rebuilt history.
            fixture.hub.push('media_pending', 'old preview', message_id='server-preview',
                             request_id='server-preview', media={'id': 'voice-preview', 'kind': 'voice'})
            pending = page.locator('[data-message-id="server-preview"]')
            expect(pending).to_be_visible()
            with fixture.hub.cond:
                fixture.hub.events[:] = [e for e in fixture.hub.events if e.get('message_id') != 'server-preview']
            page.evaluate("""() => {
                const request = window.veilDesktop.request;
                let gap = true;
                window.veilDesktop.request = async (path, body) => {
                    if (gap && path.startsWith('/api/events?')) {
                        gap = false;
                        const result = await request('/api/events?after=0', body);
                        return {...result, data: {...result.data, event_gap: true}};
                    }
                    const result = await request(path, body);
                    if (path.startsWith('/api/chat/search?') && path.includes('id=source') && !window.releaseQuote)
                        return new Promise(resolve => { window.releaseQuote = () => resolve(result); });
                    return result;
                };
            }""")
            page.wait_for_function('() => typeof window.releaseQuote === "function"')
            expect(pending).to_have_count(0)
            self.assertTrue(request('/api/message/action', {'action': 'edit', 'message_id': 'source',
                                                           'content': 'changed source'})['ok'])
            expect(preview).to_contain_text('changed source')
            page.evaluate('window.releaseQuote()')
            page.wait_for_timeout(150)
            expect(preview).to_contain_text('changed source')

    def test_live_search_when_desktop_message_is_committed(self):
        fixture, token, request = self.paired_chat()
        chat = fixture.hub.chat
        fixture._attach_chat(chat)
        fixture.model.return_value = (_text_message('Received'), 100, 20, 0)
        with chat_browser(fixture, token) as (browser, port, expect):
            desk = desktop_page(browser, request)
            phone = browser.new_page(viewport={"width": 320, "height": 700}, is_mobile=True, has_touch=True)
            open_phone_chat(phone, port, token)
            phone.get_by_role('button', name='查找聊天记录').click()
            search = phone.get_by_role('dialog', name='查找聊天记录')
            search.locator('input').first.fill('Mango')
            expect(search).to_contain_text('没有找到匹配的记录')
            expect(search.get_by_role("button", name="关闭查找")).to_be_in_viewport(ratio=1)
            draft = desk.locator('[data-chat-draft]')
            draft.fill('Mango')
            draft.press('Enter')
            expect(desk.get_by_text('Mango', exact=True)).to_be_visible()
            draft.blur()
            self.assertTrue(fixture.hub.busy)
            fixture._run_one_chat_input(chat)
            expect(search.get_by_text('Mango', exact=True)).to_be_visible()
            search.get_by_text('Mango', exact=True).click()
            expect(phone.get_by_text('Mango', exact=True)).to_be_visible()

    def test_life_board_folds_completed_and_completes_live_deadline(self):
        from datetime import date, timedelta
        fixture, token, request = self.paired_chat()
        records = fixture.hub.chat.life_records
        due = (date.today() - timedelta(days=6)).isoformat()
        records.write({"kind": "deadline", "title": "Finished commission", "date": due, "state": "completed"}, "user")
        records.write({"kind": "plan", "title": "Finished character plan", "date": due, "state": "completed"}, "character")
        title = "CurrentCommissionWithALongUnbrokenProjectName"
        records.write({"kind": "deadline", "title": title, "date": due}, "user")
        with chat_browser(fixture, token) as (browser, port, expect):
            desk = desktop_page(browser, request, '?view=life')
            phone = browser.new_page(viewport={"width": 320, "height": 720}, is_mobile=True, has_touch=True)
            phone.goto(f"http://127.0.0.1:{port}/mobile/?t={token}&view=life")
            phone.get_by_role("tab", name="计划与票根").click()
            for page in (desk, phone):
                expect(page.get_by_text("已完成与历史（2）", exact=True)).to_be_visible()
                expect(page.get_by_text("Finished commission", exact=True)).not_to_be_visible()
                expect(page.get_by_text("Finished character plan", exact=True)).not_to_be_visible()
                heading = page.get_by_role("heading", name=title)
                expect(heading).to_be_visible()
                self.assertTrue(heading.evaluate("el => el.scrollWidth <= el.clientWidth"))
                expect(page.get_by_text("已逾期", exact=True)).to_be_visible()
            ticket = phone.locator("article").filter(has_text=title)
            ticket.get_by_role("button", name="标记完成").click()
            expect(phone.get_by_text("已完成与历史（3）", exact=True)).to_be_visible()
            expect(phone.get_by_text(title, exact=True)).not_to_be_visible()
            phone.get_by_text("已完成与历史（3）", exact=True).click()
            expect(phone.get_by_text("Finished commission", exact=True)).to_be_visible()
            expect(phone.get_by_text("Finished character plan", exact=True)).to_be_visible()
            expect(phone.get_by_text(title, exact=True)).to_be_visible()
            expect(phone.get_by_text("已逾期", exact=True)).to_have_count(0)
            self.assertTrue(any(row["title"] == title and row["state"] == "completed"
                                for row in request("/api/life")["data"]["records"]))

    def test_desktop_daily_and_phone_widget_share_one_check(self):
        fixture, token, request = self.paired_chat()
        with chat_browser(fixture, token) as (browser, port, expect):
            desk = desktop_page(browser, request, '?view=life')
            phone = browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
            phone.add_init_script("""localStorage.setItem('veil.phone.desktop.layout.v2', JSON.stringify({
                theme:'mist', preset:'minimal', pageCount:2, icons:[], folders:{}, dock:[],
                widgets:[{id:'daily',kind:'todo',size:'2x2',page:0,row:1,col:1}]
            }))""")
            phone.goto(f'http://127.0.0.1:{port}/mobile/?t={token}')
            desk.get_by_role('button', name='仅当日').click()
            desk.get_by_placeholder('记一条每日待办…').fill('Daily check')
            desk.get_by_role('button', name='添加记录').click()
            widget = phone.locator('.wf-todo-row').filter(has_text='Daily check')
            widget.click(timeout=5500)
            desk.get_by_role('button', name='撤回完成', exact=True).click(timeout=5500)
            expect(widget).to_have_attribute('aria-pressed', 'false')
            self.assertEqual(request('/api/life')['data']['records'][0]['state'], 'active')

    def test_open_calendar_sees_character_writes_and_rejects_stale_form(self):
        from datetime import date
        fixture, token, request = self.paired_chat()
        with chat_browser(fixture, token) as (browser, port, expect):
            desk = desktop_page(browser, request, '?view=life')
            phone = browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
            phone.goto(f'http://127.0.0.1:{port}/mobile/?t={token}&view=life')
            add = phone.get_by_role('button', name='添加记录')
            capture = phone.locator('form').filter(has=add).get_by_role('textbox')
            capture.fill('Readiness probe')
            expect(add).to_be_enabled()
            capture.fill('')
            expect(phone.get_by_role('button', name='自动入历')).to_have_count(0)
            records = fixture.hub.chat.life_records
            records.invoke({'action': 'create', 'kind': 'event', 'title': 'Shared outing', 'date': date.today().isoformat()})
            for page in (desk, phone):
                page.get_by_text('Shared outing', exact=True).first.click()
                page.get_by_role('button', name='编辑', exact=True).click()
            desk.get_by_placeholder('标题', exact=True).fill('New plan')
            desk.get_by_role('button', name='保存', exact=True).click()
            expect(desk.get_by_text('New plan', exact=True).first).to_be_visible()
            form = phone.get_by_role('dialog', name='编辑记录')
            form.get_by_placeholder('内容', exact=True).fill('Phone draft')
            form.get_by_role('button', name='保存', exact=True).click()
            expect(form.get_by_role('alert')).to_contain_text('记录已更新')
            expect(form.get_by_placeholder('内容', exact=True)).to_have_value('Phone draft')
            phone.once('dialog', lambda dialog: dialog.accept())
            with phone.expect_response(lambda res: res.url.endswith('/api/life') and res.request.method == 'POST') as reply:
                form.get_by_role('button', name='删除', exact=True).click()
            self.assertEqual(reply.value.status, 400)
            expect(form.get_by_role('alert')).to_contain_text('记录已更新')
            self.assertEqual(json.loads(records.invoke({'action': 'list', 'kind': 'event'})[0])[0]['title'], 'New plan')
            phone.reload()
            expect(phone.get_by_text('New plan', exact=True).first).to_be_visible()
            phone.get_by_text('New plan', exact=True).first.click()
            with phone.expect_response(lambda res: res.url.endswith('/api/life') and res.request.method == 'POST'):
                phone.get_by_text('修改历史（1）', exact=True).click()
            expect(phone.locator('details[open]')).to_contain_text('Shared outing')

    def test_open_calendar_refreshes_occurrence_after_midnight(self):
        from datetime import datetime, timedelta
        fixture, token, request = self.paired_chat()
        current = datetime.now().astimezone()
        tomorrow = current + timedelta(days=1)
        with patch('veil.life.life_records.now', return_value=current.isoformat()) as clock:
            fixture.hub.chat.life_records.write({'kind': 'note', 'repeat': 'daily', 'title': 'Midnight fixture'}, 'user')
            with chat_browser(fixture, token) as (browser, port, expect):
                desk = desktop_page(browser, request, '?view=life')
                phone = browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
                phone.goto(f'http://127.0.0.1:{port}/mobile/?t={token}&view=life')
                for page in (desk, phone):
                    expect(page.get_by_role('button', name='标记完成', exact=True)).to_be_enabled()
                clock.return_value = tomorrow.isoformat()
                for page in (desk, phone):
                    page.clock.set_system_time(tomorrow)
                    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                    expect(page.get_by_role('button', name='标记完成', exact=True)).to_be_disabled()
                    day = page.get_by_title(f'{tomorrow.month}月{tomorrow.day}日', exact=True)
                    if not day.count() and page is phone:
                        page.get_by_role('button', name='展开整月').click()
                    day.click()
                    expect(page.get_by_role('button', name='标记完成', exact=True)).to_be_enabled()

    def test_lost_create_receipts_keep_one_record_on_retry(self):
        fixture, token, request = self.paired_chat()
        with chat_browser(fixture, token) as (browser, port, expect):
            phone = browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
            open_phone_chat(phone, port, token)
            lose_phone_response(phone, '/api/message/action')
            for attempt in range(2):
                phone.get_by_label('更多功能').click()
                phone.get_by_text('转账', exact=True).first.click()
                phone.get_by_label('转账金额').fill('12.10')
                phone.get_by_role('button', name='转账', exact=True).last.click()
                if not attempt:
                    expect(phone.get_by_text('Fixture timeout', exact=False).first).to_be_visible()
                    phone.get_by_role('button', name='返回主页').click()
                    phone.locator('[data-app-id="messages"]').first.click()
                    phone.locator('.imsg-pinned-card').first.click()
            phone.evaluate('window.releaseReceipts()')
            expect(phone.get_by_label('转账金额')).to_have_count(0)
            self.assertEqual(len([r for r in fixture.store.read(fixture.hub.chat.path) if r.get('virtual_card')]), 1)

            phone.goto(f'http://127.0.0.1:{port}/mobile/?t={token}&view=life')
            entry = phone.get_by_placeholder('记一条今日待办…')
            entry.fill('Fictional note')
            lose_phone_response(phone, '/api/life')
            add = phone.get_by_label('添加记录')
            add.click()
            expect(phone.get_by_text('Fixture timeout', exact=False).first).to_be_visible()
            phone.evaluate('window.releaseReceipts()')
            add.click()
            expect(entry).to_have_value('')
            self.assertEqual([r['title'] for r in request('/api/life')['data']['records']], ['Fictional note'])

    def test_wallet_on_phone_and_desktop(self):
        from veil.life.virtual_cards import act_on_virtual_card, create_virtual_card

        fixture, token, request = self.paired_chat(name="Mira", user_name="River")
        fixture._attach_chat(fixture.hub.chat)

        def account_balance():
            return next(a['balance_cents'] for a in request('/api/bookkeeping')['data']['accounts']
                        if a['name'] == 'Test cash')

        with chat_browser(fixture, token) as (browser, port, expect):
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
            other = desktop_page(browser, request, '?view=bookkeeping')
            other_frame = other.frame_locator('iframe[title="我们的账本"]')
            balance = other_frame.get_by_role('region', name='双人共享钱包卡')
            expect(balance).to_contain_text('0.00')
            fr.get_by_role('button',name='新增',exact=True).click()
            fr.get_by_placeholder('账户名称（如：信用卡、外币卡）').fill('Test cash')
            fr.get_by_placeholder('0.00',exact=True).fill('100.50')
            fr.get_by_role('button',name='添加账户').click()
            expect(fr.get_by_text('Test cash',exact=True)).to_be_visible()
            expect(balance).to_contain_text('100.50')
            account=next(a for a in request('/api/bookkeeping')['data']['accounts'] if a['name']=='Test cash')
            fr.get_by_role('button',name='记一笔').click()
            page.set_viewport_size({'width': 320, 'height': 700})
            expect(fr.get_by_role('button', name='退格删除')).to_be_in_viewport(ratio=1)
            fr.get_by_placeholder('写一句备注或名称...').fill('Lunch fixture')
            fr.get_by_label('支付账户').select_option(account['id'])
            for key in ['1','2','.','3','4']:
                fr.get_by_role('button',name=key,exact=True).click()
            fr.get_by_role('button',name='确定',exact=True).click()
            expect(fr.get_by_text('本月支出',exact=False).first).to_be_visible()
            page.set_viewport_size({'width': 430, 'height': 932})
            self.assertEqual(account_balance(),8816)
            fr.get_by_role('button',name='流水',exact=True).click()
            fr.get_by_text('Lunch fixture',exact=True).click()
            fr.get_by_label('金额', exact=True).fill('1.005')
            fr.get_by_role('button', name='保存', exact=True).click()
            self.assertTrue(fr.get_by_label('金额', exact=True).evaluate('el => el.validity.stepMismatch'))
            self.assertEqual(account_balance(), 8816)
            fr.get_by_label('金额',exact=True).fill('10.50')
            fr.get_by_label('名称',exact=True).fill('Corrected lunch')
            with patch('veil.interaction._append_event', side_effect=OSError), self.assertLogs('veil.life.bookkeeping'):
                fr.get_by_role('button',name='保存',exact=True).click()
                expect(fr.get_by_role('dialog', name='账单详情')).to_be_hidden()
                expect(fr.get_by_role('status')).to_contain_text('账本已保存')
            expect(fr.get_by_text('Corrected lunch', exact=True)).to_be_visible()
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
            expect(other_frame.get_by_text('Reward fixture', exact=True)).to_be_visible()
            other.close()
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

            desktop = desktop_page(browser, request, '?view=bookkeeping&detached=1')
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
            desktop.set_viewport_size({'width': 1440, 'height': 620})
            dfr.get_by_role('button', name='进入 River 账户详情').click()
            expect(dfr.get_by_role('region', name='账户列表')).to_be_in_viewport(ratio=0.8)
            dfr.get_by_role('region', name='零花钱小票').scroll_into_view_if_needed()
            dfr.get_by_role('button', name='切换到 Mira').click()
            dfr.get_by_role('button', name='进入 Mira 的小钱包').click()
            expect(dfr.get_by_role('region', name='Mira 的口袋零花钱')).to_be_in_viewport(ratio=0.9)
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
            expect(fr.get_by_role('dialog',name='账单详情').get_by_text('支付宝',exact=True)).to_be_visible()
            expect(fr.get_by_role('button',name='删除',exact=True)).to_have_count(0)
            fr.get_by_text('前往 Mira 钱包修改小票', exact=True).click()
            receipt = fr.get_by_role('dialog', name='编辑零花钱小票')
            expect(receipt.locator('textarea')).to_have_value('Transfer fixture')
            receipt.get_by_placeholder('0.00').fill('0.90')
            receipt.get_by_role('button', name='保存修改').click()
            expect(receipt).to_be_hidden()
            ledger = request('/api/bookkeeping')['data']
            self.assertEqual(ledger['wallet']['pocket_cents'], 280)
            self.assertEqual(next(a['balance_cents'] for a in ledger['accounts'] if a['id'] == 'alipay'), -40)

    def test_report_drilldown_keeps_the_billing_year(self):
        from datetime import date
        billing = self.enterContext(patch('veil.life.bookkeeping.date', wraps=date))
        billing.today.return_value = date(2027, 1, 5)
        fixture, token, request = self.paired_chat()
        with chat_browser(fixture, token, mobile=False) as (browser, _, expect):
            # The first days of January are still in December's billing cycle.
            self.assertTrue(request('/api/bookkeeping', {'action': 'save_prefs', 'data': {'monthStartDay': 15}})['ok'])
            for year in (2025, 2026):
                tx = dict(id=str(year), memberId='lan', type='expense', amount_cents=2300, category='daily',
                          title=f'Meal {year}', accountId='alipay', dateKey=f'{year+1}-01-05', timeLabel='12:00')
                self.assertTrue(request('/api/bookkeeping', {'action': 'add_transaction', 'data': tx})['ok'])
            desktop = desktop_page(browser, request, '?view=bookkeeping&detached=1')
            dfr = desktop.frame_locator('iframe[title="我们的账本"]')
            desktop.clock.install(time='2027-01-05T12:00:00+08:00')
            desktop.reload()
            expect(dfr.get_by_text('2026年12月', exact=True)).to_be_visible()
            chart = dfr.get_by_role('region', name='双人支出柱状图')
            chart.get_by_text('本月周', exact=True).click()
            weeks = chart.get_by_role('button', name=re.compile('共支出'))
            expect(weeks).to_have_count(5)
            expect(weeks.nth(3)).to_have_accessible_name('2027-01-05 – 2027-01-11，共支出 23.00 元')
            expect(weeks.last).to_have_accessible_name('2027-01-12 – 2027-01-14，共支出 0.00 元')
            dfr.get_by_text('收支报表', exact=True).click()
            expect(dfr.get_by_label('选择报表时间')).to_have_text('2026年12月')
            expect(dfr.get_by_text('2027年1月', exact=True)).to_have_count(0)
            dfr.get_by_label('选择报表时间').click()
            dfr.get_by_role('button', name='年', exact=True).click()
            dfr.get_by_role('button', name='确定', exact=True).click()
            dfr.get_by_role('button', name='上一年').click()
            dfr.get_by_role('button', name='看日常开销明细').click()
            main = dfr.get_by_role('main')
            expect(main.get_by_text('Meal 2025', exact=True)).to_be_visible()
            main.get_by_role('button', name='下一年').click()
            expect(main.get_by_text('Meal 2026', exact=True)).to_be_visible()
            expect(main.get_by_text('Meal 2025', exact=True)).to_have_count(0)
            dfr.get_by_role('region', name='双人周期收支汇总').get_by_text('今日', exact=True).click()
            expect(main.get_by_text('Meal 2026', exact=True)).to_be_visible()
            main.get_by_role('button', name='回到本月').click()
            expect(main.get_by_text('2026年12月', exact=True)).to_be_visible()
            billing.today.return_value = date(2027, 1, 15)
            desktop.clock.fast_forward(10 * 86400000)
            expect(main.get_by_text('2027年1月', exact=True)).to_be_visible(timeout=10000)
            summary = dfr.get_by_role('region', name='双人周期收支汇总')
            expect(summary).to_contain_text('01-15')
            expect(summary).to_contain_text('2027年')
            expect(main.get_by_text('Meal 2026', exact=True)).to_have_count(0)
            main.get_by_role('button', name='上一个月').click()
            dfr.locator('body').evaluate("el => el.ownerDocument.defaultView.dispatchEvent(new Event('focus'))")
            expect(main.get_by_text('Meal 2026', exact=True)).to_be_visible()
            dfr.get_by_text('手机预览', exact=True).click()
            expect(dfr.locator('header')).to_contain_text('2027年1月')

    def test_activity_stays_inside_narrow_and_landscape_windows(self):
        fixture, token, request = self.paired_chat()
        path = 'folder/' + 'a' * 300
        fixture.store.append('test/tools.jsonl', dict(
            request_id='request', call_id='call', tool=path, path=path, detail=path,
            time='2026-12-27T15:22:05', state='完成',
        ))

        with chat_browser(fixture, token) as (browser, port, expect):
            phone = browser.new_page(viewport={'width': 320, 'height': 568}, is_mobile=True, has_touch=True)
            phone.goto(f'http://127.0.0.1:{port}/mobile/?t={token}&view=activity')
            desktop = desktop_page(browser, request, '?view=activity&detached=1')
            for page, width, height in ((phone, 320, 568), (phone, 844, 390), (desktop, 840, 540)):
                page.set_viewport_size(dict(width=width, height=height))
                for tab in ('时间线', '终端'):
                    page.get_by_text(tab, exact=True).first.click()
                    expect(page.get_by_text(path).first).to_be_visible()
                    self.assertFalse(page.evaluate("""() => Array.from(document.querySelectorAll('main,main *'))
                        .some(el => el.clientWidth && el.scrollWidth > el.clientWidth + 1 &&
                            ['auto','scroll'].includes(getComputedStyle(el).overflowX))"""))
                self.assertGreater(page.get_by_role('log').bounding_box()['height'], 100)

    def test_interaction_notice_opens_actual_archived_source(self):
        from datetime import datetime, timezone

        from veil.interaction import execute_message_interact
        fixture, token, request = self.paired_chat(name="Peter", user_name="Lan")
        chat = fixture.hub.chat
        fixture._attach_chat(chat)
        fixture.hub.busy = False
        chat.store.append(chat.path, {"role": "user", "message_id": "notice-source",
                                     "content": "A real archived note, not copied into the notice.",
                                     "time": datetime.now(timezone.utc).isoformat()})
        execute_message_interact(chat, json.dumps({"action": "favorite", "message_id": "notice-source", "favorite": True}))
        chat.store.append(chat.path, {"role": "assistant", "message_id": "voice-receipt", "content": "[voice]",
                                     "media": {"kind": "voice", "id": "sample", "filename": "sample.wav", "mime": "audio/wav", "duration": 3},
                                     "time": datetime.now(timezone.utc).isoformat()})
        self.assertTrue(request('/api/message/action', {'action': 'voice_state', 'message_id': 'voice-receipt',
                                                        'state': 'played_complete'})['ok'])
        execute_message_interact(chat, json.dumps({"action": "pat"}))
        pat = next(event for event in fixture.hub.events if event.get("pat_actor") == "character")
        with chat_browser(fixture, token) as (browser, port, expect):
            phone = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            enable = "localStorage.setItem('veil-show-interaction-activity','true')"
            phone.add_init_script(enable)
            phone.goto(f"http://127.0.0.1:{port}/mobile/?t={token}&view=chat")
            desktop = desktop_page(browser, request)
            desktop.add_init_script(enable)
            desktop.reload()
            for page in (phone, desktop):
                notice = page.get_by_role("button", name="Peter 收藏了 Lan 的消息")
                expect(notice).to_be_visible()
                pat_notice = page.locator(f'[data-push-event="{pat["id"]}"]')
                expect(pat_notice.get_by_text(pat["text"], exact=True)).to_be_visible()
                expect(pat_notice.locator("img, svg")).to_have_count(0)
                expect(page.locator('[data-message-id="notice-source"]')).to_have_count(0)
                notice.click()
                expect(page.locator('[data-message-id="notice-source"]')).to_be_visible()
                expect(page.get_by_text("A real archived note, not copied into the notice.", exact=True)).to_be_visible()
                expect(page.locator('[data-message-id="voice-receipt"]').get_by_text('已完整播放 1 次')).to_be_visible()
            self.assertTrue(request('/api/message/action', {'action': 'delete', 'message_id': 'notice-source'})['ok'])
            for page in (phone, desktop):
                page.reload()
                expect(page.get_by_text('Peter 收藏了一条消息（原消息已不可用）', exact=True)).to_be_visible()
                expect(page.get_by_role('button', name='Peter 收藏了 Lan 的消息')).to_have_count(0)

    def test_detached_favorites_and_phone_push_preserve_draft(self):
        fixture, token, request = self.paired_chat()
        with chat_browser(fixture, token) as (browser, port, expect):
            desktop = desktop_page(browser, request, '?view=chat&detached=1')
            desktop.set_viewport_size({'width': 420, 'height': 680})
            desktop.locator('[data-chat-draft]').fill('desk draft')
            desktop.get_by_label('打开收藏页面').click()
            expect(desktop.get_by_label('搜索收藏')).to_be_visible()
            desktop.keyboard.press('Escape')
            expect(desktop.get_by_label('搜索收藏')).to_have_count(0)
            expect(desktop.locator('[data-chat-draft]')).to_have_value('desk draft')
            phone = browser.new_page(viewport={'width': 844, 'height': 390}, is_mobile=True, has_touch=True)
            phone.goto(f'http://127.0.0.1:{port}/mobile/?t={token}&view=chat')
            phone.locator('[data-chat-draft]').fill('phone draft')
            phone.get_by_label('打开收藏页面').click()
            expect(phone.get_by_label('搜索收藏')).to_be_visible()
            phone.evaluate("location.hash='push-chat'")
            expect(phone.locator('[data-chat-draft]')).to_have_value('phone draft')
            phone.get_by_role('button', name='查找聊天记录').click()
            dialog = phone.get_by_role('dialog', name='查找聊天记录')
            expect(dialog).to_be_visible()
            phone.evaluate("location.hash='push-chat'")
            expect(dialog).to_have_count(0)
            expect(phone.locator('[data-chat-draft]')).to_have_value('phone draft')

    def test_gift_receipts_on_phone_and_desktop(self):
        from veil.life.virtual_cards import card_action, create_virtual_card
        from veil.server.chat_timeline import bubble_fields

        fixture, token, request = self.paired_chat()
        fixture._attach_chat(fixture.hub.chat)
        fixture.hub.busy = False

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

        with chat_browser(fixture, token) as (browser, port, expect):
            attempts = []

            def fail_once(path, body=None):
                if body and body.get('action') == 'card_accept':
                    attempts.append(body['message_id'])
                    if len(attempts) == 1:
                        return {'ok': False, 'status': 503, 'data': {'error': 'fixture busy'}}
                return request(path, body)

            desktop = desktop_page(browser, fail_once, theme='rose')
            mobile = browser.new_page(viewport={'width':430,'height':932},has_touch=True,is_mobile=True)
            open_phone_chat(mobile, port, token)
            for page, mid, action, state in ((desktop, accepted, '领取礼物', '已收下'), (mobile, declined, '退回', '已退回')):
                page.locator(f'[data-message-id="{mid}"] [data-message-bubble] button').click()
                dialog = page.get_by_role('dialog', name='礼物详情')
                content = 'Fictional flower' if mid == accepted else 'Fictional book'
                expect(dialog.get_by_text(content, exact=True)).to_be_visible()
                dialog.get_by_role('button', name='关闭').click()
                for other in (desktop, mobile):
                    expect(other.locator(f'[data-message-id="{mid}"]')).to_contain_text('待领取')
                page.locator(f'[data-message-id="{mid}"] [data-message-bubble] button').click()
                expect(dialog.get_by_role('button', name='领取礼物')).to_be_visible()
                expect(dialog.get_by_role('button', name='退回')).to_be_visible()
                dialog.get_by_role('button', name=action).click()
                if action == '领取礼物':
                    expect(dialog.get_by_role('alert')).to_contain_text('fixture busy')
                    dialog.get_by_role('button', name=action).click()
                    expect(dialog.get_by_text('Fictional flower',exact=True)).to_be_visible()
                    dialog.get_by_role('button', name='收好珍藏').click()
                    expect(page.get_by_text('fixture busy')).to_have_count(0)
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

            for mid in (accepted, sent_transfer):
                desktop.locator(f'[data-message-id="{mid}"] [data-message-bubble] button').click(button='right')
                desktop.get_by_text('收藏', exact=True).last.click()
                expect(desktop.locator(f'[data-message-id="{mid}"] [aria-label="已收藏"]')).to_be_visible()
            mobile.get_by_role('button', name='打开收藏页面').click()
            for term, mid in (('flower', accepted), ('fictional TRANSFER', sent_transfer)):
                mobile.get_by_label('搜索收藏').fill(term)
                expect(mobile.locator('[data-favorite-id]')).to_have_count(1)
                expect(mobile.locator(f'[data-favorite-id="{mid}"]')).to_be_visible()
        fixture.model.assert_not_called()

    def test_calendar_receipt_opens_then_undo_updates_both_views(self):
        from datetime import date
        fixture, token, request = self.paired_chat()
        chat = fixture.hub.chat
        result, status, _ = chat.life_records.invoke(
            {'action': 'create', 'kind': 'event', 'title': 'Fictional outing', 'date': date.today().isoformat()})
        self.assertEqual(status, '成功', result)
        with chat_browser(fixture, token) as (browser, port, expect):
            desk = desktop_page(browser, request)
            mobile = browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
            mobile.set_default_timeout(5500)
            mobile.goto(f'http://127.0.0.1:{port}/mobile/?t={token}&view=chat')
            mobile.get_by_role('button', name='查看', exact=True).click()
            expect(mobile.get_by_text('Fictional outing', exact=True).first).to_be_visible()
            desk.get_by_role('button', name='撤销', exact=True).click()
            expect(desk.get_by_text('已撤销自动入历', exact=True)).to_be_visible()
            expect(mobile.get_by_text('Fictional outing', exact=True)).to_have_count(0)
            mobile.reload()
            expect(mobile.get_by_text('Fictional outing', exact=True)).to_have_count(0)
        fixture.model.assert_not_called()

    def test_calendar_chat_activity_uses_four_shades_on_both_views(self):
        from datetime import date

        fixture, token, request = self.paired_chat()
        today = date.today()
        days = [today.replace(day=n).isoformat() for n in range(1, 6) if n != today.day][:4]
        counts = dict(zip(days, [301, 401, 501, 601]))
        together = {'today': today.isoformat(), 'days': 1, 'streak': 1, 'since': '',
                    'lit_today': True, 'activity': counts}

        def assert_shades(page):
            cells = [page.locator(f'button[title*="{count} 条消息"]') for count in counts.values()]
            for cell in cells:
                expect(cell).to_be_visible()
            colors = [cell.evaluate('''async el => {
                await Promise.all(el.getAnimations().map(animation => animation.finished))
                return getComputedStyle(el).backgroundColor
            }''') for cell in cells]
            self.assertEqual(len(set(colors)), 4, colors)

        with patch('veil.server.chat_timeline.archive_together', return_value=(200, together)), chat_browser(fixture, token) as (browser, port, expect):
            for view in ['life', 'chat']:
                desktop = desktop_page(browser, request, f'?view={view}&detached=1')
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

    def test_phone_keeps_image_ahead_of_followup_and_shows_reply_dots(self):
        fixture, token = self.chat_fixture()
        collect, reply = Event(), Event()
        fixture.hub.input_coordinator.wait_for_complete_expression = lambda **_: collect.wait(60)
        def answer(*args, **kwargs):
            reply.wait(60)
            return 'A fictional reply', 100, 20, 10
        fixture.model.side_effect = answer

        def scenario(_):
            try:
                with chat_browser(fixture, token) as (browser, port, expect):
                    # Keep the real pet visible and interactive, without random ambient walks covering click targets.
                    page = browser.new_page(viewport={'width': 390, 'height': 844}, has_touch=True, is_mobile=True,
                                            reduced_motion='reduce')
                    page.set_default_timeout(5000)
                    open_phone_chat(page, port, token)
                    box, send = page.get_by_placeholder('和 ',exact=False), page.get_by_role('button',name='发送',exact=True)
                    pixels = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAABgAAAAYCAIAAABvFaqvAAAAKklEQVR4nGP8z0AdwEQlcxhGDSIMRsOIMBgNI8JgNIwIg9EwIgwGXxgBAHuqAS9ARg1/AAAAAElFTkSuQmCC')
                    # An intact timed-out draft retries before new files. Editing it creates a fresh caption.
                    sends = []
                    uploads = []
                    refusals = ['Fixture text refused', 'Retry unconfirmed', 'Fixture caption refused']

                    def observe_send(route):
                        body = route.request.post_data_json
                        sends.append(body)
                        if body['text'].lstrip().startswith('/'):
                            # Never let a regression execute a real command even in the fixture.
                            route.fulfill(status=503, json={'error': 'command trap', 'message': 'Fixture trapped command'})
                        elif body['text'] == 'Image sent first' and refusals:
                            route.fulfill(status=503, json={'error': 'fixture', 'message': refusals.pop(0)})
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
                    expect(page.get_by_role('button', name='移除 test.png')).to_be_visible()
                    box.fill('  Image sent first ')
                    send.click()
                    expect(page.get_by_role('button', name=re.compile('Retry unconfirmed'))).to_be_visible()
                    box.fill('/quit')
                    send.click()
                    expect(page.get_by_role('button', name=re.compile('带附件的消息不能执行命令'))).to_be_visible()
                    expect(box).to_have_value('/quit')
                    box.fill('/quit\nstill a caption')
                    send.click()
                    expect(box).to_have_value('/quit\nstill a caption')
                    self.assertEqual(len(sends), 2)
                    self.assertEqual(len(uploads), 0)
                    box.fill('Image sent first')
                    send.click()
                    expect(page.get_by_role('button', name=re.compile('Fixture caption refused'))).to_be_visible()
                    expect(box).to_have_value('Image sent first')
                    expect(page.get_by_role('button', name='移除 test.png')).to_have_count(0)
                    lose_phone_response(page)
                    send.click()
                    timeout = page.get_by_role('button', name=re.compile('Fixture timeout'))
                    expect(timeout).to_be_visible()
                    page.evaluate('window.releaseReceipts()')
                    expect(timeout).to_have_count(0)
                    image = page.locator('[data-message-id]').filter(has=page.get_by_role('img',name='test.png')).first
                    expect(image).to_be_visible()
                    expect(box).to_have_value('')
                    original, retry, photo, caption, resent = sends
                    self.assertEqual(original, retry)
                    self.assertEqual(caption['after_media'], photo['request_id'])
                    self.assertNotEqual(original['request_id'], caption['request_id'])
                    self.assertEqual(caption, resent)
                    self.assertEqual(len(uploads), 1)
                    events = fixture.hub.snapshot(0)['events']
                    self.assertEqual([e['kind'] for e in events if e['kind'] in ('media_pending','user')],
                                     ['media_pending','user'])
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
                    expect(cross.get_by_text('已送达', exact=True)).to_be_visible()
                    expect(page.locator('.typing-indicator')).to_have_count(0)
                    expect(page.locator('[data-mode=stop]')).to_have_count(0)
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
                    expect(cross.get_by_text('已送达', exact=True)).to_be_visible()
                    expect(page.locator('[data-mode=stop]')).to_be_visible()
                    users = [row for row in fixture.store.read('test/chat.jsonl') if row.get('role') == 'user']
                    reply.set()
                    expected = ['[图片]', 'Image sent first', 'Text sent second', 'Later from the other device']
                    self.assertEqual([row['content'] for row in users], expected)
                    expect(page.get_by_text('A fictional reply', exact=True).first).to_be_visible()
                    expect(cross.get_by_text('已读', exact=True)).to_be_visible()
                    expect(page.locator('.typing-indicator')).to_have_count(0)
                    for i in range(12):
                        fixture.hub.push('trace', f'Fixture tool {i}', trace='tool', request_id='long-trace')
                    fixture.hub.push('assistant', 'After tools', request_id='long-trace')
                    page.get_by_role('button', name=re.compile('用了 12 个工具')).click()
                    trace = page.get_by_role('list', name='执行记录')
                    expect(trace.get_by_role('listitem')).to_have_count(12)
                    expect(trace.locator('.veil-card-strong')).to_have_count(0)
                    self.assertTrue(trace.evaluate('(el) => el.scrollHeight > el.clientHeight && el.getBoundingClientRect().right <= innerWidth'))
                    # Actual grouped-photo taps select that photo only, and the native lightbox owns focus.
                    image_media = users[0]['media']
                    for index in range(2):
                        fixture.hub.push('assistant', '[图片]', message_id=f'group-photo-{index}',
                                         request_id=f'photo-fixture_{index}', media=image_media)
                    group = page.locator('[data-message-id="group-photo-0"]')
                    toggle = group.locator('.cps-toggle')
                    expect(toggle).to_be_visible()
                    toggle.click()
                    photos = group.locator('.cps-photo')
                    photos.nth(1).click()
                    lightbox = page.get_by_role('dialog', name='查看发送图片')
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
        from veil.chat.attachment_utils import project_media, voice_recording

        fixture, token = self.chat_fixture()
        fixture.cfg = replace(fixture.cfg, provider={**fixture.cfg.provider, 'input_modalities': ['text', 'audio']})
        release = Event()
        fixture.hub.input_coordinator.wait_for_complete_expression = lambda **_: True
        def answer(*args, **kwargs):
            release.wait(20)
            return 'A fictional voice reply', 100, 20, 10
        fixture.model.side_effect = answer

        def scenario(_):
            try:
                with chat_browser(fixture, token, args=['--autoplay-policy=no-user-gesture-required']) as (browser, port, expect):
                    page = browser.new_page(viewport={'width':430,'height':932}, has_touch=True, is_mobile=True)
                    page.add_init_script(SILENT_MIC)
                    uploads = []
                    page.on('request', lambda r: uploads.append(r) if r.url.endswith('/api/voice') else None)
                    open_phone_chat(page, port, token)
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
                    lose_phone_response(page)
                    mic.click()
                    unknown = page.get_by_text('语音发送结果尚未确认。', exact=True)
                    expect(unknown).to_be_visible()
                    page.evaluate('window.releaseReceipts()')
                    expect(unknown).to_have_count(0)
                    expect(page.get_by_role('button',name=re.compile('Fixture timeout'))).to_have_count(0)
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
                    balloon = page.locator('[data-message-id]').filter(has=page.locator('[data-voice-clock]')).last
                    expect(balloon.get_by_text('已送达', exact=True)).to_be_visible()
                    expect(page.locator('[data-mode=stop]')).to_be_visible()
                    release.set()
                    expect(balloon.get_by_text('已读', exact=True)).to_be_visible()
                    expect(page.locator('.typing-indicator')).to_have_count(0)
                    balloon.locator('[data-message-bubble]').click(button='right')
                    page.get_by_text('转文字', exact=True).click()
                    transcript = balloon.locator('[data-voice-transcript].veil-bubble-user')
                    expect(transcript).to_be_visible()
                    self.assertTrue(transcript.evaluate('(el) => Math.abs(el.getBoundingClientRect().right - el.previousElementSibling.getBoundingClientRect().right) < 2'))
            finally:
                release.set()

        with web._mock_transcription(return_value=BytesIO(b'{"text":"fixture transcript"}')):
            fixture.run_loop(scenario)

    def test_long_recording_stops_with_a_local_send_or_save_choice(self):
        fixture, token, _ = self.paired_chat()
        with chat_browser(fixture, token) as (browser, port, expect):
            page = browser.new_page(viewport={'width': 390, 'height': 844}, has_touch=True, is_mobile=True)
            page.add_init_script(SILENT_MIC)
            page.add_init_script("""const now = performance.now.bind(performance);
                window.elapsed = 0; performance.now = () => now() + window.elapsed;""")
            uploads = []
            page.on('request', lambda r: uploads.append(r) if r.url.endswith('/api/voice') else None)
            open_phone_chat(page, port, token)
            page.get_by_test_id('ar_mic').click()
            expect(page.locator('.audio-recorder.recording')).to_be_visible()
            page.evaluate('window.elapsed = 300000')
            expect(page.get_by_text('录到 5:25', exact=False)).to_be_visible()
            page.evaluate('window.elapsed = 328000')
            expect(page.get_by_text('已停录', exact=True)).to_be_visible()
            self.assertEqual(uploads, [])
            with page.expect_download() as saved:
                page.get_by_text('保存录音', exact=True).click()
            self.assertGreater(saved.value.path().stat().st_size, 0)
            page.route('**/api/voice', lambda route: route.fulfill(status=503, json={'error': 'offline'}))
            page.get_by_text('发送语音', exact=True).click()
            expect(page.get_by_text('语音上传失败，录音已保留。', exact=False)).to_be_visible()
            self.assertEqual(len(uploads), 1)
            page.get_by_text('取消', exact=True).click()
            expect(page.get_by_test_id('ar_mic')).to_be_visible()

    def test_delete_while_encoding_voice_never_uploads(self):
        fixture, token, _ = self.paired_chat()
        with chat_browser(fixture, token) as (browser, port, expect):
            page = browser.new_page(viewport={'width': 430, 'height': 932}, has_touch=True, is_mobile=True)
            page.add_init_script(SILENT_MIC)
            page.add_init_script("""const read = FileReader.prototype.readAsDataURL;
                FileReader.prototype.readAsDataURL = function(file) {
                    if (!file.type.startsWith('audio/')) return read.call(this, file);
                    window.finishAudio = () => new Promise(resolve => {
                        this.addEventListener('loadend', () => resolve());
                        read.call(this, file);
                    });
                }""")
            uploads = []
            page.on('request', lambda r: uploads.append(r) if r.url.endswith('/api/voice') else None)
            open_phone_chat(page, port, token)
            mic = page.get_by_test_id('ar_mic')
            mic.click()
            expect(page.locator('.audio-recorder.recording')).to_be_visible()
            page.wait_for_timeout(500)
            mic.click()
            page.wait_for_function('() => !!window.finishAudio')
            bubble = page.locator('[data-message-bubble]').last
            bubble.click(button='right')
            page.get_by_text('删除', exact=True).click()
            page.get_by_role('alertdialog', name='删除消息').get_by_text('删除', exact=True).click()
            expect(bubble).to_have_count(0)
            page.evaluate('window.finishAudio()')
            expect(mic).to_be_enabled()
            self.assertEqual(uploads, [])
            self.assertEqual(fixture.hub.media.index, {})

    def test_voice_upload_success_send_failure_discards_draft(self):
        fixture, token, _ = self.paired_chat()
        with chat_browser(fixture, token) as (browser, port, expect):
            page = browser.new_page(viewport={'width':430,'height':932}, has_touch=True, is_mobile=True)
            page.add_init_script(SILENT_MIC)
            fixture.hub.media.start_voice_transcription = lambda *_: None  # No external STT request.

            def fail_index_write(route):
                with patch.object(fixture.hub.media, 'rewrite_index', side_effect=OSError('index unavailable')):
                    route.fulfill(response=route.fetch())

            page.route('**/api/send', fail_index_write)
            page.goto(f'http://127.0.0.1:{port}/mobile/?t={token}&view=chat')
            mic = page.get_by_test_id('ar_mic')
            mic.click()
            expect(page.locator('.audio-recorder.recording')).to_be_visible()
            page.wait_for_timeout(1200)
            with page.expect_response(lambda r: r.url.endswith('/api/voice') and r.status == 202) as upload:
                mic.click()
            media = upload.value.json()['media']
            draft = page.locator(f'[data-message-id="voice-send-{media["id"]}"]')
            expect(page.get_by_role('button', name=re.compile('语音未发送，请重新录制。'))).to_be_visible()
            self.assertTrue(fixture.wait(lambda: not (fixture.hub.media.root / media['filename']).exists()))
            expect(draft).to_have_count(0)
            self.assertIsNone(fixture.hub.media.info(media['id']))
            self.assertEqual(fixture.store.read('test/chat.jsonl'), [])

    def test_phone_notification_icon_crop_cancel_and_save(self):
        from PIL import Image

        fixture, token, _ = self.paired_chat()
        image = Image.new('RGB', (400, 200), 'red')
        image.paste((0, 0, 255), (200, 0, 400, 200))
        buffer = BytesIO()
        image.save(buffer, 'PNG')
        file = {'name': 'fictional.png', 'mimeType': 'image/png', 'buffer': buffer.getvalue()}
        with chat_browser(fixture, token) as (browser, port, expect):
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

    def test_phone_bilingual_messages_fit_between_header_and_composer(self):
        fixture, token, _ = self.paired_chat()
        for i in range(8):
            fixture.hub.push("assistant", f"Did you save me a seat? {i}", message_id=f"seat-{i}", history=True)
        with chat_browser(fixture, token) as (browser, port, expect):
            page = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            page.route("**/api/chat/translate*", lambda route: route.fulfill(json={"translation": "给我留座了吗？"}))
            page.add_init_script("localStorage.setItem('veil.chat.translation', '1')")
            page.goto(f"http://127.0.0.1:{port}/mobile/?t={token}&view=chat")
            translations = page.get_by_text("给我留座了吗？", exact=True)
            expect(translations).to_have_count(8)
            first = page.get_by_text("Did you save me a seat? 0", exact=True)
            expect(first).to_be_in_viewport(ratio=1)
            self.assertGreaterEqual(first.bounding_box()["y"], page.locator(".veil-chat-header-name").bounding_box()["y"] +
                                    page.locator(".veil-chat-header-name").bounding_box()["height"])
            self.assertLess(translations.last.bounding_box()["y"] + translations.last.bounding_box()["height"],
                            page.locator("[data-chat-draft]").bounding_box()["y"])

    def test_phone_chat_appearance_restored_and_applied(self):
        from PIL import Image

        fixture, token, _ = self.paired_chat()
        buffer = BytesIO()
        Image.new('RGB', (80, 60), '#aa9955').save(buffer, 'PNG')
        with chat_browser(fixture, token) as (browser, port, expect):
            page = browser.new_page(viewport={'width':430, 'height':932}, has_touch=True, is_mobile=True)
            url = f'http://127.0.0.1:{port}/mobile/?t={token}&view=chat'
            page.add_init_script('''if (!localStorage.getItem("veil.desktop.appearance"))
                localStorage.setItem("veil.desktop.appearance", JSON.stringify({wallpaperOpacity: 1, bubbleOpacity: 0.55}))''')
            page.goto(url)
            page.get_by_role('button', name='聊天设置').click()
            expect(page.get_by_role('slider', name='背景显示浓度')).to_have_value('100')
            expect(page.get_by_role('slider', name='消息气泡不透明度')).to_have_value('55')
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
            page.wait_for_function('() => typeof window.releaseFirstEncode === "function"')
            picker.set_input_files({'name':'fixture.png','mimeType':'image/png','buffer':buffer.getvalue()})
            dialog = page.get_by_role('dialog',name='调整背景图片')
            expect(dialog).to_be_visible()
            preview = dialog.locator('img')
            page.wait_for_function('() => document.querySelector("dialog img")?.naturalWidth === 80')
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
            page.wait_for_function("() => getComputedStyle(document.documentElement).getPropertyValue('--fixture-chat-marker').trim() === 'passed'")
            self.assertEqual(page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--fixture-chat-marker').trim()"), 'passed')
            page.reload()
            expect(page.locator('main[data-phone-app="chat"]')).to_have_attribute('data-has-wallpaper','true')
            page.wait_for_function("() => getComputedStyle(document.documentElement).getPropertyValue('--fixture-chat-marker').trim() === 'passed'")
            page.goto(url.replace('view=chat','view=me'))
            expect(page.locator('style#veil-chat-custom-css')).to_have_count(0)
            self.assertEqual(page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--fixture-chat-marker').trim()"), '')
        fixture.model.assert_not_called()

    def check_delivery(self, *, mobile):
        fixture, token = self.chat_fixture()

        def scenario(_):
            self.assertTrue(fixture.wait(lambda: fixture.call('/api/events')[1].get('ready')))
            sent, errors = [], []

            def request(route, body=None):
                if route == '/api/send':
                    sent.append(body['request_id'])
                status, data = fixture.call(route, body)
                return {'ok': status == 200, 'status': status, 'data': data}

            with chat_browser(fixture, token, mobile=mobile) as (browser, port, expect):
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
                            () => ({ok:false,status:500,data:{error:'storage'}})),
                        detachedViews: async () => [], getVisualTheme: async () => 'rose',
                        getAvatar: async () => '',
                        getPinned: async () => false,
                    }, {get: (target,key) => target[key] || (async () => null)});
                    """
                if mobile:
                    simulate_keyboard(page)
                page.add_init_script(f"(() => {{const inject={LATE_RESULT}; window.testSendMode='late'; {transport}}})()")
                page.set_default_timeout(8000)
                if mobile:
                    open_phone_chat(page, port, token)
                    draft = page.get_by_placeholder('和 ', exact=False)
                    draft.focus()
                    page.evaluate('testKeyboardHeight(534)')
                    page.wait_for_function("() => document.documentElement.style.getPropertyValue('--phone-keyboard-height') === '310px'")
                    draft.blur()
                    page.evaluate('testKeyboardHeight(844)')
                else:
                    open_renderer(page)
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
                if mobile:
                    composer.blur()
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
                page.evaluate("""() => {
                    window.testSendMode = 'late';
                    window.releaseSend = null;
                    window.holdReceipts = new Promise(resolve => window.releaseReceipts = resolve);
                }""")
                send.click()
                page.wait_for_function('() => !!window.releaseSend')
                composer.fill('  next draft')
                page.evaluate('() => window.releaseSend()')
                expect(composer).to_have_value(sentence + '\n  next draft')
                composer.fill('  ' + sentence + '  \n  next draft edited  ')
                page.evaluate("() => {window.testSendMode='ok'; window.releaseReceipts()}")
                # Let the chat loop commit the second message even if it saw the next draft first.
                composer.blur()
                expect(composer).to_have_value('  next draft edited  ')
                expect(page.get_by_role('button', name=re.compile('storage'))).to_have_count(0)
                _, second = sent
                self.assertNotEqual(first,second)
                page.wait_for_function('id => window.arrivals.includes(id)', arg=second)
                self.assertEqual(page.evaluate('window.arrivals'), [first, second])
                expect(page.locator(f'[data-message-id="{second}"]')).to_have_count(1)
                self.assertTrue(fixture.wait(lambda: [row.get('message_id') for row in
                    fixture.store.read('test/chat.jsonl') if row.get('role')=='user'] == [first,second]))
                send.click()
                composer.blur()
                expect(composer).to_have_value('')
                expect(send).to_be_disabled()
                self.assertEqual(len(set(sent)), 3)
                self.assertTrue(fixture.wait(lambda: any(row.get('content') == 'next draft edited'
                    for row in fixture.store.read('test/chat.jsonl'))))
                if mobile:
                    from veil.interaction import execute_message_interact
                    execute_message_interact(fixture.hub.chat, json.dumps({
                        'action': 'favorite', 'message_id': first, 'favorite': True,
                        'note': 'A fictional favorite reason.',
                    }))
                    first_bubble = page.locator(f'[data-message-id="{first}"]')
                    second_bubble = page.locator(f'[data-message-id="{second}"]')
                    expect(first_bubble).to_be_visible()
                    self.assertEqual([row['id'] for row in fixture.call('/api/chat/search?favorites=1')[1]['items']], [first])
                    second_bubble.click(button='right')
                    with page.expect_response(lambda res: res.url.endswith('/api/message/action') and res.request.method == 'POST'
                                              and res.request.post_data_json == {'action': 'favorite', 'message_id': second, 'favorite': True}) as favorite:
                        page.get_by_text('收藏',exact=True).click()
                    self.assertEqual(favorite.value.status, 200)
                    self.assertEqual(favorite.value.request.post_data_json,
                                     {'action': 'favorite', 'message_id': second, 'favorite': True})
                    self.assertCountEqual([row['id'] for row in fixture.call('/api/chat/search?favorites=1')[1]['items']], [first, second])
                    page.get_by_role('button',name='打开收藏页面').click()
                    tabs = page.get_by_role('tab',name=re.compile('的收藏 · 1'))
                    expect(tabs).to_have_count(2)
                    tabs.last.click()
                    expect(page.get_by_text('A fictional favorite reason.',exact=True)).to_be_visible()
                    tabs.first.click()
                    page.get_by_role('button',name='定位原消息').click()
                    second_bubble.click(button='right')
                    with page.expect_response(lambda res: res.url.endswith('/api/message/action') and res.request.method == 'POST'
                                              and res.request.post_data_json == {'action': 'favorite', 'message_id': second, 'favorite': False}) as favorite:
                        page.get_by_text('取消收藏',exact=True).click()
                    self.assertEqual(favorite.value.status, 200)
                    self.assertEqual(favorite.value.request.post_data_json,
                                     {'action': 'favorite', 'message_id': second, 'favorite': False})
                    self.assertEqual([row['id'] for row in fixture.call('/api/chat/search?favorites=1')[1]['items']], [first])

                answers = []
                worker = Thread(target=lambda: answers.append(fixture.hub.approval('Fictional approval')), daemon=True)
                worker.start()
                self.assertTrue(fixture.wait(lambda: fixture.hub.pending is not None))
                approval_id = fixture.hub.pending
                card = page.locator('button.veil-transaction-card').filter(has_text='Fictional approval')
                try:
                    expect(card).to_be_visible()
                    card_id = card.locator('..').get_attribute('data-message-id')
                    card = page.locator(f'[data-message-id="{card_id}"] button.veil-transaction-card')
                    card.click()
                    dialog = page.get_by_role('dialog', name='授权申请')
                    expect(dialog.get_by_role('button', name='拒绝')).to_be_visible()
                    page.evaluate('window.testApprovalFail = true')
                    dialog.get_by_role('button', name='同意', exact=True).click()
                    expect(dialog.get_by_role('alert')).to_contain_text('storage')
                    self.assertEqual(fixture.hub.pending, approval_id)
                    page.evaluate('window.testApprovalFail = false')
                    # A decision arriving from the other device settles this request too.
                    self.assertEqual(fixture.call('/api/approve', {'id': approval_id, 'answer': 'n'})[0], 200)
                    expect(card).to_have_attribute('data-settled', 'true')
                    expect(dialog.get_by_text('审批已结束')).to_be_visible()
                    dialog.get_by_role('button', name='知道了').click()
                finally:
                    if fixture.hub.pending == approval_id:
                        fixture.hub.answer(approval_id, 'n')
                    worker.join(3)
                self.assertEqual(answers, ['n'])
                self.assertFalse(errors,errors)

        fixture.run_loop(scenario)
