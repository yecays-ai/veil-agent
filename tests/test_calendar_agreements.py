import json
import threading
import tempfile
import unittest
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from veil.life.calendar_agreements import CalendarAgreements
from veil.life.life_records import LifeRecords

from veil.core.budget import Budget
from veil.system.ledger_recovery import Store
from decimal import Decimal
from dataclasses import field


@dataclass
class Config:
    id: str = 'peter'
    max_output_tokens: int = 2048
    provider: dict = field(default_factory=lambda: {
        'model': 'test', 'max_input_tokens': 8192, 'input_cny_per_million': Decimal(1),
        'cached_input_cny_per_million': Decimal(0), 'output_cny_per_million': Decimal(1)})


class CalendarAgreementsTest(unittest.TestCase):
    def test_auto_save_requires_undo_receipt_and_does_not_undo_a_different_revision(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            records = LifeRecords(store, 'peter')
            before = records.write({'kind':'event','title':'Original','date':date.today().isoformat()}, 'user')
            body = {'id':before['id'],'title':'Automatic'}
            with patch.object(store, 'append', side_effect=OSError('undo journal offline')):
                with self.assertRaises(OSError):
                    records.write(body, 'character', auto=True, undo_id='a' * 24)
            self.assertEqual(records.read(), [before])

            with patch.object(records, '_save_document', side_effect=OSError('calendar offline')):
                with self.assertRaises(OSError):
                    records.write(body, 'character', auto=True, undo_id='b' * 24)
            other = records.write({'id':before['id'],'title':'Manual'}, 'user')
            with self.assertRaisesRegex(ValueError, 'record changed'):
                records.undo_auto('b' * 24)
            self.assertEqual(records.read(), [other])

            records.write(body, 'character', auto=True, undo_id='c' * 24)
            reopened = LifeRecords(Store(Path(directory)), 'peter')
            self.assertEqual(reopened.undo_auto('c' * 24), other)
            self.assertEqual(reopened.read(), [other])

    def test_cancelled_agreement_is_revived_by_a_new_agreement(self):
        root=Path.cwd()/'.task-test-temp'
        root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as directory:
            logs=[]
            def append(path,event):
                logs.append((path,event))
                target=Path(directory)/path; target.parent.mkdir(parents=True,exist_ok=True)
                with target.open('a',encoding='utf-8') as handle:
                    handle.write(json.dumps(event,ensure_ascii=False)+'\n')
            store=SimpleNamespace(root=Path(directory),mutex=threading.RLock(),
                                  read_tail=lambda path, limit:[{'role':'user','content':'明天下午三点取快递'}],
                                  append=append)
            records=LifeRecords(store,'peter')
            target=(date.today()+timedelta(days=1)).isoformat()
            event=records.write({'kind':'event','title':'Package','date':target,'time':'15:00',
                                 'state':'cancelled'},'Lan')
            def model(*args,**kwargs):
                return json.dumps({'action':'create','date':target,'time':'15:00',
                                   'title':'Package','remind':False}),12,25,0
            budget = Budget(Store(Path(directory)))
            chat=SimpleNamespace(cfg=Config(),store=store,path='chat.jsonl',budget=budget,model=model,
                                 life_records=records)
            notices=[]
            CalendarAgreements(chat,notices.append)._process('明天下午三点取快递','好', [])
            rows=records.read()
            self.assertEqual(len(rows),1)
            self.assertEqual(rows[0]['id'],event['id'])
            self.assertEqual(rows[0]['state'],'active')
            self.assertEqual(logs[-1][1]['before']['state'],'cancelled')
            self.assertTrue(notices and notices[0].calendar_undo_id)
            records.undo_auto(logs[-1][1]['undo_id'])
            self.assertEqual(records.read()[0]['state'],'cancelled')

    def test_confirmation_preserves_date_at_end_of_long_history_row(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            records = LifeRecords(store, 'peter')
            cfg = Config()
            cfg.provider['max_input_tokens'] = 131072
            target = (date.today() + timedelta(days=1)).isoformat()

            def model(messages, **_kwargs):
                change = {'action': 'none'}
                if f'We meet on {target} at 15:00.' in messages[0]['content']:
                    change = {'action': 'create', 'date': target, 'time': '15:00', 'title': 'Meet'}
                return json.dumps(change), 12, 25, 0

            chat = SimpleNamespace(cfg=cfg, store=store, budget=Budget(store), model=model, life_records=records,
                                   path='chat.jsonl')
            row = {'role': 'user', 'content': 'x' * 66000 + f' We meet on {target} at 15:00.'}
            (Path(directory) / chat.path).write_text(json.dumps(row), encoding='utf-8')
            agent = CalendarAgreements(chat, lambda _notice: None)
            with patch.object(threading.Thread, 'start'):
                agent.consider('就这么定了', '好')
            agent._drain()
            rows = records.read()
            self.assertEqual([(r['date'], r['time'], r['title']) for r in rows], [(target, '15:00', 'Meet')])

    def test_clear_agreement_is_recorded_and_visible(self):
        root=Path.cwd()/'.task-test-temp'
        root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as directory:
            logs=[]
            store=SimpleNamespace(root=Path(directory),mutex=threading.RLock(),
                                  read_tail=lambda path, limit:[{'role':'user','content':'明天下午三点取快递'}],
                                  append=lambda path,event:logs.append((path,event)))
            target=(date.today()+timedelta(days=1)).isoformat()
            model=lambda *args,**kwargs:(json.dumps({'action':'create','date':target,'time':'15:00',
                                                       'title':'Get package','remind':False}),12,25,0)
            budget = Budget(Store(Path(directory)))
            chat=SimpleNamespace(cfg=Config(),store=store,path='chat.jsonl',budget=budget,model=model,
                                 life_records=LifeRecords(store,'peter'))
            notices=[]
            agent=CalendarAgreements(chat,notices.append)
            agent._process('明天下午三点一起取快递','好，约定了', [])
            rows=chat.life_records.read()
            self.assertEqual(len(rows),1)
            self.assertTrue(rows[0]['auto_recorded'])
            self.assertEqual(rows[0]['time'],'15:00')
            self.assertEqual(notices[0].life_id,rows[0]['id'])
            self.assertEqual(logs[0][1]['before'],None)
            chat.life_records.set_auto_record_enabled(False)
            self.assertFalse(chat.life_records.auto_record_enabled())
            agent.consider('明天三点再去','好')
            self.assertEqual(len(chat.life_records.read()),1)

    def test_confirm_and_cancel_turns_queue_in_order(self):
        root=Path.cwd()/'.task-test-temp'
        root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as directory:
            logs=[]; first_started=threading.Event(); release=threading.Event(); calls=[]
            history = [{'role': 'user', 'content': 'Next Friday at 3 PM, package pickup?'}]
            store=SimpleNamespace(root=Path(directory),mutex=threading.RLock(),
                                  read_tail=lambda path, limit: history[-limit:],
                                  append=lambda path,event:logs.append((path,event)))
            target=(date.today()+timedelta(days=1)).isoformat()
            records=LifeRecords(store,'peter')
            def model(messages, **kwargs):
                calls.append(messages[0]['content'])
                if len(calls)==1:
                    first_started.set(); release.wait(2)
                    decision={'action':'create','date':target,'time':'15:00','title':'Package','remind':False}
                else:
                    decision={'action':'cancel','id':records.read()[0]['id']}
                return json.dumps(decision),12,25,0
            budget = Budget(Store(Path(directory)))
            chat=SimpleNamespace(cfg=Config(),store=store,path='chat.jsonl',budget=budget,model=model,
                                 life_records=records)
            agent=CalendarAgreements(chat,lambda notice:None)
            agent.consider('就这么定了','那就定下了')
            self.assertTrue(first_started.wait(1))
            history[:] = [{'role': 'assistant', 'content': 'The package plan is booked.'}]
            agent.consider('取消刚才的约定','好，取消')
            history[:] = [{'role': 'user', 'content': 'Unrelated later chat'}]
            worker=agent.worker
            release.set(); worker.join(3)
            self.assertEqual(len(calls),2)
            self.assertIn('Next Friday at 3 PM', calls[0])
            self.assertIn('The package plan is booked.', calls[1])
            self.assertNotIn('Unrelated later chat', calls[1])
            self.assertEqual(records.read()[0]['state'],'cancelled')

    def test_auto_update_aborts_if_record_changed_during_model_call(self):
        root=Path.cwd()/'.task-test-temp'
        root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as directory:
            logs=[]
            store=SimpleNamespace(root=Path(directory),mutex=threading.RLock(),
                                  read_tail=lambda path, limit:[],append=lambda path,event:logs.append((path,event)))
            records=LifeRecords(store,'peter')
            event=records.write({'kind':'event','title':'Movie','date':(date.today()+timedelta(days=1)).isoformat(),
                                 'time':'15:00'},'Lan')
            def model(*args,**kwargs):
                records.write({'id':event['id'],'time':'16:00'},'Lan')
                return json.dumps({'action':'update','id':event['id'],'title':'New movie'}),12,25,0
            budget = Budget(Store(Path(directory)))
            chat=SimpleNamespace(cfg=Config(),store=store,path='chat.jsonl',budget=budget,model=model,
                                 life_records=records)
            CalendarAgreements(chat,lambda notice:None)._process('明天电影改个名字','好', [])
            current=records.read()[0]
            self.assertEqual(current['time'],'16:00')
            self.assertEqual(current['title'],'Movie')

    def test_real_tail_before_delayed_classification_and_budget_opt_out(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory))
            records=LifeRecords(store,'peter')
            calls=[]; notices=[]
            first_started=threading.Event(); release=threading.Event()
            tomorrow=(date.today()+timedelta(days=1)).isoformat()
            archive=Path(directory)/'chat.jsonl'
            def replace_history(label):
                rows=[{'role':'user','content':'outside-six'}]
                rows.extend({'role':'assistant','content':f'{label}-{i} '+('长'*23000 if i==5 else '')}
                            for i in range(6))
                archive.write_text('\n'.join(json.dumps(row,ensure_ascii=False) for row in rows),encoding='utf-8')
            def model(messages, **kwargs):
                instruction=messages[0]['content']
                calls.append(instruction)
                if len(calls)==1:
                    first_started.set()
                    release.wait(3)
                title=next((name for marker,name in [('Friday packing-5','Pack'),('Saturday shipping-5','Ship')]
                            if marker in instruction and '就这么定了' in instruction),None)
                return json.dumps({'action':'create','date':tomorrow,'title':title}
                                  if title else {'action':'none'}),12,25,0
            cfg=Config(); cfg.provider['max_input_tokens']=131072
            chat=SimpleNamespace(cfg=cfg,path=archive.name,store=store,budget=Budget(store),
                                 model=model,life_records=records)
            agent=CalendarAgreements(chat,notices.append)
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
            self.assertEqual({row['title'] for row in records.read()},{'Pack','Ship'})
            self.assertEqual(len(notices),2)
            records.set_auto_record_enabled(False)
            agent.consider('就这么定了','好')
            self.assertIsNone(agent.worker)
            agent._process('already queued', 'yes', [])
            self.assertEqual(len(calls),3)
            records.set_auto_record_enabled(True)
            chat.budget=Budget(store,0,0)
            agent._process('就这么定了','好',[{'role':'user','content':'Saturday shipping-5'}])
            self.assertEqual(len(calls),3)
            self.assertEqual(len(records.read()),2)
