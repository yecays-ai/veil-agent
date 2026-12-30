"""Named phone presets and legacy theme packages, exercised through the built mobile interface."""
import json
import os
import unittest
from io import BytesIO

import test_web as web
from test_mobile_lan import serve
from veil.server.mobile_gateway import create_server


@unittest.skipUnless(os.environ.get("VEIL_REQUIRE_CHAT_UI") == "1", "requires phone renderer build and browser")
class PhoneThemePresets(unittest.TestCase):
    def test_theme_roundtrip(self):
        from playwright.sync_api import expect, sync_playwright
        from PIL import Image

        def download_theme(page):
            page.evaluate("""() => {
                const create = URL.createObjectURL;
                URL.createObjectURL = function (blob) {
                  if (blob.type === 'application/json') window.testExport = blob.text();
                  return create.call(this, blob);
                };
              }""")
            with page.expect_download() as download:
                page.get_by_role("button", name="导出主题").click()
            self.assertEqual(download.value.suggested_filename, "companion-phone-theme.json")
            return json.loads(page.evaluate("window.testExport"))

        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.hub.chat = web.Chat(fixture.cfg, fixture.store, web.Budget(fixture.store), fixture.model, output=fixture.hub.output)
        fixture.hub.ready = True
        token = "fictional_phone_key_12345"
        (fixture.store.root / "web_service.json").write_text(json.dumps({
            "port": fixture.port, "token": web.TOKEN, "gateway_token": fixture.server.gateway_token, "role_id": "test",
        }), encoding="utf8")
        legacy_image = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a9FYAAAAASUVORK5CYII="
        old = {"profile": {
            "version": 1, "colors": {"accent": "#123456"},
            "wallpaper": {"source": legacy_image, "fit": "contain", "blur": 7, "opacity": .75},
            "dock": {"background": "#123456", "radius": 9},
            "text": {"font": "serif", "weight": 500, "size": 20},
            "icons": {"activity": legacy_image}, "cssOverrides": {"--theme-font-size": "20px", "--danger": "url(javascript:alert(1))"},
        }, "pageCount": 1, "widgets": [], "iconLayout": [{"id": "appearance", "page": 1, "row": 1, "col": 1},
             {"id": "activity", "page": 1, "row": 2, "col": 3}], "dockLayout": ["messages"]}
        document = {"version": 1, "current": old, "presets": [None, {"id": "old-preset", "name": "旧版主题", "snapshot": old}]}
        with serve(create_server("127.0.0.1", 0, "127.0.0.0/24", fixture.store.root, token, "test")) as port, sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get("VEIL_CHROMIUM_PATH"))
            context = browser.new_context(viewport={"width": 430, "height": 932}, is_mobile=True, has_touch=True, accept_downloads=True)
            page = context.new_page()
            page.add_init_script("if (!localStorage.getItem('companion-phone.appearance.v1')) "
                                 "localStorage.setItem('companion-phone.appearance.v1', " + json.dumps(json.dumps(document)) + ");")
            page.add_init_script("localStorage.setItem('veil.phone.desktop.wallpaper.v1','data:image/png;base64,broken!')")
            start = f"http://127.0.0.1:{port}/mobile/?t={token}"
            page.goto(start+"&view=appearance")
            expect(page.get_by_role("button", name="应用预设 旧版主题")).to_be_enabled()
            expect(page.locator("[data-has-wallpaper='true']")).to_be_visible()
            page.get_by_role("button", name="应用预设 旧版主题").click()
            expect(page.get_by_text("已应用预设", exact=True)).to_be_visible()
            expect(page.get_by_text("旧版颜色已兼容", exact=False)).to_be_visible()
            layout = page.evaluate("JSON.parse(localStorage.getItem('veil.phone.desktop.layout.v2'))")
            self.assertEqual(layout["wallpaperFit"], "contain")
            self.assertEqual(layout["wallpaperBlur"], 7)
            self.assertEqual(layout["wallpaperScrim"], 25)
            self.assertEqual(layout["legacyDecoration"]["colors"]["accent"], "#123456")
            self.assertNotIn("--danger", layout["legacyDecoration"]["cssOverrides"])
            self.assertEqual(page.locator("[data-phone-screen]").evaluate("e => e.style.getPropertyValue('--veil-accent')"), "#123456")
            page.get_by_role("button", name="精致小组件", exact=True).click()
            page.get_by_role("button", name="暮玫瑰", exact=True).click()
            # Change a real current image, then save named snapshot.
            photo = BytesIO()
            Image.new("RGB", (120, 180), "#4477aa").save(photo, "PNG")
            page.get_by_label("更换应用图标").set_input_files({"name": "theme.png", "mimeType": "image/png", "buffer": photo.getvalue()})
            crop = page.get_by_role("dialog", name="调整应用图标")
            expect(crop).to_be_visible()
            crop.get_by_role("button", name="完成", exact=True).click()
            expect(crop).to_have_count(0)
            page.get_by_label("预设名称").fill("新主题")
            page.get_by_role("button", name="保存当前预设").click()
            expect(page.get_by_role("button", name="应用预设 新主题")).to_be_enabled()
            page.get_by_role("button", name="极简留白", exact=True).click()
            page.get_by_role("button", name="午夜浓缩", exact=True).click()
            page.get_by_role("button", name="恢复默认", exact=True).click()
            page.get_by_role("button", name="应用预设 新主题").click()
            expect(page.get_by_text("已应用预设", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="恢复默认", exact=True)).to_be_visible()
            expect(page.locator("html")).to_have_attribute("data-theme", "rose")
            package = download_theme(page)
            self.assertEqual(package["schema"], "companion-phone.theme")
            self.assertEqual(package["version"], 2)
            self.assertEqual(package["snapshot"]["layout"]["preset"], "rich")
            self.assertTrue(package["snapshot"]["photos"]["icon:messages"].startswith("data:image/"))
            page.get_by_role("button", name="删除预设 新主题").click()
            expect(page.get_by_role("button", name="应用预设 新主题")).to_have_count(0)
            page.get_by_role("button", name="极简留白", exact=True).click()
            page.get_by_label("导入主题").set_input_files({"name": "theme.json", "mimeType": "application/json", "buffer": json.dumps(package).encode()})
            expect(page.get_by_text("主题已导入", exact=True)).to_be_visible()
            page.reload()
            expect(page.get_by_role("button", name="应用预设 旧版主题")).to_be_enabled()
            expect(page.get_by_role("button", name="应用预设 新主题")).to_have_count(0)
            expect(page.get_by_role("button", name="恢复默认", exact=True)).to_be_visible()
            layout = page.evaluate("JSON.parse(localStorage.getItem('veil.phone.desktop.layout.v2'))")
            self.assertEqual(layout["preset"], "rich")
            malformed = {**package, "snapshot": {**package["snapshot"], "layout": {**package["snapshot"]["layout"], "pageCount": -1}}}
            page.get_by_label("导入主题").set_input_files({"name": "bad.json", "mimeType": "application/json", "buffer": json.dumps(malformed).encode()})
            expect(page.get_by_role("alert")).to_contain_text("主题布局格式不正确")
            self.assertEqual(page.evaluate("JSON.parse(localStorage.getItem('veil.phone.desktop.layout.v2'))"), layout)
            page.get_by_label("导入主题").set_input_files({"name": "legacy.json", "mimeType": "application/json",
                "buffer": json.dumps({"schema": "companion-phone.theme", "version": 1, "snapshot": old}).encode()})
            expect(page.get_by_text("主题已导入", exact=True)).to_be_visible()
            self.assertEqual(page.evaluate("JSON.parse(localStorage.getItem('veil.phone.desktop.layout.v2')).icons[1].page"), 0)
            # IDB write failure should neither announce success nor create a phantom preset.
            page.evaluate("""() => {const fn = IDBDatabase.prototype.transaction;
                IDBDatabase.prototype.transaction = function (stores, mode, ...rest) {
                  if (mode === 'readwrite') throw new DOMException('fixture', 'QuotaExceededError');
                  return fn.call(this, stores, mode, ...rest);
                };}""")
            page.get_by_label("预设名称").fill("无法保存")
            page.get_by_role("button", name="保存当前预设").click()
            expect(page.get_by_role("alert")).to_contain_text("图片未保存")
            expect(page.get_by_role("button", name="应用预设 无法保存")).to_have_count(0)
            context.close()

            # An unreadable v1 cache cannot poison exports of independent, valid IndexedDB photos.
            context = browser.new_context(viewport={"width": 430, "height": 932}, is_mobile=True)
            page = context.new_page()
            page.add_init_script("localStorage.setItem('companion-phone.appearance.v1','{broken')")
            page.goto(start + "&view=appearance")
            page.get_by_label("更换应用图标").set_input_files({"name":"valid.png","mimeType":"image/png","buffer":photo.getvalue()})
            page.get_by_role("dialog", name="调整应用图标").get_by_role("button", name="完成").click()
            expect(page.get_by_role("dialog", name="调整应用图标")).to_have_count(0)
            page.get_by_label("预设名称").fill("新缓存")
            page.get_by_role("button", name="保存当前预设").click()
            expect(page.get_by_role("button", name="应用预设 新缓存")).to_be_enabled()
            exported = download_theme(page)["snapshot"]["photos"]
            self.assertIsNone(exported["wallpaper"])
            self.assertTrue(exported["icon:messages"].startswith("data:image/"))
            self.assertEqual(page.evaluate("localStorage.getItem('companion-phone.appearance.v1')"), "{broken")
            context.close()
