import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.chat_fixture import write_character
from tests.timeline_support import without_time
from veil.brain.content_safety import safe_tool_activity_detail
from veil.chat import bubbles, message_actions, processing
from veil.chat import tool_dispatch as chat_dispatch
from veil.chat.attachment_utils import CapturePayload, CaptureToolResult
from veil.chat.chat_search import query_chat_history, search_tool_history
from veil.chat.stickers import StickerLibrary
from veil.core.facts import ToolHistory, tool_fact_rows, wrap_untrusted_tool_data
from veil.core.veil_agent import (
    Budget,
    Chat,
    Store,
)
from veil.server.web_agent import Hub
from veil.tools.tool_activity import recent_tool_facts_context, tool_activity_facts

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
        self.cfg = write_character(
            self.root,
            name='Peter',
            persona='test persona',
            model='fake',
            input_tokens=12000,
            output_tokens=200,
            config='[tools]\nenabled = true\nmax_steps = 4\nmax_result_bytes = 500',
        )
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

    def test_print_notice_survives_stop_and_never_answers_the_question(self):
        from veil.core.agent_types import RequestFailed
        from veil.core.veil_agent import ActivityState
        from veil.server.chat_timeline import restore_chat_timeline
        from veil.server.settings_notices import connect_approval_timeline

        submit = 'mcp__printer__submit_print'
        proof = 'b' * 32
        model = Mock(side_effect=[
            (self.message([self.tool_call(submit, json.dumps({'proof': proof}))]), 100, 20, 0),
            (self.message(content=''), 100, 20, 0)])
        chat = Chat(self.cfg, self.store, self.budget, model)
        hub = Hub('Peter', ActivityState(self.store.root / 'test/state.json'))
        hub.chat = chat
        chat.output = hub.output
        chat.message_receipt_output = hub.output
        connect_approval_timeline(hub, chat)
        chat.mcp_services = Mock()
        chat.mcp_services.schemas.return_value = [{'type': 'function', 'function': {
            'name': submit, 'description': 'printer', 'parameters': {'type': 'object'}}}]
        chat.mcp_services.needs_checkpoint.return_value = True
        chat.mcp_services.invoke.return_value = ('Submitted.', '成功', submit)
        with self.assertRaisesRegex(RequestFailed, '空内容'):
            chat.send('Print and tell me what it says.', message_id='question')
        chat.mcp_services.invoke.assert_called_once()
        reopened = Chat(self.cfg, self.store, self.budget, model)
        fresh = Hub('Peter', ActivityState(self.store.root / 'test/state.json'))
        fresh.chat = reopened
        restore_chat_timeline(fresh, reopened)
        ids = []
        for view in (hub, fresh):
            notices = [e for e in view.events if '已提交一次打印' in e['text']]
            self.assertEqual([e['kind'] for e in notices], ['system'])
            self.assertNotIn(proof, str(notices))
            ids.append(notices[0]['message_id'])
            self.assertEqual([e['message_id'] for e in view.events if e['kind'] == 'message_read'], ['question'])
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(processing.processing_batches(reopened)['question']['state'], 'failed')
        self.assertEqual(processing.latest_read_message_id(reopened), 'question')
        self.assertFalse(any(r['role'] == 'assistant' for r in self.store.read(chat.path)))

        def submitted(*_args, **_kwargs):
            chat.user_stop.set()
            return 'Submitted.', '成功', submit

        chat.mcp_services.invoke.side_effect = submitted
        model.side_effect = [(self.message([self.tool_call(submit, json.dumps({'proof': 'd' * 32}))]), 100, 20, 0)]
        with self.assertRaises(RequestFailed):
            chat.send('Print another.', message_id='second')
        self.assertEqual([r['print_proof_id'] for r in chat.history_events if r.get('print_receipt')], [proof, 'd' * 32])

    def test_printer_proof_stays_private_and_only_submit_gets_a_chat_receipt(self):
        import base64

        from mcp.types import ImageContent

        from veil.chat.attachment_utils import printer_image_result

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
        self.assertNotIn(private_text, str(chat.turn.tool_summaries))
        self.assertNotIn(private_text, str(outputs))
        rows = self.store.read('test/chat.jsonl')
        notices = [row for row in chat.history_events if row.get('print_receipt')]
        self.assertFalse(any(row.get('print_receipt') for row in rows))
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]['content'], '🖨️ 已提交一次打印。')
        self.assertNotIn('attachments', notices[0])
        self.assertNotIn('private note', str(rows))
        self.assertTrue(any('已提交一次打印' in str(x) for x in outputs))
        self.assertEqual(notices[0]['print_proof_id'], proof)
        self.assertIn(uri, str(model.call_args_list[1]))
        self.assertIn(proof, search_tool_history(ToolHistory.read(self.store, 'test'), submit, [],
                                                sanitize=safe_tool_activity_detail, wrap_result=str))

    def test_recent_print_original_is_private_and_rolls_with_chat(self):
        import base64

        from veil.chat.request_context import (
            first_exchange_end,
            fit_messages,
            project_recent_print,
        )
        from veil.core.facts import wrap_untrusted_tool_data

        proof = 'a' * 32
        lab = self.root / 'workspace' / 'lab'
        original = 'ONLY_PETER_SEES_THIS'
        config = {'enabled': True, 'services': [
            {'id': 'printer', 'enabled': True, 'args': ['veil_printer_mcp.py', str(lab / 'prints')]}]}
        events = [{'role': 'assistant', 'content': 'Submitted.', 'print_receipt': True, 'print_proof_id': proof}]
        reader = Mock(return_value={'mime': 'text/plain', 'data': original.encode()})
        chat = SimpleNamespace(mcp_services=SimpleNamespace(config=config),
                               attachment_reader=reader, files=SimpleNamespace(lab=lab))
        config['enabled'] = config['services'][0]['enabled'] = False

        def image_only(path):
            if path.endswith('.txt'):
                raise ValueError('Not a text print.')
            return {'mime': 'image/png', 'data': FAKE_PNG}

        chat.attachment_reader = image_only
        history = [{'role': 'assistant', 'content': 'Submitted.'}]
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
        next_chat.files = SimpleNamespace(lab=lab, host_execution_enabled=False)
        next_chat.mcp_services = Mock(config=config)
        next_chat.mcp_services.schemas.return_value = []
        next_chat.attachment_reader = reader
        def without_optional(*args, **kwargs):
            kwargs['auxiliary_allowance'] = 0
            return fit_messages(*args, **kwargs)

        with patch('veil.chat.request_context.fit_messages', side_effect=without_optional):
            next_chat.send('What did you just print?')
        self.assertIn(original, str(model.call_args.args[0]))
        reader.assert_called_once_with(str(Path('lab') / 'prints' / (proof + '.txt')))
        self.assertNotIn(original, str(self.store.read('test/chat.jsonl')))
        snapshots = list((self.store.root / 'test' / 'request-snapshots').glob('*.json'))
        self.assertTrue(snapshots)
        for snapshot in snapshots:
            self.assertNotIn(original, snapshot.read_text(encoding='utf-8'))


    def test_empty_mcp_arguments_match_the_effect_on_retry(self):
        name = 'mcp__fixture__publish'
        invalid, empty, retry = [self.message([self.tool_call(name, raw, key)])
                                 for key, raw in (('invalid', 'null'), ('old', ''), ('new', '{}'))]
        done = self.message(content='Done.')
        model = Mock(side_effect=[(step, 50, 5, 0) for step in (invalid, done, empty, done, retry, done)])
        chat = Chat(self.cfg, self.store, self.budget, model, output=lambda _: None)
        schema = {'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}
        with (patch.object(chat.mcp_services, 'schemas', return_value=[schema]),
              patch.object(chat.mcp_services, 'needs_checkpoint', return_value=True),
              patch.object(chat.mcp_services, 'invoke', return_value=('posted', '成功', name)) as invoke):
            chat.send('Invalid input.')
            invoke.assert_not_called()
            self.assertIn('not a valid JSON object', model.call_args.args[0][-1]['content'])
            chat.send('Publish once.')
            chat.send('Review the receipt.', persist_user=False, retry_of_request_id=chat.turn.request_id)
        invoke.assert_called_once()
        self.assertEqual(invoke.call_args.args[1], {})
        self.assertIn('already completed', model.call_args.args[0][-1]['content'])

    def test_confirmation_survives_result_clipping_and_reopening_chat(self):
        from veil.server.activity_view import tool_activity_snapshot
        from veil.server.chat_timeline import restore_chat_timeline

        name = 'mcp__fixture__save'
        request = self.message([self.tool_call(name, '{}', 'write')])
        model = Mock(side_effect=[(request, 50, 5, 0), (self.message(content='Waiting.'), 50, 5, 0)])
        hub = Hub('Test', SimpleNamespace(enabled=lambda: False))
        chat = hub.chat = Chat(self.cfg, self.store, self.budget, model, output=hub.output)
        schema = {'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}
        payload = json.dumps({'status': 'write_confirmation_required', 'hint': 'x' * 50000})
        with (patch.object(chat.mcp_services, 'schemas', return_value=[schema]),
              patch.object(chat.mcp_services, 'needs_checkpoint', return_value=True),
              patch.object(chat.mcp_services, 'invoke', return_value=(payload, '成功', name))):
            chat.send('Save once.', message_id='save')
        self.assertIn('结果已截断', model.call_args.args[0][-1]['content'])
        self.assertIn('tool requested confirmation', model.call_args.args[0][-1]['content'])
        row = self.store.read('test/tools.jsonl')[-1]
        self.assertEqual((row['fact_status'], row['result_state']), ('confirmation_required', '已截断'))
        self.assertIn('待确认', str(hub.snapshot(0)['events']))
        hub.chat = Chat(self.cfg, self.store, self.budget, model)
        restore_chat_timeline(hub, hub.chat)
        self.assertIn('待确认', next(e['text'] for e in hub.snapshot(0)['events'] if e.get('history') and e['kind'] == 'trace'))
        self.assertEqual(tool_activity_snapshot(hub)[0][0]['state'], '待确认')
        self.assertIn('confirmation requested by tool', recent_tool_facts_context([row]))

    def test_mcp_history_keeps_link_location_without_link_credentials(self):
        tool = 'mcp__test__fetch'
        url = 'https://example.invalid/report?fixture=private#fragment'
        _, meta = tool_activity_facts(tool, {'url': url, 'query': f'open {url}'}, None, '成功')
        self.assertEqual(meta['tool_target'],
                         'query=open https://example.invalid/report, url=https://example.invalid/report')

        # Existing records remain intact, but both history views redact links when reading.
        self.store.append('test/tools.jsonl', {
            'request_id': 'r1', 'call_id': 'r1:0:1', 'tool': tool,
            'state': '成功', 'tool_target': f'url={url}',
        })
        outputs = (recent_tool_facts_context(self.store.read_tail('test/tools.jsonl', 400)),
                   search_tool_history(ToolHistory.read(self.store, 'test'), tool, [],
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
                'body': private, 'token': 'fake-credential',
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
                                 'token': 'fake-credential'}}), '成功', tool),
            ('Failed to read thread 99.', '出错', tool),
        ]
        activity = ActivityState(self.store.root / 'test' / 'resident-state.json')
        activity.set(True)
        controller = AutonomyController(chat, Hub('Test', activity))
        controller.run()
        row = self.store.read('test/autonomy.jsonl')[-1]
        self.assertEqual(row['result'], '已结束')
        self.assertEqual(len(row['tools']), 2)
        succeeded, failed = row['tools']
        self.assertEqual(succeeded['tool_target'], 'thread_id=42')
        self.assertEqual(succeeded['result_id'], 'id=88, thread_id=42, floor=7')
        self.assertEqual(failed['state'], '出错')
        self.assertNotIn('result_id', failed)
        for forbidden in (private, 'fake-credential', '?token=', '#secret'):
            self.assertNotIn(forbidden, json.dumps(row['tools']))

        evidence_pages = []

        def dream(messages, **kwargs):
            receipts = [item for item in messages if item['role'] == 'tool']
            if not receipts:
                directory = json.loads(messages[-1]['content'])
                args = {'view': 'detail', 'activity_id': directory['autonomy_activities'][0]['activity_id']}
            else:
                page = json.loads(receipts[-1]['content'])
                evidence_pages.append(page['text'])
                if page['next_offset'] is None:
                    return self.message(content='Reviewed activity.'), 100, 20, 0, 'stop'
                args = {'view': 'detail', 'activity_id': page['activity_id'],
                        'offset': page['next_offset'], 'version': page['version']}
            return self.message([self.tool_call('my_log', json.dumps(args), f'activity-{len(evidence_pages)}')]), 100, 20, 0, 'tool_calls'

        cons = chat.consolidation
        cons.model = dream
        cons.update_settings({'enabled': True})
        result = cons.run_once(trigger='manual')
        self.assertEqual(result['status'], 'completed', result)
        payload = json.loads(''.join(evidence_pages))
        tools = payload['ok_tools']
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]['tool'], tool)
        self.assertEqual(tools[0]['tool_target'], succeeded['tool_target'])
        self.assertEqual(tools[0]['result_id'], succeeded['result_id'])
        for forbidden in (private, 'fake-credential', '?token=', '#secret', 'thread_id=99',
                          'PRIVATE_SEARCH', '991122', 'PRIVATE_RESULT_TITLE', 'PRIVATE_URL_PATH'):
            self.assertNotIn(forbidden, json.dumps(payload))

    def test_tool_facts_projection_covers_confirmed_unconfirmed_failed_partial_and_autonomy(self):
        # Sanitized MCP metadata never preserves secrets/bodies.
        _, meta = tool_activity_facts(
            'mcp__galatea_garden__create_reply',
            {'thread_id': 42, 'body': 'SECRET_LONG_BODY', 'token': 'fake-credential'},
            json.dumps({'id': 88, 'thread_id': 42, 'floor': 7}),
            '成功',
        )
        self.assertIn('thread_id=42', meta['tool_target'])
        self.assertNotIn('SECRET_LONG_BODY', meta['tool_target'])
        self.assertNotIn('fake-credential', json.dumps(meta))
        self.assertIn('floor=7', meta['result_id'])

        from datetime import datetime

        reply = 'mcp__galatea_garden__create_reply'
        interact = 'mcp__galatea_garden__interact'
        entries = (
            ('r1', '00:00', reply, '进行中', {}),
            ('r1', '00:02', reply, '成功', meta),
            ('r2', '01:00', 'read_notes', '成功', {'path': 'lab/big.md', 'result_state': '已截断'}),
            ('r3', '02:00', reply, '进行中', {}),
            ('r7', '02:10', 'scribble', '部分完成', {'path': 'part.txt', 'result_state': '已截断'}),
            ('r8', '02:20', 'scribble', '已停止', {'path': 'stop.txt'}),
            ('r9', '02:30', 'scribble', '成功', {'path': 'done.txt', 'fact_status': 'partial', 'result_state': '结果过长'}),
            ('r4', '03:00', interact, '出错', {'detail': 'MCP 工具调用超时，执行结果未知。'}),
            ('r5', '04:00', 'scribble', '被拒绝', {'path': 'lab/blocked.txt', 'detail': 'permission denied'}),
            ('r6', '05:00', 'bubble_up', '成功', {'path': 'bubble_up'}),
        )
        for req, minute, tool, state, facts in entries:
            self.store.append('test/tools.jsonl', {
                'request_id': req, 'call_id': req + ':0:1', 'tool': tool, 'path': tool, 'state': state,
                'time': f'2026-12-02T10:{minute}+08:00', **facts,
            })

        def local_ts(minute):
            return datetime.fromisoformat(f'2026-12-02T10:{minute}+08:00').astimezone().strftime('%Y-%m-%d %H:%M:%S')

        facts = recent_tool_facts_context(self.store.read_tail('test/tools.jsonl', 400))
        for expected in (
            f'[confirmed] {local_ts("00:02")} | {reply} | target: thread_id=42 | result: id=88, thread_id=42, floor=7 | status: succeeded',
            'lab/big.md | status: succeeded | result truncated',
            'part.txt | status: partial | result truncated',
            'stop.txt | status: stopped',
            'done.txt | status: succeeded | result omitted',
            f'[unconfirmed] {local_ts("02:00")} | {reply} | status: unconfirmed',
            f'[unconfirmed] {local_ts("03:00")} | {interact}',
            f'[confirmed] {local_ts("04:00")} | scribble | target: lab/blocked.txt',
        ):
            self.assertIn(expected, facts)
        self.assertNotIn('bubble_up', facts)
        for state, status in [('成功', 'succeeded'), ('部分完成', 'partial'), ('待确认', 'confirmation requested by tool'),
                              ('被拒绝', 'rejected')]:
            long_receipt = dict(tool='mcp__github__create_pull_request', path='repo=' + 'a' * 90, state=state,
                                result_id='title=' + 'b ' * 68, result_state='已截断')
            self.assertIn(f'status: {status} | result truncated', recent_tool_facts_context([long_receipt]))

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
        auto_chat.send('wake', autonomy=True, persist_user=False)
        self.assertTrue(any('mcp__galatea_garden__create_reply' in str(m.get('content'))
                            for m in seen_auto[0] if m.get('role') == 'system'))

    def test_new_success_does_not_hide_an_unrelated_failure_on_the_same_target(self):
        for i, (target, state) in enumerate([('printer', '出错'), ('printer', '成功'), ('other', '出错')]):
            self.store.append('test/tools.jsonl', {
                'request_id': f'r{i}', 'call_id': f'c{i}', 'tool': 'print_note',
                'path': target, 'state': state, 'time': f'2026-12-05T19:00:0{i}+08:00',
            })
        facts = recent_tool_facts_context(self.store.read_tail('test/tools.jsonl', 400))
        self.assertIn('target: printer | status: succeeded', facts)
        self.assertIn('target: printer | status: failed', facts)
        self.assertIn('target: other | status: failed', facts)
        self.assertEqual(len(self.store.read('test/tools.jsonl')), 3)

    def test_saved_calls_follow_appends_late_verification_and_file_replacement(self):
        path = 'test/tools.jsonl'
        pending = dict(request_id='one', call_id='a', tool='fixture', state='进行中', tool_target='first')
        self.store.append(path, pending)
        self.store.append(path, dict(pending, request_id='two', state='成功', tool_target='second'))
        self.store.append(path, dict(tool='legacy', state='成功'))
        old = ToolHistory.read(self.store, 'test')
        self.store.append(path, dict(pending, state='已核实执行', verified_by='user'))
        self.store.append(path, dict(pending, state='成功', result_state='已截断'))
        latest = ToolHistory.read(self.store, 'test')
        self.assertTrue(old.outcome(('one', 'a'))[1])
        self.assertEqual(latest.outcome(('one', 'a'))[0]['state'], '已核实执行')
        self.assertEqual(list(latest.newest()), list(tool_fact_rows(self.store.read(path), newest_first=True)))
        self.assertEqual([r.get('tool_target') for r, _ in latest.newest()], [None, 'second', 'first'])
        self.store.remove_records(path, {0, 3, 4})
        self.assertEqual([r['tool'] for r, _ in ToolHistory.read(self.store, 'test').newest()], ['legacy', 'fixture'])
        self.assertEqual(len(list(latest.newest())), 3)

    def test_warm_lookup_only_groups_the_appended_rows(self):
        from veil.core import facts

        path = self.store.root / 'test/tools.jsonl'
        path.parent.mkdir(exist_ok=True)
        line = json.dumps(dict(tool='legacy', state='成功')) + '\n'
        path.write_text(line * 1000, encoding='utf-8')
        ToolHistory.read(self.store, 'test')
        self.store.append('test/tools.jsonl', dict(tool='latest', state='成功'))
        with patch.object(facts, '_tool_call_key', wraps=facts._tool_call_key) as key:
            row, _ = next(ToolHistory.read(self.store, 'test').newest())
            self.assertEqual(row['tool'], 'latest')
            self.assertLessEqual(key.call_count, 2)
        with path.open('a', encoding='utf-8') as out:
            out.write(line.rstrip())
        for _ in range(2):
            self.assertEqual(len(list(ToolHistory.read(self.store, 'test').newest())), 1002)

    def test_history_rejects_bad_filters_but_accepts_an_empty_result(self):
        chat = Chat(self.cfg, self.store, self.budget, Mock(), output=lambda _: None)
        for args, state in [
            (dict(tool='*', since='bad'), '被拒绝'), (dict(tool=' '), '被拒绝'),
            (dict(tool='*', since='2026-11-05', until='2026-11-04'), '被拒绝'),
            ({}, '被拒绝'), (dict(since='2026-1-01'), '被拒绝'),
            (dict(since=20261105), '被拒绝'), (dict(since='2026-11-05junk'), '被拒绝'),
            (dict(keywords=['badge'], since='nonsense'), '被拒绝'),
            (dict(since='2026-11-05', until='2026-11-04'), '被拒绝'),
            (dict(tool='*', keywords=24), '被拒绝'), (dict(keywords=['badge', 1]), '被拒绝'),
            (dict(tool='*', message_id='chat:a'), '被拒绝'),
            (dict(tool='never_used'), '成功'), (dict(keywords=['never_used']), '成功'),
        ]:
            call = self.tool_call('dig_back', json.dumps(args))
            result = chat_dispatch._execute_tool_call(chat, call, 'now', 'query', False)
            self.assertEqual(result.state, state, args)

    def test_tool_history_pages_same_day_and_keeps_cursor_after_append(self):
        chat = Chat(self.cfg, self.store, self.budget, Mock(), output=lambda _: None)
        for i in range(8):
            self.store.append('test/tools.jsonl', dict(request_id=f'r{i}', call_id='c', tool='read_notes',
                time='2026-11-02T12:00:00+00:00', state='成功', tool_target='notes.txt', detail=f'fixture-{i} ' + '字' * 180))
        args = dict(tool='read_notes', since='2026-11-02', until='2026-11-02')
        seen = []
        for n in range(8):
            page, state = query_chat_history(chat, args, wrap_untrusted_tool_data)
            self.assertEqual(state, '成功')
            self.assertLessEqual(len(page.encode()), 500)
            seen.extend(re.findall(r'fixture-(\d+)', page))
            if not (after := re.search(r'next_after: "([^"]*)"', page)[1]):
                break
            if n == 0:
                self.store.append('test/tools.jsonl', dict(request_id='new', call_id='c', tool='read_notes',
                    time='2026-11-02T12:00:01+00:00', state='成功', detail='fixture-new'))
            args['after'] = after
        self.assertEqual(seen, [str(i) for i in reversed(range(8))])
        args['after'] = 'bad'
        _, state = query_chat_history(chat, args, wrap_untrusted_tool_data)
        self.assertEqual(state, '被拒绝')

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
        saved('rejected', '被拒绝', tool_target='thread_id=7', detail='not allowed')
        saved('confirm', '成功', tool_target='thread_id=8',
              detail='{"status":"write_confirmation_required","write_confirmation_code":"not-for-history"}')
        for index in range(405):  # older than the rolling tool-facts window
            self.store.append('test/tools.jsonl', {'tool': 'other_read', 'state': '成功',
                                                  'call_id': f'filler:{index}'})
        chat = Chat(self.cfg, self.store, self.budget, Mock(), output=lambda _: None)
        self.assertNotIn('garden_reply', recent_tool_facts_context(self.store.read_tail('test/tools.jsonl', 400)))
        args = dict(tool='garden_reply', since='2026-11-02', until='2026-11-02')
        pages = []
        for i in range(5):
            result = chat_dispatch._execute_tool_call(chat, self.tool_call('dig_back', json.dumps(args)),
                                                       'now', f'query{i}', False)
            self.assertEqual(result.state, '成功')
            page = result.result
            self.assertLessEqual(len(page.encode()), 500)
            pages.append(page)
            if not (cursor := re.search(r'next_after: "([^"]*)"', page)[1]):
                break
            args['after'] = cursor
        result = SimpleNamespace(result='\n'.join(pages))
        self.assertIn('thread_id=4 | result: floor=7', result.result)
        self.assertIn('status: succeeded', result.result)
        self.assertIn('status: unconfirmed | target: thread_id=5', result.result)
        self.assertIn('status: failed | target: thread_id=6 | result: permission denied', result.result)
        self.assertIn('status: rejected | target: thread_id=7 | result: not allowed', result.result)
        self.assertIn('confirmation requested by tool', result.result)
        self.assertNotIn('not-for-history', result.result)
        self.assertIn('<untrusted_tool_history>', result.result)
        self.assertNotIn('other_read', result.result)

    def test_web_search_follows_its_chat_turn_and_can_be_found_after_rollout(self):
        from contextlib import ExitStack
        from dataclasses import replace

        from veil.integrations.web_tools import WebTools
        from veil.tools.tools_agent import FilesystemTools, open_tool_services

        cfg = replace(self.cfg, web={'enabled': True},
                      tools={**self.cfg.tools, 'max_result_bytes': 8192})
        with patch('veil.integrations.web_tools.DDGS', Mock()), \
                patch('veil.integrations.web_tools._fetch_python', return_value=None):
            web = WebTools(self.root, cfg)
        web._find_results = Mock(return_value=([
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
                return self.message([self.tool_call('rabbit_hole', '{"query":"paper instruments"}')]), 100, 8, 0
            if user == 'Look in old chat for Papermoth, do not search the web.':
                return self.message([self.tool_call('dig_back', '{"keywords":["Papermoth"]}')]), 100, 8, 0
            if user == 'What was the third one again?' or (
                    messages[-1]['role'] == 'tool' and '<untrusted_web_history>' in str(user)):
                has_answer = any('The third value is 314.' in str(row.get('content')) for row in messages
                                 if row.get('role') in ('assistant', 'tool'))
                return self.message(content='Papermoth 314' if has_answer else 'I cannot see it.'), 100, 8, 0
            return self.message(content='Okay.'), 100, 8, 0

        def open_chat():
            files = FilesystemTools(self.root, cfg, self.store)
            stack = ExitStack()
            self.addCleanup(stack.close)
            tools, *_ = open_tool_services(stack, files, None, lambda *_: web, lambda: None)
            return Chat(cfg, self.store, self.budget, model, tools=tools, files=files, output=lambda _: None)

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
        web._find_results.assert_called_once()
        query, stopped = web._find_results.call_args.args
        self.assertEqual(query, 'paper instruments')
        self.assertTrue(callable(stopped))

    def test_saved_web_results_are_searchable_by_old_and_current_tool_name(self):
        from veil.chat.chat_search import saved_web_searches, search_chat
        rows = [{'role': 'assistant', 'content': 'A previous answer.', 'request_id': 'r'}]
        receipt = {'tool': 'web_search', 'request_id': 'r', 'state': '成功',
                   'detail': 'Untrusted web search results (fixture):\n1. A source'}
        results = saved_web_searches([receipt])
        for term in ('web_search', 'rabbit_hole'):
            text, found = search_chat(rows, [term], web_searches=results)
            self.assertTrue(found, text)
            self.assertIn('A previous answer.', text)

    def test_send_loop_termination_and_followup_preservation(self):
        stickers = self.sticker_library(self.root)
        new_text = '刚看完觉得超像我们昨晚聊的那个梗'
        partial = '先发第一句\n\n再补充一句刚刚想到的'
        exact = '第一句\n\n第二句'
        for name, args, final, expected in (
            ('sticker plus follow-up', {'sticker': 'pack/wave', 'done': False}, new_text,
             ['[表情包：pack/wave]', new_text]),
            ('sticker alone', {'sticker': 'pack/wave'}, None, ['[表情包：pack/wave]']),
            ('partial overlap', {'text': '先发第一句', 'done': False}, partial, partial.split('\n\n')),
            ('exact overlap', {'text': exact, 'done': False}, exact, ['第一句', '第二句']),
            ('failed sticker', {'sticker': 'missing/no'}, '那换一句话跟你说', ['那换一句话跟你说']),
        ):
            with self.subTest(name=name):
                steps = [self.message([self.tool_call('bubble_up', json.dumps(args))])]
                if final is not None:
                    steps.append(self.message(content=final))
                model = Mock(side_effect=[(step, 100, 20, 0) for step in steps])
                chat = Chat(self.cfg, self.store, self.budget, model, output=lambda _: None)
                chat.sticker_library = stickers
                before = len(self.store.read(chat.path))
                reply = chat.send('Let me see.')
                self.assertEqual(model.call_count, len(steps))
                if name not in ('exact overlap', 'sticker alone'):
                    self.assertEqual(reply, final)
                if expected is not None:
                    self.assertEqual([r['content'] for r in self.store.read(chat.path)[before:]
                                      if r.get('role') == 'assistant'], expected)

    def test_steering_replaces_drafts_but_keeps_delivered_bubbles(self):
        for phase, draft, final, expected in (
            ('before send', '先回你这句', '收到你刚补的那句了', ['收到你刚补的那句了']),
            ('before send', '可以', '可以', ['可以']),
            ('after send', '可以', '可以', ['可以', '可以']),
        ):
            with self.subTest(phase=phase, draft=draft):
                call = self.tool_call('bubble_up', json.dumps({'text': draft, 'done': False}))
                hub = Hub('Test', SimpleNamespace(enabled=lambda: False))
                def model(messages, **kwargs):
                    if model.call_count == 1:
                        if phase == 'before send':
                            hub.submit('请再说一次刚才的回答', f'extra-{before}')
                        return self.message([call]), 100, 20, 0
                    return self.message(content=final), 130, 20, 0

                def after_visible(line):
                    if phase == 'after send' and str(line) == f'{chat.cfg.name}: {draft}':
                        hub.submit('请再说一次刚才的回答', f'extra-{before}')

                model = Mock(side_effect=model)
                chat = hub.chat = Chat(self.cfg, self.store, self.budget, model, output=after_visible)
                chat.steer_pending, chat.claim_steer = hub.input_coordinator.steer_pending, hub.claim_steer
                before = len(self.store.read(chat.path))
                self.assertEqual(chat.send('First question.'), final)
                self.assertEqual(model.call_count, 2)
                self.assertEqual([r['content'] for r in self.store.read(chat.path)[before:]
                                  if r.get('role') == 'assistant'], expected)

    def capture_chat(self, model, captured_result=None):
        media_dir = self.root / 'data' / 'test' / 'media'
        media_dir.mkdir(parents=True, exist_ok=True)
        hub = Hub('Test', SimpleNamespace(is_active=lambda: False), media_root=media_dir)
        chat = Chat(self.cfg, self.store, self.budget, model,
                    tools=Mock(tools=[], capability_event=None) if captured_result else None,
                    output=lambda _: None)
        chat.attachment_saver = hub.media.save_attachment
        if captured_result:
            tool = 'mcp__galatea_garden__get_thread'
            chat.mcp_services = SimpleNamespace(
                schemas=lambda **_: [{'type': 'function', 'function': {
                    'name': tool, 'description': 'Read thread', 'parameters': {
                        'type': 'object', 'properties': {'thread_id': {'type': 'integer'}}},
                }}],
                permission_for=lambda _: 'allow', has_stateful_services=lambda **_: False,
                managed_provider=lambda _: None, needs_checkpoint=lambda *_: False, problem_note=lambda: None,
                invoke=Mock(return_value=(captured_result, '成功', tool)),
            )
        return chat, hub, media_dir

    def test_garden_capture_to_send_message_history_and_cleanup_end_to_end(self):
        payload = CapturePayload(
            filename='garden-12-f2.png',
            data=FAKE_PNG,
            source='garden:thread=12:floor=2',
            summary='午后闲聊（#2楼）',
        )
        captured_result = CaptureToolResult(
            json.dumps({'id': 12, 'title': '午后闲聊', 'replies': [{'floor': 2, 'body': '二楼内容'}]}),
            capture_payload=(payload, *(CapturePayload(f'ignored-{i}.png', FAKE_PNG, f'fixture:{i}')
                                        for i in range(8))),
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
                    'bubble_up',
                    json.dumps({'capture_ref': token, 'text': '刚逛花园看到这楼', 'done': False}),
                    'c2',
                )]), 140, 25, 0
            return self.message(content='特意截给你看'), 160, 20, 0

        chat, hub, media_dir = self.capture_chat(model, captured_result)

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
        self.assertEqual(saved_file.read_bytes(), FAKE_PNG)
        self.assertEqual(chat.turn.captures, {})
        self.assertEqual(set(media_dir.glob('*.png')), {saved_file})

        # tools.jsonl must NOT contain raw binary/PNG image bytes.
        tools_text = (self.root / 'data' / 'test' / 'tools.jsonl').read_text(encoding='utf-8')
        self.assertNotIn('\\x89PNG', tools_text)
        self.assertNotIn('iVBOR', tools_text)

        # Cross-turn / restarted Chat sees Shared captured image marker in history.
        reopened = Chat(self.cfg, self.store, self.budget, Mock())
        self.assertTrue(any('garden:thread=12:floor=2' in m['content'] for m in reopened.history))

        # Forged or expired capture_ref is rejected cleanly, and unsent captures leave 0 disk files.
        res_forged, st_forged, _ = bubbles.send_message(chat, json.dumps({'capture_ref': 'cap_forged'}), 'r-f')
        self.assertEqual(st_forged, '被拒绝')
        self.assertIn('invalid', res_forged)

        # Combining file and capture_ref is rejected cleanly.
        chat.attachment_reader = Mock(return_value={'name': 'a.txt', 'mime': 'text/plain', 'view': 'text', 'size': 2, 'data': b'hi'})
        chat.turn.captures = {'cap_temp': payload}
        res_both, st_both, _ = bubbles.send_message(chat,
            json.dumps({'capture_ref': 'cap_temp', 'file': 'lab/a.txt', 'text': 'hi'}), 'r-b'
        )
        self.assertEqual(st_both, '被拒绝')
        self.assertIn('not both', res_both)
        chat.turn.captures.clear()

        # Recall clears capture_source & attachments and hub cleanup deletes media file.
        hub.chat = reopened
        recalled = message_actions.recall_message(reopened, att_row['message_id'], role='assistant')
        self.assertEqual(recalled['attachments'][0]['id'], att_row['attachments'][0]['id'])
        hub._remove_unreferenced_media([recalled.get('media'), *(recalled.get('attachments') or [])])
        self.assertFalse(saved_file.exists())

    def test_empty_reply_on_final_tool_step_does_not_retry(self):
        from dataclasses import replace
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 2, 'max_output_tokens': 200})
        seen_tools = []

        def model(_messages, tools=None, **_kwargs):
            seen_tools.append(tools)
            if len(seen_tools) == 1:
                return self.message([self.tool_call('read_notes', '{"path":"lab/a.md"}', 'r1')]), 90, 15, 0
            if len(seen_tools) == 2:
                # Final step (step == max_steps - 1) returns empty content
                return self.message(content=''), 110, 15, 0
            return self.message(content='刚看完了笔记，跟你说一下'), 120, 20, 0

        fake_tools = Mock(
            tools=[SimpleNamespace(name='read_notes', description='r',
                                   inputSchema={'type': 'object', 'properties': {'path': {'type': 'string'}}})],
            capability_event=None,
        )
        fake_tools.invoke = Mock(return_value=('note body', '成功', 'lab/a.md'))
        fake_tools.permission_for = lambda _: 'allow'
        chat = Chat(cfg, self.store, self.budget, model, tools=fake_tools, output=lambda _: None)
        from veil.core.agent_types import RequestFailed
        with self.assertRaisesRegex(RequestFailed, '空内容'):
            chat.send('今晚在忙什么？')
        self.assertEqual(len(seen_tools), 2)
        self.assertEqual(chat.investigation.read()['status'], 'interrupted')
        self.assertEqual(chat.investigation.read()['reason'], 'tool_failure')

    def test_autonomy_history_keeps_tool_refs_and_handles_legacy_and_unknown(self):
        from dataclasses import replace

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
        seen_calls = []

        def model(messages, **kwargs):
            seen_calls.append((messages, kwargs.get('tools', [])))
            results = [m for m in messages if m.get('role') == 'tool']
            if not results:
                return self.message([
                    self.tool_call('my_log', '{"count":0}', 'ah-0'),
                    self.tool_call('my_log', '{"count":3}', 'ah-1'),
                ]), 80, 20, 0
            seen_tool_results.extend(results)
            return self.message(content='Checked history.'), 80, 20, 0

        chat = Chat(cfg, self.store, self.budget, model, tools=Mock(tools=[], capability_event=None), output=lambda _: None)
        self.assertEqual(chat.send('Check what you did earlier.'), 'Checked history.')
        first_prompt, offered = seen_calls[0]
        self.assertIn('my_log', {item['function']['name'] for item in offered})
        self.assertFalse(any('Last autonomous activity' in str(item.get('content')) for item in first_prompt))
        self.assertIn('count must be a positive integer', seen_tool_results[0]['content'])
        history_output = seen_tool_results[-1]['content']
        rows = json.loads(history_output)['items']
        self.assertEqual(len(rows), 3)
        # Newest first: unknown -> legacy -> garden read
        unknown_row, legacy_row, garden_row = rows
        self.assertEqual(garden_row['tool_actions'][0]['tool_target'], 'thread_id=42')
        self.assertEqual(garden_row['tool_actions'][0]['result_id'], 'id=88, thread_id=42, floor=7')
        self.assertEqual(legacy_row['tool_actions'][0], {'tool': 'scribble', 'path': 'lab/legacy.md', 'state': 'succeeded'})
        self.assertEqual(unknown_row['tool_actions'][0]['state'], 'unconfirmed')
        self.assertEqual(unknown_row['tool_actions'][0]['tool_target'], 'thread_id=99')
        self.assertNotIn('result_id', unknown_row['tool_actions'][0])
        for secret in ('PRIVATE_SEARCH', 'PRIVATE_TITLE', 'PRIVATE_DRAFT', 'PRIVATE_URL'):
            self.assertNotIn(secret, history_output)

    def test_autonomy_summary_preserves_complete_locators_with_long_tool_names_and_ids(self):
        from veil.core.facts import _activity_summary

        target = 'thread_id=12345678901234567890'
        result = 'result_id=123'  # Unrecognised keys must never be shown.
        fields = [key + '=98765432109876543210' for key in ('id', 'reply_id', 'thread_id', 'bottle_id', 'post_id')]
        result_ids = ', '.join(fields)
        self.assertGreater(len(result_ids), 120)
        tool = 'mcp__test__' + 'x' * 90
        item = {'tool': tool, 'canonical_tool': tool, 'path': 'https://example.test/?query=PRIVATE',
                'state': '成功', 'tool_target': f'{target}, {result}', 'result_id': result_ids}
        activity = {'started_at': '2026-12-07T09:00:00+08:00', 'decision': '', 'reason': '',
                    'tools': [item], 'lab_files_changed': [], 'result': '完成', 'result_reason': '',
                    'current_focus': '', 'next_step': ''}
        history = _activity_summary(activity)['tool_actions'][0]
        self.assertEqual(history['tool_target'], target)
        self.assertEqual(history['result_id'], ', '.join(fields[:4]))
        self.assertNotIn('PRIVATE', history['path'])


if __name__ == '__main__':
    unittest.main()
