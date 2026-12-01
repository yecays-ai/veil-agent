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
                         'image-button', 'speech-toggle'} <= dom.buttons)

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
        const ctx = vm.createContext({
          api: async () => { attempts += 1; return attempts === 1 ? {ok: false} : {ok: true}; },
          setTimeout: (fn, delay) => setTimeout(fn, delay),
          syncComposing: () => vm.runInContext('reportComposing(true)', ctx),
        });
        vm.runInContext(vars + '\n' + functions, ctx);
        ctx.reportComposing(true);
        setTimeout(() => {
          try {
            assert.equal(attempts, 2, 'the failed sync is retried once');
            ctx.reportComposing(true);
            setTimeout(() => {
              try {
                assert.equal(attempts, 2, 'a confirmed state is not sent again');
                assert.equal(vm.runInContext('composingState', ctx), true);
              } catch (error) { console.error(error); process.exitCode = 1; }
            }, 50);
          } catch (error) { console.error(error); process.exitCode = 1; }
        }, 1200);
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
        const start = script.indexOf('async function sendOneImage(');
        assert.notEqual(start, -1, 'sendOneImage');
        const end = script.indexOf("$('new-chat').onclick=", start);
        assert.ok(end > start, 'send()');
        const posts = [], errors = [], responses = [];
        let uuid = 0;
        const photo = key => ({file: {}, url: '', media: null, mime: 'image/jpeg', key});
        const ctx = vm.createContext({
          crypto: {randomUUID: () => 'fx' + (++uuid)},
          api: async (path, body) => {
            posts.push({path, body});
            const next = responses.shift() || {ok: true};
            if (next instanceof Error) throw next;
            if (next.error) return {ok: false, status: next.status || 409, json: async () => next};
            return {ok: true, status: 200, json: async () => next};
          },
          uploadImage: async image => {
            if (image.key === 'b') ctx.selectedImages = ctx.selectedImages.filter(item => item.key !== 'c');
            if (!image.media) image.media = {id: 'media-' + image.key};
            return image.media;
          },
          awaitingImages: new Map(),
          add: (kind, message) => errors.push(message || kind),
          resizeBox() {}, reportTyping() {}, clearQuote() {}, renderImagePreviews() {}, syncComposing() {},
          imageFile: {value: ''}, imagePreview: {hidden: false}, composer: {classList: {remove() {}}},
          log: {scrollTop: 0, scrollHeight: 0},
          busy: false, stopping: false, stopped: false, sending: false, voiceSending: false,
          speechIsActive: () => false, setBusy() {},
          sessionStorage: {removeItem() {}}, speechDraftKey: 'draft', speechDraftActive: false,
          draftRequests: new Map(), pendingQuote: null, box: {value: ''},
          selectedImages: [],
        });
        vm.runInContext(script.slice(start, end), ctx);
        (async () => {
          const first = photo('a');
          ctx.selectedImages = [first];
          ctx.box.value = 'look at this';
          responses.push(new Error('network timeout'));
          await vm.runInContext('send()', ctx);
          assert.equal(posts.length, 1, 'the network-lost attempt was posted');
          assert.equal(ctx.selectedImages.length, 1, 'the photo stays in the tray for a retry');
          responses.push({ok: true});
          await vm.runInContext('send()', ctx);
          assert.equal(posts.length, 2, 'the retry submitted the photo');
          assert.deepEqual(posts[1].body, posts[0].body, 'network retry must resend the first full payload');
          assert.equal(posts[0].body.text, 'look at this');
          assert.ok(posts[0].body.request_id.startsWith('image-'));
          assert.equal(ctx.selectedImages.length, 0, 'the photo left the tray after it was accepted');
          assert.ok(errors.some(message => message.includes('网络未确认')));

          posts.length = 0; errors.length = 0; responses.length = 0;
          const rejected = photo('r1');
          ctx.selectedImages = [rejected];
          ctx.box.value = 'old caption';
          responses.push({error: 'media_storage', status: 500, message: '（磁盘满了）'});
          await vm.runInContext('send()', ctx);
          assert.ok(errors.some(message => message.includes('消息没存上') && message.includes('磁盘满了')));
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
        const section = (start, end) => {
          const offset = script.indexOf(start);
          assert.notEqual(offset, -1, start);
          const finish = script.indexOf(end, offset);
          assert.ok(finish > offset, end);
          return script.slice(offset, finish);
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
          $: node, box: node('box'), imageFile: node('image-file'),
          log: node('log'), imageButton: node('image-button'), speechButton: node('speech-toggle'),
          stickerButton: node('sticker-button'), stickerManage: false,
          document: node('document'), ResizeObserver: class { observe() {} },
          window: {addEventListener() {}},
          crypto: { randomUUID: () => 'fixture-id-123' },
          chooseImages: files => assert.deepEqual([...files], [fakeImage]),
          syncComposing: () => {},
          speechRecorder: null, speechPermissionPending: false,
          startSpeech: () => { ctx.speechRecorder = {}; },
          stopSpeech: cancel => { ctx.speechRecorder = null; ctx.speechPermissionPending = false; ctx.cancel = cancel; },
          openStickerPanel: () => vm.runInContext('setComposerPanel("stickers")', ctx),
          closeStickerPanel: () => vm.runInContext('setComposerPanel(null)', ctx),
          api: async (path, payload) => { posts.push([path, payload]); return {ok: true, json: async () => ({ok: true})}; },
        });
        vm.runInContext([
          section('const composerMore=', "document.querySelectorAll('[data-cmd="),
          section('imageButton.onclick=', "['dragenter','dragover']"),
          section('speechButton.onclick=', "window.addEventListener('pagehide'"),
          section('stickerButton.onclick=', "$('sticker-manage').onclick"),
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
          tap('composer-more'); tap('speech-toggle');
          assert.ok(ctx.speechRecorder);
          tap('speech-toggle');
          assert.equal(ctx.cancel, false);
          ctx.speechPermissionPending = true;
          tap('speech-toggle');
          assert.equal(ctx.cancel, true);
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
