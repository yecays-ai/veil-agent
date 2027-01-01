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


def valid_ref(ref):
    if not isinstance(ref, str):
        return False
    kind, _, key = ref.partition(':')
    return not ref or (kind in ('life', 'task', 'thought', 'ongoing', 'memory', 'ledger', 'garden') and bool(key.strip()))


def schedule_page(chat, args, name, rows):
    raw = '\n'.join(describe_followup(chat, row) for row in rows)
    return detail_page(args, name, raw, stable_hash(raw), 'list', name,
                       capacity=(chat.cfg.tools or {}).get('max_result_bytes', 8192))


def describe_followup(chat, row):
    info = {k: row[k] for k in ('id', 'due', 'note', 'ref', 'alarm_id', 'at', 'reason') if row.get(k)}
    if 'alarm_id' in row:
        info['state'] = 'waiting_for_recovery' if row.get('state') == 'claimed' else row.get('state')
    if ids := row.get('source_ids'):
        info['source'] = 'chat:' + ids[-1]
    kind, _, key = row.get('ref', '').partition(':')
    try:
        if kind in ('life', 'task', 'ledger') and not (chat.task_tools_enabled and chat.cfg.tools.get('enabled', True)):
            info['current'] = 'unavailable'
        elif kind == 'life':
            info['current'] = chat.life_records.linked_record(key)
            if info['current'] and info['current']['kind'] == 'sticky':
                info['lookup'] = 'life_record(list, kind=sticky, id)'
        elif kind == 'ongoing' and chat.profile:
            item = next((r for r in chat.profile.read()['ongoing']['items'] if r['id'] == key), None)
            info['current'] = [item['status'], item['text'][:160]] if item else None
        elif kind == 'task':
            task = chat.long_tasks.find(key)
            fields = ('title', 'status', 'waiting_for', 'next_step', 'completion_evidence', 'thought_id')
            info['current'] = {k: task[k][:160] for k in fields if task.get(k)} if task else None
        elif kind == 'thought':
            from veil.chat.message_actions import private_note_sources
            idea = chat.thoughts.offer(private_note_sources(chat), can_browse=False).get(key)
            info['open_idea'] = idea[2][:160] if idea else None
            if idea and chat.task_tools_enabled:
                info['tasks'] = chat.long_tasks.for_thought(key)
        elif kind == 'ledger':
            from veil.life.bookkeeping import linked_transaction
            info['current'] = linked_transaction(chat, key)
            info['lookup'] = 'ledger(view, id)'
        elif kind == 'garden':
            info['lookup'] = 'get_my_status / list_notifications'
            wake = getattr(chat.bg, 'wake_reason', None)
            if isinstance(wake, dict) and wake.get('source') == 'garden':
                info['garden_events'] = wake['reasons']
        elif kind == 'memory':
            info['lookup'] = 'read_memory'
    except (OSError, ValueError, UserError, sqlite3.Error, KeyError, TypeError):
        info['current'] = 'unavailable'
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
