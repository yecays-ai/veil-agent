"""Summarize the outcome of a wake without hiding the reason work stopped."""

from veil.core.facts import tool_failed, tool_state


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
