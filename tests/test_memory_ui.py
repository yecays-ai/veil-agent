"""Fictional memories through the shipped pages, HTTP handlers and temporary Brain DB."""
import json
import os
import sqlite3
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
import unittest

import test_event_memory as fixtures
from veil.core.veil_agent import ActivityState
from veil.brain.brain_p4_api import memory_sha256
from veil.server.web_agent import Hub, create_local_server


class MemoryUIFlowTests(unittest.TestCase):
    def start_browser(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            if os.environ.get('VEIL_REQUIRE_MEMORY_UI') == '1':
                raise
            self.skipTest('Playwright is not installed')
        pw = self.enterContext(sync_playwright())
        try:
            browser = pw.chromium.launch()
        except Exception as exc:
            if "Executable doesn't exist" in str(exc) and os.environ.get('VEIL_REQUIRE_MEMORY_UI') != '1':
                self.skipTest('Playwright Chromium is not installed')
            raise
        self.addCleanup(browser.close)
        return browser

    def open_page(self, browser, transport, *, detached=False, request=None):
        page = browser.new_page(viewport={'width': 600 if detached else 1100, 'height': 850})
        page.set_default_timeout(8000)
        errors = []
        page.on('pageerror', lambda exc: errors.append(str(exc)))
        if request:
            page.expose_function('fixtureRequest', request)
        page.add_init_script(transport + """
window.veilDesktop = new Proxy({
            request: (path, body) => window.fixtureRequest(path, body),
            detachedViews: async () => [], getVisualTheme: async () => 'rose',
            getCustomCss: async () => ({}), getAvatar: async () => '',
            getBackground: async () => '', getPinned: async () => false,
        }, {get: (target, key) => target[key] || (async () => null)});""")
        url = (Path(__file__).resolve().parents[1] / 'desktop' / 'chat.html').as_uri()
        page.goto(url + ('?view=memory&detached=1' if detached else ''))
        page.wait_for_function('() => !!window.veilWorkspace && !!window.veilBrain')
        return page, url, errors

    def serve_brain(self, fixture, memory_id):
        hub = Hub('Example', ActivityState(fixture.store.root / 'fake' / 'resident-state.json'))
        hub.memory_tools = fixture.native
        path = f'{fixture.cfg.id}/chat.jsonl'
        message = {'message_id': 'fixture-message', 'role': 'assistant',
                   'content': 'I remember the charcoal note.', 'memory_refs': [memory_id]}
        fixture.store.append(path, message)
        hub.chat = SimpleNamespace(cfg=fixture.cfg, store=fixture.store, memory=fixture.memory,
                                   path=path, history_events=[message])
        server = create_local_server(hub, 'fixture-token', 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        requests = []
        edit_statuses = []

        def request(route, body=None):
            requests.append(route)
            if not route.startswith('/api/memory/') and route != '/api/message/action':
                data = {'events': [], 'ready': False, 'items': [], 'records': [], 'packs': []}
                return {'ok': True, 'status': 200, 'data': data}
            req = urllib.request.Request(f'http://127.0.0.1:{server.server_address[1]}{route}',
                                         data=json.dumps(body).encode() if body is not None else None,
                                         headers={'X-Token': 'fixture-token', 'Content-Type': 'application/json'})
            try:
                response = urllib.request.urlopen(req, timeout=5)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                if route == '/api/memory/edit':
                    edit_statuses.append(response.status)
                return {'ok': response.status < 400, 'status': response.status,
                        'data': json.loads(response.read())}

        return hub, request, requests, edit_statuses

    def test_library_events_and_chat_use_one_memory_surface(self):
        browser = self.start_browser()
        from playwright.sync_api import expect

        fixture = fixtures.EventMemoryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        events = fixture.native.events
        events.model = fixtures.StoryModel()
        for day, text in enumerate(['We argued about the charcoal note.',
                                    'Later the charcoal note said meh.',
                                    'The charcoal note stayed on the desk.'], 20):
            result = events.record(text, 'The charcoal note', at=f'2026-11-{day}T12:00:00+08:00')
            self.assertTrue(result)
        event_id = next(iter(events.events()))
        memory_id = events.events()[event_id]['memory_id']
        self.assertEqual(len(events.stages(event_id)), 3)
        hub, request, requests, edit_statuses = self.serve_brain(fixture, memory_id)

        for detached in [False, True]:
            page, url, errors = self.open_page(browser, '', detached=detached, request=request)
            page.evaluate('(id) => window.veilWorkspace.openMemory(id)', memory_id)
            page.wait_for_timeout(300)
            self.assertFalse(errors, errors)
            page.get_by_role('textbox', name='记忆正文', exact=True).wait_for()
            self.assertEqual(page.locator('#memory-list, #memory-detail, [data-memory-group]').count(), 0)
            page.get_by_role('button', name='查看历史版本', exact=True).click()
            page.get_by_role('button', name='恢复成这个版本', exact=True).first.wait_for()
            self.assertTrue(page.locator('#brain-library-addon').inner_text())
            if not detached:
                page.evaluate('(id) => window.veilWorkspace.openEvent(id)', event_id)
                page.get_by_role('checkbox').first.check()
                page.get_by_role('button', name='拆出所选阶段', exact=True).click()
                page.wait_for_function("() => document.querySelectorAll('#workspace-events-view input[type=checkbox]').length === 1")
                self.assertEqual(len(events.visible_events()), 2)
                page.get_by_role('checkbox').check()
                page.get_by_role('button', name='目标经历', exact=True).click()
                page.locator('.veil-select-menu.open .veil-select-option').nth(1).click()
                page.get_by_role('button', name='移到所选经历', exact=True).click()
                page.wait_for_function("() => document.querySelectorAll('#workspace-events-view input[type=checkbox]').length === 3")
                page.get_by_text('历史版本（', exact=False).wait_for()
                self.assertEqual(len(events.stages(event_id)), 3)
                page.evaluate("""() => { const n=document.createElement('button'); n.dataset.messageId='fixture-message'; document.body.append(n); inspection.showMessageMemory(n); }""")
                page.wait_for_function("() => document.querySelector('.message-memory-entry pre')?.textContent !== '正在读取…'")
                self.assertIn('charcoal', page.locator('.message-memory-entry pre').inner_text().lower())
                page.get_by_role('button', name='Close', exact=True).click()
            page.evaluate('(id) => window.veilWorkspace.openMemory(id)', memory_id)
            if detached:
                page.evaluate('(id) => window.veilWorkspace.openEvent(id)', event_id)
                page.locator('#workspace-events-view .reader-prose').first.wait_for()
                self.assertTrue(page.locator('#memory-view').is_hidden())
                page.evaluate('(id) => window.veilWorkspace.openMemory(id)', memory_id)
            editor = page.get_by_role('textbox', name='记忆正文', exact=True)
            editor.wait_for()
            if not detached:
                editor.fill('My unsaved draft')
                ok, message = fixture.native.panel_edit(
                    memory_id,
                    {'content': 'Background correction', 'title': 'Updated title',
                     'why_remembered': 'Updated reason'},
                    expected_sha256=memory_sha256(hub, memory_id, full=True))
                self.assertTrue(ok, message)
                page.get_by_role('button', name='保存修改', exact=True).click()
                page.get_by_text('版本冲突 (409)', exact=False).wait_for()
                self.assertEqual(edit_statuses[-1], 409)
                self.assertEqual(editor.input_value(), 'My unsaved draft')
                page.get_by_role('button', name='刷新全库', exact=True).click()
                title = page.get_by_role('textbox', name='记忆标题', exact=True)
                reason = page.get_by_role('textbox', name='为什么记住', exact=True)
                expect(title).to_have_value('Updated title')
                expect(reason).to_have_value('Updated reason')
                expect(editor).to_have_value('My unsaved draft')
                save = page.get_by_role('button', name='保存修改', exact=True)
                expect(save).to_be_disabled()
                self.assertEqual(edit_statuses, [409], 'refresh cannot resubmit or accept a new revision')
                self.assertEqual(request('/api/memory/library?q=' + memory_id)['data']['items'][0]['body_exact'],
                                 'Background correction')
                page.get_by_role('button', name='已核对新版，继续编辑草稿', exact=True).click()
                expect(save).to_be_enabled()
                save.click()
                page.get_by_text('你有未保存的草稿', exact=False).wait_for(state='hidden')
                self.assertEqual(edit_statuses, [409, 200])
                saved = request('/api/memory/library?q=' + memory_id)['data']['items'][0]
                self.assertEqual((saved['title'], saved['why'], saved['body_exact']),
                                 ('Updated title', 'Updated reason', 'My unsaved draft'))
                title.fill('My stale title')
                ok, message = fixture.native.panel_edit(memory_id, {'title': 'Newer title'},
                                                        expected_sha256=memory_sha256(hub, memory_id, full=True))
                self.assertTrue(ok, message)
                page.get_by_role('button', name='保存修改', exact=True).click()
                page.get_by_text('版本冲突 (409)', exact=False).wait_for()
                self.assertEqual(edit_statuses[-1], 409)
                self.assertEqual(request('/api/memory/library?q=' + memory_id)['data']['items'][0]['title'],
                                 'Newer title')
                page.get_by_role('button', name='刷新全库', exact=True).click()
                page.get_by_role('button', name='丢弃我的草稿，改用服务器版本', exact=True).click()
                expect(title).to_have_value('Newer title')
                self.assertEqual(edit_statuses, [409, 200, 409], 'discard does not write over the server')
            editor.fill('Fictional user correction to the charcoal story.')
            page.get_by_role('button', name='保存修改', exact=True).click()
            page.wait_for_function("""async (id) => {
                const {data} = await window.fixtureRequest('/api/memory/library?q=' + encodeURIComponent(id));
                return data.items?.some(item => item.body_exact === 'Fictional user correction to the charcoal story.');
            }""", arg=memory_id)
            page.reload()
            page.wait_for_function('() => !!window.veilWorkspace && !!window.veilBrain')
            page.evaluate('(id) => window.veilWorkspace.openMemory(id)', memory_id)
            expect(page.get_by_role('textbox', name='记忆正文', exact=True)).to_have_value(
                'Fictional user correction to the charcoal story.')
            page.get_by_role('button', name='查看历史版本', exact=True).click()
            restore = page.get_by_role('button', name='恢复成这个版本', exact=True).last
            restore.wait_for()
            if not detached:
                ok, message = fixture.native.panel_edit(memory_id, {'why_remembered': 'Newer reason'},
                                                        expected_sha256=memory_sha256(hub, memory_id, full=True))
                self.assertTrue(ok, message)
                restore.click()
                page.get_by_text('这段记忆在你编辑期间已被更新', exact=False).wait_for()
                current = request('/api/memory/library?q=' + memory_id)['data']['items'][0]
                self.assertEqual((current['why'], current['body_exact']),
                                 ('Newer reason', 'Fictional user correction to the charcoal story.'))
                page.get_by_role('button', name='刷新全库', exact=True).click()
                restore.wait_for(state='hidden')
                page.get_by_role('button', name='查看历史版本', exact=True).click()
            restore.click()
            page.wait_for_function("() => document.querySelector('[aria-label=记忆正文]')?.value !== 'Fictional user correction to the charcoal story.'")
            page.get_by_role('button', name='锁定（他不能改）', exact=True).click()
            page.get_by_role('button', name='解锁', exact=True).wait_for()
            self.assertTrue(fixture.native.sidecar.get(memory_id)['locked'])
            page.get_by_role('button', name='解锁', exact=True).click()
            page.get_by_role('button', name='锁定（他不能改）', exact=True).wait_for()
            page.get_by_text('原始文件', exact=True).click()
            page.wait_for_function("() => document.querySelector('#brain-library-addon details pre')?.dataset.loaded === 'true'")
            if detached:
                page.goto(url + '?view=workspace-events&detached=1')
                page.locator('#workspace-events-view .reader-prose').first.wait_for()
                self.assertEqual(page.locator('body').get_attribute('data-current-page'), 'workspace-events')
                connection = sqlite3.connect(fixture.memory.brain_authority.db_path)
                try:
                    connection.execute(
                        "INSERT INTO delete_requests(request_id,memory_id,reason,status) "
                        "VALUES('test-pending',?,'fictional','pending')", (memory_id,))
                    connection.commit()
                finally:
                    connection.close()
                page.evaluate('(id) => window.veilWorkspace.openMemory(id)', memory_id)
                page.get_by_text('等待删除审批，暂不可编辑。', exact=True).wait_for()
                self.assertEqual(page.get_by_role('button', name='保存修改', exact=True).count(), 0)
            self.assertFalse(errors, errors)
            page.close()
        for route, body in [('/api/memory/panel', None), ('/api/memory/catalog', None),
                            ('/api/memory/archived', {'id': ''})]:
            self.assertEqual(request(route, body)['status'], 404)
        self.assertFalse(any('/api/memory/panel' in path for path in requests[:-3]))

    def test_undo_does_not_save_a_different_line_ending(self):
        from test_memory import seed_brain_memory

        fixture = fixtures.EventMemoryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        original = 'historical first line\r\nhistorical second line'
        seed_brain_memory(fixture.memory, 'crlf-card', original, title='Historical card')
        _, request, _, edit_statuses = self.serve_brain(fixture, 'crlf-card')
        page, _, _ = self.open_page(self.start_browser(), '', request=request)
        page.evaluate("() => window.veilWorkspace.openMemory('crlf-card')")
        editor = page.get_by_role('textbox', name='记忆正文', exact=True)
        shown = editor.input_value()
        self.assertEqual(shown, original.replace('\r\n', '\n'))
        editor.fill('temporary edit')
        editor.fill(shown)
        page.get_by_role('button', name='保存修改', exact=True).click()
        page.get_by_text('没有需要保存的修改。', exact=True).wait_for(timeout=3000)
        self.assertEqual(edit_statuses, [])
        item, = request('/api/memory/library?id=crlf-card')['data']['items']
        self.assertEqual((item['body_exact'],item['version_count']), (original,0))

    def test_full_event_story_edit_and_restore_do_not_use_the_short_search_projection(self):
        browser = self.start_browser()
        from playwright.sync_api import expect

        fixture = fixtures.EventMemoryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        events = fixture.native.events
        events.settings['summary_chars'] = 120
        tale = 'The familiar observatory open at night. ' + 'x' * 170 + (
            '\n\nThe middle says indigo, not red.\n\n') + 'z' * 215 + ' The anniversary ended calmly.'
        result = events.record(tale, '[one,two]')
        memory_id, event_id = result['memory_id'], result['event_id']
        full = events.events()[event_id]['story']
        index = fixture.memory.content_for(memory_id)
        self.assertNotIn('indigo', index)
        self.assertIn('indigo', full)
        _, request, _, _ = self.serve_brain(fixture, memory_id)

        page, _, errors = self.open_page(browser, '', detached=True, request=request)
        page.evaluate('(id) => window.veilWorkspace.openMemory(id)', memory_id)
        editor = page.get_by_role('textbox', name='记忆正文', exact=True)
        expect(editor).to_have_value(full)
        from veil.brain.storage.brain_writer import memory_edit_revision
        old = request('/api/memory/edit', {'id': memory_id, 'changes': {'content': index.replace('calmly', 'early')},
                      'expected_sha256': memory_edit_revision(index, '[one,two]', '')})
        self.assertEqual((409, True), (old['status'], old['data']['conflict']))
        expect(editor).to_have_value(full)
        title = page.get_by_role('textbox', name='记忆标题', exact=True)
        title.fill('Observatory instance')
        page.get_by_role('button', name='保存修改', exact=True).click()
        page.wait_for_function("async id => (await window.fixtureRequest('/api/memory/library?id=' + id)).data.items[0].title === 'Observatory instance'", arg=memory_id)
        expect(editor).to_have_value(full)
        self.assertEqual(index, fixture.memory.content_for(memory_id))
        self.assertEqual(full, events.events()[event_id]['story'])

        # A second owner session edits the omitted middle without changing the search card.
        newer = full.replace('indigo', 'purple')
        current = request('/api/memory/library?id=' + memory_id)['data']['items'][0]
        update = {'id': memory_id, 'changes': {'content': newer}, 'expected_sha256': current['edit_revision']}
        self.assertEqual(200, request('/api/memory/edit', update)['status'])
        self.assertEqual(index, fixture.memory.content_for(memory_id))
        editor.fill(full.replace('indigo', 'silver'))
        page.get_by_role('button', name='保存修改', exact=True).click()
        page.get_by_text('版本冲突 (409)', exact=False).wait_for()
        self.assertEqual(newer, events.events()[event_id]['story'])
        page.get_by_role('button', name='刷新全库', exact=True).click()
        page.get_by_role('button', name='丢弃我的草稿，改用服务器版本', exact=True).click()
        expect(editor).to_have_value(newer)
        edited = newer.replace('purple', 'teal')
        editor.fill(edited)
        page.get_by_role('button', name='保存修改', exact=True).click()
        page.wait_for_function("async ([id, text]) => (await window.fixtureRequest('/api/memory/library?id=' + id)).data.items[0].body_exact === text", arg=[memory_id, edited])
        expect(editor).to_have_value(edited)
        versions = request('/api/memory/versions', {'id': memory_id})['data']['versions']
        self.assertEqual(versions[0]['body'], newer)
        page.get_by_role('button', name='查看历史版本', exact=True).click()
        page.get_by_role('button', name='恢复成这个版本', exact=True).last.click()
        expect(editor).to_have_value(full)
        self.assertEqual(events.events()[event_id]['story'], full)
        self.assertEqual(400, request('/api/memory/edit', {'id': memory_id, 'changes': {'content': 'not saved'}})['status'])
        self.assertEqual(events.events()[event_id]['story'], full)
        self.assertEqual(200, request('/api/memory/archive', {'id': memory_id})['status'])
        self.assertTrue(fixture.memory.is_archived(memory_id))
        self.assertFalse(errors, errors)

    def test_phone_and_desktop_show_actual_failures_and_keep_trace_and_health(self):
        from veil.core.agent_types import now
        from veil.brain.brain_health import load_health_settings, load_latest_report
        from veil.brain.experience_memory import ExperienceMemory, load_settings
        from veil.brain.storage.brain_migrate import migrate_role
        from veil.server.mobile_gateway import create_server
        from veil.server.web_agent import start_server
        from veil.tools.user_notices import UserNotices
        from playwright.sync_api import expect

        browser = self.start_browser()
        fixture = fixtures.EventMemoryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        root, role = fixture.store.root, fixture.cfg.id
        notices = UserNotices(root, role)
        notices.maintenance_transition('fixture', 'warning', 'Fictional receipt needs review.')
        worker = ExperienceMemory(SimpleNamespace(id=role, memory={}), fixture.store, SimpleNamespace(clock=now), None, '', None, load_settings({}))
        fixture.store.append(worker.path, {'kind': 'manual-review', 'source_key': 'fixture-draft',
            'time': now(), 'items': [{'ref': 'fixture-ref', 'kind': 'entry', 'title': 'Fictional draft',
                                      'draft': 'Fictional review content'}]})
        migrate_role(fixture.store, role)
        worker = ExperienceMemory(SimpleNamespace(id=role, memory={}), fixture.store, SimpleNamespace(clock=now), None, '', None, load_settings({}))
        notices.maintenance_transition('experience_review', 'review', 'One fictional draft needs review.')
        target = 'Lab/' + 'a' * 150 + '.txt'
        fixture.store.append(f'{role}/tools.jsonl', {
            'tool': 'append_file', 'path': target, 'state': '结果未确认', 'side_effect': True,
            'request_id': 'fixture-request', 'call_id': 'fixture-call', 'autonomy_run_id': 'finished-wake',
            'time': now(),
        })
        fixture.store.append(f'{role}/tools.jsonl', {
            'tool': 'read_text_file', 'path': 'Lab/read.txt', 'state': '出错',
            'request_id': 'log-request', 'call_id': 'log-call', 'time': now(),
            'detail': 'Fictional read failure',
        })
        # Include a checkpoint entry too: old clients can receive the same unknown as a recent issue.
        (root / role / 'investigation-checkpoint.json').write_text(json.dumps({'evidence': [{
            'request_id': 'fixture-request', 'call_id': 'fixture-call',
            'tool': 'append_file', 'state': '结果未确认', 'read_only': False, 'time': now(),
        }]}), encoding='utf-8')
        fixture.store.append(f'{role}/context-log.jsonl', {
            'kind': 'tool_step_context', 'request_id': 'log-request', 'sent': True, 'step': 1,
            'usage_status': 'reported', 'latency_seconds': 3.25, 'finish_reason': 'tool_calls', 'time': now(),
        })
        fixture.store.append(f'{role}/recall-diagnostics.jsonl', {
            'request_id': 'log-request', 'injected': ['fake-a'], 'budget_dropped': ['fake-b'], 'time': now(),
        })
        hub = Hub('Fixture', ActivityState(root / role / 'resident-state.json'), data_root=root)
        hub.chat = SimpleNamespace(cfg=fixture.cfg, store=fixture.store, memory=fixture.memory, user_notices=notices,
                                   experience=worker,
                                   pending_approvals=SimpleNamespace(list=lambda: []),
                                   path=f'{role}/chat.jsonl', history_events=[])
        desk = start_server(hub, 'fixture-token', 0)
        self.addCleanup(desk.server_close)
        self.addCleanup(desk.shutdown)
        (root / 'web_service.json').write_text(json.dumps({
            'port': desk.server_address[1], 'token': 'fixture-token',
            'gateway_token': desk.gateway_token,
        }), encoding='utf-8')
        phone_token = 'phone-fixture-key-' * 2
        gateway = create_server('127.0.0.1', 0, '127.0.0.0/24', root, phone_token, role)
        threading.Thread(target=gateway.serve_forever, daemon=True).start()
        self.addCleanup(gateway.server_close)
        self.addCleanup(gateway.shutdown)
        phone = browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
        self.addCleanup(phone.close)
        requests = []
        phone.on('request', lambda req: requests.append((req.method, req.url)))
        phone.goto(f'http://127.0.0.1:{gateway.server_address[1]}/mobile/?t={phone_token}')
        phone.wait_for_function('!!window.veilWorkspace && !!window.veilMobile')
        phone.evaluate('window.veilWorkspace.go("diagnostics")')
        expect(phone.get_by_role('heading', name='失败记录', exact=True)).to_be_visible()
        expect(phone.get_by_text('以下是历史日志，不代表目前仍有故障。', exact=True)).to_be_visible()
        issues = phone.locator('#diag-issues')
        phone_system = phone.locator('#diag-system')
        expect(phone_system.get_by_text('运行环境', exact=True)).to_be_visible()
        expect(phone_system.get_by_text('Python ', exact=False)).to_be_visible()
        expect(phone_system.get_by_text('连接状态', exact=True)).to_be_visible()
        expect(phone_system.get_by_text('MCP ', exact=False)).to_be_visible()
        expect(issues.get_by_text('Fictional read failure', exact=True)).to_be_visible()
        for label in ('结果未确认', '核实这一项', '停止这条提醒', target, 'append_file 的结果没有确认'):
            expect(phone.locator('#diagnostics-view').get_by_text(label, exact=True)).to_have_count(0)
        expect(phone.get_by_text('常用维护入口', exact=True)).to_have_count(0)
        expect(phone.get_by_text('查询日志', exact=True)).to_have_count(0)
        self.assertFalse(any('/api/diagnostics/links' in url for _, url in requests), requests)
        phone.get_by_text('筛选日志', exact=True).click()
        phone.get_by_role('button', name='模块筛选').click()
        with phone.expect_response(lambda res: '/api/diagnostics/issues?' in res.url and 'module=tools' in res.url):
            phone.get_by_role('option', name='工具执行', exact=True).click()
        expect(phone.locator('#diag-issues-summary')).not_to_have_text('查询中…')
        issue = phone.locator('#diag-issues .context-row').filter(has_text='read_text_file').first
        issue.get_by_text('详情与操作', exact=True).click()
        issue.get_by_role('button', name='查看这一轮').click()
        expect(issue.get_by_role('heading', name='这一轮发生了什么')).to_be_visible()
        expect(issue.get_by_text('3.25 秒 · tool_calls', exact=False)).to_be_visible()
        expect(issue.get_by_text('出错 · log-call', exact=False)).to_be_visible()
        expect(issue.get_by_text('预算裁掉 1 条', exact=False)).to_be_visible()
        with phone.expect_response(lambda res: '/api/diagnostics/report?scope=overview&failures=1' in res.url) as response:
            phone.get_by_role('button', name='查看报告').click()
        self.assertIn('Fictional read failure', response.value.json()['text'])
        self.assertNotIn(target, response.value.json()['text'])
        phone.keyboard.press('Escape')
        self.assertFalse(issues.evaluate('(el) => el.scrollWidth > el.clientWidth'))
        self.assertFalse(any(method == 'POST' and '/api/diagnostics/' in url for method, url in requests), requests)

        phone.evaluate('window.veilWorkspace.go("brain-health")')
        health = phone.locator('#brain-health-view')
        health.get_by_role('button', name='查看待核查草稿', exact=True).click()
        draft = phone.locator('#diag-memory-review')
        expect(draft.get_by_text('Fictional draft', exact=True)).to_be_visible()
        draft.get_by_text('查看草稿', exact=True).click()
        expect(draft.get_by_text('Fictional review content', exact=True)).to_be_visible()
        phone.once('dialog', lambda dialog: dialog.accept())
        draft.get_by_role('button', name='不采用', exact=True).click()
        expect(draft.get_by_text('没有待核查的记忆草稿。')).to_be_visible()
        draft.get_by_role('button', name='关闭', exact=True).click()

        scan = health.get_by_role('button', name='立即全面检查')
        expect(scan).to_be_visible()
        expect(health.get_by_role('button', name='保存巡检设置')).not_to_be_visible()
        expect(health.get_by_role('button', name='按日期范围巡检')).not_to_be_visible()
        health.get_by_text('按日期范围检查', exact=True).click()
        health.get_by_label('巡检开始日期').fill('2026-12-15')
        health.get_by_label('巡检结束日期').fill('2026-12-16')
        with phone.expect_response(lambda res: res.url.endswith('/api/brain/health/scan')) as period:
            health.get_by_role('button', name='按日期范围巡检').click()
        self.assertTrue(period.value.ok)
        self.assertTrue(any('期间新增记忆' in line for line in period.value.json()['period_lines']))
        expect(health.get_by_text('指定期间变化与异常（与全库当前分开）')).to_be_visible()
        self.assertEqual(load_latest_report(root, role)['from_date'], '2026-12-15')
        expect(health.get_by_text('期间新增记忆', exact=False)).to_be_visible()
        other = browser.new_page()
        self.addCleanup(other.close)
        other.goto(f'http://127.0.0.1:{gateway.server_address[1]}/mobile/?t={phone_token}')
        other.wait_for_function('!!window.veilWorkspace && !!window.veilMobile')
        other.evaluate('window.veilWorkspace.go("brain-health")')
        with other.expect_response(lambda res: res.url.endswith('/api/brain/health/scan')) as other_scan:
            other.get_by_role('button', name='立即全面检查').click()
        self.assertTrue(other_scan.value.ok)
        self.assertEqual(load_latest_report(root, role)['from_date'], '')
        health.get_by_role('button', name='查看巡检报告').click()
        expect(phone.locator('#veil-modal-body pre')).to_contain_text('2026-12-15 至 2026-12-16')
        phone.locator('#veil-modal-close').click()
        self.assertFalse(any('/api/brain/health/export' in url for _, url in requests))
        with phone.expect_response(lambda res: res.url.endswith('/api/brain/health/scan')) as full:
            scan.click()
        self.assertTrue(full.value.ok)
        self.assertEqual(full.value.request.post_data_json, {'from': '', 'to': '', 'format': 'markdown'})
        expect(health.get_by_text('指定期间变化与异常（与全库当前分开）')).to_have_count(0)
        health.get_by_role('button', name='查看巡检报告').click()
        report = phone.locator('#veil-modal-body')
        expect(report.locator('pre')).to_contain_text('健康')
        expect(report.get_by_role('button', name='下载 Markdown')).to_be_visible()
        phone.locator('#veil-modal-close').click()
        health.get_by_text('定期检查设置', exact=True).click()
        health.get_by_role('radio', name='每 6 小时检查').check()
        health.get_by_role('button', name='保存巡检设置').click()
        expect(health.get_by_text('已保存', exact=True)).to_be_visible()
        self.assertEqual(load_health_settings(root, role)['schedule'], 'every_6h')
        self.assertFalse(health.evaluate('(el) => el.scrollWidth > el.clientWidth'))

        diagnostic_unavailable = False

        def desk_rpc(path, body=None):
            if path.startswith('/api/diagnostics/overview?') and diagnostic_unavailable:
                return {'ok': False, 'status': 503, 'data': {'error': 'Fictional diagnostics outage'}}
            if not path.startswith('/api/diagnostics/'):
                return {'ok': True, 'status': 200, 'data': {}}
            request = urllib.request.Request(
                f'http://127.0.0.1:{desk.server_address[1]}{path}',
                data=None if body is None else json.dumps(body).encode(),
                headers={'X-Token': 'fixture-token', 'Content-Type': 'application/json'})
            with urllib.request.urlopen(request, timeout=5) as response:
                return {'ok': True, 'status': response.status, 'data': json.load(response)}

        desktop, _, _ = self.open_page(browser, '', request=desk_rpc)
        self.addCleanup(desktop.close)
        desktop.evaluate('window.veilWorkspace.go("diagnostics")')
        diag = desktop.locator('#diagnostics-view')
        expect(diag.get_by_role('heading', name='失败记录', exact=True)).to_be_visible()
        expect(diag.get_by_text('以下是历史日志，不代表目前仍有故障。', exact=True)).to_be_visible()
        system = desktop.locator('#diag-system')
        expect(system.get_by_text('版本与模型', exact=True)).to_be_visible()
        expect(system.get_by_text('启动于 ', exact=False)).to_be_visible()
        expect(system.get_by_text('Python ', exact=False)).to_be_visible()
        expect(system.get_by_text('连接状态', exact=True)).to_be_visible()
        expect(diag.get_by_text('Fictional read failure', exact=True)).to_be_visible()
        for label in ('结果未确认', '核实这一项', '核实依据', '确认已执行', '确认未执行', '停止这条提醒',
                      'Fictional receipt needs review.', target, 'append_file 的结果没有确认'):
            expect(diag.get_by_text(label, exact=True)).to_have_count(0)
        desktop.get_by_role('button', name='查看报告').click()
        diagnostic_report = desktop.locator('#veil-modal-body pre')
        expect(diagnostic_report).to_contain_text('Fictional read failure')
        expect(diagnostic_report).to_contain_text('模块状态')
        desktop.locator('#veil-modal-close').click()
        self.assertFalse(next(row for row in notices.maintenance_items()
                              if row['source'] == 'fixture').get('handled_at'))
        original = fixture.store.read(f'{role}/tools.jsonl')
        self.assertEqual(original[0]['state'], '结果未确认')
        expect(desktop.locator('#diag-version')).not_to_be_empty()
        diagnostic_unavailable = True
        desktop.locator('#diag-refresh').click()
        expect(desktop.locator('#diag-state')).to_have_text('读取失败')
        expect(desktop.locator('#diag-version')).to_be_empty()
        expect(system).to_be_empty()

        def legacy_scan(route):
            response = route.fetch()
            payload = response.json()
            payload.pop('markdown', None)
            payload.pop('period_lines', None)
            route.fulfill(response=response, json=payload)

        phone.route('**/api/brain/health/scan', legacy_scan)
        health.get_by_text('按日期范围检查', exact=True).click()
        health.get_by_label('巡检开始日期').fill('2026-12-11')
        health.get_by_label('巡检结束日期').fill('2026-12-12')
        health.get_by_role('button', name='按日期范围巡检').click()
        expect(health.get_by_text('2026-12-11 至 2026-12-12')).to_be_visible()
        expect(health.get_by_text('这次报告没有返回期间明细', exact=False)).to_be_visible()
        expect(health.get_by_text('无法导出', exact=False)).to_be_visible()
        expect(health.get_by_role('button', name='查看巡检报告')).to_have_count(0)
        self.assertFalse(any('/api/brain/health/export' in url for _, url in requests))

    def test_late_reads_after_navigation_cannot_replace_the_selected_memory(self):
        browser = self.start_browser()
        from playwright.sync_api import expect

        transport = r"""
            window.delayedReads = [];
            window.fixtureRequest = path => {
              const url = new URL(path, 'http://fixture');
              const route = url.pathname;
              if (route === '/api/memory/library' || ['/api/brain/overview', '/api/brain/growth'].includes(route))
                return new Promise(resolve => delayedReads.push({
                  key: route === '/api/memory/library' ? url.searchParams.get('id') || 'list' : route,
                  finish: data => resolve({ok: true, status: 200, data}),
                }));
              return Promise.resolve({ok: true, status: 200, data: {events: [], items: [], records: [], packs: []}});
            };
        """
        for detail_first in (False, True):
            with self.subTest(detail_first=detail_first):
                page, _, errors = self.open_page(browser, transport)
                self.addCleanup(page.close)
                preview = page.locator('#memory-view .reader-title')

                def finish(key, data, *, newest=False):
                    page.wait_for_function('key => delayedReads.some(read => read.key === key)', arg=key)
                    page.evaluate('''([key, data, newest]) => {
                        const matches = delayedReads.map((r, i) => r.key === key ? i : -1).filter(i => i !== -1);
                        delayedReads.splice(newest ? matches.at(-1) : matches[0], 1)[0].finish(data);
                    }''', [key, data, newest])

                def library(*ids):
                    return {'items': [{'memory_id': item, 'title': item} for item in ids],
                            'total': len(ids), 'filtered': len(ids)}

                page.evaluate('() => window.veilWorkspace.go("memory")')
                page.wait_for_function('() => delayedReads.some(read => read.key === "list")')
                page.evaluate('() => window.veilWorkspace.openMemory("linked")')
                replies = [('list', library('First', 'Second', 'Third')), ('linked', library('linked'))]
                for key, data in reversed(replies) if detail_first else replies:
                    finish(key, data)
                expect(preview).to_have_text('linked')
                expect(page.locator('#memory-view .index-item[aria-current="true"]')).to_have_count(0)
                page.locator('#memory-view .index-item').get_by_text('Third', exact=True).click()
                expect(preview).to_have_text('Third')

                search = page.locator('#memory-view .filter-bar input').first
                search.fill('old filter')
                search.press('Enter')
                page.wait_for_function('() => delayedReads.some(read => read.key === "list")')
                page.evaluate('() => {window.veilWorkspace.openMemory("A"); window.veilWorkspace.openMemory("B");}')
                finish('B', library('B'))
                expect(preview).to_have_text('B')
                page.evaluate('() => window.veilWorkspace.go("brain-home")')
                page.wait_for_function('() => delayedReads.some(read => read.key === "/api/brain/overview")')
                page.evaluate('() => window.veilWorkspace.go("memory")')
                page.wait_for_function('() => delayedReads.filter(read => read.key === "list").length === 2')
                finish('list', library('C', 'B'), newest=True)
                expect(page.locator('#brain-library-addon')).to_have_count(1)
                expect(page.locator('#memory-view .index-item[aria-current="true"]')).to_have_attribute('data-mem-id', 'B')
                finish('list', library('old list'))
                finish('/api/brain/overview', {'counts': {'active': 99}, 'layers': []})
                finish('/api/brain/growth', {'summary': {}, 'days': []})
                finish('A', library('A'))
                # Flush the queued DOM work, then inspect the still-active B and the inactive Brain page.
                page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
                expect(preview).to_have_text('B')
                expect(page.locator('#brain-home-view .kpi-grid')).to_have_count(0)
                self.assertEqual(page.locator('#memory-view .index-item').evaluate_all('rows => rows.map(row => row.dataset.memId)'),
                                 ['C', 'B'])
                self.assertFalse(errors, errors)
