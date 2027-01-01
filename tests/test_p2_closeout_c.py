"""Product entry points for spoken messages and wake scheduling while composing."""
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.timeline_support import without_time
from veil.autonomy.autonomy import AutonomyController
from veil.core.agent_types import AUTONOMY_WAKE, GLANCE_WAKE
from veil.core.veil_agent import ActivityState, Budget, Character, Chat, Store
from veil.server.web_agent import Hub


class VoiceAndWakeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        provider = dict(model='fake-model', api_key='fake', base_url='http://127.0.0.1:9',
                        max_input_tokens=32000, input_cny_per_million=Decimal('1'),
                        cached_input_cny_per_million=Decimal('0.5'), output_cny_per_million=Decimal('1'))
        cfg = Character('peter', 'Peter', 'persona', 20, 1024, provider, 'fake', tools={'enabled': False})
        store = Store(root)
        self.model = Mock(return_value=('收到', 10, 5, 0))
        self.chat = Chat(cfg, store, Budget(store), self.model)
        activity = ActivityState(root / 'peter' / 'resident-state.json')
        activity.set(True)
        self.hub = Hub(cfg.name, activity, media_root=root / 'media')
        self.hub.chat = self.chat

    def test_received_voice_duration_reaches_the_request_and_persists_in_history(self):
        chat = self.chat
        ogg = b'OggS' + b'\0' * 32
        media = self.hub.media.save_voice('audio/ogg', ogg, 'voice.ogg', duration=16)
        media['kind'] = 'voice'
        text = '[voice message] 你好呀'
        chat.persist_incoming(text, 'req-1', media)
        self.assertEqual(chat.store.read('peter/incoming-submissions.jsonl')[0]['media']['duration'], 16)

        chat.send(text, media=media, message_id='req-1')
        saved, = [row for row in chat.store.read(chat.path) if row['role'] == 'user']
        self.assertEqual(saved['media']['duration'], 16)
        expected = '[voice message, 16s] 你好呀'
        current = [m for m in self.model.call_args.args[0] if m['role'] == 'user'][-1]
        previous = next(m for m in chat.recent()[0] if m['role'] == 'user')
        for message in (current, previous):
            self.assertEqual(without_time(message['content']), expected)

        rejected_duration = self.hub.media.save_voice('audio/ogg', ogg, 'other.ogg', duration=True)
        self.assertNotIn('duration', rejected_duration)

    def test_periodic_glance_and_autonomy_wait_until_composing_stops(self):
        hub = self.hub
        for expected in (GLANCE_WAKE, AUTONOMY_WAKE):
            with self.subTest(wake=expected):
                glance = SimpleNamespace(due=lambda: True, claim_due=Mock(return_value=True))
                autonomy = SimpleNamespace(due=lambda *, allow_periodic=True: allow_periodic,
                                           claim_due=Mock(return_value=True))
                hub.glance, hub.autonomy = (glance if expected is GLANCE_WAKE else None), autonomy
                hub.input_coordinator.set_composing(True, 'window')

                def finish_typing(timeout=0):
                    if not timeout:
                        return None
                    glance.claim_due.assert_not_called()
                    autonomy.claim_due.assert_not_called()
                    hub.input_coordinator.set_composing(False, 'window')

                with patch.object(hub.input_coordinator, 'take', side_effect=finish_typing):
                    self.assertIs(hub.input_fn(), expected)
                expected_claim = glance.claim_due if expected is GLANCE_WAKE else autonomy.claim_due
                expected_claim.assert_called_once()

    def test_due_alarm_waits_until_composer_closes(self):
        chat, hub = self.chat, self.hub
        chat.cfg = replace(chat.cfg, autonomy={
            'interval_minutes': 180, 'daily_max_runs': 3, 'daily_budget_cny': Decimal('1'),
        })
        hub.autonomy = controller = AutonomyController(chat, hub)
        chat.store.replace(f'{chat.cfg.id}/autonomy-alarm.json', {'alarms': [{
            'alarm_id': 'scheduled-example',
            'at': (datetime.now().astimezone() - timedelta(minutes=1)).isoformat(),
            'reason': 'Test reminder.', 'state': 'pending',
        }]})
        hub.input_coordinator.set_composing(True, 'win-1')
        def close_composer(timeout=0):
            if not timeout:
                return None
            self.assertEqual(controller._read_alarms()[-1]['state'], 'pending')
            hub.input_coordinator.set_composing(False, 'win-1')

        with patch.object(hub.input_coordinator, 'take', side_effect=close_composer):
            self.assertIs(hub.input_fn(), AUTONOMY_WAKE)
        self.assertFalse(hub.is_user_composing())
        self.assertEqual(controller.claimed_wake_reason, 'Test reminder.')
        self.assertEqual(controller._read_alarms()[-1]['state'], 'claimed')
