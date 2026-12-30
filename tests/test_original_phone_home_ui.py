"""Exercise the redesigned VEIL phone desktop against a fictional VEIL phone gateway."""
import json
import os
import re
import unittest
from pathlib import Path

import test_web as web
from test_mobile_lan import serve
from veil.server.mobile_gateway import create_server


@unittest.skipUnless(os.environ.get("VEIL_REQUIRE_CHAT_UI") == "1", "requires phone renderer build and browser")
class OriginalPhoneHome(unittest.TestCase):
    def test_home(self):
        from playwright.sync_api import expect, sync_playwright

        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.hub.chat = web.Chat(
            fixture.cfg, fixture.store, web.Budget(fixture.store), fixture.model, output=fixture.hub.output
        )
        fixture.hub.ready = True
        token = "fictional_phone_key_12345"
        (fixture.store.root / "web_service.json").write_text(
            json.dumps({
                "port": fixture.port,
                "token": web.TOKEN,
                "gateway_token": fixture.server.gateway_token, "role_id": "test",
            }),
            encoding="utf8",
        )
        with serve(create_server("127.0.0.1", 0, "127.0.0.0/24", fixture.store.root, token, "test")) as port, sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get("VEIL_CHROMIUM_PATH"))
            for height in [932, 873]:
                with self.subTest(height=height):
                    context = browser.new_context(
                        viewport={"width": 430, "height": height},
                        screen={"width": 430, "height": 932},
                        is_mobile=True,
                        has_touch=True,
                    )
                    page = context.new_page()
                    page.add_init_script("Object.defineProperty(navigator,'standalone',{get:()=>true})")
                    page.set_default_timeout(4000)
                    errors = []
                    page.on("pageerror", lambda exc: errors.append(str(exc)))
                    start = f"http://127.0.0.1:{port}/mobile/?t={token}"
                    page.goto(start)

                    workspace = page.locator(".desktop-workspace")
                    expect(workspace).to_be_visible()
                    dock = page.locator(".dock-bar")
                    expect(dock).to_be_visible()
                    box = dock.bounding_box()
                    self.assertIsNotNone(box)
                    self.assertLessEqual(box["y"] + box["height"], height)
                    self.assertGreater(box["y"] + box["height"], height - 70)
                    self.assertEqual(page.evaluate("document.documentElement.scrollHeight"), height)

                    screen = os.environ.get("VEIL_ORIGINAL_PHONE_CAPTURE")
                    if screen:
                        page.screenshot(path=str(Path(screen) / f"home-{height}.png"))

                    # Existing edit affordances: delete a shortcut, then add it back without a second launcher.
                    tile = page.locator('[data-app-id="activity"]').first
                    tile_box = tile.bounding_box()
                    page.mouse.move(tile_box["x"] + tile_box["width"] / 2, tile_box["y"] + tile_box["height"] / 2)
                    page.mouse.down()
                    page.wait_for_timeout(450)
                    page.mouse.up()
                    expect(workspace).to_have_class(re.compile(r"is-edit"))
                    tile.get_by_role("button", name="移除 自主活动").click()
                    expect(page.locator('[data-app-id="activity"]')).to_have_count(0)
                    page.get_by_role("button", name="小组件与风格").click()
                    if height == 932:
                        page.get_by_role("button", name="暮玫瑰", exact=True).click()
                        expect(page.locator("html")).to_have_attribute("data-theme", "rose")
                    page.get_by_role("button", name="自主活动", exact=True).click()
                    expect(page.locator('[data-app-id="activity"]')).to_have_count(1)
                    page.get_by_role("button", name="完成", exact=True).click()
                    expect(workspace).not_to_have_class(re.compile(r"is-edit"))
                    if height == 932:
                        from io import BytesIO
                        from PIL import Image
                        photo = BytesIO()
                        Image.new("RGB", (120,180), "#cc5577").save(photo, "PNG")
                        dialogs = []
                        page.on("filechooser", lambda chooser: dialogs.append(chooser))
                        page.locator(".w-polaroid-wrap input").set_input_files({"name":"fixture.png","mimeType":"image/png","buffer":photo.getvalue()})
                        crop = page.get_by_role("dialog", name="调整拍立得")
                        expect(crop).to_be_visible()
                        crop.get_by_role("button",name="完成").click()
                        expect(crop).to_have_count(0)
                        expect(page.locator(".wf-polaroid-film")).to_have_attribute("style", re.compile("data:image"))
                        self.assertEqual(dialogs, [])
                        self.assertIsNone(page.evaluate("localStorage.getItem('veil.phone.polaroid.photo.v1')"))
                        page.reload()
                        expect(page.locator(".wf-polaroid-film")).to_have_attribute("style", re.compile("data:image"))

                        # Abort a real IndexedDB write: keep the crop open and the previously committed photo.
                        page.evaluate("""() => {
                          const put = IDBObjectStore.prototype.put;
                          IDBObjectStore.prototype.put = function(row, ...args) {
                            if (row.id === 'phone:polaroid') {
                              IDBObjectStore.prototype.put = put;
                              this.transaction.abort();
                            }
                            return put.call(this, row, ...args);
                          };
                        }""")
                        page.locator(".w-polaroid-wrap input").set_input_files(
                            {"name": "replacement.png", "mimeType": "image/png", "buffer": photo.getvalue()}
                        )
                        crop.get_by_role("button", name="完成").click()
                        expect(crop.get_by_role("alert")).to_contain_text("未保存")
                        crop.get_by_role("button", name="取消").click()
                        page.get_by_role("button",name="切换到第 2 页").click()
                        page.locator('[data-app-id="appearance"]').first.click()
                        expect(page.get_by_role("button",name="暮玫瑰",exact=True)).to_have_class(re.compile("active"))
                        photo_card = page.locator(".widget-surface").filter(has_text="拍立得小组件照片")
                        photo_card.get_by_role("button",name="清除",exact=True).click()
                        page.locator(".app-host-header .app-back-btn").first.click()
                        page.get_by_role("button",name="切换到第 1 页").click()
                        expect(page.locator(".wf-polaroid-film")).not_to_have_attribute("style", re.compile("data:image"))
                        self.assertIsNone(page.evaluate("localStorage.getItem('veil.phone.polaroid.photo.v1')"))
                        # Drag two shortcuts together, extract one from the new folder, and reload.
                        source = page.locator('.desktop-page [data-app-id="activity"]').first
                        target = page.locator('.desktop-page [data-app-id="brain"]').first
                        def center(tile):
                            box = tile.bounding_box()
                            return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
                        page.wait_for_timeout(400)
                        page.mouse.move(*center(source))
                        page.mouse.down()
                        page.wait_for_timeout(450)
                        expect(workspace).to_have_class(re.compile(r"is-edit"))
                        page.mouse.move(*center(target), steps=8)
                        expect(target).to_have_class(re.compile(r"is-merge-target"))
                        page.mouse.up()
                        folder = page.locator('[data-app-id^="folder:"]')
                        expect(folder).to_have_count(1)
                        page.wait_for_timeout(150)  # ignore the click synthesized for the completed drag
                        folder.click()
                        panel = page.locator(".folder-panel")
                        expect(panel).to_be_visible()
                        panel.get_by_title("移出文件夹").first.click()
                        expect(folder).to_have_count(0)
                        page.reload()
                        expect(source).to_be_visible()
                        expect(target).to_be_visible()
                        expect(folder).to_have_count(0)

                        # A newly added widget belongs to the first free rectangle, even on a later page.
                        page.mouse.move(*center(source))
                        page.mouse.down()
                        page.wait_for_timeout(450)
                        page.mouse.up()
                        page.get_by_role("button", name="小组件与风格").click()
                        page.get_by_role("button", name=re.compile("旋转黑胶唱片")).click()
                        page.get_by_role("button", name="完成", exact=True).click()
                        vinyl = page.locator(".wf-vinyl")
                        expect(vinyl).to_be_in_viewport()
                        vinyl.tap()
                        expect(vinyl).to_contain_text("已暂停")
                        page.reload()
                        expect(vinyl).to_have_count(1)
                    # Open iMessage contacts sheet -> navigate to real VEIL mobile chat -> return home
                    dock.locator(".app-tile").first.tap()
                    expect(page.locator(".imsg-large-title")).to_have_text("信息")
                    page.locator(".imsg-pinned-card").first.tap()
                    expect(page.locator("main[data-phone-app]")).to_have_attribute("data-phone-app", "chat")
                    page.get_by_role("button", name="返回主页", exact=True).tap()
                    expect(workspace).to_be_visible()

                    self.assertEqual(errors, [])
                    context.close()

            # Preserve a previously customized desktop without restoring the old default shell.
            context = browser.new_context(viewport={"width": 430, "height": 932}, is_mobile=True, has_touch=True)
            page = context.new_page()
            image = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a9FYAAAAASUVORK5CYII="
            old = {"version":1,"current":{"pageCount":1,"iconLayout":[{"id":"activity","page":1,"row":2,"col":3}],"dockLayout":["messages"],"widgets":[],"profile":{"icons":{"activity":image},"wallpaper":{"source":image,"blur":7}}},"presets":[]}
            page.add_init_script(f"localStorage.setItem('companion-phone.appearance.v1', {json.dumps(json.dumps(old))})")
            page.goto(f"http://127.0.0.1:{port}/mobile/?t={token}")
            expect(page.locator('[data-app-id="activity"] img')).to_have_attribute("src", image)
            expect(page.locator('[data-has-wallpaper="true"]')).to_be_visible()
            page.wait_for_function("localStorage.getItem('veil.phone.desktop.layout.v2') !== null")
            migrated = page.evaluate("JSON.parse(localStorage.getItem('veil.phone.desktop.layout.v2'))")
            self.assertNotIn("iconImages", migrated)
            self.assertEqual(migrated["icons"], [{"id":"activity","page":0,"row":2,"col":3}])
            self.assertEqual(migrated["wallpaperBlur"], 7)
            self.assertIsNotNone(page.evaluate("localStorage.getItem('companion-phone.appearance.v1')"))
            context.close()

            # Guard picker page cap and use keyboard to open the surviving app.
            context = browser.new_context(viewport={"width": 430, "height": 932}, is_mobile=True, has_touch=True)
            page = context.new_page()
            full = {"theme":"mist","preset":"minimal","pageCount":5,"icons":[],"dock":["messages"],"folders":{},
                    "widgets":[{"id":f"w{p}-{r}","kind":"cassette","size":"4x2","page":p,"row":r,"col":1}
                               for p in range(5) for r in (1,3,5)]}
            page.add_init_script("if (!localStorage.getItem('veil.phone.desktop.layout.v2')) "
                                 "localStorage.setItem('veil.phone.desktop.layout.v2', " + json.dumps(json.dumps(full)) + ")")
            page.goto(start)
            page.get_by_role("button", name="信息", exact=True).focus()
            page.keyboard.press("Enter")
            expect(page.locator(".imsg-large-title")).to_have_text("信息")
            page.get_by_role("button", name="桌面", exact=True).click()
            tape = page.locator(".wf-cassette").first.bounding_box()
            page.mouse.move(tape["x"] + tape["width"]/2, tape["y"] + tape["height"]/2)
            page.mouse.down()
            page.wait_for_timeout(450)
            page.mouse.up()
            page.get_by_role("button", name="小组件与风格").click()
            picker = page.get_by_role("dialog", name="桌面与小组件")
            picker.get_by_role("button", name="自主活动", exact=True).click()
            expect(picker.get_by_role("alert")).to_contain_text("桌面已满")
            picker.get_by_role("button", name=re.compile("旋转黑胶唱片")).click()
            expect(picker.get_by_role("alert")).to_contain_text("桌面已满")
            self.assertEqual(page.locator(".page-dot").count(), 5)
            picker.get_by_role("button", name="关闭").click()
            page.locator(".widget-tile").first.get_by_role("button", name="移除小组件").click()
            page.get_by_role("button", name="切换到第 5 页").click()
            page.get_by_role("button", name="小组件与风格").click()
            picker.get_by_role("button", name=re.compile("旋转黑胶唱片")).click()
            expect(page.locator(".page-dot.active")).to_have_attribute("aria-label", "切换到第 1 页")
            expect(page.locator(".wf-vinyl")).to_have_count(1)
            self.assertEqual(page.locator(".page-dot").count(), 5)
            page.evaluate("""() => {
              localStorage.setItem('veil.phone.desktop.layout.v2', JSON.stringify({
                theme:'mist', preset:'minimal', pageCount:1000000, icons:[], widgets:[], dock:['toString'], folders:{}
              }));
            }""")
            page.reload()
            expect(page.locator(".page-dot")).to_have_count(2)
            expect(page.locator("[data-app-id='messages']").first).to_be_visible()
            context.close()

            # Both genuine history projection and the phone launcher must honor sealed cards.
            from datetime import datetime, timezone
            from veil.core.agent_types import QQ_CHANNEL_TAG
            from veil.server.chat_timeline import restore_chat_timeline
            whisper = '[悄悄话]' + json.dumps({'secret': 'Hidden fixture words', 'hint': 'Paper hint'})
            for role, mid, content, fields in (
                ('assistant', 'saved-quote', 'Fixture quotation', {'favorite': True}),
                ('user', 'sealed-input', whisper, {}),
                ('assistant', 'structured-reply', 'Fixture reply', {'reply_to': 'sealed-input'}),
                ('user', 'legacy-reply', '> Test：\n> ' + whisper + '\n\nFixture legacy reply', {}),
                ('user', 'qq-sealed', QQ_CHANNEL_TAG + whisper, {}),
            ):
                fixture.store.append('test/chat.jsonl', {'role': role, 'message_id': mid, 'content': content,
                                     'time': datetime.now(timezone.utc).isoformat(), **fields})
            chat = fixture.hub.chat = web.Chat(fixture.cfg, fixture.store, web.Budget(fixture.store), fixture.model, output=fixture.hub.output)
            restore_chat_timeline(fixture.hub, chat)
            context = browser.new_context(viewport={'width': 430, 'height': 932}, is_mobile=True, has_touch=True)
            page = context.new_page()
            page.goto(start)
            expect(page.locator('.desktop-workspace')).to_be_visible()
            page.evaluate("""() => { const key = 'veil.phone.desktop.layout.v2', s = JSON.parse(localStorage.getItem(key));
              s.widgets = [{ id:'r4-quote', kind:'quote', size:'2x2', page:0, row:1, col:1 },
                { id:'r4-message', kind:'message-strip', size:'4x2', page:1, row:1, col:1 }];
              localStorage.setItem(key, JSON.stringify(s)); }""")
            page.reload()
            expect(page.locator('.wf-quote-dark')).to_contain_text('Fixture quotation')
            strip = page.locator('.w-message-strip')
            expect(strip.locator('.w-avatar-dot')).to_have_attribute('aria-label', 'Lan')
            expect(strip).to_contain_text('Paper hint')
            expect(strip).not_to_contain_text('Hidden fixture words')
            page.locator('[data-app-id="messages"]').click()
            expect(page.locator('.imsg-row').first).to_contain_text('Paper hint')
            expect(page.locator('.imsg-scroll')).not_to_contain_text('Hidden fixture words')
            page.locator('.imsg-pinned-card').first.click()
            for mid in ('structured-reply', 'legacy-reply'):
                reply = page.locator(f'[data-message-id="{mid}"]')
                expect(reply).to_contain_text('Paper hint')
                expect(reply).not_to_contain_text('Hidden fixture words')
            card = page.locator('[data-message-id="qq-sealed"]')
            expect(card).not_to_contain_text('Hidden fixture words')
            card.get_by_role('button', name=re.compile('密语小纸条')).click()
            expect(card).to_contain_text('Hidden fixture words')
            card.get_by_role('button', name=re.compile('已拆开的悄悄话')).click()
            expect(card).not_to_contain_text('Hidden fixture words')
            card.get_by_role('button', name=re.compile('密语小纸条')).click(button='right')
            page.get_by_text('引用', exact=True).click()
            expect(page.locator('body')).not_to_contain_text('Hidden fixture words')
            page.locator('[data-chat-draft]').fill('Reply without opening it')
            with page.expect_request(lambda r: r.url.endswith('/api/send') and r.method == 'POST') as outgoing:
                page.get_by_role('button', name='发送', exact=True).click()
            payload = outgoing.value.post_data_json
            self.assertEqual(payload['reply_to'], 'qq-sealed')
            self.assertEqual(payload['text'], 'Reply without opening it')
            self.assertNotIn('Hidden fixture words', outgoing.value.post_data)
            # Windows application permissions remain owned by the desktop, never the phone bridge.
            page.goto(start + '&view=more')
            page.get_by_role('tab', name='外观与偏好', exact=True).click()
            expect(page.get_by_text('通透度与阅读偏好', exact=True)).to_be_visible()
            expect(page.get_by_role('region', name='可操作的软件')).to_have_count(0)
            context.close()
