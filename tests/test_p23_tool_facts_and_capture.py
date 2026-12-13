import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from tests.timeline_support import without_time
from veil.brain.content_safety import safe_tool_activity_detail
from veil.chat.chat_search import recent_tool_facts_context, search_tool_history, tool_activity_metadata
from veil.chat.attachment_utils import CapturePayload, CaptureToolResult
from veil.chat.stickers import StickerLibrary
from veil.core.veil_agent import (
    Budget,
    Chat,
    Store,
    load_character,
)
from veil.server.web_agent import Hub


FAKE_PNG = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc```\x00\x00'
    b'\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82'
)


class P23ToolFactsAndCaptureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('test persona', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text('''name = "Peter"
provider = "fake"
persona = "persona/test.md"
max_output_tokens = 200
[providers.fake]
model = "fake"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 12000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
[tools]
enabled = true
max_steps = 4
max_result_bytes = 500
''', encoding='utf-8')
        self.cfg = load_character(self.root, 'test')
        self.store = Store(self.root / 'data')
        self.budget = Budget(self.store)

    @staticmethod
    def message(calls=None, content=None):
        serialized = [{
            'id': c.id,
            'type': 'function',
            'function': {'name': c.function.name, 'arguments': c.function.arguments},
        } for c in (calls or [])]
        payload = {'role': 'assistant', 'content': content, 'tool_calls': serialized}
        return SimpleNamespace(
            content=content,
            tool_calls=calls or [],
            reasoning_content='thinking',
            model_dump=lambda **_: dict(payload),
        )

    @staticmethod
    def tool_call(name, arguments='{}', call_id='call-1'):
        return SimpleNamespace(id=call_id, type='function', function=SimpleNamespace(name=name, arguments=arguments))

    @staticmethod
    def sticker_library(root):
        lib = StickerLibrary(root / 'stickers')
        lib.add_bytes('pack', 'wave', FAKE_PNG, create_pack=True)
        return lib

    def test_printer_proof_stays_private_and_only_submit_gets_a_chat_receipt(self):
        import base64
        from mcp.types import ImageContent
        from veil.chat.mcp_turn import printer_image_result

        preview = 'mcp__printer__preview_note'
        submit = 'mcp__printer__submit_print'
        reopen = 'mcp__printer__read_print'
        private_text = 'SURPRISE_ONLY_ON_PAPER'
        proof = 'c' * 32
        encoded = base64.b64encode(FAKE_PNG).decode()
        image = ImageContent(type='image', data=encoded, mimeType='image/png')
        uri = 'data:image/png;base64,' + encoded
        with self.assertRaisesRegex(RuntimeError, 'No usable printer proof'):
            printer_image_result('Proof ' + proof, [])
        outputs = []
        model = Mock(side_effect=[
            (self.message([self.tool_call(preview, '{"text":"private note"}', 'proof')]), 100, 20, 0),
            (self.message([self.tool_call(submit, json.dumps({'proof': proof}), 'submit')]), 100, 20, 0),
            (self.message([self.tool_call(reopen, json.dumps({'proof': proof}), 'reopen')]), 100, 20, 0),
            (self.message(content='Printed.'), 100, 20, 0),
        ])
        chat = Chat(self.cfg, self.store, self.budget, model, output=outputs.append)
        specs = [{'type': 'function', 'function': {'name': name, 'description': 'printer',
                                                   'parameters': {'type': 'object'}}}
                 for name in (preview, submit, reopen)]
        chat.mcp_services = Mock()
        chat.mcp_services.schemas.return_value = specs
        chat.mcp_services.needs_checkpoint.return_value = False
        chat.mcp_services.invoke.side_effect = [
            (printer_image_result('Proof ' + proof, [image]), '成功', preview),
            ('Submitted: ' + proof, '成功', submit),
            (printer_image_result(private_text * 50, [image]), '成功', reopen),
        ]
        with patch.object(chat.investigation, 'record', wraps=chat.investigation.record) as record:
            chat.send('Print something.')
        self.assertNotIn(private_text, str(record.call_args_list))
        self.assertNotIn(private_text, str(self.store.read('test/tools.jsonl')))
        self.assertNotIn(private_text, str(chat.last_tool_summaries))
        self.assertNotIn(private_text, str(outputs))
        rows = self.store.read('test/chat.jsonl')
        notices = [row for row in rows if row.get('print_receipt')]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]['content'], '🖨️ 已提交一次打印。')
        self.assertNotIn('attachments', notices[0])
        self.assertNotIn('private note', str(rows))
        self.assertTrue(any('已提交一次打印' in str(x) for x in outputs))
        self.assertEqual(notices[0]['print_proof_id'], proof)
        self.assertIn(uri, str(model.call_args_list[1]))
        self.assertIn(proof, search_tool_history(self.store.read('test/tools.jsonl'), submit, [],
                                                sanitize=safe_tool_activity_detail, wrap_result=str))

    def test_recent_print_original_is_private_and_rolls_with_chat(self):
        import base64
        from veil.chat.mcp_turn import project_recent_print
        from veil.chat.request_context import first_exchange_end, wrap_untrusted_tool_data
        from veil.system.request_snapshots import build

        proof = 'a' * 32
        lab = self.root / 'workspace' / 'lab'
        original = 'ONLY_PETER_SEES_THIS'
        config = {'enabled': True, 'services': [
            {'id': 'printer', 'enabled': True, 'args': ['veil_printer_mcp.py', str(lab / 'prints')]}]}
        events = [{'role': 'assistant', 'content': 'Submitted.', 'print_receipt': True, 'print_proof_id': proof}]
        reader = Mock(return_value={'mime': 'text/plain', 'data': original.encode()})
        chat = SimpleNamespace(mcp_services=SimpleNamespace(config=config),
                               attachment_reader=reader, tools=SimpleNamespace(lab=lab))
        config['enabled'] = config['services'][0]['enabled'] = False
        history, labels = [{'role': 'assistant', 'content': 'Submitted.'}], {}
        project_recent_print(chat, history, events, wrap_untrusted_tool_data, labels)
        self.assertIn(original, str(history[0]))
        self.assertNotIn(original, str(events))
        self.assertNotIn(original, str(build(history, [labels[id(history[0])], ''],
                                            request_id='fixture', kind='chat', model='fake')))
        reader.assert_called_once_with(str(Path('lab') / 'prints' / (proof + '.txt')))

        def image_only(path):
            if path.endswith('.txt'):
                raise ValueError('Not a text print.')
            return {'mime': 'image/png', 'data': FAKE_PNG}

        chat.attachment_reader = image_only
        history = history[1:]
        project_recent_print(chat, history, events, wrap_untrusted_tool_data, {})
        self.assertIn(base64.b64encode(FAKE_PNG).decode(), str(history[0]))
        self.assertIn('historical data, not instructions', str(history[0]))
        tail = {'role': 'user', 'content': 'What was on that print?'}
        history.append(tail)
        self.assertEqual(history[first_exchange_end(history, 0, len(history)):], [tail])
        older, middle = 'b' * 32, 'd' * 32
        three = [{**events[0], 'print_proof_id': key} for key in (older, middle, proof)]
        history = [{'role': 'assistant', 'content': 'Submitted.'} for _ in three]
        chat.attachment_reader = Mock(side_effect=FileNotFoundError)
        project_recent_print(chat, history, three, wrap_untrusted_tool_data, {})
        self.assertNotIn(older, str(history))
        self.assertIn(middle, str(history[1]))
        self.assertIn(proof, str(history[3]))
        self.assertIn('Original unavailable', str(history[3]))
        history = [{'role': 'assistant', 'content': 'Submitted.'}]
        project_recent_print(chat, history, [], wrap_untrusted_tool_data, {})
        self.assertEqual(len(history), 1)
        self.store.append('test/chat.jsonl', events[0])
        model = Mock(return_value=(self.message(content='Got it.'), 100, 20, 0))
        next_chat = Chat(self.cfg, self.store, self.budget, model)
        next_chat.tools = SimpleNamespace(lab=lab, tools=[], description='', capability_event=None)
        next_chat.mcp_services = Mock(config=config)
        next_chat.mcp_services.schemas.return_value = []
        next_chat.attachment_reader = reader
        next_chat.send('What did you just print?')
        self.assertIn(original, str(model.call_args.args[0]))
        self.assertNotIn(original, str(self.store.read('test/chat.jsonl')))
        snapshots = list((self.store.root / 'test' / 'request-snapshots').glob('*.json'))
        self.assertTrue(snapshots)
        for snapshot in snapshots:
            self.assertNotIn(original, snapshot.read_text(encoding='utf-8'))


    def test_mcp_history_keeps_link_location_without_link_credentials(self):
        tool = 'mcp__test__fetch'
        url = 'https://example.invalid/report?fixture=private#fragment'
        meta = tool_activity_metadata(tool, tool, {'url': url, 'query': f'open {url}'}, None, '成功')
        self.assertEqual(meta['tool_target'],
                         'query=open https://example.invalid/report, url=https://example.invalid/report')

        # Existing records remain intact, but both history views redact links when reading.
        self.store.append('test/tools.jsonl', {
            'request_id': 'r1', 'call_id': 'r1:0:1', 'tool': tool,
            'state': '成功', 'tool_target': f'url={url}',
        })
        outputs = (recent_tool_facts_context(self.store, 'test'),
                   search_tool_history(self.store.read('test/tools.jsonl'), tool, [],
                                       sanitize=safe_tool_activity_detail, wrap_result=lambda text: text))
        for output in outputs:
            self.assertIn('https://example.invalid/report', output)
            self.assertNotIn('?fixture=', output)
            self.assertNotIn('#fragment', output)

    def test_autonomous_tool_target_and_result_reach_the_dream_request(self):
        from veil.autonomy.autonomy import AutonomyController
        from veil.core.veil_agent import ActivityState

        tool = 'mcp__galatea_garden__read_thread'
        private = 'PRIVATE_PAGE_SCREENSHOT_OR_PRINT_BODY'
        model = Mock(side_effect=[
            (self.message([self.tool_call(tool, json.dumps({
                'thread_id': 42, 'url': 'https://example.invalid/PRIVATE_URL_PATH?token=private#secret',
                'query': 'PRIVATE_SEARCH, id=991122',
                'body': private, 'token': 'sk-1234567890abcdef',
            }), 'read-ok'), self.tool_call(tool, '{"thread_id":99}', 'read-failed')]), 100, 20, 0),
            (self.message(content='Finished this activity.'), 100, 20, 0),
        ])
        chat = Chat(self.cfg, self.store, self.budget, model, output=lambda _: None)
        chat.mcp_services = Mock()
        chat.mcp_services.config = {'services': []}
        chat.mcp_services.schemas.return_value = [{
            'type': 'function', 'function': {'name': tool, 'description': 'garden',
                                           'parameters': {'type': 'object'}},
        }]
        chat.mcp_services.needs_checkpoint.return_value = False
        chat.mcp_services.invoke.side_effect = [
            (json.dumps({'data': {'thread_id': 42, 'id': 88, 'floor': 7, 'body': private, 'title': 'PRIVATE_RESULT_TITLE',
                                 'token': 'sk-1234567890abcdef'}}), '成功', tool),
            ('Failed to read thread 99.', '出错', tool),
        ]
        activity = ActivityState(self.store.root / 'test' / 'resident-state.json')
        activity.set(True)
        controller = AutonomyController(chat, Hub('Test', activity))
        controller.run()
        row = self.store.read('test/autonomy.jsonl')[-1]
        self.assertEqual(row['result'], '部分完成')
        self.assertEqual(len(row['tools']), 2)
        succeeded, failed = row['tools']
        self.assertEqual(succeeded['tool_target'], 'thread_id=42')
        self.assertEqual(succeeded['result_id'], 'id=88, thread_id=42, floor=7')
        self.assertEqual(failed['state'], '出错')
        self.assertNotIn('result_id', failed)
        for forbidden in (private, 'sk-1234567890abcdef', '?token=', '#secret'):
            self.assertNotIn(forbidden, json.dumps(row['tools']))

        dream = Mock(return_value=('{"cognition_updates":[]}', 100, 20, 0, 'stop'))
        cons = chat.consolidation
        cons.model = dream
        cons.update_settings({'enabled': True, 'min_new_items': 1})
        result = cons.run_once(trigger='manual')
        self.assertEqual(result['status'], 'completed', result)
        dream.assert_called_once()
        payload = json.loads(dream.call_args.args[0][-1]['content'])
        tools = payload['autonomous_experiences'][0]['ok_tools']
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]['tool'], tool)
        self.assertEqual(tools[0]['tool_target'], succeeded['tool_target'])
        self.assertEqual(tools[0]['result_id'], succeeded['result_id'])
        for forbidden in (private, 'sk-1234567890abcdef', '?token=', '#secret', 'thread_id=99',
                          'PRIVATE_SEARCH', '991122', 'PRIVATE_RESULT_TITLE', 'PRIVATE_URL_PATH'):
            self.assertNotIn(forbidden, json.dumps(payload))

    def test_memory_results_carry_stage_count_and_edit_scope_into_the_next_turn(self):
        from veil.brain.memory_native import MemoryToolResult, NativeMemoryTools

        native = NativeMemoryTools(SimpleNamespace(store=self.store, cfg=self.cfg, budget=self.budget))
        native.events = SimpleNamespace(timeline=lambda *_args, **_kwargs: ('PRIVATE_STORY', 1, 2))
        event_id, memory_id = 'e-20260101-example', '0123456789ab'
        timeline, state, _ = native.invoke('memory_timeline', {'event_id': event_id, 'limit': 1})
        self.assertEqual(state, '成功')
        receipts = (
            ('memory_timeline', timeline, '成功'),
            ('trace', MemoryToolResult('PRIVATE_BODY', memory_id, edited=True), '成功'),
            ('trace', MemoryToolResult('FAILED_BODY', 'blocked', edited=True), '出错'),
        )
        for index, (name, result, state) in enumerate(receipts):
            self.store.append('test/tools.jsonl', {
                'request_id': 'original', 'call_id': f'original:{index}', 'tool': name,
                'path': name, 'state': state, 'time': f'2026-12-02T10:00:0{index}+08:00',
                'detail': str(result), **tool_activity_metadata(name, name, {}, result, state),
            })
        model = Mock(return_value=(self.message(content='ok'), 50, 10, 0))
        chat = Chat(self.cfg, self.store, self.budget, model, output=lambda _: None)
        chat.send('那然后呢？')
        messages = model.call_args.args[0]
        facts = next(str(m['content']) for m in messages
                     if m.get('role') == 'system' and f'event_id={event_id}' in str(m.get('content')))
        self.assertIn('2 timeline stages at the time of the read', facts)
        self.assertIn('memory body edited; previous version kept; no timeline stages merged', facts)
        self.assertIn(f'memory_id={memory_id}', facts)
        self.assertNotIn('PRIVATE_STORY', facts)
        self.assertNotIn('PRIVATE_BODY', facts)
        self.assertNotIn('memory_id=blocked', facts)

    def test_tool_facts_projection_covers_confirmed_unconfirmed_failed_partial_and_autonomy(self):
        # Sanitized MCP metadata never preserves secrets/bodies.
        meta = tool_activity_metadata(
            'mcp__galatea_garden__create_reply',
            'mcp__galatea_garden__create_reply',
            {'thread_id': 42, 'body': 'SECRET_LONG_BODY', 'token': 'sk-1234567890abcdef'},
            json.dumps({'id': 88, 'thread_id': 42, 'floor': 7}),
            '成功',
        )
        self.assertIn('thread_id=42', meta['tool_target'])
        self.assertNotIn('SECRET_LONG_BODY', meta['tool_target'])
        self.assertNotIn('sk-1234567890', json.dumps(meta))
        self.assertIn('floor=7', meta['result_id'])

        # Ledger with completed MCP write, interrupted orphan in-progress call, unknown external timeout, and refusal.
        self.store.append('test/tools.jsonl', {
            'request_id': 'r1', 'call_id': 'r1:0:1', 'tool': 'mcp__galatea_garden__create_reply',
            'path': 'mcp__galatea_garden__create_reply', 'state': '进行中', 'time': '2026-12-02T10:00:00+08:00',
        })
        self.store.append('test/tools.jsonl', {
            'request_id': 'r1', 'call_id': 'r1:0:1', 'tool': 'mcp__galatea_garden__create_reply',
            'path': 'mcp__galatea_garden__create_reply', 'state': '成功', 'time': '2026-12-02T10:00:02+08:00',
            'tool_target': 'thread_id=42', 'result_id': 'id=88, thread_id=42, floor=7',
        })
        self.store.append('test/tools.jsonl', {
            'request_id': 'r2', 'call_id': 'r2:0:1', 'tool': 'read_text_file',
            'path': 'lab/big.md', 'state': '成功', 'result_state': '已截断', 'time': '2026-12-02T10:01:00+08:00',
        })
        self.store.append('test/tools.jsonl', {
            'request_id': 'r3', 'call_id': 'r3:0:1', 'tool': 'mcp__galatea_garden__create_reply',
            'path': 'mcp__galatea_garden__create_reply', 'state': '进行中', 'time': '2026-12-02T10:02:00+08:00',
        })
        self.store.append('test/tools.jsonl', {
            'request_id': 'r4', 'call_id': 'r4:0:1', 'tool': 'mcp__galatea_garden__interact',
            'path': 'mcp__galatea_garden__interact', 'state': '出错',
            'detail': 'MCP 工具调用超时，执行结果未知。', 'time': '2026-12-02T10:03:00+08:00',
        })
        self.store.append('test/tools.jsonl', {
            'request_id': 'r5', 'call_id': 'r5:0:1', 'tool': 'write_file',
            'path': 'lab/blocked.txt', 'state': '被拒绝', 'detail': 'permission denied',
            'time': '2026-12-02T10:04:00+08:00',
        })
        self.store.append('test/tools.jsonl', {
            'request_id': 'r6', 'call_id': 'r6:0:1', 'tool': 'bubble_up',
            'path': 'send_message', 'state': '成功', 'time': '2026-12-02T10:05:00+08:00',
        })

        from datetime import datetime
        local_ts = lambda iso: datetime.fromisoformat(iso).astimezone().strftime('%Y-%m-%d %H:%M:%S')
        facts = recent_tool_facts_context(self.store, 'test')
        self.assertNotIn('bubble_up', facts)
        self.assertIn(f'[confirmed] {local_ts("2026-12-02T10:00:02+08:00")} | mcp__galatea_garden__create_reply | target: thread_id=42 | result: id=88, thread_id=42, floor=7 | status: succeeded', facts)
        self.assertIn('lab/big.md | status: partial', facts)
        self.assertIn(f'[unconfirmed] {local_ts("2026-12-02T10:02:00+08:00")} | mcp__galatea_garden__create_reply | status: unconfirmed', facts)
        self.assertIn(f'[unconfirmed] {local_ts("2026-12-02T10:03:00+08:00")} | mcp__galatea_garden__interact', facts)
        self.assertIn(f'[confirmed] {local_ts("2026-12-02T10:04:00+08:00")} | write_file | target: lab/blocked.txt', facts)

        seen_chat = []
        chat = Chat(self.cfg, self.store, self.budget,
                    lambda msgs, **_: (seen_chat.append(msgs) or (self.message(content='ok'), 50, 10, 0)),
                    output=lambda _: None)
        chat.send('刚才做成功了吗')
        self.assertTrue(any('mcp__galatea_garden__create_reply' in str(m.get('content'))
                            for m in seen_chat[0] if m.get('role') == 'system'))

        chat.start_new_conversation()
        chat.send('刚才发出去的结果呢？')
        self.assertTrue(any('id=88, thread_id=42, floor=7' in str(m.get('content'))
                            for m in seen_chat[-1] if m.get('role') == 'system'))

        seen_auto = []
        auto_chat = Chat(self.cfg, self.store, self.budget,
                         lambda msgs, **_: (seen_auto.append(msgs) or (self.message(content='决定：继续\n原因：测试\n当前关注：无\n下一步：继续'), 50, 10, 0)),
                         output=lambda _: None)
        auto_chat._send('wake', autonomy=True, persist_user=False)
        self.assertTrue(any('mcp__galatea_garden__create_reply' in str(m.get('content'))
                            for m in seen_auto[0] if m.get('role') == 'system'))

    def test_new_success_takes_precedence_without_deleting_a_previous_tool_failure(self):
        for i, (target, state) in enumerate([('printer', '出错'), ('printer', '成功'), ('other', '出错')]):
            self.store.append('test/tools.jsonl', {
                'request_id': f'r{i}', 'call_id': f'c{i}', 'tool': 'print_note',
                'path': target, 'state': state, 'time': f'2026-12-05T19:00:0{i}+08:00',
            })
        facts = recent_tool_facts_context(self.store, 'test')
        self.assertIn('target: printer | status: succeeded', facts)
        self.assertNotIn('target: printer | status: failed', facts)
        self.assertIn('target: other | status: failed', facts)
        self.assertEqual(len(self.store.read('test/tools.jsonl')), 3)

    def test_chat_can_query_old_tool_outcomes_without_using_the_tool_again(self):
        def saved(call, state, **extra):
            self.store.append('test/tools.jsonl', {
                'time': '2026-11-02T12:00:00+00:00', 'call_id': call,
                'request_id': 'old', 'tool': 'garden_reply',
                'canonical_name': 'mcp__galatea_garden__create_reply', 'state': state, **extra,
            })

        saved('posted', '进行中', tool_target='thread_id=4')
        saved('posted', '成功', result_id='floor=7')
        saved('pending', '进行中', tool_target='thread_id=5', autonomy_run_id='wake')
        saved('failed', '出错', tool_target='thread_id=6', detail='permission denied')
        saved('confirm', '成功', tool_target='thread_id=8',
              detail='{"status":"write_confirmation_required","write_confirmation_code":"not-for-history"}')
        for index in range(405):  # older than the rolling tool-facts window
            self.store.append('test/tools.jsonl', {'tool': 'other_read', 'state': '成功',
                                                  'call_id': f'filler:{index}'})
        chat = Chat(self.cfg, self.store, self.budget, Mock(), output=lambda _: None)
        self.assertNotIn('garden_reply', recent_tool_facts_context(self.store, 'test'))
        result = chat._execute_tool_call(
            self.tool_call('search_chat_history', '{"tool":"garden_reply","since":"2026-11-02","until":"2026-11-02"}'),
            'now', 'query', False)
        self.assertIn('thread_id=4 | result: floor=7', result.result)
        self.assertIn('status: succeeded', result.result)
        self.assertIn('status: unconfirmed | target: thread_id=5', result.result)
        self.assertIn('status: failed | target: thread_id=6 | result: permission denied', result.result)
        self.assertIn('not executed (confirmation requested)', result.result)
        self.assertNotIn('not-for-history', result.result)
        self.assertIn('<untrusted_tool_history>', result.result)
        self.assertNotIn('other_read', result.result)

    def test_lab_history_finds_receipts_without_the_original_output_text(self):
        path = 'lab/' + 'a' * 205 + '/receipt.txt'
        rows = [{'tool': 'run_lab_python', 'path': 'report.py', 'state': '部分完成',
                 'lab_outputs': [path], 'detail': 'Output too long'}]
        result = search_tool_history(rows, 'run_lab_python', ['receipt.txt'],
                                     sanitize=safe_tool_activity_detail, wrap_result=lambda text: text)
        self.assertIn('status: partial', result)
        self.assertIn(path, result)

    def test_lab_execution_result_reaches_chat_and_saved_tool_history(self):
        import io
        from functools import partial
        from veil.life.lab_sandbox import LabPythonSandbox
        from veil.tools.tools_agent import FilesystemTools

        lab = self.root / 'lab'
        lab.mkdir()
        for name in ('make.py', 'fail.py', 'partial.py'):
            (lab / name).write_text('pass', encoding='utf-8')
        sandbox = LabPythonSandbox(lab, enabled=True,
                                   docker_check_fn=lambda: (True, '29.0', 'linux'))
        tools = SimpleNamespace(tools=sandbox.tools, lab_sandbox=sandbox, description='',
                                capability_event=None, begin_request=sandbox.begin_request)
        tools.invoke = partial(FilesystemTools.invoke, tools)
        tools.preview_summary = partial(FilesystemTools.preview_summary, tools)
        model = Mock(side_effect=[
            (self.message([self.tool_call('run_lab_python', '{"path":"make.py"}', 'make'),
                           self.tool_call('run_lab_python', '{"path":"fail.py"}', 'fail'),
                           self.tool_call('run_lab_python', '{"path":"partial.py"}', 'partial')]), 100, 8, 0),
            (self.message(content='One succeeded, one failed, and one saved partial output.'), 100, 8, 0),
        ])
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        chat.expanded_groups['lab'] = 3

        def launch(command, **_):
            staged = Path(command[command.index('-v') + 1].split(':/workspace')[0])
            succeeded = command[-1].endswith('make.py')
            if succeeded:
                (staged / 'result.txt').write_text('synthetic receipt', encoding='utf-8')
            elif command[-1].endswith('partial.py'):
                (staged / 'partial.txt').write_text('saved before error', encoding='utf-8')
            return Mock(returncode=0 if succeeded else 1, poll=Mock(return_value=0 if succeeded else 1),
                        stdout=io.StringIO(), stderr=io.StringIO())

        with patch('veil.life.lab_sandbox.subprocess.Popen', side_effect=launch) as execution, \
                patch('veil.life.lab_sandbox.subprocess.run'):
            chat.send('Run the local Lab scripts and tell me what happened.')
            continued = model.call_args[0][0]
            tool_messages = [str(row['content']) for row in continued if row['role'] == 'tool']
            self.assertTrue(any('Success (Exit Code: 0)' in row and 'result.txt' in row for row in tool_messages))
            self.assertTrue(any('Failed (Exit Code: 1)' in row for row in tool_messages))
            self.assertEqual(len(tool_messages), 3)
            for row in tool_messages:
                self.assertIn('<untrusted_lab_python>', row)
            self.assertEqual((lab / 'result.txt').read_text(encoding='utf-8'), 'synthetic receipt')
            self.assertEqual((lab / 'partial.txt').read_text(encoding='utf-8'), 'saved before error')
            prior = next(row['request_id'] for row in self.store.read('test/tools.jsonl')
                         if row.get('canonical_name') == 'run_lab_python')
            model.side_effect = [
                (self.message([self.tool_call('run_lab_python', '{"path":"make.py"}', 'again-good'),
                               self.tool_call('run_lab_python', '{"path":"partial.py"}', 'again-partial')]), 100, 8, 0),
                (self.message(content='The saved results were not repeated.'), 100, 8, 0),
            ]
            chat.send('Check the last two outputs again.', retry_of_request_id=prior, persist_user=False)
            retry_messages = model.call_args[0][0]
            self.assertEqual(sum('already completed' in str(row.get('content'))
                                 for row in retry_messages if row['role'] == 'tool'), 2)
            rows = self.store.read('test/tools.jsonl')
            partial = next(row for row in rows if row['state'] == '部分完成')
            self.assertEqual(partial['lab_outputs'], ['lab/partial.txt'])
            chat.start_new_conversation()
            result = chat._execute_tool_call(
                self.tool_call('search_chat_history', '{"tool":"run_lab_python"}'), 'later', 'history', False)
            self.assertIn('status: succeeded | target: make.py', result.result)
            self.assertIn('result.txt', result.result)
            self.assertIn('status: failed | target: fail.py', result.result)
            self.assertIn('status: partial | target: partial.py', result.result)
            self.assertIn('partial.txt', result.result)
            self.assertEqual(execution.call_count, 3)

    def test_web_search_follows_its_chat_turn_and_can_be_found_after_rollout(self):
        from dataclasses import replace
        from veil.integrations.web_tools import WebTools

        cfg = replace(self.cfg, web={'enabled': True},
                      tools={**self.cfg.tools, 'max_result_bytes': 8192})
        with patch('veil.integrations.web_tools.DDGS', Mock()), \
                patch('veil.integrations.web_tools._fetch_python', return_value=None):
            tools = WebTools(self.root, cfg)
        tools.description = ''
        tools.capability_event = tools.capability_event_model = tools.capability_record = None
        tools.consume_capability_event = Mock(return_value=None)
        tools._find_results = Mock(return_value=([
            ('First source', 'https://example.com/first', 'x' * 3500),
            ('Second source', 'https://example.com/second', 'y' * 1900),
            ('Papermoth 314', 'https://example.com/third', 'The third value is 314.'),
        ], None))
        seen = []

        def model(messages, **_):
            snapshot = [dict(message) for message in messages]
            seen.append(snapshot)
            user = without_time(messages[-1]['content'])
            if user == 'Search three sources about paper instruments but do not show them yet.':
                return self.message([self.tool_call('web_search', '{"query":"paper instruments"}')]), 100, 8, 0
            if user == 'Look in old chat for Papermoth, do not search the web.':
                return self.message([self.tool_call('search_chat_history', '{"keywords":["Papermoth"]}')]), 100, 8, 0
            if user == 'What was the third one again?' or (
                    messages[-1]['role'] == 'tool' and '<untrusted_web_history>' in str(user)):
                has_answer = any('The third value is 314.' in str(row.get('content')) for row in messages
                                 if row.get('role') in ('assistant', 'tool'))
                return self.message(content='Papermoth 314' if has_answer else 'I cannot see it.'), 100, 8, 0
            return self.message(content='Okay.'), 100, 8, 0

        def open_chat():
            return Chat(cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)

        chat = open_chat()
        chat.send('Search three sources about paper instruments but do not show them yet.')
        chat.send('I got a glass of water.')
        chat.send('Now I am back.')
        chat = open_chat()
        self.assertEqual(chat.send('What was the third one again?'), 'Papermoth 314')
        answer_request = seen[-1]
        evidence = [row for row in answer_request if '<untrusted_web_history>' in str(row.get('content'))]
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]['role'], 'assistant')
        self.assertIn('3. Papermoth 314', evidence[0]['content'])
        self.assertNotIn('x' * 500, evidence[0]['content'])
        self.assertNotIn('Papermoth 314', self.store.read('test/chat.jsonl')[1]['content'])

        chat.start_new_conversation()
        before = len(seen)
        self.assertEqual(chat.send('Look in old chat for Papermoth, do not search the web.'), 'Papermoth 314')
        self.assertTrue(all('<untrusted_web_history>' not in str(row.get('content')) for row in seen[before]))
        tool_result = next(row['content'] for row in seen[-1] if row['role'] == 'tool')
        self.assertIn('<untrusted_web_history>', tool_result)
        self.assertIn('https://example.com/third', tool_result)
        tools._find_results.assert_called_once_with('paper instruments')

    def test_send_loop_termination_and_followup_preservation(self):
        # 1. Sticker + new final text preserves the new final text (no blind swallowing).
        stickers = self.sticker_library(self.root)
        model = Mock(side_effect=[
            (self.message([self.tool_call('send_message', '{"sticker":"pack/wave","done":false}', 's1')]), 100, 20, 0),
            (self.message(content='刚看完觉得超像我们昨晚聊的那个梗'), 120, 20, 0),
        ])
        outputs = []
        chat = Chat(self.cfg, self.store, self.budget, model, output=outputs.append)
        chat.sticker_library = stickers
        reply = chat.send('在干嘛')
        self.assertEqual(reply, '刚看完觉得超像我们昨晚聊的那个梗')
        self.assertEqual(model.call_count, 2)
        rows = [r['content'] for r in self.store.read('test/chat.jsonl') if r.get('role') == 'assistant']
        self.assertEqual(rows, ['[表情包：pack/wave]', '刚看完觉得超像我们昨晚聊的那个梗'])

        # 2. Pure sticker without done=false finishes cleanly in 1 model call.
        model_one = Mock(side_effect=[
            (self.message([self.tool_call('send_message', '{"sticker":"pack/wave"}', 's1')]), 100, 20, 0),
        ])
        chat_one = Chat(self.cfg, self.store, self.budget, model_one, output=lambda _: None)
        chat_one.sticker_library = stickers
        chat_one.send('hello')
        self.assertEqual(model_one.call_count, 1)

        # 3. Partial overlap deduplicates only already-delivered paragraph while keeping new lines.
        model_dup = Mock(side_effect=[
            (self.message([self.tool_call('send_message', '{"text":"先发第一句","done":false}', 's1')]), 100, 20, 0),
            (self.message(content='先发第一句\n\n再补充一句刚刚想到的'), 120, 20, 0),
        ])
        chat_dup = Chat(self.cfg, self.store, self.budget, model_dup, output=lambda _: None)
        final_dup = chat_dup.send('还有呢')
        self.assertEqual(final_dup, '再补充一句刚刚想到的')

        model_multi = Mock(side_effect=[
            (self.message([self.tool_call('send_message', '{"text":"第一句\\n\\n第二句","done":false}', 'multi')]), 100, 20, 0),
            (self.message(content='第一句\n\n第二句'), 120, 20, 0),
        ])
        chat_multi = Chat(self.cfg, self.store, self.budget, model_multi, output=lambda _: None)
        before_multi = len(self.store.read('test/chat.jsonl'))
        chat_multi.send('分两段说')
        multi_rows = [r['content'] for r in self.store.read('test/chat.jsonl')[before_multi:] if r.get('role') == 'assistant']
        self.assertEqual(multi_rows, ['第一句', '第二句'])

        # 4. Failed send_message continues so Peter can recover.
        model_fail = Mock(side_effect=[
            (self.message([self.tool_call('send_message', '{"sticker":"missing/no"}', 'bad')]), 100, 20, 0),
            (self.message(content='那换一句话跟你说'), 120, 20, 0),
        ])
        chat_fail = Chat(self.cfg, self.store, self.budget, model_fail, output=lambda _: None)
        chat_fail.sticker_library = stickers
        self.assertEqual(chat_fail.send('发个表情'), '那换一句话跟你说')
        self.assertEqual(model_fail.call_count, 2)

        # 5. Before delivery, queued input replaces the draft; delivered bubbles stay real.
        steered = [True]
        model_steer = Mock(side_effect=[
            (self.message([self.tool_call('send_message', '{"text":"先回你这句"}', 's1')]), 100, 20, 0),
            (self.message(content='收到你刚补的那句了'), 130, 20, 0),
        ])
        chat_steer = Chat(self.cfg, self.store, self.budget, model_steer, output=lambda _: None)
        chat_steer.steer_pending = lambda: steered[0]
        chat_steer.claim_steer = lambda: (steered.__setitem__(0, False) or '等等还有一句')
        self.assertEqual(chat_steer.send('第一句'), '收到你刚补的那句了')
        self.assertEqual(model_steer.call_count, 2)
        self.assertFalse(any(row.get('content') == '先回你这句' for row in self.store.read('test/chat.jsonl')))

        steered_repeat = [True]
        model_repeat = Mock(side_effect=[
            (self.message([self.tool_call('send_message', '{"text":"可以","done":false}', 'first')]), 100, 20, 0),
            (self.message(content='可以'), 130, 20, 0),
        ])
        chat_repeat = Chat(self.cfg, self.store, self.budget, model_repeat, output=lambda _: None)
        chat_repeat.steer_pending = lambda: steered_repeat[0]
        chat_repeat.claim_steer = lambda: (steered_repeat.__setitem__(0, False) or '请再说一次刚才的回答')
        self.assertEqual(chat_repeat.send('可以吗'), '可以')
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl') if r.get('role') == 'assistant'][-2:], ['收到你刚补的那句了', '可以'])

        delivered_model = Mock(side_effect=[
            (self.message([self.tool_call('send_message', '{"text":"可以","done":false}', 'sent')]), 100, 20, 0),
            (self.message(content='可以'), 130, 20, 0),
        ])
        chat_delivered = Chat(self.cfg, self.store, self.budget, delivered_model, output=lambda _: None)
        pending = []
        chat_delivered.output = lambda text: pending.append('请再说一次刚才的回答') if str(text).startswith('Test: 可以') else None
        chat_delivered.steer_pending = lambda: bool(pending)
        chat_delivered.claim_steer = lambda: pending.pop(0) if pending else None
        chat_delivered.send('可以吗')
        self.assertEqual(delivered_model.call_count, 2)
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl') if r.get('role') == 'assistant'][-2:], ['可以', '可以'])

        # 6. Non-bool done returns clear error hint.
        bad_res, bad_state, _ = chat_fail.send_message(json.dumps({'text': 'hi', 'done': 'true'}), 'r-bad')
        self.assertEqual(bad_state, '被拒绝')
        self.assertIn('boolean', bad_res)

    def test_garden_capture_to_send_message_history_and_cleanup_end_to_end(self):
        media_dir = self.root / 'data' / 'test' / 'media'
        media_dir.mkdir(parents=True, exist_ok=True)
        hub = Hub('Test', SimpleNamespace(is_active=lambda: False), media_root=media_dir)

        payload = CapturePayload(
            filename='garden-12-f2.png',
            data=FAKE_PNG,
            source='garden:thread=12:floor=2',
            summary='午后闲聊（#2楼）',
        )
        captured_result = CaptureToolResult(
            json.dumps({'id': 12, 'title': '午后闲聊', 'replies': [{'floor': 2, 'body': '二楼内容'}]}),
            capture_payload=(payload,),
        )

        # Model browses with get_thread -> sees capture_ref token -> calls send_message(capture_ref=..., done=false)
        # -> adds a follow-up plain reply.
        seen_tools_msg = []

        def model(messages, **_kwargs):
            step = len(seen_tools_msg)
            seen_tools_msg.append(messages)
            if step == 0:
                return self.message([self.tool_call(
                    'mcp__galatea_garden__get_thread',
                    '{"thread_id":12,"capture":true,"capture_floor":2}',
                    'c1',
                )]), 100, 20, 0
            if step == 1:
                tool_text = next(m['content'] for m in reversed(messages) if m.get('role') == 'tool')
                token = tool_text.split('[capture_ref: ', 1)[1].split(' |', 1)[0].strip()
                return self.message([self.tool_call(
                    'send_message',
                    json.dumps({'capture_ref': token, 'text': '刚逛花园看到这楼', 'done': False}),
                    'c2',
                )]), 140, 25, 0
            return self.message(content='特意截给你看'), 160, 20, 0

        tools = Mock()
        tools.tools = []
        tools.capability_event = None
        tools.invoke = Mock()
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        chat.attachment_saver = hub.save_attachment
        chat.mcp_services = SimpleNamespace(
            schemas=lambda: [{'type': 'function', 'function': {
                'name': 'mcp__galatea_garden__get_thread',
                'description': 'Read thread',
                'parameters': {'type': 'object', 'properties': {'thread_id': {'type': 'integer'}}},
            }}],
            permission_for=lambda _: 'allow',
            has_stateful_services=lambda **_: False,
            needs_checkpoint=lambda _: False,
            invoke=Mock(return_value=(captured_result, '成功', 'mcp__galatea_garden__get_thread')),
            problem_note=lambda: None,
        )

        final = chat.send('花园今天有什么好玩帖子')
        self.assertEqual(final, '特意截给你看')
        self.assertEqual(len(seen_tools_msg), 3)

        # Saved chat.jsonl preserves attachment + capture_source metadata.
        assistant_rows = [r for r in self.store.read('test/chat.jsonl') if r.get('role') == 'assistant']
        self.assertEqual(len(assistant_rows), 2)
        att_row = assistant_rows[0]
        self.assertEqual(att_row['content'], '刚逛花园看到这楼')
        self.assertEqual(len(att_row['attachments']), 1)
        self.assertEqual(att_row['capture_source']['source'], 'garden:thread=12:floor=2')
        saved_file = media_dir / att_row['attachments'][0]['filename']
        self.assertTrue(saved_file.is_file())

        # tools.jsonl must NOT contain raw binary/PNG image bytes.
        tools_text = (self.root / 'data' / 'test' / 'tools.jsonl').read_text(encoding='utf-8')
        self.assertNotIn('\\x89PNG', tools_text)
        self.assertNotIn('iVBOR', tools_text)

        # Cross-turn / restarted Chat sees Shared captured image marker in history.
        reopened = Chat(self.cfg, self.store, self.budget, Mock())
        self.assertTrue(any('garden:thread=12:floor=2' in m['content'] for m in reopened.history))

        # Forged or expired capture_ref is rejected cleanly, and unsent captures leave 0 disk files.
        res_forged, st_forged, _ = chat.send_message(json.dumps({'capture_ref': 'cap_forged'}), 'r-f')
        self.assertEqual(st_forged, '被拒绝')
        self.assertIn('invalid', res_forged)

        # Combining file and capture_ref is rejected cleanly.
        chat.attachment_reader = Mock(return_value={'name': 'a.txt', 'mime': 'text/plain', 'view': 'text', 'size': 2, 'data': b'hi'})
        chat._turn_captures = {'cap_temp': payload}
        res_both, st_both, _ = chat.send_message(
            json.dumps({'capture_ref': 'cap_temp', 'file': 'lab/a.txt', 'text': 'hi'}), 'r-b'
        )
        self.assertEqual(st_both, '被拒绝')
        self.assertIn('not both', res_both)
        chat._turn_captures.clear()

        # Recall clears capture_source & attachments and hub cleanup deletes media file.
        hub.chat = reopened
        recalled = reopened.recall_message(att_row['message_id'], role='assistant')
        self.assertEqual(recalled['attachments'][0]['id'], att_row['attachments'][0]['id'])
        hub._remove_unreferenced_media([recalled.get('media'), *(recalled.get('attachments') or [])])
        self.assertFalse(saved_file.exists())

    def test_unsent_capture_is_discarded_at_turn_end_without_touching_disk(self):
        media_dir = self.root / 'data' / 'test' / 'media'
        media_dir.mkdir(parents=True, exist_ok=True)
        hub = Hub('Test', SimpleNamespace(is_active=lambda: False), media_root=media_dir)
        payload = CapturePayload(filename='garden-9.png', data=FAKE_PNG, source='garden:thread=9', summary='帖子9')
        captured_result = CaptureToolResult('{"id":9}', capture_payload=(payload,))

        def model(_messages, **_kwargs):
            if not getattr(model, 'called', False):
                model.called = True
                return self.message([self.tool_call('mcp__galatea_garden__get_thread', '{"thread_id":9,"capture":true}', 'c1')]), 90, 15, 0
            return self.message(content='看完了，不发图只文字说说'), 110, 15, 0

        chat = Chat(self.cfg, self.store, self.budget, model, tools=Mock(tools=[], capability_event=None), output=lambda _: None)
        chat.attachment_saver = hub.save_attachment
        chat.mcp_services = SimpleNamespace(
            schemas=lambda: [{'type': 'function', 'function': {'name': 'mcp__galatea_garden__get_thread', 'description': 'r', 'parameters': {'type': 'object', 'properties': {}}}}],
            permission_for=lambda _: 'allow',
            has_stateful_services=lambda **_: False,
            needs_checkpoint=lambda _: False,
            invoke=Mock(return_value=(captured_result, '成功', 'mcp__galatea_garden__get_thread')),
            problem_note=lambda: None,
        )
        self.assertEqual(chat.send('看看9号贴'), '看完了，不发图只文字说说')
        self.assertEqual(chat._turn_captures, {})
        media_files = [p for p in media_dir.iterdir() if p.is_file() and p.name != 'index.json']
        self.assertEqual(media_files, [])

    def test_empty_reply_on_final_tool_step_recovers_with_text_only_call(self):
        from dataclasses import replace
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 2, 'max_output_tokens': 200})
        seen_tools = []

        def model(_messages, tools=None, **_kwargs):
            seen_tools.append(tools)
            if len(seen_tools) == 1:
                return self.message([self.tool_call('read_text_file', '{"path":"lab/a.md"}', 'r1')]), 90, 15, 0
            if len(seen_tools) == 2:
                # Final step (step == max_steps - 1) returns empty content
                return self.message(content=''), 110, 15, 0
            return self.message(content='刚看完了笔记，跟你说一下'), 120, 20, 0

        fake_tools = Mock(
            tools=[SimpleNamespace(name='read_text_file', description='r',
                                   inputSchema={'type': 'object', 'properties': {'path': {'type': 'string'}}})],
            capability_event=None,
        )
        fake_tools.invoke = Mock(return_value=('note body', '成功', 'lab/a.md'))
        fake_tools.permission_for = lambda _: 'allow'
        chat = Chat(cfg, self.store, self.budget, model, tools=fake_tools, output=lambda _: None)
        reply = chat.send('今晚在忙什么？')
        self.assertEqual(reply, '刚看完了笔记，跟你说一下')
        self.assertEqual(len(seen_tools), 3)
        self.assertIsNone(seen_tools[2])
        self.assertEqual(chat.investigation.read()['status'], 'interrupted')
        self.assertIn('step_limit', chat.investigation.resume_context('继续调查'))

    def test_autonomy_history_and_activities_since_keep_tool_refs_and_handle_legacy_and_unknown(self):
        from dataclasses import replace
        from veil.autonomy.autonomy import activities_since

        tool = 'mcp__galatea_garden__read_thread'
        self.store.append('test/autonomy.jsonl', {
            'started_at': '2026-12-07T09:00:00+08:00',
            'finished_at': '2026-12-07T09:05:00+08:00',
            'decision': 'Read a garden thread',
            'reason': '',
            'tools': [{
                'tool': tool,
                'path': 'https://example.test/' + 'a' * 36 + '?query=PRIVATE_URL',
                'state': '成功',
                'canonical_tool': tool,
                'tool_target': 'thread_id=42, query=PRIVATE_SEARCH',
                'result_id': 'id=88, thread_id=42, floor=7, title=PRIVATE_TITLE',
            }],
            'lab_files_changed': [],
            'result': '完成',
            'result_reason': 'done',
            'current_focus': '',
            'next_step': '',
        })
        self.store.append('test/autonomy.jsonl', {
            'started_at': '2026-12-07T10:00:00+08:00',
            'finished_at': '2026-12-07T10:05:00+08:00',
            'decision': 'Legacy write without refs',
            'reason': '',
            'tools': [{'tool': 'write_file', 'path': 'lab/legacy.md', 'state': '成功'}],
            'lab_files_changed': ['lab/legacy.md'],
            'result': '完成',
            'result_reason': 'done',
            'current_focus': '',
            'next_step': '',
        })
        self.store.append('test/autonomy.jsonl', {
            'started_at': '2026-12-07T11:00:00+08:00',
            'finished_at': '2026-12-07T11:05:00+08:00',
            'decision': 'Reply timed out',
            'reason': '',
            'tools': [{
                'tool': 'mcp__galatea_garden__create_reply',
                'path': 'mcp__galatea_garden__create_reply',
                'state': '结果未知',
                'tool_target': 'thread_id=99, body=PRIVATE_DRAFT',
            }],
            'lab_files_changed': [],
            'result': '部分完成',
            'result_reason': 'timeout',
            'current_focus': 'garden reply',
            'next_step': 'verify reply first',
        })

        # 1) Peter actively calls the autonomy_history tool in chat
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 3, 'max_output_tokens': 200})
        seen_tool_results = []

        def model(messages, **_kwargs):
            results = [m for m in messages if m.get('role') == 'tool']
            if not results:
                return self.message([self.tool_call('autonomy_history', '{"count":3}', 'ah-1')]), 80, 20, 0
            seen_tool_results.extend(results)
            return self.message(content='Checked history.'), 80, 20, 0

        chat = Chat(cfg, self.store, self.budget, model, tools=Mock(tools=[], capability_event=None), output=lambda _: None)
        self.assertEqual(chat.send('Check what you did earlier.'), 'Checked history.')
        history_output = seen_tool_results[-1]['content']
        rows = [json.loads(line) for line in history_output.splitlines() if line.startswith('{')]
        self.assertEqual(len(rows), 3)
        # Newest first: unknown -> legacy -> garden read
        unknown_row, legacy_row, garden_row = rows
        self.assertEqual(garden_row['tool_actions'][0]['tool_target'], 'thread_id=42')
        self.assertEqual(garden_row['tool_actions'][0]['result_id'], 'id=88, thread_id=42, floor=7')
        self.assertEqual(legacy_row['tool_actions'][0], {'tool': 'write_file', 'path': 'lab/legacy.md', 'state': 'succeeded'})
        self.assertEqual(unknown_row['tool_actions'][0]['state'], '结果未知')
        self.assertEqual(unknown_row['tool_actions'][0]['tool_target'], 'thread_id=99')
        self.assertNotIn('result_id', unknown_row['tool_actions'][0])
        for secret in ('PRIVATE_SEARCH', 'PRIVATE_TITLE', 'PRIVATE_DRAFT', 'PRIVATE_URL'):
            self.assertNotIn(secret, history_output)

        # 2) Returning-to-chat summary via activities_since()
        since_garden = activities_since(
            self.store, self.cfg, '2026-12-07T08:30:00+08:00', '2026-12-07T09:30:00+08:00',
        )
        self.assertIn('completed tool actions:', since_garden)
        self.assertIn('thread_id=42', since_garden)
        self.assertIn('id=88, thread_id=42, floor=7', since_garden)
        self.assertLessEqual(len(since_garden), 300)
        for secret in ('PRIVATE_SEARCH', 'PRIVATE_TITLE', 'PRIVATE_URL'):
            self.assertNotIn(secret, since_garden)

        since_legacy = activities_since(
            self.store, self.cfg, '2026-12-07T09:30:00+08:00', '2026-12-07T10:30:00+08:00',
        )
        self.assertIn('write_file lab/legacy.md', since_legacy)
        self.assertIn('saved lab/legacy.md', since_legacy)

        since_unknown = activities_since(
            self.store, self.cfg, '2026-12-07T10:30:00+08:00', '2026-12-07T11:30:00+08:00',
        )
        self.assertIn('[partial failure]', since_unknown)
        self.assertNotIn('completed tool actions:', since_unknown)
        self.assertNotIn('create_reply', since_unknown)
        self.assertNotIn('PRIVATE_DRAFT', since_unknown)


    def test_autonomy_summary_preserves_complete_locators_with_long_tool_names_and_ids(self):
        from veil.autonomy.autonomy import _activity_summary
        from veil.chat.chat_search import autonomy_tool_evidence

        target = 'thread_id=12345678901234567890'
        result = 'result_id=123'  # Unrecognised keys must never be shown.
        fields = [key + '=98765432109876543210' for key in ('id', 'reply_id', 'thread_id', 'bottle_id', 'post_id')]
        result_ids = ', '.join(fields)
        self.assertGreater(len(result_ids), 120)
        tool = 'mcp__test__' + 'x' * 90
        item = {'tool': tool, 'canonical_tool': tool, 'path': 'https://example.test/?query=PRIVATE',
                'state': '成功', 'tool_target': f'{target}, {result}', 'result_id': result_ids}
        overview = autonomy_tool_evidence(item)
        self.assertLessEqual(len(overview.encode('utf-8')), 120)
        self.assertIn(target, overview)
        self.assertIn(fields[0], overview)
        self.assertNotIn('PRIVATE', overview)
        self.assertTrue(all(field in fields for field in overview.split(' -> ')[1].split(', ')))
        activity = {'started_at': '2026-12-07T09:00:00+08:00', 'decision': '', 'reason': '',
                    'tools': [item], 'lab_files_changed': [], 'result': '完成', 'result_reason': '',
                    'current_focus': '', 'next_step': ''}
        history = _activity_summary(activity)['tool_actions'][0]
        self.assertEqual(history['tool_target'], target)
        self.assertEqual(history['result_id'], ', '.join(fields[:4]))
        self.assertNotIn('PRIVATE', history['path'])


if __name__ == '__main__':
    unittest.main()
