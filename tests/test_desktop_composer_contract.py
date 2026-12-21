"""Offline coverage of the real desktop composer handlers during shell changes."""
from pathlib import Path
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DesktopComposerContract(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'offline renderer test requires Node.js')
    def test_composing_tracks_media_without_retry_timers(self):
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
        let fakeNow = 1000, failNext = false;
        const timers = [];
        const mainCtx = vm.createContext({
          detachedView: null,
          document: {hidden: false}, window: {},
          canLoadChatMedia: true,
          crypto: { randomUUID: () => 'win-main' },
          composerPanel: null,
          selectedImages: [], imageUploading: false, choosingImage: false, pickerOpen: false,
          voiceRecorder: null, voicePermissionPending: false, voiceSending: false,
          speechState: 'idle',
          speechIsActive: () => mainCtx.speechState === 'listening' || mainCtx.speechState === 'processing',
          api: async (path, body) => {
            mainPosts.push({path, body});
            const ok = !failNext;
            failNext = false;
            return {ok};
          },
          setTimeout: (fn, delay) => { const id = timers.length + 1; timers.push({id, fn, delay, cleared: false}); return id; },
          clearTimeout: id => { const t = timers.find(item => item.id === id); if (t) t.cleared = true; },
          Date: { now: () => fakeNow },
        });
        vm.runInContext(vars, mainCtx);
        vm.runInContext("composerPanel = 'plus';", mainCtx);
        mainCtx.syncComposing();
        assert.deepEqual(mainPosts.map(post => post.body.composing), [true]);
        vm.runInContext('composerPanel = null;', mainCtx);
        mainCtx.syncComposing();
        assert.equal(mainPosts.at(-1).body.composing, false);
        mainPosts.length=0;

        vm.runInContext('pickerOpen = true;', mainCtx);
        mainCtx.syncComposing();
        assert.equal(mainPosts.at(-1).body.composing, true);
        assert.equal(mainPosts.at(-1).body.client_id, 'win-main');

        // Heartbeat fires after 25s and renews composing: true.
        fakeNow += 26000;
        mainCtx.syncComposing();
        assert.equal(mainPosts.filter(p => p.body.composing === true).length, 2);

        // Even if composingState was cleared to null after failed syncs, active heartbeat timer re-syncs from UI state.
        const activeHeartbeat = timers.findLast(t => !t.cleared && t.delay === 25000);
        assert.ok(activeHeartbeat, 'heartbeat timer is scheduled');
        vm.runInContext('composingState = null;', mainCtx);
        activeHeartbeat.fn();
        assert.equal(mainPosts.filter(p => p.body.composing === true).length, 3);

        mainCtx.composerPanel = null;
        vm.runInContext('pickerOpen = false;', mainCtx);
        mainCtx.syncComposing();
        vm.runInContext("composerPanel = 'stickers';", mainCtx);
        mainCtx.syncComposing();
        assert.equal(mainPosts.at(-1).body.composing, true);
        vm.runInContext("composerPanel = null; imeActive = true;", mainCtx);
        mainCtx.syncComposing();
        assert.equal(mainPosts.at(-1).body.composing, true, 'IME holds while value is empty');
        vm.runInContext('imeActive = false; draftActive = true;', mainCtx);
        fakeNow += 26000;
        mainCtx.syncComposing();
        assert.equal(mainPosts.at(-1).body.composing, true, 'active draft renews without keystrokes');
        vm.runInContext('draftActive = false;', mainCtx);
        mainCtx.syncComposing();
        assert.equal(mainPosts.at(-1).body.composing, false);
        let keyboardOpen = true;
        mainCtx.window.veilMobile = {isEditingDraft:()=>keyboardOpen};
        mainCtx.syncComposing();
        assert.equal(mainPosts.at(-1).body.composing, true, 'open iPhone keyboard holds even with an empty draft');
        keyboardOpen = false;
        mainCtx.syncComposing();
        assert.equal(mainPosts.at(-1).body.composing, false, 'actual iPhone dismissal releases the wait');
        delete mainCtx.window.veilMobile;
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

          failNext = true;
          vm.runInContext('draftActive = true;', mainCtx);
          mainCtx.syncComposing();
          await Promise.resolve();
          assert.equal(vm.runInContext('composingState', mainCtx), null, 'failed state was not delivered');
          assert.equal(timers.filter(timer => !timer.cleared && timer.delay === 1000).length, 0, 'best-effort presence does not schedule retry timers');
          const count = mainPosts.length;
          mainCtx.syncComposing();
          await Promise.resolve();
          assert.equal(mainPosts.length, count + 1);
          assert.equal(mainPosts.at(-1).body.composing, true);
          mainCtx.syncComposing();
          assert.equal(mainPosts.length, count + 1, 'a successful delivery is not sent again');
          assert.deepEqual(mainPosts.map(p => p.body.seq), mainPosts.map((_, i) => mainPosts[0].body.seq + i));
        })().catch(error => { console.error(error); process.exitCode = 1; });
        """
        result = subprocess.run(['node', '-e', js], cwd=ROOT, capture_output=True,
                                text=True, encoding='utf-8', errors='replace', timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which('node'), 'offline renderer test requires Node.js')
    def test_sticker_tiles_send_in_order_without_closing_panel(self):
        js = r"""
        const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
        const source = fs.readFileSync('desktop/chat-bubbles.js', 'utf8');
        const code = source.slice(source.indexOf('  let stickerSend=Promise.resolve()'),
                                  source.indexOf('  async function openStickerPanel()'));
        function node(){return {kids:[],append(...x){this.kids.push(...x)},appendChild(x){this.append(x)},
          replaceChildren(){this.kids=[]},setAttribute(){}}}
        const pack={id:'p',name:'pack',stickers:[{name:'one'},{name:'two'}]};
        const calls=[], holds=[], grid=node();
        let release, missingClose=false;
        const waitFirst=new Promise(resolve=>{release=resolve});
        const ctx=vm.createContext({stickerPackId:null,stickerCurrentPack:()=>pack,stickerLib:{packs:[pack]},
          document:{createElement:node},stickerPacks:node(),stickerGrid:grid,stickerManage:false,
          window:{veilDesktop:{stickerUrl:async()=>''},veilIcon:()=>''},
          selectedImages:[],sending:true,stopping:false,stopped:false,voiceSending:false,
          pendingStickerSends:0,syncComposing:()=>holds.push(ctx.pendingStickerSends),
          stickerSay(){}, stickerTools:node(), $:node, closeStickerPanel(){missingClose=true},
          send:async(t,isSticker)=>{assert.equal(isSticker,true);calls.push(t);if(calls.length===1)await waitFirst}});
        vm.runInContext(code+'renderStickers()',ctx);
        const [first,second]=grid.kids;
        first.onclick();second.onclick();
        (async()=>{await Promise.resolve();assert.equal(calls.length,1);release();
          await vm.runInContext('stickerSend',ctx);
          assert.deepEqual(calls,['[表情包：pack/one]','[表情包：pack/two]']);
          assert.equal(missingClose,false);assert.deepEqual(grid.kids,[first,second]);
          assert.deepEqual(holds,[1,2,1,0]);
        })().catch(e=>{console.error(e);process.exitCode=1});
        """
        result = subprocess.run(['node','-e',js],cwd=ROOT,capture_output=True,
                                text=True,encoding='utf-8',errors='replace',timeout=15)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)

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
