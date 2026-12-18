"""Fictional memories through the shipped pages, HTTP handlers and temporary Brain DB."""
import json
import os
import sqlite3
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
import unittest

import test_event_memory as fixtures
from veil.core.veil_agent import ActivityState
from veil.brain.brain_p4_api import memory_sha256
from veil.server.web_agent import Hub, make_handler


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
        hub = Hub('Example', ActivityState(fixture.store.root / 'fake' / 'resident-state.json'))
        hub.memory_tools = fixture.native
        hub.chat = SimpleNamespace(cfg=fixture.cfg, store=fixture.store, memory=fixture.memory,
                                   message_record=lambda _: (0, {'role': 'assistant', 'memory_refs': [memory_id]}))
        server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(hub, 'fixture-token'))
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
            req = urllib.request.Request(f'http://127.0.0.1:{server.server_port}{route}',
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
                    expected_sha256=memory_sha256(hub, memory_id))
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
                                                        expected_sha256=memory_sha256(hub, memory_id))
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
            editor.evaluate("node => { node.dataset.beforeSave = 'true'; }")
            page.get_by_role('button', name='保存修改', exact=True).click()
            page.locator('[data-before-save]').wait_for(state='detached')
            page.wait_for_function("() => document.querySelector('[aria-label=记忆正文]')?.value === 'Fictional user correction to the charcoal story.'")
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
                                                        expected_sha256=memory_sha256(hub, memory_id))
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
