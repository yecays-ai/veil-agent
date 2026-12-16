"""Tell fresh tool work apart from repetition without suppressing actual actions."""

from veil.chat.chat_search import LOOP_DEDUP_TOOLS
from veil.tools.tool_access import is_live_job_poll


LOOP_MESSAGE_TOOLS = frozenset({'send_message', 'stay_silent', 'reply_later'})


def tool_result_advances(seen, key, result_hash, execution, name, args, side_effect, compact, duplicate):
    delivered = execution.state == '成功' and name in LOOP_MESSAGE_TOOLS
    if seen is None:  # Explicitly bounded turns keep the original nudge policy.
        return not compact and (delivered or name not in LOOP_DEDUP_TOOLS or not duplicate)
    fingerprint = (key, result_hash, execution.state)
    fresh = fingerprint not in seen
    seen.add(fingerprint)
    # Identical receipts do not prove that successful writes did nothing.
    return (fresh or delivered or (execution.state == '成功' and side_effect)
            or is_live_job_poll(name, args, execution.result))
