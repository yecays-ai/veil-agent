"""Tell fresh tool work apart from repetition without suppressing actual actions."""

from veil.chat.chat_search import LOOP_DEDUP_TOOLS
from veil.tools.tool_access import is_live_job_poll


LOOP_MESSAGE_TOOLS = frozenset({'send_message', 'stay_silent', 'reply_later'})


def tool_result_advances(seen, key, result_hash, execution, name, args, side_effect, *, bounded):
    delivered = execution.state == '成功' and name in LOOP_MESSAGE_TOOLS
    fingerprint = (key, result_hash, execution.state)
    fresh = fingerprint not in seen
    seen.add(fingerprint)
    # Repeated reads can stop an unproductive loop, but their real results still reach the model.
    return (fresh or delivered or (bounded and name not in LOOP_DEDUP_TOOLS)
            or (execution.state == '成功' and side_effect) or is_live_job_poll(name, args, execution.result))
