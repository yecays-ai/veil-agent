"""Exercise the redesigned VEIL phone desktop against a fictional VEIL phone gateway."""
import json
import os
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
                "gateway_token": fixture.server.gateway_token,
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

                    # Open iMessage contacts sheet -> open embedded real VEIL mobile chat -> return home
                    dock.locator(".app-tile").first.tap()
                    expect(page.locator(".imsg-large-title")).to_have_text("信息")
                    page.locator(".imsg-pinned-card").first.tap()
                    chat_frame = page.frame_locator("iframe.phone-app-frame")
                    expect(chat_frame.locator("main[data-phone-app]")).to_have_attribute("data-phone-app", "chat")
                    chat_frame.get_by_role("button", name="返回主页", exact=True).tap()
                    expect(workspace).to_be_visible()

                    self.assertEqual(errors, [])
                    context.close()
