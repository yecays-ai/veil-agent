"""Offline coverage of the real desktop composer handlers during shell changes."""
from pathlib import Path
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DesktopComposerContract(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'offline renderer test requires Node.js')
    def test_composing_heartbeat_renews_lease_without_stealing_source(self):
        js = r"""
        const fs = require('node:fs');
        const vm = require('node:vm');
        const assert = require('node:assert/strict');
        const source = fs.readFileSync('desktop/chat-composer.js', 'utf8');
        const start = source.indexOf('  function sync(activity=false){');
        const end = source.indexOf('  function setPanel(', start);
        assert.ok(start >= 0 && end > start, 'extract the production sync function');
        const timers = [];
        const sent = [];
        const ctx = vm.createContext({
          enabled: true, composing: undefined, heartbeat: null, seq: 0, lease: 25000,
          panel: null, stickerSend: null, clientId: 'desktop-client',
          keyboard: () => true, mediaActive: () => false,
          document: { hidden: false },
          api: (path, payload) => { sent.push({path, ...payload}); return Promise.resolve({ok:true}); },
          setTimeout: (fn, delay) => { const id=timers.length+1; timers.push({id,fn,delay}); return id; },
          clearTimeout: () => {},
        });
        vm.runInContext(source.slice(start, end) + '\nthis.sync=sync;', ctx);
        ctx.sync(false);
        assert.equal(sent[0].activity, false, 'initial snapshot is not user activity');
        ctx.sync(true);
        assert.equal(sent[1].activity, true, 'focus/input is real user activity');
        timers.at(-1).fn();
        assert.equal(sent[2].composing, true);
        assert.equal(sent[2].activity, false, 'lease renewal must not reclaim ownership');
        ctx.sync(true);
        assert.equal(sent[3].activity, true, 'later typing can reclaim an unchanged open composer');
        """
        result = subprocess.run(['node', '-e', js], cwd=ROOT, capture_output=True,
                                      text=True, encoding='utf-8', errors='replace', timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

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
          box: { value: '', blur() {} }, selectedImages: [], choosingImage: false,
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
          setComposerPanel: () => {},
          saveSpeechDraft: () => {},
          setSpeechStatus: s => { ctx.speechState = s; },
          stopSpeechTracks: () => {},
          stopVoiceTracks: () => {},
          hideVoiceRecorder: () => {},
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
