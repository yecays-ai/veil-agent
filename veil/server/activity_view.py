"""Read-only activity and runtime context for the workspace UI."""
from collections import Counter

from veil.brain.content_safety import safe_tool_activity_detail
from veil.core.agent_types import UserError
from veil.core.facts import queued_delivery
from veil.tools.tool_facts import tool_call_groups, tool_call_outcome, tool_display_state
from veil.tools.recorded_tools import recorded_tool_name, recorded_target


def _current_deliveries(chat, snapshot):
    rows, counts = snapshot
    if not any(row.get('queued_ids') for row in rows):
        return snapshot
    resolve = queued_delivery(chat.store.read_incremental(f'{chat.cfg.id}/chat.jsonl'))
    return [resolve(row.get('autonomy_run_id'), row) for row in rows], counts


def tool_activity_snapshot(hub, limit=240):
    """Derive both workspace activity and inventory counts from one ledger tail."""
    chat = hub.chat
    if chat is None:
        return [], Counter()
    name = f'{chat.cfg.id}/tools.jsonl'
    try:
        stat = (chat.store.root / name).stat()
    except FileNotFoundError:
        return [], Counter()
    active_request = getattr(getattr(chat, 'turn', None), 'request_id', None) if hub.chat_occupied else None
    subs = getattr(getattr(chat, 'user_notices', None), 'subagents', None)
    active_subagents = frozenset(subs.active) if subs else frozenset()
    key = (chat.store.root, name, stat.st_ino, stat.st_size, stat.st_mtime_ns, limit, active_request, active_subagents)
    cached = getattr(hub, '_tool_activity_cache', None)
    if cached and cached[0] == key:
        return _current_deliveries(chat, cached[1])
    try:
        rows = chat.store.read_tail(name, 6000)
    except (OSError, UserError, ValueError):
        rows = chat.store.read_tail(name, 5000)
    counts = Counter()
    projected = []
    memory_names = {'hold', 'recall', 'trace_mem', 'dream', 'letter_write', 'letter_read',
                    'letter_lock_update', 'I', 'memory_history', 'mem_shelf', 'read_memory'}

    def legacy_id(row):
        return 'legacy:' + ':'.join(str(row.get(key, '')) for key in ('request_id', 'time', 'tool', 'path'))

    for (request_id, call_id), call in tool_call_groups(rows, legacy_id):
        row, orphaned = tool_call_outcome(call)
        if not row:
            row = call[-1]
        item = {'call_id': call_id, 'request_id': request_id, 'started_at': call[0].get('time')}
        projected.append(item)
        item.update({key: row[key] for key in ('result_state', 'queued_ids') if key in row})
        item['state'] = tool_display_state(row)
        item['tool'] = recorded_tool_name(row)
        if not orphaned:
            counts[item['tool']] += 1
        item['path'] = recorded_target(row, row.get('path') or '')
        for field, text_limit in (('detail', 2000), ('tool_input', 1000)):
            if field in row and (field == 'detail' or isinstance(row[field], str)):
                item[field] = safe_tool_activity_detail(row[field], limit=text_limit)
        if row.get('tool_input_truncated') is True:
            item['tool_input_truncated'] = True
        run = row.get('autonomy_run_id')
        glance = str(run or '').startswith('glance:')
        long_task = item['tool'] in ('quest_check', 'quest_update')
        item['source'] = ('瞄一眼' if glance else '自主活动' if run else
                          '委派任务' if row.get('category') == 'delegate' else '长期任务' if long_task else '聊天')
        item['category'] = ('glance' if glance else 'memory' if item['tool'] in memory_names else
                            'long_task' if long_task else 'tool')
        if run:
            item['autonomy_run_id'] = run
        if orphaned and row.get('side_effect') and request_id != active_request and row.get('subagent_id') not in active_subagents:
            item['state'] = '结果未确认'
        if not orphaned or not row.get('state'):
            item['finished_at'] = row.get('time')
        if item['tool'] != 'ambush_screen':
            continue
        events = [event for event in call if event.get('screen_pop_event') in ('shown', 'dismissed', 'finished')]
        if not events:
            continue
        item['screen_pop_style'] = events[-1].get('screen_pop_style')
        item['screen_pop_total'] = events[-1].get('screen_pop_total', 1)
        item['screen_pop_events'] = [{'event': event['screen_pop_event'], 'time': event.get('time'),
                                      'item': event.get('screen_pop_item')} for event in events]
        total = item.get('screen_pop_total', 1)
        event_name = 'dismissed' if item.get('screen_pop_style') == 'popup' else 'finished'
        completed = {entry.get('item') for entry in item['screen_pop_events']
                     if entry.get('event') == event_name and isinstance(entry.get('item'), int)}
        item['screen_pop_state'] = ('还开着' if item.get('screen_pop_style') == 'popup' else '弹幕播放中')
        if len(completed) >= total:
            item['screen_pop_state'] = ('已关闭' if item.get('screen_pop_style') == 'popup' else '弹幕结束')
        item['detail'] = '\n'.join(
            f"{event['event']} at {event['time']}" +
            (f" (item {event['item']})" if isinstance(event.get('item'), int) else '')
            for event in item['screen_pop_events'] if event.get('time'))
    result = projected[-limit:], counts
    hub._tool_activity_cache = (key, result)
    return _current_deliveries(chat, result)

def live_context(hub, tool_snapshot, limit=10):
    """The newest context-log rows with their tool calls."""
    chat = hub.chat
    if chat is None:
        return {'turns': [], 'notes': None}
    name = f'{chat.cfg.id}/context-log.jsonl'
    try:
        stat = (chat.store.root / name).stat()
        key = (chat.cfg.id, stat.st_size, stat.st_mtime_ns, limit)
    except OSError:
        key = None
    cached = getattr(hub, '_context_log_cache', None)
    if key is not None and cached and cached[0] == key:
        rows = cached[1]
    else:
        try:
            rows = chat.store.read_tail(name, limit) if key is not None else []
        except (OSError, UserError, ValueError):
            rows = []
        if key is not None:
            hub._context_log_cache = (key, rows)
    tools, counts = tool_snapshot
    diagnostics = _recall_details(hub) if rows else {}
    by_request = {}
    for item in tools or []:
        if item.get('request_id'):
            by_request.setdefault(item['request_id'], []).append(
                {'tool': item.get('tool'), 'state': item.get('state')})
    turns = []
    for row in reversed(rows):
        if not isinstance(row, dict):
            continue
        background = row.get('background') if isinstance(row.get('background'), dict) else {}
        turns.append({
            **{key: row.get(key) for key in ('time', 'kind', 'history_rounds', 'history_total_rounds',
                'estimated_input_tokens', 'actual_input_tokens', 'completion_tokens', 'latency_seconds',
                'usage_status', 'sent')},
            'history_dropped_rounds': row.get('history_dropped_rounds') or 0,
            'history_dropped_since': row.get('history_dropped_since') or '',
            'trim_note': row.get('trim_note') or '',
            'memory_count': len(row.get('memory_ids') or []),
            'background_count': len(background.get('paragraphs') or []) + len(background.get('core') or []),
            'tools': by_request.get(row.get('request_id'), []),
            'recall': diagnostics.get(row.get('request_id')),
        })
    checkpoint = getattr(chat, 'investigation', None)
    return {'turns': turns, 'tool_inventory': _tool_inventory(chat, counts),
            'voice_style': voice_style_view(chat),
            'work_checkpoint': checkpoint.work_view() if checkpoint else None}


def _tool_inventory(chat, counts):
    # Chat publishes its completed definition snapshot; polling never starts MCP workers.
    listed = getattr(chat, 'tool_inventory_snapshot', None)
    if not isinstance(listed, dict):
        return None
    rows = [dict(row, recent_calls=counts.get(row['name'], 0))
            for row in listed.get('rows', [])]
    return {**listed, 'rows': rows, 'recent_call_total': counts.total()}


def voice_style_view(chat):
    voice_style = getattr(chat, 'voice_style', None)
    return voice_style.status(with_text=True) if voice_style is not None else None


def _recall_details(hub):
    chat = hub.chat
    name = f'{chat.cfg.id}/recall-diagnostics.jsonl'
    diagnostics = {}
    try:
        stat = (chat.store.root / name).stat()
        key = (name, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        cached = getattr(hub, '_recall_details_cache', None)
        if cached is not None and cached[0] == key:
            return cached[1]
        for item in chat.store.read_tail(name, 40):
            if isinstance(item, dict) and item.get('request_id'):
                diagnostics[item['request_id']] = {
                    **{key: list(item.get(key) or []) for key in (
                        'candidate_ids', 'ombre', 'hidden', 'vector', 'dropped', 'injected', 'opening', 'budget_dropped',
                        'items', 'reused', 'carried', 'relevant_recall') if key in item},
                    **{key: item[key] if isinstance(item.get(key), dict) else {} for key in (
                        'judge', 'budget', 'retrieval', 'degraded', 'relationship_base', 'association') if key in item},
                    'final_trim': item.get('final_trim') or '',
                    'failure': item.get('failure') or '',
                }
    except (OSError, UserError, ValueError):
        return {}
    hub._recall_details_cache = (key, diagnostics)
    return diagnostics
