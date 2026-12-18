"""Offline coverage of the real desktop composer handlers during shell changes."""
from pathlib import Path
import shutil
import subprocess
import unittest
from html.parser import HTMLParser

ROOT = Path(__file__).resolve().parents[1]


class ComposerMarkup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tray = None
        self.buttons = set()

    def handle_starttag(self, tag, attributes):
        attributes = dict(attributes)
        if tag == 'section' and attributes.get('id') == 'composer-tray':
            self.tray = attributes
        if tag == 'button' and self.tray is not None and not getattr(self, 'after_tray', False):
            self.buttons.add(attributes.get('id'))

    def handle_endtag(self, tag):
        if tag == 'section' and self.tray is not None:
            self.after_tray = True


class DesktopComposerContract(unittest.TestCase):
    def test_plus_contains_existing_actions(self):
        dom = ComposerMarkup()
        dom.feed((ROOT / 'desktop/chat.html').read_text(encoding='utf-8'))
        self.assertIsNotNone(dom.tray)
        self.assertIn('hidden', dom.tray)
        self.assertTrue({'sticker-button', 'transfer-button', 'gift-button',
                         'image-button'} <= dom.buttons)
        self.assertNotIn('speech-toggle', dom.buttons)

    @unittest.skipUnless(shutil.which('node'), 'offline renderer test requires Node.js')
    def test_a_failed_composing_sync_is_retried_and_never_cached_as_sent(self):
        # P2-1: a dropped /api/composing call must not leave Peter waiting on a stale composing state.
        js = r"""
        const fs = require('node:fs');
        const vm = require('node:vm');
        const assert = require('node:assert/strict');
        const script = fs.readFileSync('desktop/chat.js', 'utf8');
        const vars = script.slice(script.indexOf('let composingState=null'), script.indexOf('function syncComposing()'));
        const functions = script.slice(script.indexOf('function reportComposing'), script.indexOf('let voiceRecorder=null'));
        assert.ok(vars && functions, 'composing state block');
        let attempts = 0;
        const timers = new Map();
        let timerId = 0;
        const ctx = vm.createContext({
          api: async () => { attempts += 1; return {ok: attempts > 1}; },
          Date: { now: () => 1000 },
          setTimeout: (fn, delay) => { timers.set(++timerId, {fn, delay}); return timerId; },
          clearTimeout: id => timers.delete(id),
          syncComposing: () => vm.runInContext('reportComposing(true)', ctx),
        });
        vm.runInContext(vars + '\n' + functions, ctx);
        (async () => {
          ctx.reportComposing(true);
          await Promise.resolve();
          const retries = [...timers.values()].filter(timer => timer.delay === 1000);
          assert.equal(retries.length, 1, 'the failed sync schedules one retry');
          assert.equal(vm.runInContext('composingState', ctx), null);
          retries[0].fn();
          await Promise.resolve();
          assert.equal(attempts, 2, 'the failed sync is retried once');
          ctx.reportComposing(true);
          assert.equal(attempts, 2, 'a confirmed state is not sent again');
          assert.equal(vm.runInContext('composingState', ctx), true);
        })().catch(error => { console.error(error); process.exitCode = 1; });
        """
        result = subprocess.run(['node', '-e', js], cwd=ROOT, capture_output=True,
                                text=True, encoding='utf-8', errors='replace', timeout=15)
        self.assertEqual(result.returncode, 0, (result.stdout or '') + (result.stderr or ''))

    @unittest.skipUnless(shutil.which('node'), 'offline renderer test requires Node.js')
    def test_photo_send_keeps_the_first_payload_and_skips_cancelled_photos(self):
        # P2-1: a retry resends the exact first payload, and a photo she cancels while the batch is
        # sending is never uploaded; the caption still goes with the last photo actually sent.
        js = r"""
        const fs = require('node:fs');
        const vm = require('node:vm');
        const assert = require('node:assert/strict');
        const script = fs.readFileSync('desktop/chat.js', 'utf8');
        const start = script.indexOf('async function send(text)');
        const end = script.indexOf("$('new-chat').onclick=", start);
        assert.ok(start >= 0 && end > start, 'send()');
        const posts = [], receipts = [], errors = [], errorIds = [], responses = [], origins = [];
        let uuid = 0;
        const photo = key => ({file: {}, url: '', media: null, mime: 'image/jpeg', key});
        const ctx = vm.createContext({
          crypto: {randomUUID: () => 'fx' + (++uuid)},
          newMessageId: () => 'fx' + (++uuid),
          api: async (path, body) => {
            if (path.startsWith('/api/events?photo_receipt=')) {
              assert.equal(body, undefined, 'receipt lookup is read-only');
              receipts.push(decodeURIComponent(path.split('=')[1]));
              return {ok: true, status: 200, json: async () => ({photo_receipt: 'unconfirmed'})};
            }
            assert.equal(path, '/api/send');
            posts.push({path, body});
            const next = responses.shift() || {ok: true};
            if (next instanceof Error) throw next;
            if (next.error) return {ok: false, status: next.status || 409, json: async () => next};
            return {ok: true, status: 200, json: async () => next};
          },
          rememberBubbleOrigin: (id, source) => origins.push({id, source}),
          pendingTextBubbles: new Map(),
          findMessageBubble: () => null,
          takePendingText(id) {
            const bubble = ctx.pendingTextBubbles.get(id);
            ctx.pendingTextBubbles.delete(id);
            return bubble;
          },
          flushRevealQueue() {}, syncMessageReceipt() {},
          scrollIfFollowing: action => action(),
          renderBubbleWithMotion: (_event, render) => render(),
          add: (kind, message, _a, _b, _c, _d, id) => {
            if (kind === 'error') { errors.push(message); errorIds.push(id); }
            return {remove() {}};
          },
          resizeBox() {}, clearQuote() {}, renderImagePreviews() {}, syncComposing() {},
          window: {}, draftActive: false,
          imageFile: {value: ''}, imagePreview: {hidden: false}, composer: {classList: {remove() {}}},
          log: {scrollTop: 0, scrollHeight: 0},
          busy: false, stopping: false, stopped: false, sending: false, choosingImage: false, voiceSending: false, stopReplyInFlight: false,
          speechIsActive: () => false, setBusy() {},
          sessionStorage: {removeItem() {}}, speechDraftKey: 'draft', speechDraftActive: false,
          draftRequests: new Map(), pendingQuote: null, box: {value: ''},
          selectedImages: [],
        });
        vm.runInContext(fs.readFileSync('desktop/chat-photos.js', 'utf8'), ctx);
        ctx.refreshPhotoStack = ctx.renderImagePreviews = () => {};
        ctx.uploadImage = async image => {
          if (image.key === 'b') ctx.selectedImages = ctx.selectedImages.filter(item => item.key !== 'c');
          return image.media ||= {id: 'media-' + image.key};
        };
        vm.runInContext(script.slice(start, end), ctx);
        (async () => {
          const first = photo('a');
          ctx.selectedImages = [first];
          ctx.box.value = 'look at this';
          ctx.choosingImage = true;
          await vm.runInContext('send()', ctx);
          assert.equal(posts.length, 0, 'do not send a partially prepared photo batch');
          ctx.choosingImage = false;
          responses.push(new Error('network timeout'));
          await vm.runInContext('send()', ctx);
          assert.equal(posts.length, 1, 'the network-lost attempt only posted once');
          assert.deepEqual(receipts, [posts[0].body.request_id], 'look up the exact admitted photo');
          assert.equal(ctx.selectedImages.length, 1, 'the photo stays in the tray for a retry');
          assert.equal(first.status, '等待收回执');
          assert.deepEqual(errors, [], 'an unconfirmed receipt must not show a red send error');
          responses.push({ok: true});
          await vm.runInContext('send()', ctx);
          assert.equal(posts.length, 2, 'the retry submitted the photo');
          assert.deepEqual(posts[1].body, posts[0].body, 'network retry must resend the first full payload');
          assert.equal(posts[0].body.text, 'look at this');
          assert.match(posts[0].body.request_id, /^photo-[a-z0-9-]+_[a-z0-9-]+$/);
          assert.deepEqual(origins, posts.map(post => ({id: post.body.request_id, source: ctx.box})));
          assert.equal(ctx.selectedImages.length, 0, 'the photo left the tray after it was accepted');

          posts.length = 0; errors.length = 0; responses.length = 0;
          const rejected = photo('r1');
          ctx.selectedImages = [rejected];
          ctx.box.value = 'old caption';
          responses.push({error: 'media_storage', status: 500, message: '（磁盘满了）'});
          await vm.runInContext('send()', ctx);
          assert.ok(errors.some(message => message.includes('消息没存上') && message.includes('磁盘满了')));
          assert.deepEqual(errorIds, [posts[0].body.request_id], 'real failures retain their photo request ID');
          const extra = photo('r2');
          ctx.selectedImages.push(extra);
          ctx.box.value = 'new caption';
          await vm.runInContext('send()', ctx);
          assert.deepEqual(posts.slice(1).map(item => item.body.text), ['[图片]', 'new caption']);

          posts.length = 0; errors.length = 0; responses.length = 0;
          const one = photo('b'), two = photo('c'), three = photo('d');
          ctx.selectedImages = [one, two, three];
          ctx.box.value = 'look at both';
          await vm.runInContext('send()', ctx);
          assert.deepEqual(posts.map(item => item.body.text), ['[图片]', 'look at both']);
          assert.equal(posts.length, 2, 'the cancelled photo was never uploaded or submitted');
          assert.equal(ctx.selectedImages.length, 0);
          assert.equal(ctx.box.value, '', 'the caption sent with the last photo clears the draft');
        })().catch(error => { console.error(error); process.exitCode = 1; });
        """
        result = subprocess.run(['node', '-e', js], cwd=ROOT, capture_output=True,
                                text=True, encoding='utf-8', errors='replace', timeout=15)
        self.assertEqual(result.returncode, 0, (result.stdout or '') + (result.stderr or ''))

    @unittest.skipUnless(shutil.which('node'), 'offline renderer test requires Node.js')
    def test_existing_actions_dispatch_in_offline_composer(self):
        # Execute renderer-owned handlers, but stub native UI, microphone, and HTTP.
        # This does not assert CSS layout or invoke a backend.
        js = r"""
        const fs = require('node:fs');
        const vm = require('node:vm');
        const assert = require('node:assert/strict');
        const script = fs.readFileSync('desktop/chat.js', 'utf8');
        const section = (start, end, source = script) => {
          const offset = source.indexOf(start);
          assert.notEqual(offset, -1, start);
          const finish = source.indexOf(end, offset);
          assert.ok(finish > offset, end);
          return source.slice(offset, finish);
        };
        const nodes = new Map();
        const node = id => {
          if (!nodes.has(id)) nodes.set(id, {
            value: '', hidden: true, attributes: {}, events: {},
            classList: {toggle() {}},
            setAttribute(key, value) { this.attributes[key] = value; },
            addEventListener(key, fn) { this.events[key] = fn; },
            showModal() { this.open = true; }, close() { this.open = false; },
            focus() { this.focused = true; }, click() { this.clicked = true; },
            contains(target) { return target === this; },
          });
          return nodes.get(id);
        };
        const posts = [];
        const fakeImage = { name: 'fixture.png' };
        const ctx = vm.createContext({
          composerPanel: null,
          $: node, box: node('box'), imageFile: node('image-file'),
          log: node('log'), imageButton: node('image-button'),
          stickerButton: node('sticker-button'), stickerManage: false,
          document: node('document'), ResizeObserver: class { observe() {} },
          window: {addEventListener() {}},
          crypto: { randomUUID: () => 'fixture-id-123' },
          chooseImages: files => assert.deepEqual([...files], [fakeImage]),
          syncComposing: () => {}, setBusy() {}, busy: false,
          speechRecorder: null, speechPermissionPending: false,
          startSpeech: () => { ctx.speechRecorder = {}; },
          stopSpeech: cancel => { ctx.speechRecorder = null; ctx.speechPermissionPending = false; ctx.cancel = cancel; },
          openStickerPanel: () => vm.runInContext('setComposerPanel("stickers")', ctx),
          closeStickerPanel: () => vm.runInContext('setComposerPanel(null)', ctx),
          api: async (path, payload) => { posts.push([path, payload]); return {ok: true, json: async () => ({ok: true})}; },
        });
        vm.runInContext([
          section('const composerMore=', "col.addEventListener('click'"),
          section('imageButton.onclick=', "['dragenter','dragover']"),
          section('stickerButton.onclick=', "$('sticker-manage').onclick",
                  fs.readFileSync('desktop/chat-bubbles.js', 'utf8')),
        ].join('\n'), ctx);
        const tap = id => node(id).onclick({ stopPropagation() {} });
        const tray = node('composer-tray');
        const stickers = node('sticker-panel');
        const modal = node('virtual-card-dialog');
        const plus = node('composer-more');
        (async () => {
          tap('composer-more');
          assert.equal(tray.hidden, false);
          assert.equal(plus.attributes['aria-expanded'], 'true');
          node('box').events.focus();
          assert.equal(tray.hidden, true);
          assert.equal(plus.attributes['aria-expanded'], 'false');
          tap('composer-more'); tap('sticker-button');
          assert.equal(stickers.hidden, false);
          assert.equal(tray.hidden, true);
          node('document').events.click({ target: node('outside') });
          assert.equal(stickers.hidden, true);
          tap('composer-more'); tap('image-button');
          assert.equal(node('image-file').clicked, true);
          node('image-file').files = [fakeImage];
          node('image-file').onchange();
          assert.equal(tray.hidden, true);
          tap('transfer-button');
          assert.ok(modal.open);
          assert.ok(node('virtual-card-amount').required);
          node('virtual-card-amount').value = ' 2.50 ';
          await node('virtual-card-form').onsubmit({ preventDefault() {} });
          assert.equal(modal.open, false);
          tap('composer-more'); tap('gift-button');
          assert.ok(modal.open);
          assert.equal(node('virtual-card-amount').required, false);
          assert.ok(node('virtual-card-content').required);
          node('virtual-card-content').value = 'fixture gift';
          await node('virtual-card-form').onsubmit({ preventDefault() {} });
          assert.equal(modal.open, false);
          assert.deepEqual(posts.map(([path, payload]) => [path, payload.action]), [
            ['/api/message/action', 'create_transfer'], ['/api/message/action', 'create_gift'],
          ]);
          assert.equal(posts[0][1].card.amount, '2.50');
          assert.equal(posts[1][1].card.content, 'fixture gift');
        })().catch(error => { console.error(error); process.exitCode = 1; });
        """
        result = subprocess.run(['node', '-e', js], cwd=ROOT, capture_output=True,
                                text=True, encoding='utf-8', errors='replace', timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which('node'), 'offline renderer test requires Node.js')
    def test_composing_tracks_active_media_not_idle_plus_or_detached_windows(self):
        js = r"""
        const fs = require('node:fs');
        const vm = require('node:vm');
        const assert = require('node:assert/strict');
        const script = fs.readFileSync('desktop/chat.js', 'utf8');
        const vars = script.slice(script.indexOf('const canSyncComposing='), script.indexOf('let voiceRecorder=null'));

        // 1. Detached non-chat window must never send /api/composing.
        const detachedPosts = [];
        const detachedCtx = vm.createContext({
          detachedView: 'activity',
          canLoadChatMedia: false,
          crypto: { randomUUID: () => 'win-detached' },
          composerPanel: 'plus',
          selectedImages: [], imageUploading: false, choosingImage: false, pickerOpen: false,
          voiceRecorder: null, voicePermissionPending: false, voiceSending: false,
          speechIsActive: () => false,
          api: async (path, body) => { detachedPosts.push({path, body}); return {ok: true}; },
          setTimeout, clearTimeout, Date,
        });
        vm.runInContext(vars, detachedCtx);
        detachedCtx.syncComposing();
        detachedCtx.reportComposing(false);
        assert.equal(detachedPosts.length, 0, 'detached non-chat window must not push composing');

        // 2. Main chat window tracks plus panel and heartbeats past 25s.
        const mainPosts = [];
        let fakeNow = 1000;
        const timers = [];
        const mainCtx = vm.createContext({
          detachedView: null,
          canLoadChatMedia: true,
          crypto: { randomUUID: () => 'win-main' },
          composerPanel: null,
          selectedImages: [], imageUploading: false, choosingImage: false, pickerOpen: false,
          voiceRecorder: null, voicePermissionPending: false, voiceSending: false,
          speechState: 'idle',
          speechIsActive: () => mainCtx.speechState === 'listening' || mainCtx.speechState === 'processing',
          api: async (path, body) => { mainPosts.push({path, body}); return {ok: true}; },
          setTimeout: (fn, delay) => { const id = timers.length + 1; timers.push({id, fn, delay, cleared: false}); return id; },
          clearTimeout: id => { const t = timers.find(item => item.id === id); if (t) t.cleared = true; },
          Date: { now: () => fakeNow },
        });
        vm.runInContext(vars, mainCtx);
        mainCtx.composerPanel = 'plus';
        mainCtx.syncComposing();
        assert.deepEqual(mainPosts.map(post => post.body.composing), [false]);
        assert.equal(timers.length, 0, 'idle + menu does not renew composing');

        vm.runInContext('pickerOpen = true;', mainCtx);
        mainCtx.syncComposing();
        assert.equal(mainPosts.at(-1).body.composing, true);
        assert.equal(mainPosts.at(-1).body.client_id, 'win-main');

        // Heartbeat fires after 25s and renews composing: true with monotonic seq.
        fakeNow += 26000;
        mainCtx.syncComposing();
        assert.equal(mainPosts.filter(p => p.body.composing === true).length, 2);
        assert.ok(mainPosts[2].body.seq > mainPosts[1].body.seq, 'seq increases monotonically');

        // Even if composingState was cleared to null after failed syncs, active heartbeat timer re-syncs from UI state.
        const activeHeartbeat = timers.findLast(t => !t.cleared && t.delay === 25000);
        assert.ok(activeHeartbeat, 'heartbeat timer is scheduled');
        vm.runInContext('composingState = null;', mainCtx);
        activeHeartbeat.fn();
        assert.equal(mainPosts.filter(p => p.body.composing === true).length, 3);

        mainCtx.composerPanel = null;
        vm.runInContext('pickerOpen = false;', mainCtx);
        mainCtx.syncComposing();
        // Getting permission and starting the recorder are one uninterrupted expression.
        const voiceScript = fs.readFileSync('desktop/chat-voice.js', 'utf8');
        const voice = voiceScript.slice(voiceScript.indexOf('async function startVoice('),
                                   voiceScript.indexOf('async function uploadVoice('));
        const finish = voiceScript.slice(voiceScript.indexOf('async function finishVoice('),
                                    voiceScript.indexOf('async function retryVoice('));
        const stream = { getTracks: () => [{ stop() {} }] };
        const controls = {};
        Object.assign(mainCtx, {
          voiceRecorder: null, voicePermissionPending: false, voiceSending: false,
          sending: false, stopping: false, stopped: false, busy: true,
          voiceCancelled: false, voiceChunks: [], voiceStream: null, voiceStarted: 0, voiceTimer: null,
          navigator: { mediaDevices: { getUserMedia: async () => stream } },
          MediaRecorder: class {
            start() { this.state = 'recording'; }
            stop() { this.state = 'inactive'; return this.onstop(); }
          },
          voiceMime: () => '', voiceHold: { dataset: {}, setAttribute() {} },
          $: id => controls[id] ??= {}, window: { veilIcon: () => '' },
          setBusy() {}, resetVoiceButton() {}, stopVoiceTracks() {}, add() {},
          setInterval: () => 1,
        });
        vm.runInContext(voice + finish, mainCtx);
        (async () => {
          const start = mainPosts.length;
          await mainCtx.startVoice();
          assert.equal(mainCtx.voiceRecorder.state, 'recording');
          assert.deepEqual(mainPosts.slice(start).map(post => post.body.composing), [true]);
          mainCtx.stopVoice(true);
          assert.equal(mainPosts.at(-1).body.composing, false, 'cancelling releases the wait');
        })().catch(error => { console.error(error); process.exitCode = 1; });
        """
        result = subprocess.run(['node', '-e', js], cwd=ROOT, capture_output=True,
                                text=True, encoding='utf-8', errors='replace', timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which('node'), 'offline renderer test requires Node.js')
    def test_busy_allows_voice_and_user_event_flushes_reveal_queue(self):
        js = r"""
        const fs = require('node:fs');
        const vm = require('node:vm');
        const assert = require('node:assert/strict');
        const script = fs.readFileSync('desktop/chat.js', 'utf8');
        const voiceScript = fs.readFileSync('desktop/chat-voice.js', 'utf8');
        const section = (start, end, source = script) => {
          const offset = source.indexOf(start);
          assert.notEqual(offset, -1, start);
          const finish = source.indexOf(end, offset);
          assert.ok(finish > offset, end);
          return source.slice(offset, finish);
        };

        const rendered = [], prefetched = [];
        let typingRemoved = false;
        const col = {
          appendChild() {},
        };
        const timers = [];
        const now = Date.parse('2026-01-01T12:00:00Z');
        let micCalls = 0;
        const replyButton={dataset:{},setAttribute(){}};
        const mutationButton = { disabled: false };
        const ctx = vm.createContext({
          revealQueue: [], revealTimer: null, roundStartedAt: now, roundHasReply: false,
          displayedEventIds: new Set(), displayedErrorRequests: new Set(), awaitingImages: new Map(),
          messageReceipt: null, replyDotsReady: () => true,
          messageActionLayer: { querySelectorAll(selector) {
            assert.equal(selector, '[data-requires-idle]');
            return [mutationButton];
          } },
          busy: true, transcribingVoice: false, stopping: false, stopped: false, typing: null, stopReplyPending: false, stopReplyInFlight: false,
          sending: false, voiceSending: false, voiceRecorder: null, voicePermissionPending: false,
          speechRecorder: null, speechPermissionPending: false, speechState: 'idle',
          speechCancelled: false, speechSession: null, speechDraftActive: false,
          sendBtn: { disabled: false, dataset: {}, setAttribute() {} },
          window: { veilIcon: name => name },
          scrollIfFollowing: action => action(),
          voiceHold: { disabled: false, dataset: {}, setAttribute() {}, title: '', innerHTML: '' },
          box: { value: '' }, selectedImages: [], choosingImage: false,
          col,
          $: id => id==='request-reply'?replyButton:null,
          document: {
            createElement() {
              return {
                id: '', innerHTML: '', dataset: {}, setAttribute() {},
                append(...children) { this.children=children; this.lastElementChild = children.at(-1); },
                appendChild() {},
                remove() { typingRemoved = true; },
              };
            },
          },
          navigator: { mediaDevices: { getUserMedia: async () => { micCalls += 1; throw new Error('stop-here'); } } },
          MediaRecorder: function() {},
          speechIsActive: () => ctx.speechState === 'listening' || ctx.speechState === 'processing' || !!ctx.speechRecorder || ctx.speechPermissionPending,
          bubbleDelay: () => 2400,
          prefetchLiveBubble: e => prefetched.push(e.id),
          showEvent: e => rendered.push({ id: e.id, kind: e.kind, text: e.text }),
          add: () => {},
          syncComposing: () => {},
          saveSpeechDraft: () => {},
          setSpeechStatus: s => { ctx.speechState = s; },
          stopSpeechTracks: () => {},
          stopVoiceTracks: () => {},
          resetVoiceButton: () => {},
          api: async () => ({ ok: true }),
          setTimeout: (fn, delay) => { const id = timers.length + 1; timers.push({ id, fn, delay, cleared: false }); return id; },
          clearTimeout: id => { const t = timers.find(item => item.id === id); if (t) t.cleared = true; },
          Date: { now: () => now, parse: Date.parse }, console,
        });
        vm.runInContext([
          section('function applyRevealedEvent(', 'function add('),
          fs.readFileSync('desktop/chat-bubbles.js', 'utf8').slice(fs.readFileSync('desktop/chat-bubbles.js', 'utf8').indexOf('function phoneComposerOpen(')).split('let messageActionLayer=')[0],
          voiceScript.slice(voiceScript.indexOf('async function startVoice('), voiceScript.indexOf('function stopVoice(')),
        ].join('\n'), ctx);

        (async () => {
          // 1. User event must flush pending assistant revealQueue immediately and render in order.
          ctx.receiveEvent({ id: 1, kind: 'assistant', text: 'delayed reply' }, false);
          assert.equal(ctx.revealQueue.length, 1);
          assert.deepEqual(prefetched,[1]);
          assert.equal(rendered.length, 0);

          // Busy + revealQueue must NOT disable voiceHold or block startVoice.
          ctx.setBusy(true);
          assert.equal(mutationButton.disabled, true, 'message changes wait until idle');
          assert.equal(ctx.voiceHold.disabled, false, 'voiceHold stays enabled while busy');
          assert.equal(ctx.sendBtn.dataset.mode, 'stop');
          assert.equal(ctx.typing.className, 'msg assistant');
          assert.equal(ctx.typing.children[1].className, 'typing-indicator');
          assert.equal(ctx.typing.children.length,2,'no stop button in the transcript');
          assert.equal(replyButton.dataset.mode,'request');
          ctx.box.value = 'second line while Peter replies';
          ctx.setBusy(true);
          assert.equal(ctx.sendBtn.dataset.mode, 'send');
          assert.equal(ctx.sendBtn.disabled, false);
          assert.equal(replyButton.dataset.mode,'stop','stop moves beside the still-active send button');
          ctx.box.value = '';
          ctx.selectedImages.push({});
          ctx.choosingImage = true;
          ctx.setBusy(true);
          assert.equal(ctx.sendBtn.disabled, true);
          ctx.choosingImage = false;
          ctx.setBusy(true);
          assert.equal(ctx.sendBtn.disabled, false);
          assert.equal(ctx.sendBtn.dataset.mode, 'send');
          ctx.selectedImages.pop();
          ctx.setBusy(true);
          assert.equal(ctx.sendBtn.dataset.mode, 'stop');
          await ctx.startVoice();
          assert.equal(micCalls, 1, 'startVoice proceeds while busy');

          ctx.receiveEvent({ id: 2, kind: 'user', text: 'steer message', time: new Date(now).toISOString() }, false);
          assert.equal(ctx.revealQueue.length, 0);
          assert.deepEqual(rendered.map(r => r.text), ['delayed reply', 'steer message']);

          // 2. The composer control reveals queued bubbles immediately without making a stop request.
          rendered.length = 0;
          ctx.receiveEvent({ id: 3, kind: 'assistant', text: 'queued tail' }, false);
          ctx.setBusy(false);
          assert.equal(mutationButton.disabled, false, 'message changes return when idle');
          assert.equal(ctx.sendBtn.dataset.mode, 'stop');
          await ctx.stopTurn();
          assert.equal(ctx.sendBtn.dataset.mode, 'send');
          assert.equal(ctx.revealQueue.length, 0);
          assert.deepEqual(rendered.map(r => r.text), ['queued tail']);
          assert.equal(typingRemoved, true);

          // A delayed stop POST must finish before a new send can be started.
          let stopReply;
          ctx.api=()=>new Promise(resolve=>{stopReply=resolve});
          ctx.setBusy(true);
          ctx.receiveEvent({ id: 4, kind: 'assistant', text: 'saved bubble' }, false);
          rendered.length = 0;
          const waiting=ctx.stopTurn();
          assert.equal(rendered.length,0,'an active stop is not Fast Forward');
          assert.equal(ctx.revealQueue.length,1);
          ctx.setBusy(false);
          assert.equal(ctx.sendBtn.disabled,true);
          stopReply({ok:true});
          await waiting;
          assert.equal(ctx.sendBtn.disabled,false);
        })().catch(error => { console.error(error); process.exitCode = 1; });
        """
        result = subprocess.run(['node', '-e', js], cwd=ROOT, capture_output=True,
                                text=True, encoding='utf-8', errors='replace', timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
