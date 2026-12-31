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
                if (body?.action === 'read' && window.readFailures > 0) {
                    window.readFailures--;
                    return {ok:false,status:503,data:{ok:false}};
                }
                if(path==='/api/send'&&window.failSend){window.failSend=false;return {ok:false,status:503,data:{error:'fixture refused'}};}
                if(path==='/api/media')return {ok:true,data:{media:{id:body.upload_id}}};
                if(path==='/api/stop'&&window.delayStop)return new Promise(resolve=>window.releaseStop=()=>resolve({ok:true,data:{}}));
                if(path==='/api/message/action'&&body?.action==='delete'&&window.delayDelete){
                    snapshot.message_action_busy=true;
                    return new Promise(resolve=>window.releaseDelete=()=>{
                        snapshot.events.push({id:3,kind:'message_removed',message_id:body.message_id,text:'',time:new Date().toISOString()});
                        snapshot.message_action_busy=false;
                        resolve({ok:true,data:{}});
                    });
                }
                if(path.startsWith('/api/events'))return {ok:true,data:{...snapshot,events:snapshot.events.filter(e=>e.id>Number(new URL(path,location.href).searchParams.get("after")))}};
                if(path.startsWith('/api/chat/search'))return {ok:true,data:{items:window.searchItems||[],more:false}};
                if(path==='/api/chat/translate'){window.translationRequests ||= [];translationRequests.push(body.text);return window.failTranslation?{ok:false,data:{error:"fixture failed translation"}}:{ok:true,data:{translation:"translated "+body.text}};}
                return {ok:true,data:{}};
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

    def test_delete_does_not_flash_reply_dots(self):
        from playwright.sync_api import expect
        page = self.open()
        for width, height in ((1280, 800), (430, 932)):
            with self.subTest(width=width):
                page.set_viewport_size({"width": width, "height": height})
                page.reload()
                page.evaluate("""snapshot.events=[
                    {id:1,kind:'assistant',text:'old reply',message_id:'delete-target',time:new Date().toISOString(),history:true},
                    {id:2,kind:'assistant',text:'keep reply',message_id:'keep-target',time:new Date().toISOString(),history:true}
                ]; window.delayDelete=true;""")
                page.clock.run_for(1000)
                target = page.locator('[data-message-id="delete-target"]')
                target.locator('[data-message-bubble]').click(button='right')
                page.get_by_role('menu').get_by_text('删除', exact=True).click()
                page.get_by_role('alertdialog').get_by_text('删除', exact=True).click()
                page.wait_for_function("() => !!window.releaseDelete")
                page.clock.run_for(2200)
                expect(page.locator('.typing-indicator i')).to_have_count(0)
                expect(page.locator('[data-mode="stop"]')).to_have_count(0)
                page.evaluate('() => releaseDelete()')
                page.clock.run_for(1000)
                expect(target).to_have_count(0)
                expect(page.locator('[data-message-id="keep-target"]')).to_be_visible()
                expect(page.locator('.typing-indicator i')).to_have_count(0)
                page.evaluate("snapshot.busy=true")
                page.clock.run_for(1000)
                expect(page.locator('.typing-indicator i')).to_have_count(3)
                expect(page.locator('[data-mode="stop"]')).to_be_visible()
                page.evaluate("snapshot.busy=false")
                page.clock.run_for(1000)
                expect(page.locator('.typing-indicator i')).to_have_count(0)

    def test_retry_preserves_attachment_chain(self):
        from playwright.sync_api import expect
        page = self.open()
        page.get_by_role('button', name='展开面板').click()
        page.get_by_role('button', name='媒体 / 文件').click()
        page.locator('input[type=file]').set_input_files([
            {'name': 'a.pdf', 'mimeType': 'application/pdf', 'buffer': b'fixture A'},
            {'name': 'b.pdf', 'mimeType': 'application/pdf', 'buffer': b'fixture B'},
        ])
        # Reject the second submission before admission, after accepting the first.
        page.evaluate("""() => { const next=veilDesktop.request; let count=0;
            veilDesktop.request=async(path,body)=>{if(path==='/api/send'&&++count===2)window.failSend=true;
                return next(path,body);}; }""")
        send = page.get_by_role('button', name='发送消息')
        send.click()
        expect(page.get_by_role('button', name='移除 a.pdf')).to_have_count(0)
        expect(page.get_by_role('button', name='移除 b.pdf')).to_be_visible()
        expect(send).to_be_enabled()
        send.click()
        expect(page.get_by_role('button', name='移除 b.pdf')).to_have_count(0)
        bodies = page.evaluate("calls.filter(c=>c.path==='/api/send').map(c=>c.body)")
        self.assertEqual(len(bodies), 3)
        self.assertEqual(bodies[1]['after_media'], bodies[0]['request_id'])
        self.assertEqual(bodies[1], bodies[2])

    def test_retry_uses_current_whisper_callback(self):
        from playwright.sync_api import expect
        page = self.open()
        page.get_by_role('button', name='展开面板').click()
        page.get_by_role('button', name='悄悄话', exact=True).click()
        secret = page.get_by_placeholder('写下悄悄话…')
        submit = page.get_by_role('button', name='折好发送')
        secret.fill(' A ')
        page.evaluate('window.failSend=true')
        submit.click()
        expect(submit).to_be_enabled()
        expect(secret).to_have_value(' A ')
        secret.fill('A')
        submit.click()
        page.get_by_role('button', name='悄悄话', exact=True).click()
        expect(secret).to_have_value('')
        bodies = page.evaluate("calls.filter(c=>c.path==='/api/send').map(c=>c.body)")
        self.assertEqual(bodies[-1], bodies[-2])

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
        # A queued steer remains delivered until processing starts.
        box.fill('')
        expect(page.get_by_role('button',name='发送消息')).to_be_disabled()
        expect(page.locator('.typing-indicator i')).to_have_count(0)
        page.evaluate("snapshot.events.push({id:3,kind:'message_processing',text:'',message_id:'b',time:new Date().toISOString()})")
        page.clock.fast_forward(1500)
        expect(page.locator('.typing-indicator i')).to_have_count(3)
        # A still-busy turn can be stopped and saved bubbles remain visible.
        page.evaluate('window.delayStop=true')
        page.get_by_role('button',name='停止回复').click()
        page.wait_for_function("() => !!window.releaseStop")
        expect(first).to_be_visible()
        page.evaluate("snapshot={...snapshot,busy:false,events:[]}")
        page.clock.fast_forward(1500)
        expect(page.get_by_role('button',name='发送消息')).to_be_disabled()
        box.fill('next draft')
        page.evaluate('() => releaseStop()')
        expect(page.get_by_role('button',name='发送消息')).to_be_enabled()

    def test_hidden_reply_keeps_edit_recall_and_removal_order(self):
        from playwright.sync_api import expect
        page = self.open()
        page.evaluate("""snapshot={...snapshot,busy:true,events:[
             {id:1,kind:'assistant',text:'history',message_id:'history',time:new Date().toISOString(),history:true}
        ]}""")
        page.clock.run_for(1000)
        expect(page.locator('[data-message-id="history"]')).to_be_visible()
        page.evaluate("""snapshot.events.push(
             {id:2,kind:'user',text:'request',message_id:'request',time:new Date().toISOString()},
             {id:3,kind:'assistant',text:'old '.repeat(70),message_id:'edit-hidden',time:new Date().toISOString()},
             {id:4,kind:'assistant',text:'old recall',message_id:'recall-hidden',time:new Date().toISOString(),favorite:true,has_heart:true,reactions:{user:'❤️'}},
             {id:5,kind:'assistant',text:'must never return',message_id:'remove-hidden',time:new Date().toISOString()}
        )""")
        page.clock.run_for(700)
        expect(page.locator('[data-message-id="edit-hidden"]')).to_have_count(0)
        page.evaluate("""snapshot.events.push(
             {id:6,kind:'message_updated',text:'edited while hidden',message_id:'edit-hidden',time:new Date().toISOString(),edited:true},
             {id:7,kind:'message_recalled',text:'[Message recalled]',message_id:'recall-hidden',time:new Date().toISOString()},
             {id:8,kind:'message_removed',text:'',message_id:'remove-hidden',time:new Date().toISOString()}
        )""")
        page.clock.run_for(9000)
        expect(page.locator('[data-message-id="edit-hidden"]')).to_contain_text('edited while hidden')
        expect(page.locator('[data-message-id="recall-hidden"]')).to_contain_text('已撤回这条消息')
        expect(page.locator('[data-message-id="recall-hidden"] [aria-label*=偷看]')).to_have_count(0)
        expect(page.locator('[data-message-id="remove-hidden"]')).to_have_count(0)
        page.evaluate("""snapshot.events.push(
             {id:9,kind:'assistant',text:'old queue after reset',message_id:'reset-hidden',time:new Date().toISOString()},
             {id:10,kind:'reset',text:'',time:new Date().toISOString()}
        )""")
        page.clock.run_for(5000)
        expect(page.locator('[data-message-id]')).to_have_count(0)

    def test_recorder_error_after_start_unlocks_and_allows_retry(self):
        from playwright.sync_api import expect
        page=self.open()
        # Dispatch through the same real recorder object used by the composer.
        page.evaluate("""() => {
            const Native=window.MediaRecorder;
            window.MediaRecorder=class extends Native {
                constructor(...args){super(...args); window.fixtureRecorder=this;}
            };
        }""")
        mic=page.get_by_title('录音', exact=True)
        mic.click()
        expect(page.get_by_title('取消录音',exact=True)).to_be_visible()
        page.evaluate("""fixtureRecorder.dispatchEvent(new Event('error'))""")
        expect(page.locator('.audio-recorder.recording')).to_have_count(0)
        expect(page.get_by_role('textbox',name='输入给 Peter 的消息')).to_be_visible()
        mic.click()
        expect(page.get_by_title('取消录音',exact=True)).to_be_visible()
        page.get_by_title('取消录音',exact=True).click()
        expect(page.locator('.audio-recorder.recording')).to_have_count(0)
        self.assertFalse(page.evaluate("calls.some(c=>c.path==='/api/voice')"))

    def test_translation_retries_after_toggle_and_edited_content(self):
        from playwright.sync_api import expect
        page = self.open()
        page.evaluate("""window.failTranslation=true; snapshot.events=[
             {id:1,kind:'assistant',text:'original fictional sentence',message_id:'t',time:new Date().toISOString(),history:true}
        ]""")
        page.clock.run_for(1500)
        expect(page.locator('[data-message-id="t"]')).to_be_visible()
        toggle=page.get_by_title('双语译文', exact=True)
        toggle.click()
        page.clock.run_for(1000)
        expect(page.get_by_text('fixture failed translation',exact=True)).to_be_visible()
        page.clock.run_for(1000)
        self.assertEqual(page.evaluate('translationRequests'), ['original fictional sentence'])
        page.evaluate('window.failTranslation=false')
        toggle.click()
        toggle.click()
        page.clock.run_for(1000)
        expect(page.get_by_text('translated original fictional sentence',exact=True)).to_be_visible()
        page.evaluate("""snapshot.events.push({id:2,kind:'message_updated',message_id:'t',text:'edited fictional sentence',edited:true,time:new Date().toISOString()})""")
        page.clock.run_for(1500)
        expect(page.get_by_text('translated edited fictional sentence',exact=True)).to_be_visible()
        self.assertEqual(page.evaluate('translationRequests'), ['original fictional sentence','original fictional sentence','edited fictional sentence'])

    def test_translation_refreshes_when_model_selection_changes(self):
        from playwright.sync_api import expect
        page = self.open()
        page.evaluate("""snapshot.models={use:{peter:'chat',translation:'first'},models:[],revision:'one'};
            snapshot.events=[{id:1,kind:'assistant',text:'fictional sentence',message_id:'t',time:new Date().toISOString(),history:true}];""")
        page.clock.run_for(1500)
        page.get_by_title('双语译文', exact=True).click()
        page.clock.run_for(1000)
        expect(page.get_by_text('translated fictional sentence', exact=True)).to_be_visible()
        self.assertEqual(page.evaluate('translationRequests'), ['fictional sentence'])
        page.evaluate("snapshot.models={...snapshot.models,use:{peter:'chat',translation:'second'},revision:'two'}")
        page.clock.run_for(3000)
        expect(page.get_by_text('translated fictional sentence', exact=True)).to_be_visible()
        self.assertEqual(page.evaluate('translationRequests'), ['fictional sentence', 'fictional sentence'])

    def test_translation_ignores_observer_callback_after_message_removed(self):
        from playwright.sync_api import expect
        page = self.open()
        page.evaluate("""window.heldTranslation = []; const NativeObserver = window.IntersectionObserver;
            window.IntersectionObserver = class extends NativeObserver {
                constructor(callback, options) { super(callback, options); this.callback = callback; }
                observe(target) {
                    if (target.dataset.translationText) {
                        heldTranslation.push(() => this.callback([{target, isIntersecting:true}], this));
                        return;
                    }
                    super.observe(target);
                }
            };
            snapshot.events=[{id:1,kind:'assistant',text:'deleted fictional sentence',message_id:'deleted-translation',
              time:new Date().toISOString(),history:true}];""")
        page.clock.run_for(1000)
        page.get_by_title('双语译文', exact=True).click()
        page.clock.run_for(1000)
        self.assertTrue(page.evaluate("heldTranslation.length > 0"))
        page.evaluate("""snapshot.events.push({id:2,kind:'message_removed',message_id:'deleted-translation',
            text:'',time:new Date().toISOString()})""")
        page.clock.run_for(1000)
        expect(page.locator('[data-message-id="deleted-translation"]')).to_have_count(0)
        page.evaluate("heldTranslation.splice(0).forEach(callback => callback())")
        self.assertEqual(page.evaluate('window.translationRequests || []'), [])

    def open_with_visible_messages(self):
        page = self.open()
        page.bring_to_front()
        page.evaluate("""() => {
            document.hasFocus = () => true;
            const NativeObserver = window.IntersectionObserver;
            window.IntersectionObserver=class extends NativeObserver {
                constructor(callback,options){super(callback,options);this.callback=callback;}
                observe(target){
                    if(target.dataset.readMessage){queueMicrotask(()=>this.callback([{target,isIntersecting:true}],this));return;}
                    super.observe(target);
                }
            };
        }""")
        return page

    def test_bookmark_batch_retries_only_the_unfinished_selection(self):
        from playwright.sync_api import expect
        page = self.open()
        page.evaluate("""() => {
            snapshot.events = ['one','two','three'].map((text,i) => ({
                id:i+1,kind:'user',text,message_id:text,time:new Date().toISOString(),history:true
            }));
            const request = veilDesktop.request;
            window.saved = [];
            veilDesktop.request = async (path, body) => {
                if (body?.action !== 'favorite') return request(path, body);
                saved.push(body.message_id);
                if (saved.length === 1) return new Promise(resolve => window.finish = () => resolve({ok:true,data:{}}));
                return saved.length === 2 ? {ok:false,status:409,data:{error:'fixture busy'}} : {ok:true,data:{}};
            };
        }""")
        page.clock.run_for(2000)
        page.get_by_text('one', exact=True).click(button='right')
        page.get_by_text('多选', exact=True).click()
        page.get_by_text('全选', exact=True).click()
        button = page.get_by_role('button', name='批量收藏')
        button.click()
        expect(button).to_be_disabled()
        self.assertEqual(page.evaluate('saved'), ['one'])
        page.evaluate('finish()')
        expect(page.get_by_text('还有 2 条未收藏')).to_be_visible()
        button.click()
        expect(button).to_have_count(0)
        self.assertEqual(page.evaluate('saved'), ['one', 'two', 'two', 'three'])

    def test_search_restarts_on_changed_revision_even_when_total_is_unchanged(self):
        from playwright.sync_api import expect
        page = self.open_with_visible_messages()
        page.evaluate("""() => {
            const request = veilDesktop.request;
            window.offsets = [];
            veilDesktop.request = async (path, body) => {
                if (!path.startsWith('/api/chat/search')) return request(path, body);
                const query = new URL(path, location.href).searchParams;
                const offset = Number(query.get('offset')), limit = Number(query.get('limit') || 30);
                offsets.push(offset);
                const revision = offsets.length === 1 ? 'old' : 'new';
                const items = Array.from({length:60}, (_, i) => ({id:'m'+i, sender:'assistant',
                    text:revision+' row '+i, time:new Date().toISOString()})).slice(offset, offset + limit);
                return {ok:true, data:{revision, items, total:60, more:offset + limit < 60}};
            };
        }""")
        page.get_by_role('button', name='查找聊天记录').click()
        dialog = page.get_by_role('dialog', name='查找聊天记录')
        page.clock.run_for(500)
        expect(dialog).to_contain_text('old row 0')
        dialog.get_by_role('button', name='加载更多').click()
        expect(dialog.locator('article')).to_have_count(60)
        expect(dialog).to_contain_text('new row 0')
        expect(dialog).not_to_contain_text('old row')
        self.assertEqual(page.evaluate('offsets'), [0, 30, 0])

    def test_search_covers_receipts_and_updates_after_edit(self):
        from playwright.sync_api import expect
        page = self.open_with_visible_messages()
        page.evaluate("""window.searchItems=[{id:'one',sender:'assistant',text:'first version',time:new Date().toISOString()}]""")
        page.get_by_role('button', name='查找聊天记录').click()
        dialog = page.get_by_role('dialog', name='查找聊天记录')
        page.clock.run_for(500)
        expect(dialog).to_contain_text('first version')
        page.evaluate("""snapshot.events=[{id:1,kind:'assistant',text:'first version',
            message_id:'one',time:new Date().toISOString(),history:true}]""")
        page.clock.run_for(2000)
        page.evaluate("""searchItems[0].text='new version';
            snapshot.events.push({...snapshot.events[0],id:2,edited:true,text:'new version'})""")
        page.clock.run_for(2000)
        expect(dialog).to_contain_text('new version')
        self.assertFalse(page.evaluate("calls.some(c=>c.body?.action==='read')"))
        page.keyboard.press('Escape')
        expect(dialog).to_have_count(0)
        page.clock.run_for(1000)
        self.assertEqual(page.evaluate("calls.filter(c=>c.body?.action==='read').map(c=>c.body.message_ids)"), [['one']])

    def test_read_receipt_retries_once_while_visible(self):
        page = self.open_with_visible_messages()
        page.evaluate("""
            window.readFailures = 1;
            snapshot.events = [{id:1,kind:'assistant',text:'visible reply',
                message_id:'visible',time:new Date().toISOString(),history:true}];
        """)
        page.clock.run_for(2000)
        page.wait_for_function("() => window.readFailures === 0")
        page.clock.run_for(2000)
        self.assertEqual(page.evaluate("""calls.filter(c => c.body?.action === 'read')
            .map(c => c.body.message_ids)"""), [['visible'], ['visible']])

    def test_read_receipt_observes_replacement_with_same_message_count(self):
        from playwright.sync_api import expect
        page = self.open_with_visible_messages()
        page.evaluate("""snapshot.events=[
            {id:1,kind:'assistant',text:'old fictional reply',message_id:'old-read',time:new Date().toISOString(),history:true}
        ]""")
        page.clock.run_for(2000)
        page.clock.run_for(1000)
        self.assertTrue(page.evaluate("calls.some(c=>c.path==='/api/message/action'&&c.body.action==='read'&&c.body.message_ids.includes('old-read'))"))
        page.evaluate("""snapshot.events.push(
            {id:2,kind:'message_removed',message_id:'old-read',text:'',time:new Date().toISOString()},
            {id:3,kind:'assistant',text:'new fictional reply',message_id:'new-read',time:new Date().toISOString(),history:true})""")
        page.clock.run_for(2000)
        page.clock.run_for(1000)
        expect(page.locator('[data-message-id="old-read"]')).to_have_count(0)
        expect(page.locator('[data-message-id="new-read"]')).to_be_visible()
        self.assertTrue(page.evaluate("calls.some(c=>c.path==='/api/message/action'&&c.body.action==='read'&&c.body.message_ids.includes('new-read'))"))

    def test_jump_to_older_reply_does_not_follow_new_bottom(self):
        from playwright.sync_api import expect
        page=self.open()
        page.evaluate("""snapshot.events=Array.from({length:42},(_,i)=>({id:i+1,kind:i%2?'assistant':'user',text:'Fictional message '+i+' '+('long text '.repeat(12)),message_id:'jump-'+i,time:new Date().toISOString(),history:true}));
          window.searchItems=[{id:'jump-5',sender:'assistant',time:snapshot.events[5].time,text:snapshot.events[5].text}];""")
        page.clock.run_for(1200)
        expect(page.locator('[data-message-id="jump-41"]')).to_be_visible()
        page.get_by_role('button',name='查找聊天记录').click()
        page.get_by_placeholder('搜索关键词、文件名、链接或礼物…').fill('Fictional message 5')
        page.clock.run_for(700)
        page.get_by_role('button',name='定位',exact=True).click()
        page.clock.run_for(1000)
        def near_target():
            return page.evaluate("""() => {const scroll=document.querySelector('[data-chat-scroll]'),r=scroll.getBoundingClientRect(),m=document.querySelector('[data-message-id="jump-5"]').getBoundingClientRect(); return m.top>=r.top-5&&m.bottom<=r.bottom+5&&scroll.scrollHeight-scroll.scrollTop-scroll.clientHeight>500;}""")
        self.assertTrue(near_target())
        page.evaluate("""snapshot.events.push({id:43,kind:'assistant',text:'New bottom',message_id:'jump-new',time:new Date().toISOString()})""")
        page.clock.run_for(2000)
        self.assertTrue(near_target())
