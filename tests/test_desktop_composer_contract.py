"""Browser-driven contract for the actual React composer and its preload RPCs."""
import os
import unittest

from test_chat_send_ui import open_renderer, RENDERER


class DesktopComposerContract(unittest.TestCase):
    def open(self):
        required = os.environ.get('VEIL_REQUIRE_CHAT_UI') == '1' or os.environ.get('VEIL_REQUIRE_MEMORY_UI') == '1'
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            if required:
                raise
            self.skipTest('Playwright not installed')
        if not (RENDERER / 'index.html').is_file() and not required:
            self.skipTest('React renderer not built')
        pw = self.enterContext(sync_playwright())
        try:
            browser = pw.chromium.launch(executable_path=os.environ.get('VEIL_CHROMIUM_PATH') or None,
                args=['--use-fake-device-for-media-stream','--use-fake-ui-for-media-stream'])
        except Exception as exc:
            if not required and "Executable doesn't exist" in str(exc):
                self.skipTest('Playwright Chromium not installed')
            raise
        self.addCleanup(browser.close)
        page = browser.new_page(permissions=['microphone'])
        page.add_init_script("""
            window.calls=[];
            window.snapshot={ready:true,busy:false,started_at:1,events:[],name:'Peter',character_name:'Peter'};
            window.veilDesktop=new Proxy({request:async(path,body)=>{
                calls.push({path,body});
                if(path==='/api/stop'&&window.delayStop)return new Promise(resolve=>window.releaseStop=()=>resolve({ok:true,data:{}}));
                return {ok:true,data:path.startsWith('/api/events')?snapshot:{}};
            }},{get:(o,k)=>o[k]||(async()=>null)});
        """)
        page.clock.install()
        open_renderer(page)
        return page

    def test_composing_heartbeat_renews_lease_without_stealing_source(self):
        page = self.open()
        box = page.get_by_role('textbox',name='输入给 Peter 的消息')
        box.focus()
        box.fill('First draft')
        page.wait_for_function("calls.some(c=>c.path==='/api/composing'&&c.body.composing&&c.body.activity)")
        page.evaluate('window.calls=[]')
        page.clock.fast_forward(24000)
        page.wait_for_function("calls.some(c=>c.path==='/api/composing'&&c.body.composing)")
        self.assertTrue(page.evaluate("calls.filter(c=>c.path==='/api/composing'&&c.body.composing).every(c=>c.body.activity===false)"))
        page.evaluate('window.calls=[]')
        box.fill('Further input')
        page.wait_for_function("calls.some(c=>c.path==='/api/composing'&&c.body.composing&&c.body.activity)")

    def test_busy_allows_voice_and_user_event_flushes_reveal_queue(self):
        from playwright.sync_api import expect
        page=self.open()
        page.evaluate("snapshot={...snapshot,busy:true}")
        page.clock.fast_forward(1500)
        expect(page.locator('.typing-indicator i')).to_have_count(3)
        microphone=page.get_by_title('录音',exact=True)
        microphone.click()
        expect(page.get_by_title('取消录音',exact=True)).to_be_visible()
        page.get_by_title('取消录音',exact=True).click()
        self.assertFalse(page.evaluate("calls.some(c=>c.path==='/api/voice')"))
        box=page.get_by_role('textbox',name='输入给 Peter 的消息')
        box.fill('steer message')
        expect(page.get_by_role('button',name='发送消息')).to_be_enabled()
        page.evaluate("""snapshot={...snapshot,events:[
          {id:1,kind:'assistant',text:'delayed reply',message_id:'a',time:new Date().toISOString()},
          {id:2,kind:'user',text:'steer message',message_id:'b',time:new Date().toISOString()}
        ]}""")
        page.clock.fast_forward(1500)
        first=page.locator('[data-message-id="a"]')
        second=page.locator('[data-message-id="b"]')
        expect(first).to_be_visible()
        expect(second).to_be_visible()
        self.assertLess(first.bounding_box()['y'],second.bounding_box()['y'])
        # A still-busy turn can be stopped and saved bubbles remain visible.
        page.evaluate('window.delayStop=true')
        page.get_by_role('button',name='让 Peter 立刻回复').click()
        page.wait_for_function("() => !!window.releaseStop")
        expect(first).to_be_visible()
        page.evaluate("snapshot={...snapshot,busy:false,events:[]}")
        page.clock.fast_forward(1500)
        expect(page.get_by_role('button',name='发送消息')).to_be_disabled()
        page.evaluate('() => releaseStop()')
        expect(page.get_by_role('button',name='发送消息')).to_be_enabled()
