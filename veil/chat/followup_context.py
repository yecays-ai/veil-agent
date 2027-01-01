"""Current facts shared by private follow-ups, chat and autonomous alarms."""
import json
import sqlite3
from datetime import datetime

from veil.core.agent_types import UserError
from veil.core.facts import stable_hash
from veil.tools.job_control import detail_page


def local_time(value):
    if not isinstance(value, str):
        raise ValueError('Use a local ISO timestamp.')
    return datetime.fromisoformat(value.strip()).astimezone()


def valid_ref(ref, chat=None):
    if not isinstance(ref, str):
        return False
    kind, _, key = ref.partition(':')
    if kind == 'chat' and chat is not None:
        from veil.chat.processing import quote_sources
        return key in quote_sources(chat, [{'reply_to': key}])
    return not ref or (kind in ('life', 'task', 'thought', 'ongoing', 'memory', 'ledger', 'garden') and bool(key.strip()))


def schedule_page(chat, args, name, rows):
    raw = '\n'.join(describe_followup(row) for row in rows)
    return detail_page(args, name, raw, stable_hash(raw), 'list', name,
                       capacity=(chat.cfg.tools or {}).get('max_result_bytes', 8192))


def describe_followup(row):
    info = {k: row[k] for k in ('id', 'due', 'note', 'ref', 'alarm_id', 'at', 'reason') if row.get(k)}
    if 'alarm_id' in row:
        info['state'] = 'waiting_for_recovery' if row.get('state') == 'claimed' else row.get('state')
    if ids := row.get('source_ids'):
        info['source'] = 'chat:' + ids[-1]
    return json.dumps(info, ensure_ascii=False)


def linked_context(chat):
    if not chat.task_tools_enabled or not chat.cfg.tools.get('enabled', True):
        return ''
    from veil.life.life_care import wake_hint

    parts = []
    try:
        if sticky := chat.life_records.sticky_directory():
            parts.append('Sticky wall (life_record list kind=sticky), IDs and revisions: ' + json.dumps(sticky))
        controller = chat.autonomy_controller
        if not chat.turn.autonomy and controller:
            stamp = datetime.now().astimezone()
            if controller.can_deliver_care(stamp):
                parts.append(wake_hint(chat.store.root / chat.cfg.id, stamp, chat, due_only=True))
    except (OSError, ValueError, UserError, sqlite3.Error):
        parts.append('Life updates unavailable.')
    return '\n'.join(filter(None, parts))
