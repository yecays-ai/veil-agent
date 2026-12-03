"""Isolated unit tests for P2-closeout C."""
import base64
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import json
import queue
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.autonomy.autonomy import AutonomyController
from veil.core.veil_agent import ActivityState, Budget, Character, Chat, Store
from veil.tools.tools_agent import FilesystemTools
from veil.server.web_agent import AUTONOMY_WAKE, GLANCE_WAKE, Hub


def _make_chat(root: Path, *, reply='ok'):
    role = root / 'peter'
    role.mkdir(parents=True, exist_ok=True)
    provider = {
        'model': 'fake-model',
        'api_key': 'fake',
        'base_url': 'http://127.0.0.1:9',
        'max_input_tokens': 32000,
        'input_cny_per_million': Decimal('1'),
        'cached_input_cny_per_million': Decimal('0.5'),
        'output_cny_per_million': Decimal('1'),
    }
    cfg = Character('peter', 'Peter', 'persona', 20, 1024, provider, 'fake', tools={'enabled': False})
    store = Store(root)
    budget = Budget(store, clock=lambda: '2026-12-03T15:00:00+08:00')
    def default_model(messages, **kw):
        return reply, 10, 5, 0

    chat = Chat(cfg, store, budget, default_model)
    return chat


def _make_hub(chat, **kw):
    activity = SimpleNamespace(enabled=lambda: True, set=lambda v: None)
    hub = Hub(chat.cfg.name, activity, **kw)
    hub.chat = chat
    return hub


class GlanceCapabilityTests(unittest.TestCase):
    def test_set_glance_records_event_only_on_real_change_and_updates_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chat = _make_chat(root)
            hub = _make_hub(chat)

            class FakeGlance:
                def __init__(self, initial=True):
                    self._enabled = initial

                def enabled(self):
                    return self._enabled

                def set_enabled(self, value):
                    self._enabled = bool(value)
                    return self._enabled

            hub.glance = FakeGlance(initial=True)
            chat.glance_enabled = hub.glance.enabled

            self.assertIn('Glance: enabled.', chat.current_capability_snapshot())
            self.assertTrue(hub.set_glance(True))
            self.assertIsNone(chat.capability_history_record)

            self.assertTrue(hub.set_glance(False))
            self.assertIn('Glance: paused or unavailable.', chat.current_capability_snapshot())
            self.assertIn('Glance is now off.', chat.capability_history_record)

            self.assertTrue(hub.set_glance(False))
            lines_after_noop = chat.capability_history_record.splitlines()
            self.assertEqual(len([line for line in lines_after_noop if 'Glance is now' in line]), 1)

            self.assertTrue(hub.set_glance(True))
            self.assertIn('Glance: enabled.', chat.current_capability_snapshot())
            self.assertIn('Glance is now on.', chat.capability_history_record)

    def test_glance_switch_reaches_next_model_request_only_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chat = _make_chat(root)
            chat.cfg.tools['folder'] = 'peter/workspace'
            chat.tools = FilesystemTools(root, chat.cfg, chat.store)
            model = Mock(return_value=('okay', 10, 5, 0))
            chat.model = model
            hub = _make_hub(chat)

            class Glance:
                enabled = lambda self: self.state
                state = True

                def set_enabled(self, value):
                    self.state = value
                    return value

            hub.glance = Glance()
            self.assertTrue(hub.set_glance(False))
            self.assertTrue(hub.set_glance(False))
            model.assert_not_called()
            # Reopen the existing capability store before the first chat.
            chat.tools = FilesystemTools(root, chat.cfg, chat.store)

            def send_and_get_notices(message):
                chat.send(message)
                return '\n'.join(m['content'] for m in model.call_args.args[0]
                                 if m['role'] == 'system'
                                 and m['content'].startswith('Program-generated capability update: '))

            first = send_and_get_notices('Hello.')
            self.assertEqual(first.count('Glance is now off.'), 1)
            self.assertEqual(send_and_get_notices('Still here.'), '')
            self.assertTrue(hub.set_glance(True))
            self.assertEqual(send_and_get_notices('Back.').count('Glance is now on.'), 1)

    def test_set_glance_unavailable_platform_records_no_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chat = _make_chat(root)
            hub = _make_hub(chat)

            class UnavailableGlance:
                def enabled(self):
                    return False

                def set_enabled(self, value):
                    return False

            hub.glance = UnavailableGlance()
            chat.glance_enabled = hub.glance.enabled
            self.assertTrue(hub.set_glance(True))
            self.assertIsNone(chat.capability_history_record)
            self.assertIn('Glance: paused or unavailable.', chat.current_capability_snapshot())


class VoiceDurationContextTests(unittest.TestCase):
    def test_save_voice_validates_duration_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chat = _make_chat(root)
            hub = _make_hub(chat, media_root=root / 'media')
            (root / 'media').mkdir(parents=True, exist_ok=True)
            ogg = b'OggS' + b'\x00' * 32

            saved = hub.save_voice('audio/ogg', ogg, 'v1.ogg', duration=16)
            self.assertEqual(saved['duration'], 16)
            self.assertEqual(hub.media_index[saved['id']]['duration'], 16)

            for bad in (0, -3, 1201, True, 'bad', float('nan'), None):
                row = hub.save_voice('audio/ogg', ogg, 'v.ogg', duration=bad)
                self.assertIsNotNone(row)
                self.assertNotIn('duration', row)

    def test_voice_duration_flows_from_persist_incoming_to_chat_jsonl_and_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chat = _make_chat(root)
            captured_messages = []

            def fake_call(messages, **kw):
                captured_messages.append([dict(m) for m in messages])
                return '收到', 10, 5, 0

            chat.model = fake_call
            media = {'id': 'm1', 'filename': 'm1.ogg', 'mime': 'audio/ogg', 'kind': 'voice', 'duration': 16}
            chat.persist_incoming('[voice message] 你好呀', 'req-1', media)

            incoming = chat.store.read(f'{chat.cfg.id}/incoming-submissions.jsonl')
            self.assertEqual(incoming[0]['media']['duration'], 16)

            chat.send('[voice message] 你好呀', media=media, message_id='req-1')
            stored_events = chat.store.read(chat.path)
            user_event = next(e for e in stored_events if e.get('role') == 'user')
            self.assertEqual(user_event['media']['duration'], 16)

            # Current turn _user_content()
            last_user = [m for m in captured_messages[0] if m['role'] == 'user'][-1]
            self.assertEqual(last_user['content'], '[voice message, 16s] 你好呀')

            # History recent()
            history, _ = chat.recent()
            hist_user = [m for m in history if m['role'] == 'user'][0]
            self.assertEqual(hist_user['content'], '[voice message, 16s] 你好呀')

    def test_voice_without_duration_or_from_non_web_never_duplicates_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chat = _make_chat(root)

            # Non-web source without [voice message] prefix and without duration
            self.assertEqual(
                chat._user_content('今天下雨了', {'kind': 'voice'}),
                '[voice message] 今天下雨了',
            )
            # Non-web source with duration
            self.assertEqual(
                chat._user_content('今天下雨了', {'kind': 'voice', 'duration': 9}),
                '[voice message, 9s] 今天下雨了',
            )
            # Web source already having [voice message] prefix and no duration
            self.assertEqual(
                chat._user_content('[voice message] 今天下雨了', {'kind': 'voice'}),
                '[voice message] 今天下雨了',
            )
            # Batched user_events path
            self.assertEqual(
                chat._user_content(
                    '[voice message] 今天下雨了',
                    None,
                    [{'content': '[voice message] 今天下雨了', 'media': {'kind': 'voice', 'duration': 12}}],
                ),
                '[voice message, 12s] 今天下雨了',
            )


class ComposingWakeGuardTests(unittest.TestCase):
    def test_input_fn_defers_glance_and_autonomy_while_composing_and_wakes_when_idle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chat = _make_chat(root)
            hub = _make_hub(chat)
            calls = {'glance_claim': 0, 'autonomy_claim': 0}

            class FakeGlance:
                def due(self):
                    return True

                def claim_due(self):
                    calls['glance_claim'] += 1
                    return True

            class FakeAutonomy:
                def due(self, *, allow_periodic=True):
                    return allow_periodic

                def claim_due(self, *, allow_periodic=True):
                    calls['autonomy_claim'] += 1
                    return True

            hub.glance = FakeGlance()
            hub.autonomy = FakeAutonomy()

            # Simulate Lan composing (e.g., typing / recording / panel open)
            hub.set_composing(True, 'win-1')
            self.assertTrue(hub.is_user_composing())

            # Put a stop sentinel after a short delay? Easier: intercept inbox.get to flip composing off on 1st poll
            original_get = hub.inbox.get
            polls = {'n': 0}

            def controlled_get(block=True, timeout=0.5):
                polls['n'] += 1
                if not block:
                    raise queue.Empty
                if polls['n'] >= 1 and hub.is_user_composing():
                    # While composing was True, neither claim_due should have been called!
                    self.assertEqual(calls['glance_claim'], 0)
                    self.assertEqual(calls['autonomy_claim'], 0)
                    hub.set_composing(False, 'win-1')
                    raise queue.Empty
                return original_get(block=block, timeout=timeout)

            hub.inbox.get = controlled_get
            woke = hub._input_fn()
            self.assertIs(woke, GLANCE_WAKE)
            self.assertEqual(calls['glance_claim'], 1)
            self.assertEqual(calls['autonomy_claim'], 0)

            # Now test autonomy wake when glance is None
            calls['glance_claim'] = 0
            hub.glance = None
            hub.set_composing(True, 'win-1')
            polls['n'] = 0
            woke2 = hub._input_fn()
            self.assertIs(woke2, AUTONOMY_WAKE)
            self.assertEqual(calls['autonomy_claim'], 1)


    def test_due_alarm_is_claimed_while_composing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chat = _make_chat(root)
            activity = ActivityState(root / 'peter' / 'resident-state.json')
            activity.set(True)
            hub = Hub(chat.cfg.name, activity)
            chat.cfg = replace(chat.cfg, autonomy={
                'interval_minutes': 180, 'daily_max_runs': 3, 'daily_budget_cny': Decimal('1'),
            })
            hub.autonomy = controller = AutonomyController(chat, hub)
            controller._save_alarm({
                'alarm_id': 'scheduled-example',
                'at': (datetime.now().astimezone() - timedelta(minutes=1)).isoformat(),
                'reason': 'Test reminder.', 'state': 'pending',
            })
            hub.set_composing(True, 'win-1')
            with patch.object(hub.inbox, 'get',
                              side_effect=[queue.Empty, AssertionError('alarm was postponed')]):
                self.assertIs(hub._input_fn(), AUTONOMY_WAKE)
            self.assertTrue(hub.is_user_composing())
            self.assertEqual(controller.claimed_wake_reason, 'Test reminder.')
            self.assertEqual(controller._read_alarm()['state'], 'consumed')


if __name__ == '__main__':
    unittest.main()
