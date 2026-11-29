"""P7-S5 U-04 · the real autonomous-wake chain (ticket 477 · PR #478, M5).

`tests/test_p7_e2e_scenarios.py` proves U-04 by calling ``chat.send(..., autonomy=True)``
directly. This file proves the same capability through the *real production autonomy entry*:

    AutonomyController.run()
      -> Chat.send(autonomy=True, wake_context=...)
      -> SituationEnvelope(entry_mode='autonomy') + wake_context
      -> ExperienceHintProvider -> rendered EXPERIENCE_DATA block in the real model request
      -> context-log.jsonl diagnostics -> autonomy.jsonl output_audit / p7_feedback
      -> experience-feedback.jsonl autonomy_outcome (recorded by AutonomyController)

Everything runs offline with a scripted fake model on fictional, role-local temp data; no
network, no paid model, no VEIL Lab and no formal Peter data is touched.
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from veil.autonomy.autonomy import AutonomyController
from veil.brain.experience_provider import EvidenceValidator
from veil.brain.recall.leisure_association import audit_autonomy_output
from veil.brain.storage import brain_events, brain_writer, veil_brain
from veil.core.veil_agent import ActivityState, Budget, Chat, Store, load_character
from veil.server.web_agent import Hub

ROLE = 'test'
EXP_ID = 'exp-u04-autonomy'
# Program-built wake text always starts with "This autonomous activity started at ...";
# without an embedding vector P7 falls back to lexical matching, so the trigger must overlap it.
TRIGGER = 'autonomous activity'
GUIDANCE = '待办按截止日分组，医疗事项排最前'
# A clean autonomous decision that follows the seeded lesson and claims no tool action.
REPLY = (
    '决定：待办按截止日分组，医疗事项排最前\n'
    '原因：上次自主活动验证过这个顺序。\n'
    '当前关注：待办整理\n'
    '下一步：等新的待办信息。'
)


# --------------------------------------------------------------------------- fixtures


def _init_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(veil_brain.SCHEMA)
    brain_events.ensure_schema(conn)
    brain_writer.ensure_schema(conn)
    conn.commit()
    conn.close()


def _add_memory(root: Path, memory_id: str = 'mem-u04') -> str:
    conn = sqlite3.connect(root / 'data' / ROLE / 'brain.db')
    try:
        brain_writer.apply_create_memory(conn, {
            'id': memory_id,
            'body': 'fictional evidence for the autonomy lesson',
            'title': 'fictional autonomy evidence',
            'type': 'story',
            'importance': 7,
            'domain': [],
            'tags': ['p7-s5-test'],
        })
        conn.commit()
        brain_writer.refresh_digest(conn)
    finally:
        conn.close()
    return f'memory:{memory_id}'


def _write_character(root: Path) -> None:
    (root / 'characters' / 'test').mkdir(parents=True, exist_ok=True)
    (root / 'persona').mkdir(exist_ok=True)
    (root / 'persona' / 'test.md').write_text('Fictional test persona', encoding='utf-8')
    # No [tools] section: this is a tool-free wake, so Chat consumes a plain text model reply.
    (root / 'characters' / 'test' / 'character.toml').write_text(
        '''name = "Test"
provider = "fake"
persona = "persona/test.md"
max_output_tokens = 200

[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 60000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"

[autonomy]
interval_minutes = 1
daily_max_runs = 2
daily_budget_cny = "2"
''',
        encoding='utf-8',
    )


def _make_chat(root: Path, *, model) -> tuple[Chat, Store]:
    cfg = load_character(root, 'test')
    store = Store(root / 'data')
    budget = Budget(store, daily=Decimal('10'), monthly=Decimal('300'))
    chat = Chat(cfg, store, budget, model)
    return chat, store


def _candidate(refs) -> dict:
    return {
        'id': EXP_ID,
        'schema_version': 'p7.experience.v1',
        'content_key': EXP_ID,
        'kind': 'autonomy_lesson',
        'experience_type': 'success',
        'domain': 'autonomous_practice',
        'trigger_condition': TRIGGER,
        'guidance': GUIDANCE,
        'reason': 'fictional acceptance reason',
        'exceptions': [],
        'evidence_refs': list(refs),
        'origin_evidence_tier': 'L4_legacy_unverified',
        'status': 'confirmed',
        'promoted_by': 'lan',
        'decided_by': 'lan',
        'locked': False,
        'created_at': '2026-11-29T10:00:00+08:00',
        'updated_at': '2026-11-29T10:00:00+08:00',
    }


def _seed(chat: Chat, refs) -> dict:
    """Persist one confirmed candidate exactly like the existing S5 tests do."""
    validator = EvidenceValidator(chat.cfg, chat.store, memory=chat.memory, profile=chat.profile)
    candidate = _candidate(refs)
    candidate['evidence_fingerprints'] = validator.current_fingerprints(refs, milliseconds=2000)
    state = chat.consolidation._load_state()
    state['experience_candidates'] = list(state.get('experience_candidates') or []) + [candidate]
    chat.consolidation._save_state(state)
    return candidate


def _enable(chat: Chat, **values) -> dict:
    settings = {'enabled': True, 'session_cooldown_turns': 0}
    settings.update(values)
    result = chat.experience_hint_provider.update_settings(settings, expected_revision=1)
    if not result.get('ok'):
        raise AssertionError(f'cannot enable P7: {result}')
    return result


def _system_text(messages) -> str:
    return '\n'.join(str(message.get('content') or '') for message in messages or ()
                     if isinstance(message, dict) and message.get('role') == 'system')


def _has_hint_block(messages) -> bool:
    text = _system_text(messages)
    return 'EXPERIENCE_DATA' in text and 'END_EXPERIENCE_DATA' in text


def _candidate_row(chat: Chat, exp_id: str) -> dict:
    return next(row for row in chat.consolidation.all_experience_candidates()
                if row.get('id') == exp_id)


class _WakeModel:
    """Tool-free fake model: one scripted decision text, every request recorded."""

    def __init__(self, reply: str = REPLY):
        self.reply = reply
        self.calls = []

    def __call__(self, messages, **_kwargs):
        self.calls.append(messages)
        return self.reply, 120, 20, 0


class P7AutonomyChainTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        _write_character(self.root)
        _init_db(self.root / 'data' / ROLE / 'brain.db')

    # ------------------------------------------------------------------ helpers

    def _autonomy_wake(self, reply: str = REPLY, *, enable_p7: bool = True,
                       allow_in_autonomy: bool = True) -> SimpleNamespace:
        ref = _add_memory(self.root)
        model = _WakeModel(reply)
        chat, store = _make_chat(self.root, model=model)
        _seed(chat, [ref])
        if enable_p7:
            settings = {} if allow_in_autonomy else {'allow_in_autonomy': False}
            _enable(chat, **settings)
        activity = ActivityState(store.root / ROLE / 'resident-state.json')
        activity.set(True)
        hub = Hub('Test', activity, data_root=store.root, config_root=self.root)
        controller = AutonomyController(chat, hub)
        return SimpleNamespace(model=model, chat=chat, store=store, hub=hub,
                               controller=controller, activity=activity, ref=ref, sent=[])

    @staticmethod
    def _spy_send(wake: SimpleNamespace) -> None:
        """Record the exact Chat.send() call the real controller makes (argument shape only)."""
        original = wake.chat.send

        def recording_send(text, **kwargs):
            wake.sent.append({'text': text, **kwargs})
            return original(text, **kwargs)

        wake.chat.send = recording_send

    def _feedback_rows(self, wake: SimpleNamespace) -> list[dict]:
        return [row for row in wake.store.read(f'{ROLE}/experience-feedback.jsonl')
                if isinstance(row, dict)]

    def _autonomy_rows(self, wake: SimpleNamespace) -> list[dict]:
        return [row for row in wake.store.read(f'{ROLE}/autonomy.jsonl')
                if isinstance(row, dict)]

    def _context_rows(self, wake: SimpleNamespace) -> list[dict]:
        return [row for row in wake.store.read(f'{ROLE}/context-log.jsonl')
                if isinstance(row, dict)]

    # ------------------------------------------------------------------ tests

    def test_u04_real_autonomy_wake_injects_confirmed_autonomous_practice(self):
        """AutonomyController.run() -> Chat.send(autonomy=True, wake_context=...) -> hint block."""
        wake = self._autonomy_wake()
        self._spy_send(wake)
        wake.controller.run()

        # Requirement 1a: the production wake controller really goes through Chat.send with the
        # autonomy flag and the structured wake situation (never send() called by the test body).
        self.assertEqual(len(wake.sent), 1)
        call = wake.sent[0]
        self.assertIs(call.get('autonomy'), True)
        self.assertIn('wake_context', call)
        self.assertFalse(call['wake_context']['has_active_long_task'])
        self.assertEqual(call['wake_context']['wake_kind'], 'autonomy')
        self.assertIn('This autonomous activity started at', call['text'])

        # Requirement 1b: the seeded confirmed lesson is rendered into the actual model request.
        self.assertEqual(len(wake.model.calls), 1, 'a tool-free wake is exactly one real request')
        messages = wake.model.calls[-1]
        self.assertTrue(_has_hint_block(messages), 'the wake request must carry the P7 data block')
        system_text = _system_text(messages)
        self.assertIn('<<<EXPERIENCE_DATA>>>', system_text)
        self.assertIn('<<<END_EXPERIENCE_DATA>>>', system_text)
        self.assertEqual(system_text.count(GUIDANCE), 1)
        self.assertIn(TRIGGER, system_text)

        injected = list(wake.chat._turn_p7_injected or [])
        seeded = next(item for item in injected if item.get('id') == EXP_ID)
        self.assertEqual(seeded.get('domain'), 'autonomous_practice')
        self.assertEqual(seeded.get('status'), 'confirmed')
        self.assertEqual(wake.chat._turn_p7_entry_mode, 'autonomy')

        # Requirement 2: the per-request diagnostics log has the autonomy row for that wake.
        log_rows = [row for row in self._context_rows(wake) if row.get('kind') == 'autonomy']
        self.assertEqual(len(log_rows), 1)
        log_row = log_rows[0]
        self.assertTrue(log_row.get('request_id'))
        self.assertTrue(log_row.get('sent'))
        diagnostics = log_row['p7_experience_hints']
        # Chat.p7_experience_hints_context() persists the final slot status after rendering;
        # the provider-stage status is 'matched' (asserted right below) and becomes 'injected'.
        self.assertEqual(diagnostics['status'], 'injected')
        self.assertEqual(diagnostics['selected'], 1)
        self.assertEqual(diagnostics['provider_selected'], 1)
        self.assertGreater(int(diagnostics['used_tokens']), 0)
        self.assertEqual([item.get('id') for item in diagnostics['injected_items']], [EXP_ID])
        self.assertEqual(diagnostics['injected_items'][0]['domain'], 'autonomous_practice')
        # Provider-level match record for the same wake (the "matched" stage of the brief).
        provider_debug = wake.chat.experience_hint_provider.diagnostics()
        self.assertEqual(provider_debug['status'], 'matched')
        self.assertEqual(provider_debug['ids'], [EXP_ID])
        # The autonomy run id joins the request log to the persisted activity record.
        autonomy_rows = self._autonomy_rows(wake)
        self.assertEqual(len(autonomy_rows), 1)
        self.assertEqual(log_row['autonomy_run_id'], autonomy_rows[0]['started_at'])

    def test_u04_real_autonomy_wake_output_audit_is_clean_and_p7_feedback_links_experience(self):
        """The wake decision follows the lesson and the persisted run audit/feedback stay clean."""
        wake = self._autonomy_wake()
        wake.controller.run()

        rows = self._autonomy_rows(wake)
        self.assertEqual(len(rows), 1)
        record = rows[0]
        self.assertEqual(record['started_at'], wake.controller.rows[-1]['started_at'])

        # Requirement 3a: the scripted wake deliberately follows the lesson's priority/order wording.
        self.assertIn('医疗事项排最前', record['decision'])
        self.assertIn('按截止日分组', record['decision'])

        # Requirement 3b: output_audit exists and is genuinely clean (no narration / unbacked claim).
        audit = record.get('output_audit')
        self.assertIsInstance(audit, dict)
        self.assertIs(audit['clean'], True)
        self.assertEqual(audit['flags'], [])
        self.assertIs(audit['third_person_narration'], False)
        self.assertIs(audit['unbacked_tool_claim'], False)
        self.assertEqual(audit['successful_tools'], 0)

        # Requirement 3c: the run row links back to the injected experience.
        p7_feedback = record.get('p7_feedback')
        self.assertIsInstance(p7_feedback, dict)
        self.assertTrue(p7_feedback.get('request_id'))
        self.assertEqual(p7_feedback.get('experience_ids'), [EXP_ID])

        # Exposure accounting is real: the confirmed candidate saw one actual injection.
        candidate = _candidate_row(wake.chat, EXP_ID)
        self.assertGreaterEqual(int(candidate['verification'].get('exposed_count') or 0), 1)

        # Control: the same production audit does flag narration / unbacked tool claims, so the
        # clean result above is meaningful and not vacuous.
        self.assertIs(audit_autonomy_output('*looks around* ' + REPLY)['clean'], False)
        self.assertIs(audit_autonomy_output('我已经查看了待办，整理好了。')['clean'], False)

    def test_u04_real_autonomy_wake_records_autonomy_outcome_feedback(self):
        """AutonomyController records the clean wake outcome in the experience feedback ledger."""
        wake = self._autonomy_wake()
        wake.controller.run()

        rows = self._autonomy_rows(wake)
        self.assertEqual(len(rows), 1)
        record = rows[0]
        run_id = record['started_at']

        outcomes = [row for row in self._feedback_rows(wake)
                    if row.get('event_type') == 'autonomy_outcome']
        self.assertEqual(len(outcomes), 1, 'exactly one autonomy_outcome for the wake')
        event = outcomes[0]
        self.assertEqual(event.get('exp_id'), EXP_ID)
        self.assertEqual(event.get('autonomy_run_id'), run_id)
        self.assertEqual(event.get('result_id'), f'autonomy:{run_id}')
        self.assertEqual(event.get('evidence_ref'), f'autonomy:{run_id}')
        self.assertEqual(event.get('request_id'), record['p7_feedback']['request_id'])
        self.assertIs(event.get('clean'), True)
        self.assertEqual(event.get('ok_tool_count'), 0)
        self.assertEqual(event.get('failed_tool_count'), 0)
        # A clean wake with no objective tool result is L3 autonomy reflection, so it is recorded
        # as neutral evidence: per plan section 3.3 L3 reflections must never count as positive
        # evidence (that would let a solo self-narration promote itself). record_autonomy_outcome()
        # (veil/brain/experience_feedback.py) only derives 'neutral'/'negative' here, therefore the
        # M5 brief's "outcome == positive" cannot be produced by this wake path.
        self.assertEqual(event.get('outcome'), 'neutral')
        self.assertEqual(event.get('evidence_tier'), 'L3_autonomy_reflection')

        # The same wake also wrote delivery truth through the real Chat.send() path.
        deliveries = [row for row in self._feedback_rows(wake)
                      if row.get('event_type') == 'delivery_sent']
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].get('entry_mode'), 'autonomy')
        self.assertEqual(deliveries[0].get('exp_id'), EXP_ID)

        # Verification stats and candidate state stay consistent with a neutral L3 outcome.
        candidate = _candidate_row(wake.chat, EXP_ID)
        verification = candidate['verification']
        self.assertGreaterEqual(int(verification.get('exposed_count') or 0), 1)
        self.assertTrue(verification.get('last_exposed_at'))
        self.assertEqual(int(verification.get('positive_outcomes') or 0), 0)
        self.assertEqual(int(verification.get('negative_outcomes') or 0), 0)
        self.assertIs(verification.get('review_flag'), False)
        self.assertEqual(candidate['status'], 'confirmed',
                         'a neutral L3 outcome must neither promote nor demote the candidate')

    def test_u04_off_switch_and_allow_in_autonomy_off_keep_wake_injection_free(self):
        """The same wake path stays hint-free when P7 is OFF or blocked for autonomy."""
        # (a) P7 never enabled: the real wake must not inject anything.
        wake = self._autonomy_wake(enable_p7=False)
        wake.controller.run()
        self.assertEqual(wake.chat._turn_p7_entry_mode, 'autonomy')
        self.assertFalse(_has_hint_block(wake.model.calls[-1]))
        self.assertEqual(list(wake.chat._turn_p7_injected or []), [])
        log_rows = [row for row in self._context_rows(wake) if row.get('kind') == 'autonomy']
        self.assertEqual(len(log_rows), 1)
        self.assertEqual(log_rows[-1]['p7_experience_hints']['status'], 'disabled')
        self.assertEqual(log_rows[-1]['p7_experience_hints']['injected_items'], [])
        self.assertEqual([row for row in self._feedback_rows(wake)
                          if row.get('event_type') == 'autonomy_outcome'], [])

        # (b) P7 enabled but allow_in_autonomy=False: the same wake must still stay clean.
        _enable(wake.chat, allow_in_autonomy=False)
        wake.model.calls.clear()
        wake.controller.run()
        self.assertFalse(_has_hint_block(wake.model.calls[-1]))
        self.assertEqual(list(wake.chat._turn_p7_injected or []), [])
        log_rows = [row for row in self._context_rows(wake) if row.get('kind') == 'autonomy']
        self.assertEqual(len(log_rows), 2)
        self.assertEqual(log_rows[-1]['p7_experience_hints']['status'], 'skipped_entry_mode')
        self.assertEqual(log_rows[-1]['p7_experience_hints']['injected_items'], [])
        self.assertEqual(wake.chat.experience_hint_provider.diagnostics()['status'],
                         'skipped_entry_mode')
        records = self._autonomy_rows(wake)
        self.assertEqual(len(records), 2)
        for record in records:
            self.assertEqual(record['p7_feedback']['experience_ids'], [])
        self.assertEqual([row for row in self._feedback_rows(wake)
                          if row.get('event_type') == 'autonomy_outcome'], [])
        # The confirmed candidate is untouched by both blocked wakes.
        self.assertEqual(int(_candidate_row(wake.chat, EXP_ID)['verification'].get('exposed_count') or 0), 0)


if __name__ == '__main__':
    unittest.main()
