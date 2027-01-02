import http.client
import json
import tempfile
import unittest
import urllib.error
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.chat import bubbles
from veil.chat import tool_schemas as chat_tools
from veil.chat.voice_output import (
    MiniMaxVoice,
    VoiceConfig,
    VoiceError,
    billed_characters,
    load_voice_config,
)
from veil.core.agent_types import UserError
from veil.core.veil_agent import Budget, Character, Chat, Store, make_voice, self_facts
from veil.paths import atomic_write_bytes


class FakeResponse:
    def __init__(self, body):
        self.body = body
        self.offset = 0
        self.headers = {'Content-Length': str(len(body))}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, size=-1):
        if size < 0:
            size = len(self.body) - self.offset
        chunk = self.body[self.offset:self.offset + size]
        self.offset += len(chunk)
        return chunk


class IncompleteResponse(FakeResponse):
    def read(self, _size=-1):
        raise http.client.IncompleteRead(b'partial')


class VoiceOutputTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.root / 'data')
        self.budget = Budget(self.store)
        provider = {'model': 'fake', 'max_input_tokens': 6000,
                    'input_cny_per_million': Decimal('1'),
                    'cached_input_cny_per_million': Decimal('0.5'),
                    'output_cny_per_million': Decimal('2')}
        self.cfg = Character('peter', 'Peter', 'fictional persona', 20, 50, provider, 'fake',
                             tools={'enabled': True, 'max_steps': 2, 'max_output_tokens': 50})
        self.voice_cfg = VoiceConfig('secret', 'peter-voice', 'speech-2.8-hd', 'cn', Decimal('3.5'))

    def test_incomplete_config_hides_voice_and_complete_config_uses_default_price(self):
        (self.root / '.env').write_text('MINIMAX_API_KEY=secret\nMINIMAX_VOICE_ID=id\n', encoding='utf-8')
        self.assertIsNone(load_voice_config(self.root))
        (self.root / '.env').write_text(
            'MINIMAX_API_KEY=secret\nMINIMAX_VOICE_ID=id\nMINIMAX_MODEL=speech-2.8-hd\n'
            'MINIMAX_REGION=global\n', encoding='utf-8')
        self.assertIsNone(load_voice_config(self.root))  # never reads the old key as a voice ID
        self.cfg.voice = {'provider': 'minimax'}
        self.assertIsNone(make_voice(self.root, self.cfg, Store(self.root / 'isolated-data'), self.budget))
        self.assertIn('MINIMAX_VOICE_ID=id', (self.root / '.env').read_text(encoding='utf-8'))
        noel = Character('noel', 'Noel', 'fictional persona', 20, 50, self.cfg.provider, 'fake', voice={'provider': 'minimax'})
        self.assertIsNone(make_voice(self.root, noel, self.store, self.budget))
        voice = make_voice(self.root, self.cfg, self.store, self.budget)
        self.assertIsInstance(voice, MiniMaxVoice)
        self.assertEqual((voice.config.region, voice.config.cny_per_10k_chars), ('global', Decimal('3.5')))
        path = self.store.root / 'peter' / 'voice-id.txt'
        self.assertEqual(path.read_text(encoding='utf-8').strip(), 'id')
        self.assertEqual((self.root / '.env').read_text(encoding='utf-8'),
                         'MINIMAX_API_KEY=secret\nMINIMAX_MODEL=speech-2.8-hd\nMINIMAX_REGION=global\n')
        self.assertEqual(make_voice(self.root, self.cfg, self.store, self.budget).config.voice_id, 'id')
        path.unlink()
        self.assertIsNone(make_voice(self.root, self.cfg, self.store, self.budget))
        noel_path = self.store.root / 'noel' / 'voice-id.txt'
        noel_path.parent.mkdir(parents=True)
        noel_path.write_text('noel-voice', encoding='utf-8')
        noel_voice = make_voice(self.root, noel, self.store, self.budget)
        self.assertIsInstance(noel_voice, MiniMaxVoice)
        self.assertEqual(noel_voice.config.voice_id, 'noel-voice')
        captured = {}
        payload = json.dumps({'base_resp': {'status_code': 0}, 'data': {'audio': b'ID3abc'.hex()}}).encode()
        noel_voice.opener = lambda req, timeout: (captured.update(json.loads(req.data)), FakeResponse(payload))[1]
        noel_voice.synthesize('hello')
        self.assertEqual(captured['voice_setting']['voice_id'], 'noel-voice')

    def test_voice_migration_failure_preserves_both_files_and_blocks_start(self):
        env = self.root / '.env'
        original = 'MINIMAX_API_KEY=fake\nMINIMAX_VOICE_ID=old\nMINIMAX_MODEL=voice\nMINIMAX_REGION=global\n'
        env.write_text(original, encoding='utf-8')
        self.cfg.voice = {'provider': 'minimax'}
        def fail_env(path, *args, **kwargs):
            if path.resolve() == env.resolve():
                raise OSError('fixture failure')
            return atomic_write_bytes(path, *args, **kwargs)
        with patch('veil.chat.voice_output.atomic_write_bytes', side_effect=fail_env):
            with self.assertRaises(UserError):
                make_voice(self.root, self.cfg, self.store, self.budget)
        self.assertEqual(env.read_text(encoding='utf-8'), original)
        self.assertEqual((self.store.root / 'peter' / 'voice-id.txt').read_text(encoding='utf-8').strip(), 'old')
        self.assertEqual(make_voice(self.root, self.cfg, self.store, self.budget).config.voice_id, 'old')
        self.assertNotIn('MINIMAX_VOICE_ID', env.read_text(encoding='utf-8'))

    def test_billing_counts_cjk_as_two_and_saves_relative_mp3_path(self):
        audio = b'ID3fictional-mp3'
        payload = json.dumps({'base_resp': {'status_code': 0},
                              'data': {'audio': audio.hex()}}).encode()
        captured = {}

        def opener(request, timeout):
            captured['url'] = request.full_url
            captured['headers'] = dict(request.header_items())
            captured['body'] = json.loads(request.data)
            captured['timeout'] = timeout
            return FakeResponse(payload)

        voice = MiniMaxVoice(self.voice_cfg, self.store, self.budget, 'peter', opener=opener)
        media = voice.synthesize('你\U00020000A')
        self.assertEqual(billed_characters('你\U00020000A'), 5)
        self.assertEqual(self.budget.totals()[0], Decimal('0.00175'))
        self.assertEqual(captured['url'], 'https://api.minimaxi.com/v1/t2a_v2')
        self.assertEqual(captured['body']['voice_setting']['voice_id'], 'peter-voice')
        self.assertEqual(captured['body']['audio_setting']['format'], 'mp3')
        self.assertEqual(media['path'], f"media/{media['filename']}")
        self.assertEqual((self.store.root / 'peter' / media['path']).read_bytes(), audio)

    def test_opener_exception_after_dispatch_leaves_no_pending_charge(self):
        voice = MiniMaxVoice(self.voice_cfg, self.store, self.budget, 'peter',
                             opener=Mock(side_effect=RuntimeError('lost response')))
        with self.assertRaises(RuntimeError):
            voice.synthesize('hello')
        self.assertEqual(self.budget.totals(), (Decimal('0.00175'), Decimal('0.00175'), 0))

    def test_refused_voice_connection_releases_unsent_charge(self):
        opener = Mock(side_effect=urllib.error.URLError(ConnectionRefusedError('offline')))
        voice = MiniMaxVoice(self.voice_cfg, self.store, self.budget, 'peter', opener=opener)
        with self.assertRaises(VoiceError) as failure:
            voice.synthesize('hello')
        self.assertFalse(failure.exception.outcome_unknown)
        self.assertEqual(Budget(self.store).totals(), (0, 0, 0))
        self.assertEqual(self.store.read('costs.jsonl')[-1]['accounting'], 'request-not-sent')

    def test_success_with_unusable_audio_does_not_restore_the_spending_limit(self):
        from veil.core.agent_types import BudgetExceeded

        self.budget.daily = Decimal('0.00175')
        opener = Mock(return_value=FakeResponse(b'{"base_resp":{"status_code":0},"data":{"audio":"0000"}}'))
        voice = MiniMaxVoice(self.voice_cfg, self.store, self.budget, 'peter', opener=opener)
        with self.assertRaises(VoiceError) as failure:
            voice.synthesize('hello')
        self.assertTrue(failure.exception.outcome_unknown)
        with self.assertRaises(BudgetExceeded):
            voice.synthesize('hello')
        opener.assert_called_once()
        self.assertEqual(Budget(self.store).totals(), (Decimal('0.00175'), Decimal('0.00175'), 0))
        self.assertEqual(self.store.read('costs.jsonl')[-1]['accounting'], 'minimax-voice-usage-unknown')

    def test_incomplete_response_becomes_unknown_outcome_voice_error(self):
        voice = MiniMaxVoice(
            self.voice_cfg, self.store, self.budget, 'peter',
            opener=lambda *_args, **_kwargs: IncompleteResponse(b''))
        with self.assertRaises(VoiceError) as caught:
            voice.synthesize('hello')
        self.assertTrue(caught.exception.outcome_unknown)
        self.assertEqual(self.budget.totals()[0], Decimal('0.00175'))

    def test_voice_schema_identity_and_history_only_change_when_configured(self):
        disabled = Chat(self.cfg, self.store, self.budget, Mock())
        disabled_schema = next(s for s in chat_tools.tool_schemas(disabled)
                               if s['function']['name'] == 'bubble_up')
        self.assertNotIn('voice', disabled_schema['function']['parameters']['properties'])
        self.assertNotIn('voice', disabled_schema['function']['description'].lower())
        self.assertEqual(bubbles.send_message(disabled, '{"text":"hello"}', 'text-request', 'text-call')[0], 'Sent.')
        self.assertIn('You have no voice.', self_facts(self.cfg, self.budget)[0])

        voice = Mock()
        enabled = Chat(self.cfg, self.store, self.budget, Mock(), voice=voice)
        schema = next(s for s in chat_tools.tool_schemas(enabled) if s['function']['name'] == 'bubble_up')
        self.assertEqual(schema['function']['parameters']['properties']['voice']['description'],
                         'Send audio and keep the text.')
        self.assertIn('bubble_up voice: true', self_facts(self.cfg, self.budget, capabilities=[schema])[0])
        self.assertIn('You have no voice.', self_facts(self.cfg, self.budget, capabilities=[disabled_schema])[0])

        media = {'id': 'a' * 32, 'filename': 'a' * 32 + '.mp3',
                 'path': 'media/' + 'a' * 32 + '.mp3', 'mime': 'audio/mpeg', 'name': 'voice message'}
        self.store.append('peter/chat.jsonl', {'role': 'assistant', 'content': 'hello', 'media': media})
        reopened = Chat(self.cfg, self.store, self.budget, Mock(), voice=voice)
        self.assertEqual(reopened.history[-1]['content'], '[voice message] hello')
        self.assertEqual(reopened.history_events[-1]['content'], 'hello')

    def test_wrong_key_is_not_retried_and_releases_the_voice_reservation(self):
        opener = Mock(side_effect=urllib.error.HTTPError(
            'https://api.minimaxi.com/v1/t2a_v2', 401, 'unauthorized', {}, None))
        voice = MiniMaxVoice(self.voice_cfg, self.store, self.budget, 'peter', opener=opener)
        with self.assertRaisesRegex(VoiceError, '鉴权失败'):
            voice.synthesize('hello')
        opener.assert_called_once()
        self.assertEqual(self.budget.totals(), (Decimal(0), Decimal(0), Decimal(0)))
        rows = [row for row in self.store.read('costs.jsonl') if row['type'] != 'dispatch']
        self.assertEqual([row['accounting'] for row in rows],
                         ['minimax-voice', 'minimax-voice-failed'])

    def test_success_persists_original_audio_and_transcript(self):
        media = {'id': 'b' * 32, 'filename': 'b' * 32 + '.mp3',
                 'path': 'media/' + 'b' * 32 + '.mp3', 'mime': 'audio/mpeg', 'name': 'voice message'}
        voice = Mock()
        voice.synthesize.return_value = media
        output = []
        chat = Chat(self.cfg, self.store, self.budget, Mock(), output=output.append, voice=voice)
        result = bubbles.send_message(chat, '{"text":"hello","voice":true}', 'request-1', 'call-1')
        self.assertEqual(result[0], 'Sent as a voice message.')
        saved = self.store.read('peter/chat.jsonl')[-1]
        self.assertEqual((saved['content'], saved['media']['path']), ('hello', media['path']))
        self.assertEqual(output[-1].row, saved)

    def test_failed_voice_tool_turn_creates_only_the_marked_text_bubble(self):
        call = SimpleNamespace(id='voice-call', function=SimpleNamespace(
            name='bubble_up', arguments='{"text":"still here","voice":true}'))
        message = SimpleNamespace(
            content=None, tool_calls=[call], reasoning_content=None,
            model_dump=lambda exclude_none=True: {'role': 'assistant', 'tool_calls': [{
                'id': call.id, 'type': 'function', 'function': {
                    'name': call.function.name, 'arguments': call.function.arguments}}]})
        model = Mock(side_effect=[(message, 100, 20, 0),
                                  (SimpleNamespace(content='', tool_calls=[]), 120, 5, 0)])
        voice = Mock()
        voice.synthesize.side_effect = VoiceError('MiniMax 鉴权失败，请检查 API Key 和账号区域。')
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, output=output.append, voice=voice)
        reply = chat.send('send me a voice message')
        self.assertIn('语音生成失败：MiniMax 鉴权失败', reply)
        rows = self.store.read('peter/chat.jsonl')
        self.assertEqual([row['role'] for row in rows], ['user', 'assistant'])
        self.assertNotIn('media', rows[-1])
        self.assertEqual(model.call_count, 1)
        receipt = self.store.read('peter/tools.jsonl')[-1]
        self.assertIn('sent as text instead', receipt['detail'])
        self.assertEqual(sum(str(item).startswith('Peter: ') for item in output), 1)
        voice.synthesize.assert_called_once_with('still here')


if __name__ == '__main__':
    unittest.main()
