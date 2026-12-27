"""Summarize the outcome of a wake without hiding the reason work stopped."""

from decimal import Decimal

from veil.core.facts import tool_failed, tool_state


def finish_turn(record, turn, answer, cfg, activity, *, interrupted, budget_exhausted):
    record.pop('waiting_for_delivery', None)
    record.pop('program_stop_reason', None)
    if turn is not None:
        record['tools'].extend(dict(item) for item in turn.tool_summaries)
    actual = (turn.actual_model or {}) if turn is not None else {}
    record['model'] = str(actual.get('label') or actual.get('model') or '')
    if answer is not None:
        note = answer.strip()[:1000]
        quiet = '本次安静结束。' if turn and turn.has_private_update else '本次没有留下想法。'
        record.update(note=note, reason='', decision=note[:300] or quiet)
        if interrupted or (turn and turn.autonomy_interrupted):
            record.update(result='被打断', result_reason='在当前工具步骤后让位给聊天、暂停或服务退出。')
        elif turn and turn.autonomy_budget_limited:
            budget_exhausted = True
            record.update(result='搁置', result_reason=turn.autonomy_budget_reason or '后台预算池或程序总预算已到上限。')
        elif turn and turn.autonomy_cost_limited and not turn.autonomy_step_limited:
            cap = record.get('allocated_cny')
            amount = f'约 ¥{Decimal(cap):.6f} ' if cap is not None else ''
            record.update(result='搁置', result_reason=f'达到本次动态分配{amount}的停止开工具阈值；可能另有收尾调用。')
        elif turn and turn.autonomy_step_limited:
            limit = activity.autonomy_settings(cfg).get('max_tool_steps', (cfg.tools or {}).get('max_steps', 1))
            record.update(result='搁置', result_reason=f'达到每次 {limit} 个工具步骤的硬上限。')
        elif not activity.enabled():
            record.update(result='被打断', result_reason='自主活动已暂停。')
        elif any(i.get('queued_call_id') for i in record['tools']):
            record.update(result='搁置', result_reason='消息已排队，尚未确认送达。', waiting_for_delivery=True)
        else:
            record.update(result='完成' if any(i.get('state') == '成功' for i in record['tools']) else '搁置',
                          result_reason=f'按 {cfg.name} 本次决定结束。')
    finish_result(record, turn.tool_stop_reason if turn is not None else '', budget_exhausted)


def finish_delivery(record, state):
    if any(t.get('queued_call_id') for t in record['tools']):
        return
    if record.pop('waiting_for_delivery', False) and not record.get('program_stop_reason'):
        if state == '成功':
            record.update(result='完成', result_reason='排队的消息已送达。')
        elif state == '已停止':
            record.update(result='被打断', result_reason='排队的消息已取消。')
    finish_result(record, '', False)


def finish_result(record, stop, budget_exhausted):
    successful = any(item.get('state') in ('成功', '部分完成') for item in record['tools'])
    failures = [item for item in record['tools'] if tool_failed(item)]
    if stop and not budget_exhausted and record['result'] != '被打断':
        record['result'] = '部分完成' if successful else '失败'
        record['result_reason'] = stop
        record['decision'] = '本次因程序限制中断。'
        record['program_stop_reason'] = stop
    elif record['result'] == '完成' and any(item.get('state') == '已降级' for item in record['tools']) and not failures:
        record['result'] = '部分完成' if successful else '搁置'
        record['result_reason'] = '有窗口未读取，详见工具记录。'
    elif record['result'] == '失败' and successful:
        record['result'] = '部分完成'
    elif record['result'] in ('完成', '搁置') and failures:
        record['result'] = '部分完成' if successful else '失败'
        if not budget_exhausted:
            record['result_reason'] = '未成功或结果不可用的工具操作：' + '、'.join(
                item['tool'] + '（' + tool_state(item) + '）' for item in failures)
