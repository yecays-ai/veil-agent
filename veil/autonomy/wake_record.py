"""Summarize the outcome of a wake without hiding the reason work stopped."""

import json
from decimal import Decimal

from veil import prompts
from veil.core.agent_types import UserError
from veil.core.capability_state import capability_record
from veil.core.facts import (
    activity_actions,
    activity_history,
    daily_activity_stats,
    stable_hash,
    wrap_untrusted_tool_data,
)
from veil.tools.job_control import detail_page, directory_page


def finish_turn(record, turn, answer, cfg, activity, *, interrupted, budget_exhausted):
    record.pop('awaiting_delivery', None)
    record.pop('program_stop_reason', None)
    if turn is not None:
        record['tools'].extend(dict(item) for item in turn.tool_summaries)
    actual = (turn.actual_model or {}) if turn is not None else {}
    record['model'] = str(actual.get('label') or actual.get('model') or '')
    stop = turn.tool_stop_reason if turn is not None else ''
    if answer is not None:
        note = '' if stop and answer.strip() == stop else answer.strip()[:1000]
        quiet = '本次安静结束。' if turn and turn.has_private_update else '本次没有留下想法。'
        record.update(note=note, reason='', decision=note[:300] or quiet)
        if interrupted or (turn and turn.autonomy_interrupted):
            record.update(result='被打断', result_reason='在当前工具步骤后让位给聊天、暂停或服务退出。')
        elif turn and turn.autonomy_budget_reason is not None:
            budget_exhausted = True
            record.update(result='搁置', result_reason=turn.autonomy_budget_reason or '后台预算池或程序总预算已到上限。')
        elif turn and turn.autonomy_limit == 'cost':
            cap = record.get('allocated_cny')
            amount = f'约 ¥{Decimal(cap):.6f} ' if cap is not None else ''
            record.update(result='搁置', result_reason=f'达到本次动态分配{amount}的停止开工具阈值。')
        elif turn and turn.autonomy_limit == 'steps':
            limit = activity.autonomy_settings(cfg).get('max_tool_steps', (cfg.tools or {}).get('max_steps', 1))
            stop = f'达到每次 {limit} 个工具步骤的硬上限。'
        elif not activity.enabled():
            record.update(result='被打断', result_reason='自主活动已暂停。')
        elif any(i.get('queued_ids') for i in record['tools']):
            record.update(result='搁置', result_reason='消息已排队，尚未确认送达。', awaiting_delivery=True)
        else:
            record.update(result='已结束', result_reason=f'按 {cfg.name} 本次决定结束。')
    if stop and not budget_exhausted and record.get('result') != '被打断':
        record.update(result='搁置', result_reason=stop, program_stop_reason=stop)
        if not record.get('note'):
            record['decision'] = '本次因程序限制中断。'


def wake_actions(store, character, run_id):
    from veil.tools.tool_facts import interrupted_wake_tools
    rows = store.read_incremental(f'{character}/tools.jsonl')
    # Paging the wake must not append the query itself to the history being read.
    actions = interrupted_wake_tools((row for row in rows if not row.get('wake_query')), run_id)
    return activity_actions({'tools': actions}, per_call=True)


def wake_quota_fact(chat):
    controller = chat.autonomy_controller
    if controller is None:
        return ''
    used, limit = controller._eligible_count(), controller.daily_max_runs
    return f'Autonomous wakes today: {used}/{limit} used ({max(0, limit - used)} left).'


def read_activity(chat, args):
    name = 'my_log'
    if not isinstance(args, dict):
        return 'Choose a my_log view.', '被拒绝', name
    view = args.get('view', 'detail' if args.get('activity_id') else 'recent')
    if view == 'capabilities' and not chat.turn.dream:
        record = capability_record(chat.store.root / chat.cfg.id / 'capabilities.json')
        return record or 'No capability changes are recorded yet.', '成功', name
    if view == 'alarms' and chat.autonomy_controller and not chat.turn.dream:
        alarms = {a['alarm_id']: a for a in chat.autonomy_controller._pending_alarms(recovering=True)}
        for alarm in alarms.values():
            if alarm['state'] == 'claimed':
                alarm['state'] = 'waiting_for_recovery'
        return directory_page(args, 'alarms', list(alarms), alarms.get, ('alarm_id', 'at', 'reason', 'ref', 'state'))
    if view == 'current':
        if not chat.turn.autonomy or chat.turn.dream or not chat.bg or not chat.bg.run_id:
            return 'No current wake.', '被拒绝', name
        key = chat.bg.run_id
        rows = wake_actions(chat.store, chat.cfg.id, key)
        page, state, _ = detail_page(args, key, json.dumps(rows, ensure_ascii=False), stable_hash(rows), 'wake_id', name)
        if state != '成功':
            return page, state, name
        return wrap_untrusted_tool_data('host_output', prompts.text('safety.untrusted_host_output'), page), state, name
    if view == 'wakes_today':
        return wake_quota_fact(chat) or 'The wake count is unavailable here.', '成功', name
    if view == 'today_stats':
        rows = chat.store.read_incremental(f'{chat.cfg.id}/autonomy.jsonl')
        return json.dumps(daily_activity_stats(rows), ensure_ascii=False), '成功', name
    if view not in ('recent', 'directory', 'detail'):
        return 'Choose a view offered by my_log.', '被拒绝', name
    try:
        pending_only = args.get('pending_only', False)
        if type(pending_only) is not bool or (pending_only and not chat.turn.dream):
            raise UserError('pending_only=true is available during Dream only.')
        fields = {k: args[k] for k in ('query', 'after', 'created_from', 'created_to', 'activity_id', 'offset', 'version', 'limit') if k in args}
        result = activity_history(chat.store, chat.cfg, args.get('count', None if view == 'directory' else 3),
                                  view=view, result_limit=(chat.cfg.tools or {}).get('max_result_bytes', 8192),
                                  pending_ids=chat.turn.dream_pending.get(name, frozenset()) if pending_only else None,
                                  include_unconfirmed=not chat.turn.dream, **fields)
        return result, '成功', name
    except UserError as exc:
        return str(exc), '被拒绝', name
