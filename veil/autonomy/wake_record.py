"""Summarize the outcome of a wake without hiding the reason work stopped."""

from decimal import Decimal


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
            record.update(result='搁置', result_reason=f'达到本次动态分配{amount}的停止开工具阈值；可能另有收尾调用。')
        elif turn and turn.autonomy_limit == 'steps':
            limit = activity.autonomy_settings(cfg).get('max_tool_steps', (cfg.tools or {}).get('max_steps', 1))
            record.update(result='搁置', result_reason=f'达到每次 {limit} 个工具步骤的硬上限。')
        elif not activity.enabled():
            record.update(result='被打断', result_reason='自主活动已暂停。')
        elif any(i.get('queued_ids') for i in record['tools']):
            record.update(result='搁置', result_reason='消息已排队，尚未确认送达。', awaiting_delivery=True)
        else:
            record.update(result='已结束', result_reason=f'按 {cfg.name} 本次决定结束。')
    if stop and not budget_exhausted and record['result'] != '被打断':
        record.update(result='搁置', result_reason=stop, program_stop_reason=stop)
        if not record.get('note'):
            record['decision'] = '本次因程序限制中断。'
