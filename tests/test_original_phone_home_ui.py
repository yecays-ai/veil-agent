"""Exercise the original Veil launcher against a fictional VEIL phone gateway."""
import io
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
        from playwright.sync_api import sync_playwright, expect
        from PIL import Image
        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.hub.chat = web.Chat(fixture.cfg, fixture.store, web.Budget(fixture.store), fixture.model, output=fixture.hub.output)
        fixture.hub.ready = True
        token = "fictional_phone_key_12345"
        (fixture.store.root / "web_service.json").write_text(json.dumps({
            "port":fixture.port,"token":web.TOKEN,"gateway_token":fixture.server.gateway_token
        }), encoding="utf8")
        with serve(create_server("127.0.0.1",0,"127.0.0.0/24",fixture.store.root,token,"test")) as port, sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get("VEIL_CHROMIUM_PATH"))
            for height in [932,873]:
                with self.subTest(height=height):
                    context = browser.new_context(viewport={"width":430,"height":height},screen={"width":430,"height":932},is_mobile=True,has_touch=True)
                    page=context.new_page()
                    cdp=context.new_cdp_session(page)
                    page.add_init_script("Object.defineProperty(navigator,'standalone',{get:()=>true})")
                    page.set_default_timeout(4000)
                    errors=[]
                    page.on("pageerror",lambda exc:errors.append(str(exc)))
                    start=f"http://127.0.0.1:{port}/mobile/?t={token}"
                    page.goto(start)
                    home=page.locator(".desktop-home")
                    expect(page.locator(".desktop-app").first).to_be_visible()
                    page.add_style_tag(content=":root{--app-safe-top:59px!important;--app-safe-bottom:34px!important}")
                    dock=page.locator(".desktop-dock")
                    box=dock.bounding_box()
                    self.assertLessEqual(box["y"]+box["height"],height)
                    self.assertGreater(box["y"]+box["height"],height-55)
                    first=page.locator(".desktop-app .home-icon").first.bounding_box()
                    self.assertGreaterEqual(first["width"],60)
                    self.assertEqual(page.evaluate("document.documentElement.scrollHeight"),height)
                    page.locator(".desktop-page").first.evaluate("(e)=>e.scrollTo(0,400)")
                    self.assertEqual(page.locator(".desktop-page").first.evaluate("(e)=>e.scrollTop"),0)
                    screen=os.environ.get("VEIL_ORIGINAL_PHONE_CAPTURE")
                    if screen: page.screenshot(path=str(Path(screen)/f"home-{height}.png"))
                    def hold(loc):
                        rect=loc.bounding_box(); point={"x":int(rect["x"]+rect["width"]/2),"y":int(rect["y"]+rect["height"]/2)}
                        cdp.send("Input.dispatchTouchEvent",{"type":"touchStart","touchPoints":[point]})
                        page.wait_for_timeout(650)
                        cdp.send("Input.dispatchTouchEvent",{"type":"touchEnd","touchPoints":[]})
                        expect(home).to_have_class(re.compile("is-editing"))
                    item=page.locator('[data-app-id="settings"]')
                    hold(item.locator("a"))
                    item.locator(".home-app").tap()
                    cell=page.get_by_role("button",name="Place selected item at row 6 column 4")
                    cell.tap()
                    expect(item).to_have_css("grid-row-start","6")
                    expect(item).to_have_css("grid-column-start","4")
                    page.get_by_role("button",name="Done",exact=True).tap(); page.reload()
                    expect(item).to_have_css("grid-column-start","4");expect(item).to_have_css("grid-row-start","6")
                    hold(item.locator("a"))
                    item.locator(".desktop-app-remove").tap()
                    expect(item).to_have_count(0)
                    page.get_by_role("button",name="Done",exact=True).tap();page.reload()
                    expect(item).to_have_count(0)
                    hold(page.locator('[data-app-id="appearance"] a'))
                    page.get_by_role("button",name="Edit",exact=True).tap()
                    page.get_by_role("button",name="Add App",exact=True).tap()
                    page.get_by_role("button",name="Add 设置",exact=True).tap()
                    expect(item).to_be_visible()
                    page.get_by_role("button",name="Done",exact=True).tap();page.reload()
                    expect(item).to_be_visible()
                    hold(item.locator("a"))
                    item.locator(".home-app").tap()
                    page.get_by_role("button",name="Edit",exact=True).tap()
                    page.get_by_role("button",name="更换此图标",exact=True).tap()
                    icon=page.get_by_role("group",name="设置 icon",exact=True)
                    expect(icon).to_be_in_viewport()
                    png=io.BytesIO(); Image.new("RGB",(48,48),"#299faf").save(png,format="PNG")
                    icon.locator("input[type=file]").set_input_files({"name":"icon.png","mimeType":"image/png","buffer":png.getvalue()})
                    dialog=page.get_by_role("dialog");expect(dialog).to_be_visible()
                    dialog.get_by_role("button",name="Use original").tap()
                    expect(icon.locator("img.image-preview")).to_be_visible()
                    page.get_by_role("link",name="Back to Home").tap()
                    expect(item.locator(".home-icon img")).to_be_visible()
                    page.reload();expect(item.locator(".home-icon img")).to_be_visible()
                    page.locator('[data-app-id="appearance"] a').tap()
                    page.locator("summary").filter(has_text="图标").tap()
                    icon.get_by_role("button",name="Default 设置 icon").tap()
                    expect(icon.locator("img.image-preview")).to_have_count(0)
                    page.get_by_text("Dock",exact=True).tap()
                    current=page.get_by_label("我的主页 in Dock",exact=True)
                    current.tap();expect(current).not_to_be_checked()
                    new=page.get_by_label("设置 in Dock",exact=True);new.tap();expect(new).to_be_checked()
                    page.get_by_role("button",name="Reverse Dock order").tap()
                    page.get_by_role("link",name="Back to Home").tap();expect(dock).to_be_visible();page.reload()
                    expect(item.locator(".home-icon img")).to_have_count(0)
                    expect(dock.locator("a").first).to_have_text(re.compile("设置"))
                    expect(dock.get_by_role("link",name="我的主页")).to_have_count(0)
                    for view,section in {"more":"settings","chat":"chat","bookkeeping":"ledger","memory":"memory-vault","brain-home":"recall","peter":"profile","mcp":"mcp","activity":"activity","life":"journal","favorites":"favorites","diagnostics":"diagnostics"}.items():
                        link=page.locator(".desktop-home a").evaluate_all("(a)=>a.map(x=>x.getAttribute('href'))")
                        actual=next(url for url in link if url.endswith("view="+view))
                        page.locator(f'.desktop-home a[href="{actual}"]').first.tap()
                        expect(page.locator("main[data-phone-app]")).to_have_attribute("data-phone-app",section)
                        if view in ("bookkeeping", "me"):
                            page.frame_locator("iframe").get_by_role("button",name="返回应用首页").tap()
                        else:
                            page.get_by_role("button",name="返回主页",exact=True).tap()
                        expect(home).to_be_visible()
                    self.assertEqual(errors,[])
                    context.close()
            browser.close()
