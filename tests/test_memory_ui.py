"""Fictional memories through the shipped pages, HTTP handlers and temporary Brain DB."""
import json
import os
import sqlite3
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace
import unittest

import test_event_memory as fixtures
from test_chat_send_ui import open_renderer, RENDERER_URL, RENDERER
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
        if not (RENDERER / 'index.html').is_file() and os.environ.get('VEIL_REQUIRE_MEMORY_UI') != '1':
            self.skipTest('compiled React renderer is not built')
        pw = self.enterContext(sync_playwright())
        try:
            browser = pw.chromium.launch(executable_path=os.environ.get("VEIL_CHROMIUM_PATH") or None)
        except Exception as exc:
            if "Executable doesn't exist" in str(exc) and os.environ.get('VEIL_REQUIRE_MEMORY_UI') != '1':
                self.skipTest('Playwright Chromium is not installed')
            raise
        self.addCleanup(browser.close)
        return browser

    def open_page(self, browser, transport, *, detached=False, request=None, view='memory'):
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
            onShowView: show => { window.showView = show; },
            getAvatar: async () => '',
            getPinned: async () => false,
        }, {get: (target, key) => target[key] || (async () => null)});""")
        open_renderer(page, '?view=' + view + ('&detached=1' if detached else ''))
        return page, RENDERER_URL, errors

    def open_memory(self, page, title):
        page.get_by_role('tab', name='记忆档案').click()
        page.get_by_role('button').filter(has_text=title).first.click()
        page.get_by_role('button', name='编辑', exact=True).click()
        return page.get_by_role('textbox', name='记忆正文', exact=True)

    def versions(self, page):
        page.get_by_role('button', name='版本', exact=True).click()
        restore = page.get_by_role('button', name='恢复此版本',include_hidden=True).last
        restore.locator('xpath=ancestor::details/summary').click()
        return restore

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
            page, _, errors = self.open_page(browser, '', detached=detached, request=request)
            page.on('dialog', lambda d: d.accept())
            page.get_by_role('tab',name='共同经历').click()
            page.get_by_role('button').filter(has_text='The charcoal note').first.click()
            if not detached:
                page.get_by_role('checkbox').first.check()
                page.get_by_role('button',name='拆出所选',exact=True).click()
                expect(page.get_by_role('checkbox')).to_have_count(1)
                self.assertEqual(len(events.visible_events()),2)
                page.get_by_role('checkbox').first.check()
                page.get_by_label('目标经历').select_option(event_id)
                page.get_by_role('button',name='移动所选',exact=True).click()
                expect(page.get_by_role('checkbox')).to_have_count(3)
                self.assertEqual(len(events.stages(event_id)),3)
                refs = request('/api/message/action',{'action':'memory','message_id':'fixture-message'})
                self.assertEqual(refs['status'],200)
                self.assertIn(memory_id,refs['data']['items'])
            item = request('/api/memory/library?id=' + memory_id)['data']['items'][0]
            title = item['title']
            editor = self.open_memory(page,title)
            editor.wait_for()
            if not detached:
                page.get_by_role('button', name='取消', exact=True).click()
                page.get_by_role('button', name='关联经历：').click()
                expect(page.get_by_role('checkbox')).to_have_count(3)
                editor = self.open_memory(page, title)
                editor.fill('My unsaved draft')
                ok, message = fixture.native.panel_edit(
                    memory_id, {'content': 'Background correction', 'title': 'Updated title',
                                'why_remembered': 'Updated reason'},
                    expected_sha256=memory_sha256(hub, memory_id, full=True))
                self.assertTrue(ok,message)
                page.get_by_role('button',name='保存',exact=True).click()
                expect(page.get_by_text('保存失败，草稿仍在。',exact=False)).to_be_visible()
                self.assertEqual(edit_statuses, [409])
                expect(editor).to_have_value('My unsaved draft')
                page.get_by_role('button',name='读取最新版本').click()
                save=page.get_by_role('button',name='保存',exact=True)
                expect(save).to_be_disabled()
                page.get_by_text('查看服务器最新版本').click()
                expect(page.get_by_text('Background correction',exact=True)).to_be_visible()
                page.get_by_role('button',name='已核对，继续编辑').click()
                expect(save).to_be_enabled()
                # Discarding a stale draft must not write; reread and explicitly start a fresh edit.
                page.get_by_role('button',name='取消',exact=True).click()
                self.assertEqual(edit_statuses,[409])
                page.get_by_role('button',name='编辑',exact=True).click()
                expect(editor).to_have_value('Background correction')
            editor.fill('Fictional user correction to the charcoal story.')
            page.get_by_role('button',name='保存',exact=True).click()
            page.wait_for_function("""async (id) => {
                const {data} = await window.fixtureRequest('/api/memory/library?id=' + encodeURIComponent(id));
                return data.items?.some(item => item.body_exact === 'Fictional user correction to the charcoal story.');
            }""",arg=memory_id)
            page.reload()
            current=request('/api/memory/library?id='+memory_id)['data']['items'][0]
            editor=self.open_memory(page,current['title'])
            expect(editor).to_have_value('Fictional user correction to the charcoal story.')
            page.get_by_role('button',name='取消',exact=True).click()
            restore=self.versions(page)
            expect(restore).to_be_visible()
            if not detached:
                ok,message=fixture.native.panel_edit(memory_id,{'why_remembered':'Newer reason'},
                    expected_sha256=memory_sha256(hub,memory_id,full=True))
                self.assertTrue(ok,message)
                restore.click()
                expect(page.get_by_role('alert')).to_be_visible()
                current=request('/api/memory/library?id='+memory_id)['data']['items'][0]
                self.assertEqual((current['why'],current['body_exact']),
                    ('Newer reason','Fictional user correction to the charcoal story.'))
                page.reload()
                self.open_memory(page,current['title'])
                page.get_by_role('button',name='取消',exact=True).click()
                restore=self.versions(page)
            restore.click()
            page.get_by_role('button',name='锁定',exact=True).click()
            expect(page.get_by_role('button',name='解锁',exact=True)).to_be_visible()
            self.assertTrue(fixture.native.sidecar.get(memory_id)['locked'])
            page.get_by_role('button',name='解锁',exact=True).click()
            expect(page.get_by_role('button',name='锁定',exact=True)).to_be_visible()
            if detached:
                connection=sqlite3.connect(fixture.memory.brain_authority.db_path)
                try:
                    connection.execute("INSERT INTO delete_requests(request_id,memory_id,reason,status) VALUES('test-pending',?,'fictional','pending')",(memory_id,))
                    connection.commit()
                finally:
                    connection.close()
                page.reload()
                page.get_by_role('button').filter(has_text=current['title']).first.click()
                expect(page.get_by_role('button',name='编辑',exact=True)).to_be_disabled()
            self.assertFalse(errors,errors)
            page.close()
        for route, body in [('/api/memory/panel', None), ('/api/memory/catalog', None),
                            ('/api/memory/archived', {'id': ''})]:
            self.assertEqual(request(route, body)['status'], 404)
        self.assertFalse(any('/api/memory/panel' in path for path in requests[:-3]))

    def test_detached_delete_rechecks_the_memory_that_was_confirmed(self):
        from playwright.sync_api import expect
        from test_memory import seed_brain_memory

        fixture = fixtures.EventMemoryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        seed_brain_memory(fixture.memory, 'shared', 'Earlier version', title='Shared card')
        _, request, _, _ = self.serve_brain(fixture, 'shared')
        browser = self.start_browser()
        detached, _, _ = self.open_page(browser, '', request=request, detached=True)
        main, _, _ = self.open_page(browser, '', request=request)
        detached.get_by_role('button').filter(has_text='Shared card').first.click()
        expect(detached.locator('article').get_by_text('Earlier version', exact=True).last).to_be_visible()
        self.open_memory(main, 'Shared card').fill('Updated content')
        main.get_by_role('button', name='保存', exact=True).click()
        expect(main.locator('article').get_by_text('Updated content', exact=True).last).to_be_visible()
        detached.once('dialog', lambda dialog: dialog.accept())
        detached.get_by_role('button', name='删除', exact=True).click()
        expect(detached.get_by_text('这条记忆已更新，未删除。请重新打开后核对。')).to_be_visible()
        item, = request('/api/memory/library?id=shared')['data']['items']
        self.assertEqual(item['body_exact'], 'Updated content')
        self.assertFalse(item['delete_pending'])
        self.assertTrue(request('/api/memory/versions', {'id': 'shared'})['data']['versions'])
        main.get_by_role('button', name='归档', exact=True).click()
        expect(main.get_by_role('button', name='恢复活跃')).to_be_visible()
        self.assertTrue(request('/api/memory/library?id=shared')['data']['items'][0]['archived'])
        main.get_by_role('button', name='恢复活跃').click()
        expect(main.get_by_role('button', name='归档', exact=True)).to_be_visible()
        self.assertFalse(request('/api/memory/library?id=shared')['data']['items'][0]['archived'])
        self.assertTrue(request('/api/memory/delete', {'id': 'shared', 'expected_sha256': item['edit_revision']})['ok'])

    def test_undo_does_not_save_a_different_line_ending(self):
        from test_memory import seed_brain_memory

        fixture = fixtures.EventMemoryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        original = 'historical first line\r\nhistorical second line'
        seed_brain_memory(fixture.memory, 'crlf-card', original, title='Historical card')
        _, request, _, edit_statuses = self.serve_brain(fixture, 'crlf-card')
        page, _, _ = self.open_page(self.start_browser(), '', request=request)
        editor = self.open_memory(page,'Historical card')
        shown = editor.input_value()
        self.assertEqual(shown, original.replace('\r\n', '\n'))
        editor.fill('temporary edit')
        editor.fill(shown)
        from playwright.sync_api import expect
        expect(page.get_by_role('button',name='保存',exact=True)).to_be_disabled()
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
        result = events.record(tale, '[one,two]', source_key='chat:fixture-message:entry:0')
        memory_id, event_id = result['memory_id'], result['event_id']
        full = events.events()[event_id]['story']
        index = fixture.memory.content_for(memory_id)
        self.assertNotIn('indigo', index)
        self.assertIn('indigo', full)
        _, request, _, _ = self.serve_brain(fixture, memory_id)

        page, _, errors = self.open_page(browser, '', detached=True, request=request)
        page.on('dialog',lambda d:d.accept())
        current=request('/api/memory/library?id='+memory_id)['data']['items'][0]
        page.get_by_role('tab', name='记忆档案').click()
        source = page.get_by_role('button', name='记忆来源')
        source.click()
        page.get_by_role('option', name='经历整理').click()
        page.get_by_role('button').filter(has_text=current['title']).first.click()
        page.get_by_text('原始文件与来源', exact=True).click()
        expect(page.get_by_text('来源 · 经历整理', exact=True)).to_be_visible()
        page.get_by_role('button', name='返回列表').click()
        source.click()
        page.get_by_role('option', name='全部来源').click()
        editor=self.open_memory(page,current['title'])
        expect(editor).to_have_value(full)
        from veil.brain.storage.brain_writer import memory_edit_revision
        old = request('/api/memory/edit', {'id': memory_id, 'changes': {'content': index.replace('calmly', 'early')},
                      'expected_sha256': memory_edit_revision(index, '[one,two]', '')})
        self.assertEqual((409, True), (old['status'], old['data']['conflict']))
        expect(editor).to_have_value(full)
        title = page.get_by_role('textbox', name='记忆标题', exact=True)
        title.fill('Observatory instance')
        page.get_by_role('button', name='保存', exact=True).click()
        page.wait_for_function("async id => (await window.fixtureRequest('/api/memory/library?id=' + id)).data.items[0].title === 'Observatory instance'", arg=memory_id)
        page.get_by_role('button',name='编辑',exact=True).click()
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
        page.get_by_role('button', name='保存', exact=True).click()
        page.get_by_text('保存失败，草稿仍在。',exact=False).wait_for()
        self.assertEqual(newer, events.events()[event_id]['story'])
        page.get_by_role('button',name='读取最新版本').click()
        page.get_by_text('查看服务器最新版本').wait_for()
        page.get_by_role('button',name='取消',exact=True).click()
        page.get_by_role('button',name='编辑',exact=True).click()
        expect(editor).to_have_value(newer)
        edited = newer.replace('purple', 'teal').replace('The familiar', 'The changed')
        editor.fill(edited)
        page.get_by_role('button', name='保存', exact=True).click()
        page.wait_for_function("async ([id, text]) => (await window.fixtureRequest('/api/memory/library?id=' + id)).data.items[0].body_exact === text", arg=[memory_id, edited])
        expect(page.get_by_role('button',name='编辑',exact=True)).to_be_visible()
        versions = request('/api/memory/versions', {'id': memory_id})['data']['versions']
        self.assertEqual(versions[0]['body'], newer)
        page.evaluate("""() => {
            const request = window.veilDesktop.request;
            window.veilDesktop.request = async (path, body) => {
                const response = await request(path, body);
                if (path.endsWith('/restore-version')) await new Promise(resolve => window.resumeRestore = resolve);
                if (path.startsWith('/api/memory/read?') && !window.resumeRaw)
                    await new Promise(resolve => window.resumeRaw = resolve);
                return response;
            };
        }""")
        page.get_by_text("原始文件与来源", exact=True).click()
        page.wait_for_function("() => !!window.resumeRaw")
        self.versions(page).click()
        page.wait_for_function("() => !!window.resumeRestore")
        edit = page.get_by_role('button', name='编辑', exact=True)
        self.assertTrue(edit.is_disabled())
        page.evaluate("() => window.resumeRestore()")
        expect(edit).to_be_enabled()
        page.evaluate("() => window.resumeRaw()")
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        raw = page.get_by_text("原始文件与来源", exact=True)
        raw.click()
        expect(raw.locator("xpath=..//pre")).to_contain_text("The familiar observatory")
        expect(raw.locator("xpath=..//pre")).not_to_contain_text("The changed observatory")
        edit.click()
        expect(editor).to_have_value(full)
        self.assertEqual(events.events()[event_id]['story'], full)
        self.assertEqual(400, request('/api/memory/edit', {'id': memory_id, 'changes': {'content': 'not saved'}})['status'])
        self.assertEqual(events.events()[event_id]['story'], full)
        page.get_by_role('button', name='取消', exact=True).click()
        page.get_by_role('button', name='归档', exact=True).click()
        edit = page.get_by_role('button', name='编辑', exact=True)
        expect(edit).to_be_disabled()
        self.assertTrue(fixture.memory.is_archived(memory_id))
        self.assertNotIn(memory_id, fixture.memory.surfaced_versions)
        raw = request('/api/memory/read?id=' + memory_id)
        self.assertEqual(raw['status'], 200)
        self.assertIn('The familiar observatory', raw['data']['text'])
        self.assertEqual(fixture.native.invoke('read_memory', {'memory_id': memory_id})[1], '被拒绝')
        self.assertNotIn(memory_id, fixture.memory.surfaced_versions)
        expect(self.versions(page)).to_be_disabled()
        page.get_by_role('button', name='恢复活跃', exact=True).click()
        expect(edit).to_be_enabled()
        self.assertFalse(fixture.memory.is_archived(memory_id))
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
        notices.maintenance_transition([('fixture', 'warning', 'Fictional receipt needs review.')])
        chat_path = f'{role}/chat.jsonl'
        worker = ExperienceMemory(SimpleNamespace(id=role, memory={}), fixture.store, SimpleNamespace(clock=now), None, chat_path, None, load_settings({}))
        fixture.store.append(worker.path, {'kind': 'manual-review', 'source_key': 'fixture-draft',
            'time': now(), 'items': [{'ref': 'fixture-ref', 'kind': 'entry', 'title': 'Fictional draft',
                                      'draft': 'Fictional review content'}]})
        migrate_role(fixture.store, role)
        worker = ExperienceMemory(SimpleNamespace(id=role, memory={}), fixture.store, SimpleNamespace(clock=now), None, chat_path, None, load_settings({}))
        notices.maintenance_transition([('experience_review', 'review', 'One fictional draft needs review.')])
        target = 'Lab/' + 'a' * 150 + '.txt'
        fixture.store.append(f'{role}/tools.jsonl', {
            'tool': 'append_file', 'path': target, 'state': '结果未确认', 'side_effect': True,
            'request_id': 'fixture-request', 'call_id': 'fixture-call', 'autonomy_run_id': 'finished-wake',
            'time': now(),
        })
        fixture.store.append(f'{role}/tools.jsonl', {
            'tool': 'read_notes', 'path': 'Lab/read.txt', 'state': '出错',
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
                                   path=chat_path, history_events=[])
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
        def rpc(path,body=None):
            req=urllib.request.Request(
                f'http://127.0.0.1:{desk.server_address[1]}{path}',
                data=None if body is None else json.dumps(body).encode(),
                headers={'X-Token':'fixture-token','Content-Type':'application/json'})
            try:
                response=urllib.request.urlopen(req,timeout=10)
            except urllib.error.HTTPError as exc:
                response=exc
            with response:
                return {'ok':response.status<400,'status':response.status,'data':json.load(response)}

        overview=rpc('/api/diagnostics/overview?failures=1')
        self.assertTrue(overview['ok'])
        issues=rpc('/api/diagnostics/issues?failures=1&hours=720&module=tools')
        self.assertTrue(issues['ok'])
        packed=json.dumps(issues['data'],ensure_ascii=False)
        self.assertIn('Fictional read failure',packed)
        self.assertNotIn(target,packed)
        trace=rpc('/api/diagnostics/trace?request_id=log-request')
        self.assertTrue(trace['ok'])
        self.assertIn('3.25',json.dumps(trace['data']))
        report=rpc('/api/diagnostics/report?scope=overview&failures=1')
        self.assertIn('Fictional read failure',report['data']['text'])
        self.assertNotIn(target,report['data']['text'])
        for path in ('/api/diagnostics/overview?failures=1','/api/diagnostics/issues?failures=1&hours=720'):
            self.assertNotIn(target,json.dumps(rpc(path)['data']))

        home = phone.url
        phone.goto(home + '&view=memory')
        phone.get_by_role('tab', name='共同经历').click()
        expect(phone).to_have_url(home + '&view=workspace-events')
        phone.reload()
        expect(phone.get_by_role('tab', name='共同经历', selected=True)).to_be_visible()
        phone.get_by_role('tab', name='记忆档案').click()
        expect(phone).to_have_url(home + '&view=memory')
        phone.goto(home + '&view=brain-recall')
        expect(phone.get_by_role('tab', name='召回链路', selected=True)).to_be_visible()
        phone.get_by_role('tab', name='健康检查').click()
        expect(phone).to_have_url(home + '&view=brain-health')
        phone.reload()
        expect(phone.get_by_role('tab', name='健康检查', selected=True)).to_be_visible()
        phone.goto(home)
        phone.locator('[data-app-id="diagnostics"]').click()
        phone.get_by_role('tab',name='系统诊断').click()
        expect(phone.get_by_text('Fictional read failure',exact=True)).to_be_visible()
        expect(phone.get_by_text(target,exact=True)).to_have_count(0)

        desktop, _, errors=self.open_page(browser,'',request=rpc,view='diagnostics',detached=True)
        expect(desktop.get_by_text('Fictional read failure',exact=True)).to_be_visible()
        issue=desktop.locator('article').filter(has_text='Fictional read failure')
        issue.get_by_role('button',name='查看这一轮').click()
        expect(issue.get_by_text('3.25',exact=False)).to_be_visible()
        self.assertFalse(errors,errors)
        self.assertFalse(next(row for row in notices.maintenance_items() if row['source']=='fixture').get('handled_at'))
        self.assertEqual(fixture.store.read(f'{role}/tools.jsonl')[0]['state'],'结果未确认')

        health, _, errors = self.open_page(browser, '', request=rpc, view='brain-health', detached=True)
        health.get_by_role('button', name='待核查草稿').click()
        dialog = health.get_by_role('dialog', name='待核查的记忆草稿')
        draft = dialog.locator('article').filter(has_text='Fictional draft')
        draft.get_by_text('查看草稿').click()
        expect(draft.get_by_text('Fictional review content')).to_be_visible()
        health.once('dialog', lambda d: d.accept())
        draft.get_by_role('button', name='关闭草稿').click()
        expect(dialog.get_by_text('没有待核查的草稿')).to_be_visible()
        self.assertFalse(rpc('/api/diagnostics/memory-review')['data']['items'])
        dialog.get_by_role('button', name='关闭', exact=True).click()

        health.get_by_text('按日期范围巡检').click()
        health.get_by_label('巡检开始日期').fill('2026-12-15')
        health.get_by_label('巡检结束日期').fill('2026-12-16')
        health.get_by_role('button', name='检查日期范围').click()
        expect(health.get_by_text('期间新增记忆', exact=False).first).to_be_visible()
        self.assertEqual(load_latest_report(root, role)['from_date'], '2026-12-15')
        health.reload()
        health.get_by_role('button',name='立即检查',exact=True).click()
        expect(health.get_by_text('检查完成',exact=True)).to_be_visible()
        self.assertEqual(load_latest_report(root,role)['from_date'],'')
        health.get_by_label('检查频率').select_option('every_6h')
        health.get_by_role('button',name='保存',exact=True).click()
        expect(health.get_by_text('已保存',exact=True)).to_be_visible()
        self.assertEqual(load_health_settings(root,role)['schedule'],'every_6h')
        self.assertFalse(errors,errors)
        self.assertFalse(any(method=='POST' and '/api/diagnostics/' in url for method,url in requests))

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
        page, _, errors = self.open_page(browser, transport, detached=True)
        def finish(key, data, *, newest=False):
            page.wait_for_function('key => delayedReads.some(read => read.key === key)',arg=key)
            page.evaluate("""([key,data,newest]) => {
                const matches=delayedReads.map((r,i)=>r.key===key?i:-1).filter(i=>i!==-1);
                delayedReads.splice(newest?matches.at(-1):matches[0],1)[0].finish(data);
            }""",[key,data,newest])
        def library(*ids):
            return {'items':[{'memory_id':x,'title':x,'bucket':'dynamic'} for x in ids],'total':len(ids),'filtered':len(ids)}
        finish('list',library('A','B','C'))
        page.get_by_role('button',name='A',exact=True).click()
        page.get_by_role('button',name='B',exact=True).click()
        finish('B',library('B'))
        expect(page.get_by_role('heading',name='B',exact=True)).to_be_visible()
        finish('A',library('A'))
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        expect(page.get_by_role('heading',name='B',exact=True)).to_be_visible()
        page.get_by_role('button',name='返回列表',exact=True).click()
        search=page.get_by_role('textbox',name='搜索记忆')
        search.fill('old')
        search.press('Enter')
        page.wait_for_function('() => delayedReads.some(read => read.key === "list")')
        search.fill('new')
        search.press('Enter')
        page.wait_for_function('() => delayedReads.filter(read=>read.key==="list").length===2')
        finish('list',library('C','B'),newest=True)
        finish('list',library('old list'))
        expect(page.get_by_role('button',name='C',exact=True)).to_be_visible()
        expect(page.get_by_role('button',name='old list',exact=True)).to_have_count(0)

        page.get_by_role('button', name='C', exact=True).click()
        finish('C', library('C'))
        page.get_by_role('button', name='编辑', exact=True).click()
        editor = page.get_by_role('textbox', name='记忆正文', exact=True)
        editor.fill('discard only after confirmation')
        page.evaluate("() => { window.prompts = 0; window.confirm = () => ++window.prompts === 2; }")
        self.assertFalse(page.evaluate("showView('workspace-events')"))
        expect(editor).to_have_value('discard only after confirmation')
        self.assertTrue(page.evaluate("showView('workspace-events')"))
        expect(page.get_by_role('tab', name='共同经历', selected=True)).to_be_visible()
        self.assertTrue(page.evaluate("showView('memory')"))
        expect(page.get_by_role('tab', name='记忆档案', selected=True)).to_be_visible()
        expect(editor).to_have_count(0)
        self.assertEqual(page.evaluate("window.prompts"), 2)
        self.assertFalse(errors,errors)

    def test_mobile_memory_tabs_are_local_after_profile_navigation(self):
        from playwright.sync_api import expect
        browser = self.start_browser()
        page = browser.new_page(viewport={'width':430,'height':932}, is_mobile=True, has_touch=True)
        page.add_init_script("""
          window.veilDesktop = {
            request: async (path, body) => {
              const p = new URL(path, location.href).pathname;
              let data = {};
              if(p==='/api/events') data={events:[],ready:true,busy:false,started_at:1,character_name:'Fixture',user_name:'Owner'};
              else if(p==='/api/peter-page') data=path.includes('view=cognition') ? {learned:{sections:{facts:{text:'Fixture cognition'},growth:{text:'Fixture growth'}}}} : {persona:{text:'Fixture persona'},background:{text:'Fixture background'}};
              else if(p==='/api/memory/library') data={items:[{memory_id:'m1',title:'Fixture memory'}],filtered:1};
              else if(p==='/api/memory/events') data={items:[{event_id:'e1',title:'Fixture event'}],count:1};
              else if(p==='/api/message/action') data={relationship:{user:{blocked:false},character:{blocked:false}}};
              else if(p==='/api/stickers') data={packs:[]};
              return {ok:true,status:200,data};
            },getAvatar:async()=>null,windowControl:async()=>false,onWindowMaximized:()=>()=>{}
          };
        """)
        open_renderer(page, '?view=memory')
        expect(page.get_by_text('Fixture memory',exact=True)).to_be_visible()
        page.get_by_role('tab',name='共同经历').click()
        expect(page.get_by_text('Fixture event',exact=True)).to_be_visible()
        page.get_by_role('tab',name='习得认知').click()
        expect(page.get_by_text('Fixture cognition',exact=True)).to_be_visible()
        page.get_by_role('tab',name='记忆档案').click()
        expect(page.get_by_text('Fixture memory',exact=True)).to_be_visible()
        page.goto(RENDERER_URL + '?view=peter')
        page.get_by_role('button',name='记忆与认知').click()
        expect(page.get_by_text('Fixture cognition',exact=True)).to_be_visible()
        page.get_by_role('tab',name='共同经历').click()
        expect(page.get_by_text('Fixture event',exact=True)).to_be_visible()
