import json
import threading
import tempfile
import unittest
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from veil.life.calendar_agreements import CalendarAgreements
from veil.life.life_records import LifeRecords

from veil.core.budget import Budget
from veil.system.ledger_recovery import Store
from decimal import Decimal


@dataclass
class Config:
    id: str = 'peter'
    max_output_tokens: int = 2048
    provider: dict = field(default_factory=lambda: {
        'model': 'test', 'max_input_tokens': 8192, 'input_cny_per_million': Decimal(1),
        'cached_input_cny_per_million': Decimal(0), 'output_cny_per_million': Decimal(1)})


class CalendarAgreementsTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory)
        self.store = Store(self.root)
        self.records = LifeRecords(self.store, 'peter')
        self.target = (date.today() + timedelta(days=1)).isoformat()
        self.cfg = Config()
        self.notices = []

    def agent(self, model):
        chat = SimpleNamespace(cfg=self.cfg, store=self.store, path='chat.jsonl',
                               budget=Budget(self.store), model=model, life_records=self.records)
        return CalendarAgreements(chat, self.notices.append)

    def history(self, rows):
        (self.root / 'chat.jsonl').write_text(
            ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows), encoding='utf-8')

    def journal(self):
        return self.store.read('peter/calendar-agreements.jsonl')

    def test_auto_save_requires_undo_receipt_and_does_not_undo_a_different_revision(self):
        before = self.records.write({'kind': 'event', 'title': 'Original', 'date': self.target}, 'user')
        body = {'id': before['id'], 'title': 'Automatic'}
        with patch.object(self.store, 'append', side_effect=OSError('undo journal offline')):
            with self.assertRaises(OSError):
                self.records.write(body, 'character', auto=True, undo_id='a' * 24)
        self.assertEqual(self.records.read(), [before])
        with patch.object(self.records, '_save_document', side_effect=OSError('calendar offline')):
            with self.assertRaises(OSError):
                self.records.write(body, 'character', auto=True, undo_id='b' * 24)
        other = self.records.write({'id': before['id'], 'title': 'Manual'}, 'user')
        with self.assertRaisesRegex(ValueError, 'record changed'):
            self.records.undo_auto('b' * 24)
        self.assertEqual(self.records.read(), [other])
        self.records.write(body, 'character', auto=True, undo_id='c' * 24)
        reopened = LifeRecords(Store(self.root), 'peter')
        self.assertEqual(reopened.undo_auto('c' * 24), other)
        self.assertEqual(reopened.read(), [other])
        # Same-timestamp manual edit must still reject undo_auto via revision, and before=None deletes cleanly once.
        with patch('veil.life.life_records.now', return_value='2026-11-25T20:00:00+08:00'):
            fresh = self.records.write({'kind': 'event', 'title': 'Walk', 'date': self.target}, 'Peter', auto=True, undo_id='d' * 24)
            self.assertIsNone(self.records.undo_auto('d' * 24))
            with self.assertRaises(ValueError):
                self.records.undo_auto('d' * 24)
            base = self.records.write({'kind': 'event', 'title': 'Walk', 'date': self.target, 'time': '20:00'}, 'Peter')
            auto_row = self.records.write({'id': base['id'], 'title': 'Long walk'}, 'Peter', auto=True, undo_id='e' * 24)
            manual = self.records.write({'id': auto_row['id'], 'remind': True, 'remind_before': 15}, 'Lan')
            self.assertEqual(manual['updated_at'], auto_row['updated_at'])
            with self.assertRaisesRegex(ValueError, 'record changed'):
                self.records.undo_auto('e' * 24)

    def test_cancelled_agreement_is_revived_by_a_new_agreement(self):
        event = self.records.write({'kind': 'event', 'title': 'Package', 'date': self.target,
                                    'time': '15:00', 'state': 'cancelled'}, 'user')
        decision = {'action': 'create', 'date': self.target, 'time': '15:00', 'title': 'Package'}
        self.agent(lambda *_a, **_kw: (json.dumps(decision), 12, 25, 0))._process('明天下午三点取快递', '好', [])
        row, = self.records.read()
        self.assertEqual((row['id'], row['state']), (event['id'], 'active'))
        receipt, = self.journal()
        self.assertEqual(receipt['before']['state'], 'cancelled')
        self.assertEqual(self.notices[0].calendar_undo_id, receipt['undo_id'])
        self.records.undo_auto(receipt['undo_id'])
        self.assertEqual(self.records.read()[0]['state'], 'cancelled')

    def test_calendar_sees_the_same_sealed_batch_as_chat(self):
        message = '[悄悄话]' + json.dumps({'secret': 'hidden-text', 'hint': 'visible-card'})
        batch = [{'role': 'user', 'content': 'tomorrow'}, {'role': 'user', 'content': message}]
        self.history([{'role': 'user', 'content': 'retracted', 'recalled': True}, *batch])
        agent = self.agent(None)
        with patch.object(threading.Thread, 'start'):
            agent.consider('tomorrow\n' + message, 'ok', user_events=batch)
        user, _, recent, _ = agent.pending.pop()
        for visible in (user, str(recent)):
            self.assertIn('tomorrow', visible)
            self.assertIn('visible-card', visible)
            self.assertNotIn('hidden-text', visible)
            self.assertNotIn('retracted', visible)

    def test_confirmation_preserves_date_at_end_of_long_history_row(self):
        self.cfg.provider['max_input_tokens'] = 131072

        def model(messages, **_kwargs):
            change = {'action': 'none'}
            if f'We meet on {self.target} at 15:00.' in messages[0]['content']:
                change = {'action': 'create', 'date': self.target, 'time': '15:00', 'title': 'Meet'}
            return json.dumps(change), 12, 25, 0

        self.history([{'role': 'user', 'content': 'x' * 66000 + f' We meet on {self.target} at 15:00.'}])
        agent = self.agent(model)
        with patch.object(threading.Thread, 'start'):
            agent.consider('就这么定了', '好')
        agent._drain()
        row, = self.records.read()
        self.assertEqual((row['date'], row['time'], row['title']), (self.target, '15:00', 'Meet'))

    def test_clear_agreement_is_recorded_and_visible(self):
        decision = {'action': 'create', 'date': self.target, 'time': '15:00', 'title': 'Get package'}
        agent = self.agent(lambda *_a, **_kw: (json.dumps(decision), 12, 25, 0))
        agent._process('明天下午三点一起取快递', '好，约定了', [])
        row, = self.records.read()
        self.assertTrue(row['auto_recorded'])
        self.assertEqual(row['time'], '15:00')
        self.assertEqual(self.notices[0].life_id, row['id'])
        self.assertIsNone(self.journal()[0]['before'])
        self.records.undo_auto(self.notices[0].calendar_undo_id)
        self.assertIsNone(agent.take_notice())

    def test_changed_chat_cannot_create_an_appointment(self):
        row = dict(message_id='plan', role='user', content='Meet tomorrow at 15:00')
        self.history([row])

        def model(*args, **kwargs):
            self.history([{**row, 'content': 'Cancelled'}])
            return json.dumps(dict(action='create', date=self.target, title='Meet')), 12, 25, 0

        agent = self.agent(model)
        with patch.object(threading.Thread, 'start'):
            agent.consider(row['content'], 'Yes', user_events=[row])
        agent._drain()
        self.assertEqual(self.records.read(), [])
        self.assertFalse(self.notices)

    def test_confirm_and_cancel_turns_queue_in_order(self):
        started, release = threading.Event(), threading.Event()
        calls = []

        def model(messages, **_kwargs):
            calls.append(messages[0]['content'])
            if len(calls) == 1:
                started.set()
                release.wait(3)
                decision = {'action': 'create', 'date': self.target, 'time': '15:00', 'title': 'Package'}
            else:
                decision = {'action': 'cancel', 'id': self.records.read()[0]['id']}
            return json.dumps(decision), 12, 25, 0

        agent = self.agent(model)
        self.history([{'role': 'user', 'content': 'Next Friday at 3 PM, package pickup?'}])
        agent.consider('就这么定了', '那就定下了')
        worker = agent.worker
        try:
            self.assertTrue(started.wait(2))
            self.history([{'role': 'assistant', 'content': 'The package plan is booked.'}])
            agent.consider('取消刚才的约定', '好，取消')
            self.history([{'role': 'user', 'content': 'Unrelated later chat'}])
        finally:
            release.set()
            worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(calls), 2)
        self.assertIn('Next Friday at 3 PM', calls[0])
        self.assertIn('The package plan is booked.', calls[1])
        self.assertNotIn('Unrelated later chat', calls[1])
        self.assertEqual(self.records.read()[0]['state'], 'cancelled')

    def test_auto_update_aborts_if_record_changed_during_model_call(self):
        event = self.records.write({'kind': 'event', 'title': 'Movie', 'date': self.target, 'time': '15:00'}, 'user')

        def model(*_args, **_kwargs):
            self.records.write({'id': event['id'], 'time': '16:00'}, 'user')
            return json.dumps({'action': 'update', 'id': event['id'], 'title': 'New movie'}), 12, 25, 0

        with patch('veil.life.life_records.now', return_value=event['updated_at']):
            self.agent(model)._process('明天电影改个名字', '好', [])
        current, = self.records.read()
        self.assertEqual((current['time'], current['title']), ('16:00', 'Movie'))

    def test_real_tail_before_delayed_classification_and_budget_opt_out(self):
        calls=[]
        first_started=threading.Event(); release=threading.Event()
        def replace_history(label):
            rows=[{'role':'user','content':'outside-six'}]
            rows.extend({'role':'assistant','content':f'{label}-{i} '+('长'*23000 if i==5 else '')}
                        for i in range(6))
            self.history(rows)
        def model(messages, **kwargs):
            instruction=messages[0]['content']
            calls.append(instruction)
            if len(calls)==1:
                first_started.set()
                release.wait(3)
            title=next((name for marker,name in [('Friday packing-5','Pack'),('Saturday shipping-5','Ship')]
                        if marker in instruction and '就这么定了' in instruction),None)
            return json.dumps({'action':'create','date':self.target,'title':title}
                              if title else {'action':'none'}),12,25,0
        self.cfg.provider['max_input_tokens'] = 131072
        agent = self.agent(model)
        replace_history('Friday packing')
        agent.consider('就这么定了','行')
        worker=agent.worker
        try:
            self.assertTrue(first_started.wait(2))
            replace_history('Saturday shipping')
            agent.consider('就这么定了','好呀')
            replace_history('weather tomorrow at 3 PM')
            agent.consider('明天三点会下雨吗','有可能下雨')
            replace_history('unrelated later chat')
        finally:
            release.set()
            worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(calls),3)
        for request,label in zip(calls,('Friday packing','Saturday shipping','weather tomorrow at 3 PM')):
            for i in range(6):
                self.assertIn(f'{label}-{i}',request)
            self.assertNotIn('outside-six',request)
            self.assertNotIn('unrelated later chat',request)
        self.assertEqual({row['title'] for row in self.records.read()},{'Pack','Ship'})
        self.assertEqual(len(self.notices),2)
        self.records.set_auto_record_enabled(False)
        agent.consider('就这么定了','好')
        self.assertIsNone(agent.worker)
        agent._process('already queued', 'yes', [])
        self.assertEqual(len(calls),3)
        self.records.set_auto_record_enabled(True)
        agent.chat.budget = Budget(self.store, 0, 0)
        agent._process('就这么定了','好',[{'role':'user','content':'Saturday shipping-5'}])
        self.assertEqual(len(calls),3)
        self.assertEqual(len(self.records.read()),2)
