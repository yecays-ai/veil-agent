"""S3 verification tests: unified Gemini native protocol, modality routing, lock-free I/O, optional image_gen & face reference."""
import base64
import json
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from veil.chat.tool_dispatch import _execute_tool_call
from veil.chat.tool_schemas import tool_schemas
from veil.core.agent_types import RequestFailed
from veil.core.budget import Budget
from veil.core.character_config import load_character
from veil.core.model_client import make_model
from veil.core.veil_agent import Chat
from veil.persona.persona_versions import (
    peter_page,
    read_identity_reference,
    save_peter_page,
)
from veil.system.ledger_recovery import Store

TOML = '''
name = "Test"
persona = "persona/test.md"
provider = "openai_ch"
history_rounds = 4
max_output_tokens = 256

[tools]
enabled = true
max_steps = 4

[providers.openai_ch]
model = "fake-openai"
base_url = "https://relay.invalid/v1"
api_key_env = "FAKE_KEY"
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
max_input_tokens = 32768
input_modalities = ["text", "image", "audio", "pdf"]

[providers.gemini_ch]
model = "gemini-2.5-pro"
base_url = "https://relay.invalid/v1"
api_key_env = "FAKE_KEY"
protocol = "gemini_native"
input_cny_per_million = "10"
cached_input_cny_per_million = "2"
output_cny_per_million = "30"
max_input_tokens = 128000
input_modalities = ["text", "image", "audio", "pdf", "video"]
'''

TINY_PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='
)


class _FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code, self._payload = status_code, payload
        self.text = json.dumps(payload, ensure_ascii=False)
        self.headers = {}

    def json(self):
        return self._payload


class S3ModelBaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('Fictional persona', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text(TOML, encoding='utf-8')
        (self.root / '.env').write_text('FAKE_KEY=sk-test-123456\n', encoding='utf-8')
        self.store = Store(self.root / 'data')

    def test_gemini_native_protocol_tools_multimodal_and_usage_accounting(self):
        from veil.chat.tool_schemas import REQUEST_APPROVAL

        cfg = load_character(self.root, 'test')
        cfg.models.use('peter', 'builtin:gemini_ch')
        cfg = load_character(self.root, 'test')
        budget = Budget(self.store)
        captured = []

        def fake_post(url, *, json=None, headers=None, timeout=None):
            captured.append((url, json, headers))
            if len(captured) == 1:
                return _FakeResponse(200, {
                    'candidates': [{
                        'content': {'role': 'model', 'parts': [
                            {'thought': True, 'text': 'checking video and calling tool'},
                            {'functionCall': {'name': 'ping', 'args': {'x': 1}}, 'thoughtSignature': 'sig-abc'},
                        ]},
                        'finishReason': 'STOP',
                    }],
                    'usageMetadata': {
                        'promptTokenCount': 250,
                        'candidatesTokenCount': 26,
                        'thoughtsTokenCount': 196,
                        'cachedContentTokenCount': 50,
                        'promptTokensDetails': [{'modality': 'TEXT', 'tokenCount': 66}, {'modality': 'VIDEO', 'tokenCount': 184}],
                    },
                })
            return _FakeResponse(200, {
                'candidates': [{'content': {'role': 'model', 'parts': [{'text': 'Saw the clip and pinged.'}]}, 'finishReason': 'STOP'}],
                'usageMetadata': {'promptTokenCount': 300, 'candidatesTokenCount': 20, 'thoughtsTokenCount': 10},
            })

        clients, model = make_model(self.root, cfg)
        fake_pool = Mock()
        fake_pool.post.side_effect = fake_post
        with patch('veil.core.model_client.connection_pool', return_value=fake_pool):
            with clients:
                msgs = [
                    {'role': 'system', 'content': 'Be concise.'},
                    {'role': 'user', 'content': [
                        {'type': 'text', 'text': 'Watch this'},
                        {'type': 'video', 'file_uri': 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'},
                    ]},
                ]
                tools = [{'type': 'function', 'function': {
                    'name': 'ping', 'description': 'Ping',
                    'parameters': {'type': 'object', 'properties': {'x': {'type': 'integer'}}, 'additionalProperties': False},
                }}, REQUEST_APPROVAL]
                req_id, _ = budget.reserve(cfg, messages=msgs, tools=tools)
                resp, _ = budget.dispatch_reserved_model(req_id, cfg, model, msgs, accounting='chat', tools=tools, detail=True)
                msg, prompt, completion, cache, finish = resp
                self.assertEqual(prompt, 250)
                self.assertEqual(completion, 222)  # 26 visible + 196 thoughts
                self.assertEqual(cache.tokens, 50)
                self.assertEqual(cache.reasoning_tokens, 196)
                self.assertEqual(cache.modality_tokens, {'TEXT': 66, 'VIDEO': 184})
                self.assertEqual(finish, 'stop')
                self.assertEqual(msg.tool_calls[0].function.name, 'ping')
                self.assertEqual(msg.tool_calls[0].thought_signature, 'sig-abc')
                # Verify request payload translated cleanly
                url, body, headers = captured[0]
                self.assertEqual(url, 'https://relay.invalid/v1beta/models/gemini-2.5-pro:generateContent')
                self.assertEqual(headers['x-goog-api-key'], 'sk-test-123456')
                self.assertEqual(body['systemInstruction']['parts'][0]['text'], 'Be concise.')
                self.assertEqual(body['contents'][0]['parts'][1]['fileData']['fileUri'], 'https://www.youtube.com/watch?v=dQw4w9WgXcQ')
                self.assertNotIn('additionalProperties', body['tools'][0]['functionDeclarations'][0]['parameters'])
                amount = body['tools'][0]['functionDeclarations'][1]['parameters']['properties']['amount_cny']
                self.assertNotIn('exclusiveMinimum', amount)
                self.assertEqual(amount['minimum'], 0)
                # Continuation with functionResponse
                msgs.append(msg.model_dump())
                msgs.append({'role': 'tool', 'tool_call_id': msg.tool_calls[0].id, 'content': 'pong'})
                body2, p2, c2, _, _ = model(msgs, tools=tools, detail=True)
                self.assertEqual(body2.content, 'Saw the clip and pinged.')
                self.assertEqual(captured[1][1]['contents'][1]['parts'][0]['thoughtSignature'], 'sig-abc')
                self.assertEqual(captured[1][1]['contents'][2]['parts'][0]['functionResponse']['name'], 'ping')
        settles = [r for r in self.store.read('costs.jsonl') if r.get('type') == 'settle']
        self.assertEqual(settles[0]['modality_tokens'], {'TEXT': 66, 'VIDEO': 184})
        self.assertEqual(settles[0]['reasoning_tokens'], 196)
        self.assertEqual(settles[0]['completion_tokens'], 222)

    def test_openai_protocol_blocks_video_instead_of_silently_dropping(self):
        cfg = load_character(self.root, 'test')  # default is openai_ch
        budget = Budget(self.store)
        chat = Chat(cfg, self.store, budget, Mock())
        msgs = [{'role': 'user', 'content': [{'type': 'text', 'text': 'watch'}, {'type': 'video', 'file_uri': 'https://example.com/a.mp4'}]}]
        with self.assertRaises(RequestFailed) as ctx:
            chat.model_router.dispatch_step(chat, role='peter', messages=msgs, tools=None, request_id='r1', autonomy=False, tool_turn=False)
        self.assertIn('Gemini 原生协议', str(ctx.exception))

    def test_model_call_does_not_hold_settings_lock_during_http_io(self):
        cfg = load_character(self.root, 'test')
        cfg.models.use('peter', 'builtin:gemini_ch')
        cfg = load_character(self.root, 'test')
        entered, release = threading.Event(), threading.Event()
        fake_pool = Mock()

        def slow_post(*args, **kwargs):
            entered.set()
            release.wait(2.0)
            return _FakeResponse(200, {'candidates': [{'content': {'role': 'model', 'parts': [{'text': 'ok'}]}, 'finishReason': 'STOP'}],
                                       'usageMetadata': {'promptTokenCount': 10, 'candidatesTokenCount': 5}})

        fake_pool.post.side_effect = slow_post
        clients, model = make_model(self.root, cfg)
        with patch('veil.core.model_client.connection_pool', return_value=fake_pool):
            with clients:
                t = threading.Thread(target=lambda: model([{'role': 'user', 'content': 'hi'}]))
                t.start()
                self.assertTrue(entered.wait(2.0))
                # Must acquire lock immediately without waiting for slow_post!
                self.assertTrue(cfg.models.lock.acquire(blocking=False))
                cfg.models.lock.release()
                release.set()
                t.join(2.0)

    def test_token_images_require_a_bound_and_charge_returned_usage_on_both_protocols(self):
        import httpx

        from veil.chat.tool_dispatch import _invoke_generate_image

        cfg = load_character(self.root, 'test')
        budget = Budget(self.store)
        chat = Chat(cfg, self.store, budget, Mock())
        ep = cfg.models.save({'endpoints': [{'name': 'image', 'base_url': 'https://image.invalid/v1',
                                             'key': 'fake'}], 'models': []})['endpoints'][0]
        image = base64.b64encode(TINY_PNG).decode('ascii')
        for protocol, cap in [('openai', None), ('openai', 4096), ('gemini_native', None)]:
            model = dict(endpoint=ep['id'], model='image', protocol=protocol, billing='tokens', max_input_tokens=50000,
                         provider_output_tokens=cap, input_cny_per_million='2', output_cny_per_million='8')
            view = cfg.models.save({'endpoints': [ep], 'models': [model]})
            cfg.models.use('image_gen', next(m['id'] for m in view['models'] if not m['builtin']))
            gemini = protocol == 'gemini_native'
            payload = ({'candidates': [{'content': {'parts': [{'inlineData': {'data': image}}]}}],
                        'usageMetadata': {'promptTokenCount': 100, 'candidatesTokenCount': 4000}} if gemini else
                       {'data': [{'b64_json': image}], 'usage': {'input_tokens': 100, 'output_tokens': 4000}})
            before = budget.totals()[0]
            with patch('veil.core.model_client.connection_pool') as pool:
                pool.return_value.post.return_value = _FakeResponse(200, payload)
                budget.daily = before + Decimal('0.021')
                self.assertEqual(_invoke_generate_image(chat, {'prompt': 'boat'}, False)[1], '出错')
                pool.assert_not_called()
                budget.daily = Decimal('1')
                result = _invoke_generate_image(chat, {'prompt': 'boat'}, False)
                if not gemini and not cap:
                    self.assertIn('输出上限', result[0])
                    pool.assert_not_called()
                    continue
                self.assertEqual(result[1], '成功')
                if gemini:
                    self.assertEqual(pool.return_value.post.call_args.kwargs['json']['generationConfig']['maxOutputTokens'], 4096)
                self.assertEqual(budget.totals()[0] - before, Decimal('0.0322'))
                broken = json.loads(json.dumps(payload).replace(image, 'bad!'))
                pool.return_value.post.return_value = _FakeResponse(200, broken)
                self.assertEqual(_invoke_generate_image(chat, {'prompt': 'boat'}, False)[1], '结果未确认')
                self.assertEqual(budget.totals()[0] - before, Decimal('0.0644'))
                pool.return_value.post.side_effect = httpx.ConnectError('refused')
                self.assertEqual(_invoke_generate_image(chat, {'prompt': 'boat'}, False)[1], '出错')
                self.assertEqual(self.store.read('costs.jsonl')[-1]['accounting'], 'request-not-sent')
        self.assertEqual(Budget(self.store).totals(), (Decimal('0.1288'), Decimal('0.1288'), 0))

    def test_optional_image_gen_and_character_face_reference_closure(self):
        cfg = load_character(self.root, 'test')
        budget = Budget(self.store)
        chat = Chat(cfg, self.store, budget, Mock())
        # Default: image_gen unset -> generate_image NOT visible to Peter!
        names = {s['function']['name'] for s in tool_schemas(chat, full=True)}
        self.assertNotIn('generate_image', names)
        # Configure optional image_gen model (reusing catalog)
        view = cfg.models.save({'endpoints': [{'name': 'topapi', 'base_url': 'https://top.invalid/v1', 'key': 'sk-top-999'}], 'models': []})
        ep = view['endpoints'][0]['id']
        view = cfg.models.save({
            'endpoints': [{'id': ep, 'name': 'topapi', 'base_url': 'https://top.invalid/v1'}],
            'models': [{'endpoint': ep, 'model': 'nano-banana-2', 'label': 'Nano Banana', 'protocol': 'gemini_native',
                        'billing': 'call', 'cny_per_call': '0.08', 'thinking': False, 'max_input_tokens': 32768}],
        })
        img_id = next(m['id'] for m in view['models'] if not m['builtin'])
        cfg.models.use('image_gen', img_id)
        # Without attachment_saver, generate_image stays hidden; once attachment_saver is wired, it is exposed
        self.assertNotIn('generate_image', {s['function']['name'] for s in tool_schemas(chat, full=True)})
        chat.attachment_saver = lambda *a, **k: {'id': 'att1', 'filename': 'att1.png', 'mime': 'image/png'}
        names = {s['function']['name'] for s in tool_schemas(chat, full=True)}
        self.assertIn('generate_image', names)
        # Save character face reference via peter_page API
        data_uri = 'data:image/png;base64,' + base64.b64encode(TINY_PNG).decode('ascii')
        page = save_peter_page(chat, {'action': 'save_identity_reference', 'description': 'short dark hair, warm eyes', 'image_data_uri': data_uri})
        self.assertTrue(page['identity_reference']['has_image'])
        self.assertEqual(page['identity_reference']['description'], 'short dark hair, warm eyes')
        # Call generate_image with include_self_reference=True -> sends ref image + description; decodes Markdown data URL (TopAPI format)
        md_reply = f'Here you go!\n![generated](data:image/png;base64,{base64.b64encode(TINY_PNG).decode("ascii")})'
        posted = []
        fake_pool = Mock()

        def fake_img_post(url, *, json=None, headers=None):
            posted.append((url, json))
            return _FakeResponse(200, {'candidates': [{'content': {'parts': [{'text': md_reply}]}}]})

        fake_pool.post.side_effect = fake_img_post
        with patch('veil.core.model_client.connection_pool', return_value=fake_pool):
            call = Mock(id='tc1', function=Mock(name='generate_image', arguments=json.dumps({
                'prompt': 'wearing a cozy beige sweater in a cafe', 'include_self_reference': True, 'aspect_ratio': '3:4',
            })))
            call.function.name = 'generate_image'
            reserve = budget.reserve

            def stop_during_reservation(*args, **kwargs):
                reservation = reserve(*args, **kwargs)
                chat.user_stop.set()
                return reservation

            with patch.object(budget, 'reserve', side_effect=stop_during_reservation):
                stopped = _execute_tool_call(chat, call, 'stopped', '0', False, tool_schemas(chat, full=True))
            self.assertIn('已停止', str(stopped.result))
            self.assertEqual(posted, [])
            self.assertEqual(budget.totals(), (0, 0, 0))
            chat.user_stop.clear()
            exec_res = _execute_tool_call(chat, call, 'req1', '0', False, tool_schemas(chat, full=True))
            self.assertEqual(exec_res.state, '成功')
            self.assertEqual(len(posted), 1)
            parts = posted[0][1]['contents'][0]['parts']
            self.assertIn('inlineData', parts[0])  # Face reference attached!
            self.assertIn('short dark hair, warm eyes', parts[1]['text'])
            # Now call with include_self_reference=False -> NO face reference attached!
            call2 = Mock(id='tc2', function=Mock(name='generate_image', arguments=json.dumps({'prompt': 'a sunset over the sea'})))
            call2.function.name = 'generate_image'
            exec_res2 = _execute_tool_call(chat, call2, 'req2', '0', False, tool_schemas(chat, full=True))
            self.assertEqual(exec_res2.state, '成功')
            self.assertEqual(len(posted[1][1]['contents'][0]['parts']), 1)
            self.assertNotIn('inlineData', posted[1][1]['contents'][0]['parts'][0])
        # Verify budget settled 2 calls x 0.08 = 0.16 under image_gen
        spent, pending = budget.category_totals(category='image_gen')
        self.assertEqual(spent, Decimal('0.16'))
        self.assertEqual(pending, Decimal('0'))
        # Remove face reference cleanly
        page2 = save_peter_page(chat, {'action': 'save_identity_reference', 'description': 'short dark hair', 'remove_image': True})
        self.assertFalse(page2['identity_reference']['has_image'])
        self.assertFalse(read_identity_reference(self.store.root, 'test')['has_image'])
        self.assertIn('identity_reference', peter_page(chat))

    def test_unified_mime_media_pipeline_audio_pdf_video_and_youtube(self):
        from veil.chat.attachment_utils import MediaFiles, project_media
        media_dir = self.store.root / 'test' / 'media'
        mf = MediaFiles(media_dir)
        # 1. MP4 video upload + Gemini native inlineData projection vs OpenAI rejection
        fake_mp4 = b'\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom'
        vrow = mf.save_media('video/mp4', fake_mp4, 'clip.mp4')
        self.assertIsNotNone(vrow)
        self.assertEqual(vrow['kind'], 'video')
        (media_dir / vrow['filename']).write_bytes(fake_mp4)
        msgs = [{'role': 'user', 'content': [{'type': 'text', 'text': '看这个'}, {'type': 'media_reference', 'id': vrow['id'], 'mime': 'video/mp4', 'name': 'clip.mp4', 'tokens': 4096}]}]
        self.assertIsNone(project_media(msgs, protocol='openai', video=False, media_dir=media_dir))
        proj = project_media(msgs, protocol='gemini_native', video=True, media_dir=media_dir)
        self.assertEqual(proj[0]['content'][1]['type'], 'video')
        self.assertEqual(proj[0]['content'][1]['inline_data']['mime_type'], 'video/mp4')
        # 2. YouTube link auto-projected to file_uri on gemini_native, untouched on openai
        yt_msgs = [{'role': 'user', 'content': '帮我看 https://youtu.be/dQw4w9WgXcQ 这段'}]
        self.assertEqual(project_media(yt_msgs, protocol='openai', video=False), yt_msgs)
        yt_proj = project_media(yt_msgs, protocol='gemini_native', video=True)
        self.assertEqual(yt_proj[0]['content'][1], {'type': 'video', 'file_uri': 'https://youtu.be/dQw4w9WgXcQ'})

    def test_history_media_does_not_block_a_new_text_turn(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(TOML.replace('["text", "image", "audio", "pdf"]', '["text"]'), encoding='utf-8')
        cfg = load_character(self.root, 'test')
        budget = Budget(self.store)
        chat = Chat(cfg, self.store, budget, Mock())
        router = chat.model_router
        candidate = router._candidates_for_role(cfg, 'peter')[0]
        for mime, kind in (('video/mp4', 'video'), ('application/pdf', 'pdf')):
            for default in (True, False):
                with self.subTest(mime=mime, default=default):
                    ref = {'type': 'media_reference', 'id': 'a' * 32, 'mime': mime,
                           'historical': True, 'tokens': 4096}
                    messages = [{'role': 'user', 'content': [ref]}, {'role': 'assistant', 'content': 'Saw it'},
                                {'role': 'user', 'content': 'Hello'}]
                    c = {**candidate, 'is_default': default}
                    reason, prepared = router._prepare_candidate(cfg, budget, chat.model, c, 'peter', messages, None,
                                                                   media_dir=self.store.root / 'test' / 'media')
                    self.assertEqual(reason, '')
                    self.assertEqual(prepared[2][-1]['content'], 'Hello')
                    self.assertIn('omitted', prepared[2][0]['content'][0]['text'])
                    ref['historical'] = False
                    reason, _ = router._prepare_candidate(cfg, budget, chat.model, c, 'peter', messages, None)
                    self.assertEqual(reason, kind + '_unsupported')

    def test_historical_photo_does_not_block_text_only_alternative(self):
        from veil.chat.attachment_utils import project_media
        from veil.core.model_request import required_modalities
        part = {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,fixture'}, 'historical': True}
        msgs = [{'role': 'user', 'content': [{'type':'text','text':'earlier photo'}, part]},
                {'role': 'assistant', 'content': 'Saw it'}, {'role': 'user', 'content': 'Hello'}]
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(TOML.replace('["text", "image", "audio", "pdf"]', '["text"]'), encoding='utf-8')
        cfg = load_character(self.root, 'test')
        budget = Budget(self.store)
        chat = Chat(cfg, budget.store, budget, Mock())
        router = chat.model_router
        c = {**router._candidates_for_role(cfg, 'peter')[0], 'is_default': False}
        self.assertNotIn('image', required_modalities(msgs))
        reason, prepared = router._prepare_candidate(cfg, budget, chat.model, c, 'peter', msgs, None)
        self.assertEqual(reason, '')
        self.assertEqual(prepared[2][0]['content'][-1], {'type':'text','text':'[Photo omitted on this route]'})
        self.assertNotIn('historical', project_media(msgs)[0]['content'][-1])
        part.pop('historical')
        self.assertIn('image', required_modalities(msgs))
        self.assertEqual(router._prepare_candidate(cfg, budget, chat.model, c, 'peter', msgs, None)[0], 'image_unsupported')

    def test_youtube_is_projected_once_in_the_provider_request(self):
        from veil.core.model_client import _to_gemini_parts
        cfg = load_character(self.root, 'test')
        cfg.models.use('peter', 'builtin:gemini_ch')
        cfg = load_character(self.root, 'test')
        budget = Budget(self.store)
        chat = Chat(cfg, self.store, budget, Mock())
        candidate = next(c for c in chat.model_router._candidates_for_role(cfg, 'peter') if c['id'] == 'builtin:gemini_ch')
        url = 'https://youtu.be/dQw4w9WgXcQ'
        messages = [{'role': 'user', 'content': f'Watch {url} {url}'}]
        reason, prepared = chat.model_router._prepare_candidate(
            cfg, budget, chat.model, candidate, 'peter', messages, None, media_dir=self.store.root / 'test' / 'media')
        self.assertEqual(reason, '')
        parts = _to_gemini_parts(prepared[2][0]['content'])
        self.assertEqual([p['fileData']['fileUri'] for p in parts if 'fileData' in p], [url])

    def test_voice_listen_receipt_requires_audio_on_the_actual_route(self):
        cfg = load_character(self.root, 'test')
        cfg.models.use('peter', 'builtin:gemini_ch')
        cfg = load_character(self.root, 'test')
        chat = Chat(cfg, self.store, Budget(self.store), Mock())
        media_dir = self.store.root / 'test' / 'media'
        media_dir.mkdir(parents=True, exist_ok=True)
        media_id = 'b' * 32
        (media_dir / (media_id + '.wav')).write_bytes(b'fictional wav bytes')
        candidate = next(c for c in chat.model_router._candidates_for_role(cfg, 'peter')
                         if c['id'] == 'builtin:gemini_ch')
        messages = [{'role': 'user', 'content': [
            {'type': 'text', 'text': 'Please listen'},
            {'type': 'media_reference', 'id': media_id, 'mime': 'audio/wav'},
        ], '_voice_replay_id': media_id, '_voice_replay_message_id': 'voice-send-' + media_id,
            '_voice_replay_call_id': 'tool-1'}]
        reason, prepared = chat.model_router._prepare_candidate(
            cfg, chat.budget, chat.model, candidate, 'peter', messages, None,
            media_dir=media_dir,
        )
        self.assertEqual(reason, '')
        self.assertEqual(prepared[2][0]['content'][1]['type'], 'input_audio')
        self.assertEqual(prepared[4], [('voice-send-' + media_id, media_id, 'tool-1', True, False)])
        self.assertNotIn('_voice_replay_id', prepared[2][0])
        from veil.chat.attachment_utils import project_media
        messages[0]['content'][1].update(historical=True, transcribed=True, transcript='saved voice words')
        for tool_text in ('saved voice words', 'result clipped'):
            projected = project_media([{'role': 'tool', 'content': tool_text}, *messages], audio=False)
            self.assertEqual(projected[-1]['_voice_transcript_ids'], [media_id])
            combined = str(projected[0]['content']) + str(projected[-1]['content'])
            self.assertEqual(combined.count('saved voice words'), 1)


    def test_media_projection_does_not_lower_the_request_token_estimate(self):
        cfg = load_character(self.root, 'test')
        cfg.models.use('peter', 'builtin:gemini_ch')
        cfg = load_character(self.root, 'test')
        budget = Budget(self.store)
        chat = Chat(cfg, self.store, budget, Mock())
        media_dir = self.store.root / 'test' / 'media'
        media_dir.mkdir(parents=True, exist_ok=True)
        media_id = 'a' * 32
        (media_dir / (media_id + '.mp4')).write_bytes(
            b'\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom')
        messages = [{'role': 'user', 'content': [
            {'type': 'text', 'text': 'watch this'},
            {'type': 'media_reference', 'id': media_id, 'mime': 'video/mp4', 'name': 'clip.mp4', 'tokens': 40960},
        ]}]
        candidate = next(c for c in chat.model_router._candidates_for_role(chat.cfg, 'peter')
                         if c['id'] == 'builtin:gemini_ch')
        reason, prepared = chat.model_router._prepare_candidate(
            chat.cfg, budget, chat.model, candidate, 'peter', messages, None, media_dir=media_dir)
        self.assertEqual(reason, '')
        self.assertGreaterEqual(prepared[3], 40960)
        self.assertEqual(prepared[2][0]['content'][1]['type'], 'video')


if __name__ == '__main__':
    unittest.main()
